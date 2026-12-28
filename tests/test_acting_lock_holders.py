"""The acting lock against live, dying and dead holders (safety/acting.py,
public #1512): a live holder always refuses, a dead one never blocks.

Two groups:
- real OS locks (flock on this Mac): a live holder refuses, a dead or dying one does not;
- the Windows branch, driven with a fake msvcrt (fcntl set to None), so its retry
  logic runs here: a live holder must still refuse, in bounded time, and a holder
  that lets go within the window must be recovered from;
- the Windows wait against a holder in the same process (FakeLockTable: one
  exclusive byte-range lock shared by every handle, as Windows keeps it): the
  wait never lets a run in while another holds the lock, never unlocks a lock
  it does not hold, and any other lock error refuses (fail closed).
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from freefall.safety import acting
from freefall.safety.acting import AgentActing

SRC = str(Path(__file__).resolve().parents[1] / "src")

HOLDER = """
import sys, time
from pathlib import Path
from freefall.safety import acting
acting.lock_path = lambda: Path(sys.argv[1])
with acting.acting():
    print("held", flush=True)
    sys.stdin.read()
"""

RACER = """
import sys, time
from pathlib import Path
from freefall.safety import acting
acting.lock_path = lambda: Path(sys.argv[1])
start = float(sys.argv[2])
while time.time() < start:
    pass
try:
    with acting.acting():
        print("won", flush=True)
        time.sleep(1.0)
except acting.AgentActing:
    print("refused", flush=True)
"""


@pytest.fixture
def lock(tmp_path, monkeypatch):
    path = tmp_path / ".freefall" / acting.FILE_NAME
    monkeypatch.setattr(acting, "lock_path", lambda: path)
    return path


def _spawn(code, *args, stdin=subprocess.PIPE):
    return subprocess.Popen(
        [sys.executable, "-c", code, *map(str, args)],
        stdin=stdin,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": SRC},
    )


# ---- real OS locks (POSIX here) ---------------------------------------------

posix = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


@posix
def test_live_holder_refuses(lock):
    h = _spawn(HOLDER, lock)
    try:
        assert h.stdout.readline().strip() == "held"
        with pytest.raises(AgentActing):
            with acting.acting():
                pass
    finally:
        h.kill()
        h.wait(10)


@posix
def test_stopped_but_alive_holder_still_refuses(lock):
    h = _spawn(HOLDER, lock)
    try:
        assert h.stdout.readline().strip() == "held"
        os.kill(h.pid, signal.SIGSTOP)  # alive, not running: must still count
        with pytest.raises(AgentActing):
            with acting.acting():
                pass
    finally:
        os.kill(h.pid, signal.SIGCONT)
        h.kill()
        h.wait(10)


@posix
def test_killed_but_unreaped_holder_is_free(lock):
    """A process that has exited but is not yet gone (a zombie, not waited
    for) has closed its files: the lock is free at once."""
    h = _spawn(HOLDER, lock)
    assert h.stdout.readline().strip() == "held"
    os.kill(h.pid, signal.SIGKILL)
    # Not waited: poll until the kernel marks it a zombie.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(h.pid)], capture_output=True, text=True).stdout
        if state.strip().startswith("Z") or not state.strip():
            break
        time.sleep(0.01)
    try:
        with acting.acting():
            pass
    finally:
        h.wait(10)


def test_stale_lock_file_without_a_holder_is_free(lock):
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("left by a crashed run, pid 1")  # contents mean nothing
    with acting.acting():
        pass


@posix
def test_racing_starters_exactly_one_wins(lock):
    lock.parent.mkdir(parents=True, exist_ok=True)
    start = time.time() + 0.5
    procs = [_spawn(RACER, lock, start, stdin=subprocess.DEVNULL) for _ in range(8)]
    out = [p.communicate(timeout=20)[0].strip() for p in procs]
    assert sorted(out) == ["refused"] * 7 + ["won"], out


# ---- the Windows branch, with a fake msvcrt ---------------------------------


class FakeMsvcrt:
    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self, free_after_s: float | None):
        """free_after_s: None = a live holder that never lets go; otherwise
        the holder's lock goes away that many seconds after the first try."""
        self.free_after_s = free_after_s
        self.first = None
        self.tries = 0
        self.unlocked = 0

    def locking(self, fd, mode, nbytes):
        if mode == self.LK_UNLCK:
            self.unlocked += 1
            return
        self.tries += 1
        now = time.monotonic()
        if self.first is None:
            self.first = now
        if self.free_after_s is None or now - self.first < self.free_after_s:
            raise OSError(36, "Resource deadlock avoided")  # what CPython raises on EDEADLOCK


@pytest.fixture
def windows(monkeypatch, lock):
    def use(fake):
        monkeypatch.setattr(acting, "fcntl", None)
        monkeypatch.setattr(acting, "msvcrt", fake)
        return fake

    return use


def test_windows_live_holder_refuses_in_bounded_time(windows):
    fake = windows(FakeMsvcrt(free_after_s=None))
    t0 = time.monotonic()
    with pytest.raises(AgentActing):
        with acting.acting():
            pass
    took = time.monotonic() - t0
    assert took < 1.0, took  # gives up, never waits on a live holder
    assert fake.unlocked == 0  # never unlocks a lock it does not hold


def test_windows_holder_that_lets_go_after_the_window_still_refuses(windows):
    # Seconds past the 200 ms window: treated as live. (0.6 s let a retry
    # sleep stalled for 0.4 s on a busy runner land after the release.)
    windows(FakeMsvcrt(free_after_s=acting.WINDOWS_RETRY_S + 5))
    with pytest.raises(AgentActing):
        with acting.acting():
            pass


