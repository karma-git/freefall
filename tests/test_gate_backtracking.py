"""The deny patterns stay linear on adversarial input.

Every prefix with every unit of clients/brain/gate/tests/fixtures/backtracking.json
(pieces of each alternative of the deny patterns) is repeated n times and to
the 2,000-character `type` cap. A search must not grow faster than linear and
must finish in a few ms at the cap. clients/brain/gate/tests/backtracking.rs
runs the same list on the Rust engine.
"""

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from freefall.safety import gate as g

DATA = json.loads(
    (Path(__file__).resolve().parents[1] / "clients/brain/gate/tests/fixtures/backtracking.json").read_text(
        encoding="utf-8"
    )
)
CHECKS = {
    "deny": lambda t: g.DENY_TEXT.search(g.normalize_for_deny(t)),
    "windows": g.windows_deny,
    "windows_ask": g.windows_asks,
}
# Below this a timing is mostly noise, so growth is not judged on it.
FLOOR_MS = 0.5
# Linear growth doubles the time when the input doubles; quadratic is 4x.
MAX_RATIO = 3.0
# Python 3.11 to 3.13 on an M-series Mac: the slowest unit takes about 2.5 ms.
CAP_MS = 10.0
# A search this slow at a small size is exponential: fail before larger ones.
ABORT_MS = 200.0


def _ms(check, text: str, runs: int = 5) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        check(text)
        best = min(best, time.perf_counter() - start)
    return best * 1000


def _ms_pair(check, small: str, big: str, runs: int) -> tuple[float, float]:
    """Best of runs for each text, the runs taken in turn: a burst of other
    work on the machine slows both texts alike instead of only the bigger one."""
    s = b = float("inf")
    for _ in range(runs):
        s, b = min(s, _ms(check, small, 1)), min(b, _ms(check, big, 1))
    return s, b


# Best-of runs for each try: a pair or a cap time fails only when every try
# fails (other work on the machine makes single timings noisy).
TRIES = (5, 15, 31)
# A pair or a cap time fails when every try of the first round fails, as
# before, and every try of at least one of the next two rounds fails too,
# each after a longer pause: load that lasts through one round (public #432:
# a busy CI runner) seldom lasts into the next. A pair that passes the first
# round returns at once, so a passing case costs what it did, and a real
# super-linear search is caught about as often as before.
ROUNDS = 3
PAUSE_S = 0.25


def _fails_again(fails) -> bool:
    """True when fails(runs) holds on every try of the first round and of at
    least one later round."""

    def round_(n: int) -> bool:
        time.sleep(PAUSE_S * n)
        return all(fails(runs) for runs in TRIES)

    return round_(0) and any(round_(n) for n in range(1, ROUNDS))


def _grows(check, small: str, big: str):
    """The two timings of the last failing try when the bigger text grows
    faster than linear (see _fails_again)."""
    last = None

    def fails(runs: int) -> bool:
        nonlocal last
        s, b = last = _ms_pair(check, small, big, runs)
        return b > FLOOR_MS and b > MAX_RATIO * max(s, FLOOR_MS / 2)

    return last if _fails_again(fails) else None


