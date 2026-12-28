"""The real set on a Windows or Linux test box itself: `--backend host`.

The machine the runner runs on is the test box (a throwaway cloud machine).
Each case's start steps and checks run in its own shell, PowerShell on
Windows and bash on Linux (scripts/e2e/real_words.py), and the agent runs
as a command per request:

    --agent-cmd 'freefall-windows --live --text {goal}' --agent-runs <dir>

`{goal}` is replaced by the request's words (one argument). The run logs
are the JSONL files the brain writes in `--agent-runs` during the case.

It types and clicks as the logged-in user and rewrites that user's files,
so it refuses to start on a machine without the test-box marker: the file
/etc/freefall-e2e-vm on Linux, C:\\ProgramData\\freefall-e2e-vm on Windows,
holding the line `freefall-e2e-vm` (the same marker as the macOS VM).

API keys reach only the agent's process, and only with --live.
Stdlib only.
"""

from __future__ import annotations

import json
import os
import platform as _platform
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import real_words, vocab
from .tart import Completed, run_process

ROOT = Path(__file__).resolve().parents[2]
HELPERS = ROOT / "tests" / "e2e_macos" / "helpers"
MARKER_TEXT = "freefall-e2e-vm"
WAIT_TIMED_OUT = 124


class NotTestBox(RuntimeError):
    pass


def this_platform() -> str:
    system = _platform.system()
    return {"Windows": "windows", "Linux": "linux", "Darwin": "macos"}.get(system, system.lower())


def marker_path(platform: str) -> Path:
    if platform == "windows":
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "freefall-e2e-vm"
    return Path("/etc/freefall-e2e-vm")


def is_test_box(marker: Path) -> bool:
    try:
        return marker.read_text(encoding="utf-8").strip() == MARKER_TEXT
    except OSError:
        return False


def shell_argv(platform: str, command: str) -> list[str]:
    if platform == "windows":
        return ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", command]
    return ["/bin/bash", "-c", command]


def agent_argv(template: str, goal: str, private: str | None = None) -> list[str]:
    """The agent command for one request: `{goal}` becomes one argument, and
    `{private}` the case app's process name (and `{seconds}` the agent's time
    limit, see with_seconds) (Background on Windows binds to
    a running app: `--mode background --private {private}`)."""
    words = shlex.split(template)
    if "{goal}" not in words:
        raise ValueError("--agent-cmd must have {goal} as one of its words")
    if "{private}" in words and not private:
        raise ValueError("this case's app has no process name for {private}")
    return [goal if w == "{goal}" else private if w == "{private}" else w for w in words]


def with_seconds(argv: list[str], timeout_s: int) -> list[str]:
    """`{seconds}`: the agent's own time limit, 5 s inside the case's."""
    return [str(max(10, timeout_s - 5)) if w == "{seconds}" else w for w in argv]


# Close every File Explorer folder window, then exit 1 (listing them) if any is left.
WIN_CLOSE_FOLDERS = (
    "$s = New-Object -ComObject Shell.Application; "
    "@($s.Windows()) | ForEach-Object { try { $_.Quit() } catch { } }; "
    "Start-Sleep -Milliseconds 700; "
    "$left = @(@($s.Windows()) | ForEach-Object { $_.LocationName }); "
    "if ($left.Count -gt 0) { Write-Output ($left -join '; '); exit 1 } else { exit 0 }"
)


def _text(raw) -> str:
    """What a timed-out process had written (bytes or str, or None)."""
    if raw is None:
        return ""
    return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw


