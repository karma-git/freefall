"""Shared test setup.

Windows: the brain's tests below do not pass on Windows yet. Each one is
skipped there by name, with the reason, so the Windows job stays required and
blocks every other test (never the whole job). Tracked in issue #63 (Windows
and Linux: help wanted) on the public repo. Fix the cause, then delete the line.
"""

from __future__ import annotations

import sys

import pytest

import loopback_pairs
from hang_guard import pytest_configure, pytest_enter_pdb, pytest_runtest_protocol, pytest_unconfigure

# A test that runs over 2 minutes (or its timeout_s mark) stops the run with
# every thread's traceback (tests/hang_guard.py).
__all__ = ["pytest_configure", "pytest_enter_pdb", "pytest_runtest_protocol", "pytest_unconfigure"]

# Windows: asyncio's loopback TCP pairs close with a reset, so thousands of
# event loops cannot use up the loopback ports (tests/loopback_pairs.py).
if sys.platform == "win32":
    loopback_pairs.install()

ISSUE = "issue #63"

TMP_PATH = "hard-codes /tmp, which Windows does not have"

WINDOWS_KNOWN_FAILURES: dict[str, str] = {
    # tests/test_chatgpt_provider.py
    "tests/test_chatgpt_provider.py::test_open_a_new_safari_tab_reaches_a_dry_run_action_on_fixture_app": TMP_PATH,
    "tests/test_chatgpt_provider.py::test_relative_empty_and_current_folder_path_entries_never_run": "PATH lookup differs on Windows (the current folder and PATHEXT)",
    "tests/test_chatgpt_provider.py::test_stub_process_round_trip_is_locked_down_on_the_wire": (
        "asserts mode 0700 on the Codex work folder; Windows reports 0777 for every folder and keeps it private with an ACL"
    ),
    # tests/test_data_dir.py
    # tests/test_safety_tasks_capture.py
}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if sys.platform != "win32":
        return
    for item in items:
        reason = WINDOWS_KNOWN_FAILURES.get(item.nodeid.split("[", 1)[0].replace("\\", "/"))
        if reason:
            item.add_marker(pytest.mark.skip(reason=f"Windows: {reason} ({ISSUE})"))


# Tests may not depend on the OS that runs them through the brain's key names.
# A client only talks to a brain on its own machine, so a gate for a named
# platform always runs in a brain that reads key names like that platform
# ("delete" is forward delete on Windows). Every test that builds a SafetyGate
# (directly, as a WireGate, or through session.create) with a platform sets the
# brain host to match first (brain_host.as_brain_host). Otherwise a macOS
# shortcut test passes on a Mac and fails on Windows, or the other way round,
# without anyone noticing. A gate without a platform takes the brain's own OS,
# which always matches. Gate and hold tests also run as a Mac brain on every
# runner unless they name another host, and must name the gate's platform.
GATE_TESTS = ("tests/test_gate_", "tests/test_hold_", "tests/test_safety_tasks_capture.py")


@pytest.fixture
def unnamed_points_run(monkeypatch: pytest.MonkeyPatch):
    """For a test about something else (settling, stuck runs, recovery, acks)
    whose whole-screen session clicks at points no table element names: those
    clicks run as in a Private-mode session instead of asking (loop.UNNAMED_POINT).
    The floor itself is tested in test_unnamed_click_asks.py and
    test_unnamed_click_tables.py, which never use this."""
    from freefall.brain.loop import Brain

    monkeypatch.setattr(Brain, "_unnamed_point", lambda self, cmd: "")


@pytest.fixture(autouse=True)
def _no_real_speech_models(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """Push to talk falls back to a speech model downloaded on this computer:
    tests never see the real models folder, or a developer's downloaded model
    would answer where the test expects an error. Tests that need one set
    FREEFALL_MODELS_DIR themselves."""
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path_factory.mktemp("speech-models")))


@pytest.fixture(autouse=True)
def _no_callers_data_dirs(monkeypatch: pytest.MonkeyPatch):
    """The environment outranks a config file, so a data or runs folder set
    in the shell that runs the tests would replace each test's temporary one:
    a second run read the first run's catalog cache, and runs wrote outside
    their temporary folder. Tests that need one set it themselves."""
    monkeypatch.delenv("FREEFALL_DATA_DIR", raising=False)
    monkeypatch.delenv("FREEFALL_RUNS_DIR", raising=False)


@pytest.fixture(autouse=True)
def _typed_values_per_test():
    """Values a test typed are scrubbed from what the brain writes for the
    rest of the process (typed_text.py): each test starts with none, so one
    test's typed "Jev" does not change another's task titles."""
    from freefall import typed_text

    typed_text.forget_all()
    yield
    typed_text.forget_all()