def _whole(prefix: str, unit: str, length: int) -> str:
    """The prefix and as many whole units as fit in length characters (a cut
    unit can end in a match, which answers early and hides the growth)."""
    return prefix + unit * max(1, (length - len(prefix)) // len(unit))


# Python cannot interrupt a running regex, so the sweep runs in a child
# process. The child says "ready" once it has imported the gate (a cold start
# on a CI runner takes seconds and is not a case), names each case before it
# starts and times it itself: a case over CASE_S fails with its time. A case
# that never answers is exponential: after STALL_S of silence the test stops
# the child and fails with that case. Labels are ASCII (`!a`), so the pipe's
# encoding cannot crash the child (Windows writes pipes in the ANSI code page).
STARTUP_S = 120.0
CASE_S = 10.0
STALL_S = 120.0


def _sweep(say) -> None:
    say("ready")
    for prefix in DATA["prefixes"]:
        for unit in DATA["units"]:
            for name, check in CHECKS.items():
                label = f"{name} {prefix!a} + {unit!a}"
                say(f"case {label}")
                start = time.perf_counter()
                aborted = next((n for n in DATA["sizes"] if _ms(check, prefix + unit * n, 1) > ABORT_MS), None)
                if aborted is not None:
                    say(f"slow {label} x {aborted}: over {ABORT_MS} ms")
                    continue
                small_n, big_n = DATA["sizes"][-2:]
                pairs = [(prefix + unit * small_n, prefix + unit * big_n, "x 40 to x 80")]
                half_text = _whole(prefix, unit, DATA["cap"] // 2)
                cap_text = _whole(prefix, unit, DATA["cap"])
                # Only runs with the same answer compare: a match ends early.
                if bool(check(half_text)) == bool(check(cap_text)):
                    pairs.append((half_text, cap_text, "half cap to cap"))
                for small, big, what in pairs:
                    grown = _grows(check, small, big)
                    if grown:
                        say(f"slow {label}: {what} {grown[0]:.2f} -> {grown[1]:.2f} ms")
                if _fails_again(lambda runs, check=check, text=cap_text: _ms(check, text, runs) > CAP_MS):
                    say(f"slow {label}: over {CAP_MS} ms at the cap")
                took = time.perf_counter() - start
                if took > CASE_S:
                    say(f"slow {label}: the case took {took:.1f} s")
    say("done")


# The sweep takes about 2 minutes on a fast machine and limits each case
# itself (CASE_S, STALL_S above), so the run's 2 minute limit does not fit it.
@pytest.mark.timeout_s(900)
def test_every_deny_pattern_stays_linear_on_adversarial_repeats():
    child = subprocess.Popen(
        [sys.executable, __file__],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    lines: queue.Queue = queue.Queue()

    def read() -> None:
        for line in child.stdout:
            lines.put(line)
        lines.put(None)  # end of output: the child exited

    threading.Thread(target=read, daemon=True).start()
    slow, other, current, ready, finished = [], [], "start", False, False
    try:
        while not finished:
            try:
                line = lines.get(timeout=STALL_S if ready else STARTUP_S)
            except queue.Empty:
                wait = f"no answer in {STALL_S:.0f} s (exponential)" if ready else f"not ready in {STARTUP_S:.0f} s"
                slow.append(f"{current}: {wait}")
                break
            if line is None:
                break
            line = line.rstrip("\n")
            if line == "ready":
                ready = True
            elif line.startswith("case "):
                current = line[5:]
            elif line.startswith("slow "):
                slow.append(line[5:])
            elif line == "done":
                finished = True
            else:
                other.append(line)
    finally:
        child.kill()
        child.wait()
    output = "\n".join(other[-30:])
    assert finished or slow, f"the sweep stopped at {current} (exit {child.returncode}):\n{output}"
    assert not slow, "\n".join(slow)


def test_the_growth_check_still_catches_a_quadratic_search():
    """The pauses, rounds and interleaving must not hide real growth. The
    text triples here, so a quadratic grows 9x against the 3x limit and noise
    on a busy machine cannot bring it under (doubling gives 4x, close enough
    to 3x that a loaded run can read under it on one try)."""
    quadratic = re.compile(r"a*b").search  # every start scans to the end

    assert _grows(quadratic, "a" * 1500, "a" * 4500) is not None


def test_skipping_duplicate_readings_preserves_the_full_normalization():
    for text in [
        "`$'" * 40,
        "`  `$'value'`$@`",
        "function name { echo $'x'; }",
        "case x in a) echo $'a';; esac",
        "$((1 + 2)) $'x'",
        "$'a\0b'",
        r"$'a\0b'",
        "$'a' `$'b'`",
    ]:
        readings = [g.ansi_c_strings_v1(text)]
        for quotes, legacy in [(True, False), (True, True), (False, False)]:
            readings.extend(g.ansi_c_strings(text, quotes, cut, legacy) for cut in (True, False))
        done = dict.fromkeys(g._unquoted(r) for r in readings)
        extra = {}
        for reading in readings:
            value = g._EMPTY_PARAMS.sub("", reading)
            value = g._LITERAL_OUTPUT.sub(g._literal_output, value)
            value = g._expand_variables(value)
            extra[g._unquoted(g._flatten_substitutions(g._drop_empty_substitutions(value)))] = None
        expected = g.READINGS_SEP.join([r for r in extra if r not in done] + list(done))
        assert g.normalize_for_deny(text) == expected


if __name__ == "__main__":
    _sweep(lambda line: print(line, flush=True))