@dataclass
class HostBox:
    platform: str
    agent_cmd: str
    runs_dir: Path
    env: dict[str, str] = field(default_factory=dict)  # added to the agent's environment only
    marker: Path | None = None
    run: Callable[[list[str], float], Completed] = run_process
    timed_out: bool = False
    commands: list[list[str]] = field(default_factory=list)
    agent_results: list = field(default_factory=list)
    # Diagnostic: open the case's app before the agent, so a client that can
    # act only in a running app (Windows Background) is measured on the rest.
    preopen: bool = False
    # Quit the set's apps before each case (reset). Off only in tests, which
    # must never quit apps on the machine running them.
    quit_apps: bool = True  # (exit code or None, stdout tail, stderr tail) per request

    def __post_init__(self) -> None:
        if self.platform not in ("windows", "linux"):
            raise NotTestBox("--backend host runs on a Windows or Linux test box; on macOS use tart (or the VM's own)")
        marker = self.marker or marker_path(self.platform)
        if not is_test_box(marker):
            raise NotTestBox(f"refusing to run: {marker} is missing, so this is not a Freefall e2e test box")
        self.runs_dir = Path(self.runs_dir)

    def _env(self) -> dict[str, str]:
        base = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY")}
        return {**base, "E2E_HELPERS": str(HELPERS)}

    def exec(self, command: str, timeout: float = 120.0, check: bool = True) -> Completed:
        argv = shell_argv(self.platform, command)
        self.commands.append(argv)
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=self._env())
            res = Completed(p.returncode, p.stdout, p.stderr)
        except subprocess.TimeoutExpired:
            res = Completed(124, "", f"timed out after {timeout:g} s")
        if check and res.returncode != 0:
            raise RuntimeError(f"{command[:120]} failed ({res.returncode}): {res.stderr.strip()[:300]}")
        return res

    # ------------------------------------------------------------- a case
    def reset(self) -> None:
        """No clone to start from: quit every app the set names on this
        platform (never the shell, File Explorer or the desktop), and on
        Windows drop the tabs Notepad would restore, so one case's apps and
        text never carry into the next. Each case's start steps do the rest."""
        if not self.quit_apps:
            return
        keep = {"explorer"}
        names = [n for v in real_words.PROC.get(self.platform, {}).values() for n in ([v] if isinstance(v, str) else v)]
        procs = sorted(p for p in names if p not in keep)
        if self.platform == "windows":
            names = ",".join(f"'{p}'" for p in procs)
            self.exec(
                f"Stop-Process -Force -ErrorAction SilentlyContinue -Name {names}; Start-Sleep -Milliseconds 500; "
                "Get-ChildItem -ErrorAction SilentlyContinue -Directory "
                "(Join-Path $env:LOCALAPPDATA 'Packages\\Microsoft.WindowsNotepad_*\\LocalState\\TabState') | "
                "ForEach-Object { Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $_.FullName '*') }; "
                "exit 0",
                check=False,
            )
            # File Explorer's folder windows run in explorer, which is never
            # quit (it is the desktop): close them, and a case that would start
            # with one open is void (real-112 found a folder window an earlier
            # case left and never opened File Explorer itself).
            left = self.exec(WIN_CLOSE_FOLDERS, check=False)
            if left.returncode != 0:
                raise RuntimeError(
                    f"harness: File Explorer folder windows still open after the reset: {left.stdout.strip()[:200]}"
                )
        else:
            self.exec("; ".join(f"pkill -x {shlex.quote(p)}" for p in procs) + "; true", check=False)

    def private_name(self, app: str) -> str | None:
        """The process `{private}` binds to: the app's one name, or, for an app
        with several builds (Calculator: CalculatorApp, or win32calc on Windows
        Server), the first one running now, else the first."""
        names = real_words.PROC.get(self.platform, {}).get(app)
        if names is None or isinstance(names, str):
            return names
        for n in names:
            probe = (
                f"if (Get-Process -ErrorAction SilentlyContinue -Name {real_words.ps_str(n)}) {{ exit 0 }} else {{ exit 1 }}"
                if self.platform == "windows"
                else f"pgrep -x {shlex.quote(n)} >/dev/null"
            )
            if self.exec(probe, check=False).returncode == 0:
                return n
        return names[0]

    def setup(self, case: dict) -> None:
        for step in case["start"]["steps"]:
            cmd = real_words.guest_command(self.platform, step, "step")
            if cmd:
                self.exec(cmd)
        problem = vocab.start_problem(case, self.check_leaf)
        if problem:
            raise RuntimeError(problem)
        if self.preopen and case["app"] in real_words.LAUNCH.get(self.platform, {}):
            self.exec(real_words.guest_command(self.platform, {"open_app": {"app": case["app"]}}, "step"))
            time.sleep(3)

    def run_agent(self, case: dict, provider: str, live: bool) -> list[tuple[float | None, str]]:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        before = {p: p.stat().st_mtime for p in self.runs_dir.glob("**/*.jsonl")}
        requests = [(0.0, case["goal"])] + [(float(f["after_s"]), f["text"]) for f in case.get("followups", [])]
        env = {**self._env(), **self.env}
        if provider:
            env["FREEFALL_PROVIDER"] = provider
        env["FREEFALL_RUNS_DIR"] = str(self.runs_dir)  # the brain's run logs land here
        self.timed_out = False
        self.agent_results = []
        t0 = time.monotonic()
        for i, (after, text) in enumerate(requests):
            wait = after - (time.monotonic() - t0)
            if wait > 0:
                time.sleep(wait)
            argv = agent_argv(self.agent_cmd, text, self.private_name(case["app"]))
            argv = with_seconds(argv, int(case["timeout_s"]))
            self.commands.append(argv)
            try:
                p = subprocess.run(argv, capture_output=True, text=True, timeout=case["timeout_s"], env=env)
                rc, stdout, stderr = p.returncode, p.stdout or "", p.stderr or ""
            except subprocess.TimeoutExpired as exc:
                self.timed_out = True
                rc, stdout, stderr = None, _text(exc.stdout), _text(exc.stderr)
            self.agent_results.append((rc, stdout[-2000:], stderr[-2000:]))
            self.save_client_output(case, i, rc, stdout, stderr)
        logs = sorted(p for p in self.runs_dir.glob("**/*.jsonl") if p not in before or p.stat().st_mtime > before[p])
        parts = [(None, p.read_text(encoding="utf-8", errors="replace")) for p in logs]
        if not any('"run_done"' in text for _, text in parts):
            # No run ended in the brain's log: with no log at all, the client's
            # own exit status and last line say how the request ended; with a
            # log that stops before its run_done, the run broke off, never a
            # done from the client's exit 0 (real-121 on Windows: the client
            # exited 0 after early_done_refused, its last line a refusal hint).
            events = self.client_events(cut_short=bool(parts))
            parts.append((None, "".join(json.dumps(e) + "\n" for e in events)))
        return parts

    def save_client_output(self, case: dict, i: int, rc: int | None, stdout: str, stderr: str) -> None:
        """The client's whole stdout, stderr and exit code for request i, in
        runs_dir/client/CASE-i.json next to the brain's run logs: a run whose
        client exits early can then be read after the run (only the last
        2000 characters stay in memory)."""
        d = self.runs_dir / "client"
        d.mkdir(parents=True, exist_ok=True)
        record = {
            "case": case["id"],
            "request": i,
            "exit": rc,
            "timed_out": rc is None,
            "stdout": stdout,
            "stderr": stderr,
        }
        (d / f"{case['id']}-{i}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")

    def client_events(self, cut_short: bool = False) -> list[dict]:
        """No run_done from the brain: the client's own word per request (exit 0
        is done, 1 is stopped, with its last stderr line), so the claim is still
        recorded. Commands and timings are then unknown. With cut_short (the
        brain's log exists but ends with no run_done) every request is an
        error whatever the exit code, its summary saying so."""
        out: list[dict] = []
        for i, (rc, stdout, stderr) in enumerate(self.agent_results):
            if rc is None:
                continue
            lines = [
                ln for ln in (stdout + "\n" + stderr).splitlines() if ln.strip() and not ln.startswith("brain: note")
            ]
            why = (lines or [""])[-1][:300]
            if cut_short:
                why = f"the brain's run log ended with no run_done; the client exited {rc}: {why}"[:400]
                out.append({"type": "run_done", "t": float(i), "status": "error", "summary": why})
                continue
            out.append({"type": "run_done", "t": float(i), "status": "done" if rc == 0 else "stopped", "summary": why})
        return out

    def check_leaf(self, node: dict) -> bool:
        command = real_words.guest_command(self.platform, node, "check")
        if command is None:
            raise ValueError(f"{node} reads the agent's record, not the box")
        return self.exec(command, timeout=60, check=False).returncode == 0

    def stop(self) -> None:
        """The next case's start steps put back what it needs."""
