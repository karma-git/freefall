"""The macOS VM backend: Tart (Apple Virtualization), pinned in README.md.

Each case starts from a fresh APFS clone of the base image (instant, and
nothing a case does survives it), boots it headless, and talks to the test
user over ssh with a key of its own (no host ssh config, keys or agent):

  tart clone <base> <vm>; tart run <vm> --no-graphics; tart ip <vm> --wait 120
  ssh tester@<ip> -- <start steps, the agent, the pass check>
  tart stop <vm>; tart delete <vm>

The agent runs inside the VM, on the VM's own screen, never the host's. A
case with one request runs Freefall's CLI there (`helpers/run_agent.sh`
hands it to the agent service in the test user's GUI session). A case with
followups sends every request the way a user does, typed into the app's
input, each at its own time while the earlier ones may still run: the CLI
cannot take a second request, and only a request sent while a task runs
shows whether the build queues it or refuses it as busy.

Not yet run against a real VM: there was no room for one on the machine this
was written on. Command construction is unit-tested.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import vocab

TART_VERSION = "2.43.0"
TART_SHA256 = "5816bc7d7c292bea1255a0f6a394d3765b07fe776ed899cf8e8de4459a2c1411"  # tart.tar.gz of that release
ROOT = Path(__file__).resolve().parents[2]
SSH_KEY = ROOT / ".scratch" / "e2e" / "vm" / "id_ed25519"
KNOWN_HOSTS = ROOT / ".scratch" / "e2e" / "vm" / "known_hosts"
HELPERS = '"$HOME/E2E/helpers"'
APP_RUNS = "$HOME/E2E/app-runs"  # where the app's brain writes its session logs (README)
WAIT_TIMED_OUT = 124  # helpers/wait_app.sh: not every run ended in time


@dataclass
class Completed:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def passed_or_unreadable(node: dict, res: Completed, reads: list | None = None) -> bool:
    """A check leaf's result: exit 0 passes. A page word (real_words.READS_PAGE)
    that exits real_words.UNREADABLE could not read the page: that raises a
    "harness: ..." error, so the case is a harness problem, not a fail. A page
    word that fails says what it read (its `read:` line), kept in `reads`."""
    from . import real_words

    name, _ = vocab.split(node, "check")
    page = name in getattr(real_words, "READS_PAGE", ())
    if res.returncode == getattr(real_words, "UNREADABLE", None) and page:
        why = (res.stderr or "").strip().splitlines()
        last = why[-1][:400] if why else ""
        raise RuntimeError(last if last.startswith("harness:") else f"harness: {name} could not read the page")
    if res.returncode != 0 and page and reads is not None:
        seen = [ln[:700] for ln in (res.stderr or "").splitlines() if ln.startswith("read: ")]
        reads.append({"check": node, "read": seen[-1] if seen else "read: nothing (no read line)"})
    return res.returncode == 0


# The automatic login's desktop is up: the ssh user's Dock and Finder run.
DESKTOP_UP = 'pgrep -u "$(id -u)" -x Dock >/dev/null && pgrep -u "$(id -u)" -x Finder >/dev/null'
DESKTOP_SETTLE_S = 3.0

# The seed's Calendar events sit at day offsets from the day it ran ("Team
# standup" tomorrow), so a base or image from another day starts those cases
# with the events on the wrong days: "move tomorrow's standup" finds none,
# while the oracle, which finds an event by its title, still passes. The day:
# the local base's save (~/E2E/base/saved_at, UTC), else the seed script's
# own record (~/E2E/seed_day, --print-seed). Then today, on the machine.
SEED_DAY = (
    'b="$HOME/E2E/base/saved_at"; '
    'if [ -f "$b" ]; then date -r "$(date -j -u -f %Y-%m-%dT%H:%M:%SZ "$(cat "$b")" +%s)" +%F; '
    'elif [ -f "$HOME/E2E/seed_day" ]; then cat "$HOME/E2E/seed_day"; fi; date +%F'
)


def uses_seed_dates(case: dict) -> bool:
    """A case that reads or changes the seeded Calendar events: its app is
    Calendar, or a step or check of it is an event word."""
    if case.get("app") == "Calendar":
        return True
    text = json.dumps([case.get(k) for k in ("start", "check", "oracle", "task_checks")])
    return '"event_' in text


def seed_day_problem(out: str) -> str | None:
    """SEED_DAY's output (the seed day, then today): a harness error when the
    base was seeded on another day or the day is unknown, None when it is today."""
    days = [ln.strip() for ln in (out or "").splitlines() if ln.strip()]
    if len(days) < 2:
        return (
            "harness: the base has no seed day (~/E2E/base/saved_at or ~/E2E/seed_day), so its Calendar "
            "events may be on the wrong days: seed it again (README, Building the base image)"
        )
    seeded, today = days[-2], days[-1]
    if seeded != today:
        return (
            f"harness: the base was seeded on {seeded} and today is {today}: its Calendar events are on "
            "the wrong days; seed and save the base again (README, Building the base image)"
        )
    return None


# Exit codes of a check command that never answered: run_process's timeout and
# missing program, and ssh's own failure.
CHECK_ERROR_CODES = (124, 127, 255)
# AppleScript errors where the check never got an answer from the app: not
# running (-600), connection gone (-609), AppleEvent timed out (-1712), not
# allowed to send it (-1743), could not launch (-10810).
APPLE_EVENT_ERRORS = (-600, -609, -1712, -1743, -10810)


def check_error(res: Completed) -> str | None:
    """Why a check command could not answer, None when it answered (passed or
    failed): it timed out, could not run, or its AppleScript could not reach
    the app (APPLE_EVENT_ERRORS). Such a leaf reads as failed, so a
    deliberate wrong run would look caught when the check only broke:
    runner.run_oracle_local counts it as not caught. An error that means the
    thing is not there (-1728 can't get, -1719 bad index) is an answer."""
    err = (res.stderr or "").strip()
    last = err.splitlines()[-1][:300] if err else ""
    if res.returncode in CHECK_ERROR_CODES:
        return last or f"exit {res.returncode}"
    if res.returncode != 0 and "execution error" in err:
        code = re.search(r"\((-?\d+)\)\s*$", last)
        if code and int(code.group(1)) in APPLE_EVENT_ERRORS:
            return last
    return None


def run_process(argv: list[str], timeout: float) -> Completed:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return Completed(127, "", f"{argv[0]} not found")
    except subprocess.TimeoutExpired:
        return Completed(124, "", f"{argv[0]} timed out after {timeout:g} s")
    return Completed(p.returncode, p.stdout, p.stderr)


def split_files(text: str) -> dict[str, str]:
    """`=== name` sections (fetch_command) back into {name: content}."""
    out: dict[str, str] = {}
    name = None
    for line in text.splitlines(keepends=True):
        if line.startswith("=== "):
            name = line[4:].strip()
            out[name] = ""
        elif name is not None:
            out[name] += line
    return out


@dataclass
class TartVM:
    base: str = "freefall-e2e-base"
    name: str = "freefall-e2e-case"
    user: str = "tester"
    key: Path = SSH_KEY
    known_hosts: Path = KNOWN_HOSTS
    tart: str = "tart"
    run: Callable[[list[str], float], Completed] = run_process
    spawn: Callable[[list[str]], object] = field(default=lambda argv: subprocess.Popen(argv))
    ip: str | None = None
    commands: list[list[str]] = field(default_factory=list)
    timed_out: bool = False  # the last run_agent: the app did not finish every request in time
    via_app: bool = False  # every request typed into the app, not only a case's followups
    page_reads: list = field(default_factory=list)  # what failed page words read (passed_or_unreadable)
    check_errors: list = field(default_factory=list)  # check leaves that could not answer (check_error)

    def _do(self, argv: list[str], timeout: float = 120.0, check: bool = True) -> Completed:
        self.commands.append(argv)
        res = self.run(argv, timeout)
        if check and res.returncode != 0:
            raise RuntimeError(f"{' '.join(argv[:3])} failed ({res.returncode}): {res.stderr.strip()[:300]}")
        return res

    def reset(self) -> None:
        """A fresh clone of the base image, booted, with ssh answering."""
        self.stop()
        self._do([self.tart, "clone", self.base, self.name])
        # Nothing of the host's reaches the guest: no clipboard, no sound.
        argv = [self.tart, "run", self.name, "--no-graphics", "--no-clipboard", "--no-audio"]
        self.commands.append(argv)
        self.spawn(argv)
        self.ip = self._do([self.tart, "ip", self.name, "--wait", "120"], timeout=150).stdout.strip()
        if not self.ip:
            raise RuntimeError("tart ip returned no address")
        for _ in range(60):
            if self.exec("true", timeout=10, check=False).returncode == 0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("ssh to the VM did not answer")
        # ssh answers before the automatic login has finished: a case's
        # `open -a` then had no window server. Wait for the user's desktop.
        for _ in range(45):
            if self.exec(DESKTOP_UP, timeout=10, check=False).returncode == 0:
                time.sleep(DESKTOP_SETTLE_S)
                return
            time.sleep(2)
        raise RuntimeError("harness: the VM's desktop did not come up (no Dock and Finder for the login user)")

    def stop(self) -> None:
        self._do([self.tart, "stop", self.name], check=False)
        self._do([self.tart, "delete", self.name], check=False)

    def ssh_argv(self, command: str) -> list[str]:
        if not self.ip:
            raise RuntimeError("the VM is not running")
        return [
            "ssh",
            "-F",
            "/dev/null",  # not the host's ssh config
            "-i",
            str(self.key),
            "-o",
            "IdentitiesOnly=yes",  # only this key, never the host's others
            "-o",
            "IdentityAgent=none",  # and never the host's ssh agent
            "-o",
            "ForwardAgent=no",
            "-o",
            f"UserKnownHostsFile={self.known_hosts}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "BatchMode=yes",
            f"{self.user}@{self.ip}",
            "--",
            "/bin/bash -c " + shlex.quote(command),
        ]

    def exec(self, command: str, timeout: float = 120.0, check: bool = True) -> Completed:
        return self._do(self.ssh_argv(command), timeout=timeout, check=check)

    # ------------------------------------------------------------- a case
    def setup(self, case: dict) -> None:
        if uses_seed_dates(case):
            problem = seed_day_problem(self.exec(SEED_DAY, timeout=30, check=False).stdout)
            if problem:
                raise RuntimeError(problem)
        for step in case["start"]["steps"]:
            cmd = vocab.guest_step(step)
            if cmd:
                self.exec(cmd)
        problem = vocab.start_problem(case, self.check_leaf)
        if problem:
            raise RuntimeError(problem)

    @staticmethod
    def requests(case: dict) -> list[tuple[float, str]]:
        return [(0.0, case["goal"])] + [(float(f["after_s"]), f["text"]) for f in case.get("followups", [])]

    def agent_command(self, case: dict, provider: str, live: bool) -> str:
        """One guest command that sends every request at its own time, all in
        flight together, and waits for them: a followup is never held back
        until the task before it ends."""
        runs = f"$HOME/E2E/runs/{case['id']}"
        mode = "app" if case.get("followups") or self.via_app else ("live" if live else "dry-run")
        parts = []
        for i, (after, text) in enumerate(self.requests(case)):
            words = [str(i), str(case["timeout_s"]), provider, mode, f"{after:g}", text]
            parts.append(f'{HELPERS}/run_agent.sh "{runs}" ' + " ".join(shlex.quote(w) for w in words) + " &")
        n = len(parts)
        tail = "wait"
        if mode == "app":
            # The app runs them in its own session: wait for every run to end there.
            tail += f'; {HELPERS}/wait_app.sh "{APP_RUNS}" {n} {int(case["timeout_s"])}'
        return " ".join(parts) + " " + tail

    @staticmethod
    def fetch_command(case: dict) -> str:
        runs = f"$HOME/E2E/runs/{case['id']}"
        return (
            f'for f in "{runs}"/*.jsonl "{runs}"/*.wall "{APP_RUNS}"/*.jsonl; do [ -e "$f" ] || continue; '
            'printf \'=== %s\\n\' "$(basename "$f")"; cat "$f"; printf \'\\n\'; done; true'
        )

    def run_agent(self, case: dict, provider: str, live: bool) -> list[tuple[float | None, str]]:
        """Run the case's requests; returns its run logs as (send time, JSONL)
        in request order, for record.join."""
        n = len(self.requests(case))
        res = self.exec(self.agent_command(case, provider, live), timeout=case["timeout_s"] * n + 120, check=False)
        # wait_app.sh's own code for "the app never finished every request".
        self.timed_out = res.returncode == WAIT_TIMED_OUT
        files = split_files(self.exec(self.fetch_command(case)).stdout)
        logs = sorted(k for k in files if k.endswith(".jsonl"))
        walls = []
        for k in sorted(k for k in files if k.endswith(".wall")):
            try:
                walls.append(float(files[k].strip()))
            except ValueError:
                walls.append(None)
        if len(logs) == len(walls):
            return [(walls[i], files[k]) for i, k in enumerate(logs)]
        return [(None, files[k]) for k in logs]

    def check_leaf(self, node: dict) -> bool:
        """One VM word of a pass check: its guest command exits 0."""
        command = vocab.guest_check(node)
        if command is None:
            raise ValueError(f"{node} reads the agent's record, not the VM")
        res = self.exec(command, timeout=60, check=False)
        why = check_error(res)
        if why:
            self.check_errors.append({"check": node, "error": why})
        return passed_or_unreadable(node, res, self.page_reads)
