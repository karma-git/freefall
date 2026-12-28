"""failure_message works before the session's task path is loaded.

`server/session.py` loads its task path (brain loop, providers, audio) on
first use (`load_task_modules`). `failure_message` read REFUSED_STUCK from
that lazy set, so a caller that reached it first got a NameError for any
stuck result: tests/test_repeat_guard_retype.py failed 3 tests when run on
its own, and passed in the full suite only because an earlier test had built
a Session. A fresh interpreter is the only honest check: in this process the
task path may already be loaded by another test.
"""

import subprocess
import sys

CHECK = """
from freefall.brain.loop import REFUSED_STUCK, RunResult
from freefall.server import session
assert not session._task_path_loaded, "the check needs the task path unloaded"
refused = RunResult("stuck", error=REFUSED_STUCK + " in 3 turns in a row, so nothing ran")
print(session.failure_message(refused))
print(session.failure_message(RunResult("stuck", error="x")))
"""


def test_failure_message_before_the_task_path_loads():
    run = subprocess.run([sys.executable, "-c", CHECK], capture_output=True, text=True, timeout=120)
    assert run.returncode == 0, run.stderr
    refused, plain = run.stdout.splitlines()
    assert refused.startswith("Stopped: every planned line was refused for several turns, so nothing ran")
    assert plain == "Stopped: the same actions kept repeating without progress"
