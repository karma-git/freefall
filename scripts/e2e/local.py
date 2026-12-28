"""The suite on this Mac itself: a backend for a machine that is the test VM.

A cloud macOS machine is often a VM with no nested virtualization, so Tart
cannot clone a VM per case inside it. `--backend local` runs the same guest
commands (start steps, the agent, the pass checks) in this machine's own
shell, with the same helpers as the Tart image (tests/e2e_macos/helpers):

  local_reset.sh restore   before each case: the apps quit, the test user's
                           files, app data and settings put back from the
                           base copy saved once after seeding
  agent_service.sh         started here as a child, not as a LaunchAgent
  freefall serve --runs-dir     a brain for the app to use (Settings > Brain with
                           Start the brain automatically off), for the cases
                           that type into the app

It types and clicks as the logged-in user and rewrites that user's files, so
it refuses to start on any machine without the test VM marker
(/etc/freefall-e2e-vm, README "The agent in the VM"), which no host has.

API keys reach only the processes started here, through their environment:
the runner passes the keys it was started with (and nothing else) to the
agent service and the brain, and never writes them anywhere.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .tart import HELPERS, Completed, TartVM, run_process

MARKER = Path("/etc/freefall-e2e-vm")  # fixed on purpose, as in agent_service.sh
CHECKOUT_HELPERS = Path(__file__).resolve().parents[2] / "tests" / "e2e_macos" / "helpers"
MARKER_TEXT = "freefall-e2e-vm"


class NotTestVM(RuntimeError):
    pass


def is_test_vm(marker: Path = MARKER) -> bool:
    try:
        return marker.read_text(encoding="utf-8").strip() == MARKER_TEXT
    except OSError:
        return False


def popen(argv: list[str], env: dict[str, str], log: Path) -> subprocess.Popen:
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fh:
        # Its own process group, so close() also ends the runs it started.
        return subprocess.Popen(
            argv, env=env, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True
        )


BRAIN_PORT = 8765  # the brain's default port (freefall serve), where the app connects
# Quits the Freefall app the way local_reset.sh does: a polite quit with an
# 8 s cap, then a hard stop if it is still running.
QUIT_APP = (
    "/usr/bin/perl -e 'alarm 8; exec @ARGV' /usr/bin/osascript -e "
    '\'if application "Freefall" is running then tell application "Freefall" to quit\' >/dev/null 2>&1; '
    "sleep 1; pkill -9 -x Freefall 2>/dev/null; true"
)


def port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    """Something accepts connections on host:port."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