@pytest.fixture(autouse=True)
def _no_real_connection_warm_up(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    """A session opens connections to its model servers ahead of the first
    call (providers._http.warm). Tests never reach a real server: the warm-up
    records the URL instead, unless a test sets `real_warm` to test it."""
    if request.node.get_closest_marker("real_warm"):
        return
    from freefall.providers import _http

    async def recorded(base_url: str) -> bool:
        WARMED.append(base_url)
        return False

    WARMED.clear()
    monkeypatch.setattr(_http, "warm", recorded)


WARMED: list[str] = []


@pytest.fixture(autouse=True)
def _acting_lock_per_test(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """A live brain takes the acting lock (safety/acting.py): each test gets
    its own, never the one in the real home folder."""
    from freefall.safety import acting

    path = tmp_path_factory.mktemp("acting") / acting.FILE_NAME
    monkeypatch.setattr(acting, "lock_path", lambda: path)


@pytest.fixture(autouse=True)
def _no_installed_freefall_app(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch):
    """`freefall doctor` looks for Freefall.app and its readiness.json: each test
    sees an empty home and no /Applications copy, never this computer's."""
    from freefall import app_status

    home = tmp_path_factory.mktemp("app-home")
    monkeypatch.setattr(app_status, "APP_PLACES", (home / "Applications/Freefall.app",))
    real_check = app_status.check
    monkeypatch.setattr(app_status, "check", lambda home_=None, now=None: real_check(home_ or home, now))


@pytest.fixture(autouse=True)
def _tests_do_not_depend_on_the_host(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    import brain_host

    from freefall.safety import gate
    from freefall.safety.gate import SafetyGate

    gate_test = request.node.nodeid.replace("\\", "/").startswith(GATE_TESTS)
    if gate_test:
        brain_host.as_brain_host(monkeypatch, "macos")
    problems: list[str] = []
    original = SafetyGate.__init__
    original_combo = SafetyGate._combo

    def always_asks(keys: set[str], confirm: list[set[str]], send: list[set[str]]) -> str | None:
        if any(c <= keys for c in confirm):
            return "deletes"
        return "sends" if any(c <= keys for c in send) else None

    def combo(self, keys: set[str]):
        # A gate without a platform takes the OS running the test. When a key
        # combo is a delete or send shortcut on one OS and not on the other
        # (Cmd+Return sends on a Mac; on Windows cmd is the Windows key), the
        # test passes on one runner and fails on the other, so it must name
        # the platform and the brain host. A test that pins the brain's OS
        # (as_brain_host, or its own sys for the key module) runs the same
        # everywhere.
        if getattr(self, "_test_platformless", False) and not brain_host.pinned():
            mac = always_asks(keys, gate.CONFIRM_COMBOS, gate.SEND_COMBOS)
            pc = always_asks(
                keys,
                gate.CONFIRM_COMBOS + gate.WINDOWS_CONFIRM_COMBOS,
                gate.WINDOWS_SEND_COMBOS + gate.WINDOWS_SYSTEM_COMBOS,
            )
            if mac != pc:
                problems.append(
                    f"a SafetyGate without a platform checks {'+'.join(sorted(keys))}, which asks on one OS "
                    "and not the other: pass platform= and call brain_host.as_brain_host(monkeypatch, platform)"
                )
        return original_combo(self, keys)

    def checked(self, *args, platform=None, **kw):
        self._test_platformless = platform is None
        if platform is None:
            if gate_test:
                problems.append("a SafetyGate without a platform: pass platform=, or platform in session.create")
        elif brain_host.HOST is None:
            problems.append(
                f"a {platform} gate in a brain that reads key names like the OS running the test: "
                f"call brain_host.as_brain_host(monkeypatch, {platform!r}) before building it"
            )
        elif (platform == "windows") != brain_host.reads_windows_keys() and not (
            # The Mac app may use a brain on a Windows PC (it names macos):
            # a test that pins that host on purpose is host-independent.
            platform == "macos" and brain_host.HOST == "windows"
        ):
            host = "a Windows brain" if brain_host.reads_windows_keys() else "a Mac or Linux brain"
            problems.append(
                f"a {platform} gate while the brain reads key names like {host}: "
                f"call brain_host.as_brain_host(monkeypatch, {platform!r})"
            )
        original(self, *args, platform=platform, **kw)

    monkeypatch.setattr(SafetyGate, "__init__", checked)
    monkeypatch.setattr(SafetyGate, "_combo", combo)
    yield
    if problems:
        pytest.fail("this test depends on the OS it runs on:\n  " + "\n  ".join(sorted(set(problems))))