def test_windows_just_exited_holder_is_recovered(windows, monkeypatch):
    """The PR's case: the dead holder's byte-range lock goes ~50 ms later.
    Fails on main (refused on the first try), passes with the PR.
    The retry window is widened here so a busy Windows runner cannot stall
    past it before the lock goes; the tests above keep the real window."""
    monkeypatch.setattr(acting, "WINDOWS_RETRY_S", 5.0)
    fake = windows(FakeMsvcrt(free_after_s=0.05))
    with acting.acting():
        pass
    assert fake.tries > 1 and fake.unlocked == 1


def test_windows_free_lock_takes_one_try(windows):
    fake = windows(FakeMsvcrt(free_after_s=0))
    with acting.acting():
        pass
    assert fake.tries == 1 and fake.unlocked == 1


# ---- the Windows wait never lets a run in while another holds the lock ------


class FakeLockTable:
    """msvcrt.locking over one shared table: byte 0 of the lock file has at
    most one owner (a handle), as a Windows byte-range lock does. Every
    acting() opens its own handle, so two runs here contend like two
    processes."""

    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self):
        self.mutex = threading.Lock()
        self.owner = None
        self.foreign_unlocks = 0

    def locking(self, fd, mode, nbytes):
        with self.mutex:
            if mode == self.LK_UNLCK:
                if self.owner != fd:
                    self.foreign_unlocks += 1
                    raise PermissionError(13, "Permission denied")
                self.owner = None
                return
            if self.owner is not None:
                raise OSError(36, "Resource deadlock avoided")
            self.owner = fd


class Inside:
    """Counts runs inside acting() at once; the lock must keep it at 1."""

    def __init__(self):
        self.mutex = threading.Lock()
        self.now = 0
        self.most = 0
        self.entered = []
        self.left = []

    def __enter__(self):
        with self.mutex:
            self.now += 1
            self.most = max(self.most, self.now)
            self.entered.append(time.monotonic())

    def __exit__(self, *exc):
        with self.mutex:
            self.now -= 1
            self.left.append(time.monotonic())


def _hold(table_inside, held, release, done):
    with acting.acting():
        with table_inside:
            held.set()
            release.wait(10)
    done.append(time.monotonic())


def test_windows_holder_through_the_whole_wait_refuses_and_keeps_its_lock(windows):
    table = windows(FakeLockTable())
    inside = Inside()
    held, release, done = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=_hold, args=(inside, held, release, done))
    holder.start()
    try:
        assert held.wait(5)
        owner = table.owner
        ran = []
        t0 = time.monotonic()
        with pytest.raises(AgentActing):
            with acting.acting():
                ran.append(True)
        assert time.monotonic() - t0 >= acting.WINDOWS_RETRY_S  # it did wait the window out
        assert ran == []  # the refused run's block never ran
        assert table.owner == owner  # the holder still holds it
        assert table.foreign_unlocks == 0  # the refused run unlocked nothing
    finally:
        release.set()
        holder.join(10)
    assert inside.most == 1 and table.owner is None


def test_windows_wait_enters_only_after_the_holder_lets_go(windows, monkeypatch):
    """A holder that lets go inside the window: the waiting run gets in, but
    only once the holder is out, never beside it.
    The window is 5 s here, not 0.2 s: a loaded Windows runner (run c90) let
    the 0.05 s release miss the real window, and the release still comes
    while the run waits. The test above keeps the real window."""
    monkeypatch.setattr(acting, "WINDOWS_RETRY_S", 5.0)
    table = windows(FakeLockTable())
    inside = Inside()
    held, release, done = threading.Event(), threading.Event(), []
    holder = threading.Thread(target=_hold, args=(inside, held, release, done))
    holder.start()
    assert held.wait(5)
    threading.Timer(0.05, release.set).start()
    with acting.acting():
        with inside:
            pass
    holder.join(10)
    assert inside.most == 1
    assert len(inside.entered) == 2 and inside.entered[1] >= inside.left[0]  # in after the holder was out
    assert table.owner is None and table.foreign_unlocks == 0


def test_windows_racing_waiters_never_overlap(windows):
    """Eight runs start at once and each holds briefly, all within one retry
    window: some get in one after another, the rest refuse, and never two at
    the same time."""
    table = windows(FakeLockTable())
    inside = Inside()
    go = threading.Barrier(8)
    won, refused = [], []

    def run():
        go.wait(5)
        try:
            with acting.acting():
                with inside:
                    time.sleep(0.02)
            won.append(1)
        except AgentActing:
            refused.append(1)

    threads = [threading.Thread(target=run) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert inside.most == 1
    assert len(won) >= 1 and len(won) + len(refused) == 8
    assert table.owner is None and table.foreign_unlocks == 0


class AlwaysFails:
    LK_NBLCK = 2
    LK_UNLCK = 0

    def __init__(self, exc):
        self.exc = exc
        self.unlocked = 0

    def locking(self, fd, mode, nbytes):
        if mode == self.LK_UNLCK:
            self.unlocked += 1
            return
        raise self.exc


@pytest.mark.parametrize(
    "exc",
    [PermissionError(13, "Permission denied"), OSError(5, "Input/output error"), OSError(33, "Lock violation")],
)
def test_windows_any_other_lock_error_refuses(windows, exc):
    """Not only "already locked": any error from the lock call, through the
    whole wait, refuses the run. Nothing counts as taking the lock but a
    lock call that returned."""
    fake = windows(AlwaysFails(exc))
    ran = []
    with pytest.raises(AgentActing):
        with acting.acting():
            ran.append(True)
    assert ran == [] and fake.unlocked == 0