@dataclass
class LocalMac(TartVM):
    marker: Path = MARKER
    home: Path = field(default_factory=Path.home)
    # The run's environment additions for the agent service and the brain:
    # its keys and the decider. Never logged, never written to a file.
    env: dict[str, str] = field(default_factory=dict)
    python: str = ""  # the Freefall venv's python (default ~/freefall/.venv/bin/python, as agent_service.sh)
    launch: Callable[[list[str], dict[str, str], Path], object] = popen
    run: Callable[[list[str], float], Completed] = run_process
    port_open: Callable[[str, int], bool] = port_open
    processes: list = field(default_factory=list)
    # --trace-gate: the brain runs through helpers/brain_trace.py, which adds
    # gate verdicts and client.state arrivals to each session's run log.
    trace: bool = False
    # The app's mode when the run's first case was reset; None until then.
    app_mode: str | None = None

    def __post_init__(self) -> None:
        if not is_test_vm(self.marker):
            raise NotTestVM(
                f"refusing to run: {self.marker} is missing, so this is not the Freefall e2e test VM "
                "(tests/e2e_macos/README.md, The agent in the VM)"
            )
        if not self.python:
            self.python = str(self.home / "freefall" / ".venv" / "bin" / "python")
        self.user = os.environ.get("USER", self.user)
        self.ip = "local"

    def stale_helpers(self, checkout: Path = CHECKOUT_HELPERS) -> list[str]:
        """The checkout's helpers that ~/E2E/helpers (what every guest command
        runs, a copy or a link to one checkout's helpers) lacks or holds
        another version of. A link to an older checkout ran the old reset:
        Dark mode it did not clear leaked into the next case, and only a
        deliberate wrong run showed it."""
        installed = self.home / "E2E" / "helpers"
        stale = []
        for f in sorted(checkout.iterdir()):
            if f.is_file():
                there = installed / f.name
                if not there.is_file() or there.read_bytes() != f.read_bytes():
                    stale.append(f.name)
        return stale

    # ------------------------------------------------------------ commands
    def ssh_argv(self, command: str) -> list[str]:
        return ["/bin/bash", "-c", command]

    def exec(self, command: str, timeout: float = 120.0, check: bool = True) -> Completed:
        return self._do(self.ssh_argv(command), timeout=timeout, check=check)

    # ------------------------------------------------------------ the run
    def child_env(self) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
        return {**base, **self.env}

    def start(self) -> None:
        """The agent service and the app's brain, once for the whole run."""
        if self.run(["/usr/bin/pgrep", "-f", "agent_service.sh"], 10).returncode == 0:
            raise RuntimeError(
                "an agent service is already running (a LaunchAgent?): stop it, or two services would take each request"
            )
        # A brain left serving by a run that was killed: this run's brain could not
        # bind (port in use) and the app would use the old one, old Python and all.
        if self.run(["/usr/bin/pgrep", "-f", "serve --runs-dir"], 10).returncode == 0 or self.port_open(
            "127.0.0.1", BRAIN_PORT
        ):
            raise RuntimeError(
                f"a brain is already serving (127.0.0.1:{BRAIN_PORT} or a 'serve --runs-dir' process, left by a "
                "killed run?): stop it, or the app would use that brain instead of this run's"
            )
        env = self.child_env()
        logs = self.home / "E2E" / "logs"
        self.processes.append(
            self.launch(
                ["/bin/bash", str(self.home / "E2E" / "helpers" / "agent_service.sh")], env, logs / "service.log"
            )
        )
        entry = [str(self.home / "E2E" / "helpers" / "brain_trace.py")] if self.trace else ["-m", "freefall.cli"]
        brain = [self.python, *entry, "serve", "--runs-dir", str(self.home / "E2E" / "app-runs")]
        self.processes.append(self.launch(brain, env, logs / "brain.log"))

    def close(self) -> None:
        # The app first, then its brain: a brain stopped under a running app
        # reads to the app as a lost connection, and its "Lost the brain.
        # Reconnecting" toast lands on the last case's video right after a
        # correct answer (real-009-multiply, 26 Dec 2026). The next reset quits
        # the app anyway, so nothing a case checks changes.
        if self.processes:
            self.exec(QUIT_APP, timeout=30, check=False)
        for p in self.processes:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (OSError, AttributeError):
                continue
        for p in self.processes:
            try:
                p.wait(timeout=10)
            except (subprocess.TimeoutExpired, AttributeError):
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except (OSError, AttributeError):
                    pass
        self.processes = []

    def setup(self, case: dict) -> None:
        """The case's start steps, after writing the case where the traced brain
        reads it (helpers/brain_trace.py answers the case's expected_asks yes)."""
        f = self.home / "E2E" / "current-case.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(case), encoding="utf-8")
        super().setup(case)

    def app_mode_now(self) -> str:
        """The app's mode setting (Dry-run, Background, Drive, Guide), "" when unset."""
        r = self.exec("defaults read ai.freefall.app mode", timeout=30, check=False)
        return r.stdout.strip() if r.returncode == 0 else ""

    def reset(self) -> None:
        """Back to the base state: what a fresh clone of the base image is for Tart.

        Then the mode guard: the app's mode must still be the one the run
        started in. A click on the app's own panel can switch it (in one early Drive
        run, every case from multi-004 on ran in Dry-run); the case then
        fails here as harness, naming the mode it found, instead of the mode
        being put back quietly, so the case where it flipped shows."""
        self.exec(f"{HELPERS}/local_reset.sh restore", timeout=600)
        if self.app_mode is None:
            self.app_mode = self.app_mode_now()
            return
        found = self.app_mode_now()
        if found != self.app_mode:
            raise RuntimeError(
                f"harness: the app's mode is {found or 'unset'!r}, the run started in {self.app_mode or 'unset'!r} "
                "(defaults ai.freefall.app mode); the previous case changed it"
            )

    def stop(self) -> None:
        """Nothing to delete: the next reset puts everything back."""
