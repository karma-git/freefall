"""scripts/bench_speed.py (make bench-speed): the end-of-speech timing trace
runs offline and reports what it measured. Exported with the public tree."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from coarse_clock import TICK_S, as_windows_clock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_speed.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/bench_speed.py")


@pytest.fixture(scope="module")
def bench():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("bench_speed", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_speed"] = mod  # its dataclasses look themselves up there
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("bench_speed", None)
    sys.path.remove(str(SCRIPT.parent))


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def args(tmp_path, **kw):
    base = dict(
        runs=1,
        scenario="all",
        label="t",
        seed=1,
        port=free_port(),
        endpoint="vad",
        stt_ms=10,
        ttft_ms=50,
        decide_ms=10,
        jitter=0.1,
        exec_ms=5,
        render_ms=20,
        ax_ms=10,
        timeout=20,
        scratch=str(tmp_path),
        planner="fake",
        codex_start_ms=0,
        busy_screen=False,
        busy_ms=250,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_every_scenario_has_its_fixture_and_speech_ends_inside_it(bench):
    for name in bench.SCENARIOS:
        pcm = bench.load_pcm(name)
        end = bench.last_voiced_s(pcm)
        assert 0.3 < end <= len(pcm) / 2 / bench.RATE, name


def test_silence_has_no_speech_end(bench):
    assert bench.last_voiced_s(b"\0\0" * bench.RATE) == 0.0


def test_replay_covers_every_fixture_a_fan_and_a_cough(bench, tmp_path):
    results = bench.replay(args(tmp_path, runs=2))
    assert {"pause", "trailing", "scroll+fan", "scroll+cough", *bench.SCENARIOS} <= set(results)
    for name, runs in results.items():
        assert len(runs) == 2
        for r in runs:
            assert r["no_end"] == (r["endpoint_ms"] is None), name
            if not r["no_end"] and not r["cut_off"]:
                assert r["endpoint_ms"] > 0, name
    table = bench.replay_table(results).splitlines()
    assert table[0].startswith("| audio |") and len(table) == 2 + len(results)


def test_table_reports_p50_p95_and_success(bench):
    runs = [
        dict(
            endpoint_ms=500,
            feedback_ms=800,
            pointer_ms=None,
            action_ms=None,
            answer_ms=2000,
            done_ms=2400,
            planner_turns=1,
            model_frames=3,
            ok=True,
        ),
        dict(
            endpoint_ms=520,
            feedback_ms=820,
            pointer_ms=None,
            action_ms=None,
            answer_ms=None,
            done_ms=2600,
            planner_turns=1,
            model_frames=2,
            ok=False,
        ),
    ]
    out = bench.table({"answer": runs})
    row = out.splitlines()[-1]
    assert row == "| answer | 510 / 519 | 810 / 819 | - | - | 2000 / 2000 | 2500 / 2590 | 1.0 | 2.5 | 1/2 |"


@pytest.mark.parametrize("clock", ["fine", "windows"])
def test_trace_runs_offline_through_the_real_wire(bench, tmp_path, monkeypatch, clock):
    """One run per scenario, fast stand-in latencies: every clock is measured
    from the end of speech and in order; the instant scroll needs no planner.
    "In order" allows equal readings: the first feedback can come within the
    same millisecond, or the same 15.6 ms Windows clock tick, as the endpoint
    (the Windows runner read endpoint 548 ms and feedback 548 ms)."""
    if clock == "windows":
        as_windows_clock(monkeypatch)
    # The bench drops API keys and sets the fake provider's timings for its
    # process: give it a copy so the rest of the suite sees the old values.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="all")
    results = {}
    for name in ("search", "answer", "scroll", "click"):
        a.scenario = name
        a.port = free_port()
        results.update(asyncio.run(bench.main_async(a)))
    search, answer, scroll = results["search"][0], results["answer"][0], results["scroll"][0]
    for r in (search, answer, scroll):
        assert r["ok"], r
        assert 0 < r["endpoint_ms"] <= r["feedback_ms"] <= r["done_ms"], r
    assert search["feedback_ms"] <= search["action_ms"] and search["planner_turns"] >= 1
    assert answer["action_ms"] is None and answer["feedback_ms"] <= answer["answer_ms"]
    assert scroll["planner_turns"] == 0 and scroll["action_ms"] is not None
    click = results["click"][0]
    assert click["ok"] and click["pointer_ms"] is not None and click["pointer_ms"] <= click["action_ms"], click


@pytest.mark.skipif(sys.platform == "win32", reason="the bench's codex-stub is a #! script")
def test_codex_stub_planner_runs_a_task_with_its_start_up_delay(bench, tmp_path, monkeypatch):
    """--planner codex-stub: the chatgpt: provider on tests/codex_stub.py, a
    fresh app-server per run that takes --codex-start-ms to answer."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, scenario="search", planner="codex-stub", codex_start_ms=400)
    (run,) = asyncio.run(bench.main_async(a))["search"]
    assert run["ok"] and run["planner_turns"] == 1, run
    assert run["action_ms"] > run["endpoint_ms"]


def test_a_busy_screen_counts_frames_and_skips_uploads_the_table_answers(bench, tmp_path, monkeypatch):
    """--busy-screen: the banner changes the screen while the planner writes.
    Frames to the model are counted, the element table answers the stale-plan
    check, and the counting is undone afterwards."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.decide.fake import FakeDecider
    from freefall.providers.fake import FakeProvider
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    stream, decide = FakeProvider.stream, FakeDecider.decide
    a = args(tmp_path, scenario="answer", busy_screen=True, busy_ms=60, ttft_ms=600)
    r = asyncio.run(bench.main_async(a))["answer"][0]
    assert r["ok"], r
    assert r["planner_frames"] >= 1 and r["model_frames"] == r["planner_frames"] + r["decider_frames"]
    assert r["replans_skipped"] >= 1, r
    assert FakeProvider.stream is stream and FakeDecider.decide is decide


def test_every_result_file_says_it_is_a_simulator_run_with_a_stub_model(bench):
    fake = bench.run_label(dict(planner="fake", ttft_ms=1200, decide_ms=400, stt_ms=300))
    assert fake["kind"] == "simulator" and fake["not_a_real_model_run"] is True
    assert (fake["model"], fake["planner"], fake["stub_delay_ms"]) == ("stub", "fake:scripted", 1200.0)
    assert (fake["stub_decider_ms"], fake["stub_stt_ms"]) == (400.0, 300.0)
    assert "not the speed of any model" in fake["measures"]
    # Files recorded before --planner existed ran the scripted stand-in.
    assert bench.run_label(dict(ttft_ms=1200, decide_ms=400, stt_ms=300)) == fake
    codex = bench.run_label(dict(planner="codex-stub", ttft_ms=1200, decide_ms=400, stt_ms=300))
    assert (codex["model"], codex["planner"], codex["stub_delay_ms"]) == ("stub", "codex-stub", 0.0)
    replay = bench.run_label(dict(replay=True, ttft_ms=1200))
    assert (replay["kind"], replay["model"], replay["stub_delay_ms"]) == ("simulator", "none", None)
    assert replay["not_a_real_model_run"] is True


def test_a_new_run_writes_the_simulator_fields_at_the_top_of_its_file(bench, tmp_path, monkeypatch):
    import json

    argv = ["bench_speed.py", "--replay", "--runs", "1", "--label", "t", "--scratch", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", argv)
    assert bench.main() == 0
    data = json.loads((tmp_path / "endpoint-result-t.json").read_text())
    assert list(data)[:2] == ["kind", "not_a_real_model_run"]
    assert {k: data[k] for k in bench.run_label(data["args"])} == bench.run_label(data["args"])
    assert data["results"] and "scratch" not in data["args"]


def test_the_loop_tasks_take_their_steps_through_the_real_wire(bench, tmp_path, monkeypatch):
    """--loop: each fixed task reaches its goal on the fuller simulated app,
    one step for the search and two for the tasks that need a second look,
    with every step's clocks taken from the brain's own log."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    a = args(tmp_path, loop=True, endpoint="release:0", stt_ms=0, jitter=0)
    results = asyncio.run(bench.main_async(a))
    assert list(results) == list(bench.LOOP_SCENARIOS)
    assert bench.JUDGE["goal"] is None  # the verifier is only set during a loop run
    for name, want_steps in (("loop-search", 1), ("loop-open", 2), ("loop-menu", 2)):
        (r,) = results[name]
        assert r["ok"], (name, r)
        loop = r["loop"]
        assert len(loop["steps"]) == want_steps, (name, loop)
        assert loop["status"] == "done" and loop["decider_calls"] >= 1
        assert 0 <= loop["idle_ms"] <= loop["task_ms"]
        for s in loop["steps"]:
            assert s["commands"] >= 1 and s["model_ms"] >= a.ttft_ms * 0.9 - TICK_S * 1000, (name, s)
            assert s["frame_age_ms"] >= 0 and s["verify_ms"] > 0, (name, s)
        assert r["capture_ms"] and len(r["capture_ms"]) == len(r["encode_ms"])
    row = bench.loop_table(results).splitlines()[2]
    assert row.startswith("| loop-search | 1/1 | 1.0 / 1.0 |"), row


def test_a_loop_run_never_touches_the_real_acting_lock_or_settings(bench, tmp_path, monkeypatch):
    """A bench run posts input, so it holds the acting lock: that lock must be
    the bench's own, inside its scratch HOME, or the real app would refuse
    tasks while it runs (and a real app holding the lock would stop the
    bench's tasks). No user config or shell setting reaches it, and the
    environment is back as it was afterwards."""
    monkeypatch.setattr(os, "environ", os.environ.copy())
    from freefall import config
    from freefall.safety import acting
    from freefall.server import dispatch, session

    monkeypatch.setattr(dispatch, "SCRIPTED_VENDORS", set(dispatch.SCRIPTED_VENDORS))
    monkeypatch.setattr(session, "make_stt", session.make_stt)
    real_lock = Path.home() / ".freefall" / acting.FILE_NAME
    used: list[Path] = []

    def lock_path():
        # The module's own rule (conftest points every test at a temp lock;
        # this test checks what the bench itself does), refusing the real
        # lock before anything opens it.
        p = Path.home() / ".freefall" / acting.FILE_NAME
        used.append(p)
        if p == real_lock:
            raise AssertionError("the bench reached the real acting lock")
        return p

    monkeypatch.setattr(acting, "lock_path", lock_path)
    read: list[list] = []
    orig_load = config.load_config

    def load_config(path=None, overrides=None):
        read.append([path])
        return orig_load(path, overrides)

    monkeypatch.setattr(config, "load_config", load_config)
    os.environ.update(FREEFALL_PROVIDER="openai:gpt-6-luna", FREEFALL_EXIT_WITH_APP="1", HOME=str(Path.home()))
    before = dict(os.environ)
    a = args(tmp_path, loop=True, scenario="loop-search", endpoint="release:0", stt_ms=0, jitter=0)
    (r,) = asyncio.run(bench.main_async(a))["loop-search"]
    assert r["ok"], r
    assert used and all(tmp_path.resolve() in p.parents for p in used), used
    assert real_lock not in used
    assert read == [[str(tmp_path.resolve() / "bench-config.toml")]]  # never the user's or the project's file
    assert dict(os.environ) == before


def test_model_call_stats_show_what_a_prompt_cache_and_a_repeat_check_see(bench):
    calls = [
        dict(who="planner", text="system:rules\x00user:task A", system="rules", images=["f1"], seqs=[1]),
        dict(who="decider", text="", images=["f1"], seqs=[1]),
        dict(
            who="planner",
            text="system:rules\x00user:task A\x00user:B",
            system="rules",
            images=["f2", "f2"],
            seqs=[2, 2],
        ),
    ]
    s = bench.model_call_stats(calls)
    assert (s["planner_calls"], s["decider_calls"], s["system_same"]) == (2, 1, 2)
    assert s["prefix_kept"] == [1.0]  # the first request is all inside the second: a cache can reuse it whole
    assert (s["images_sent"], s["images_unique"], s["repeat_images"], s["same_frame_twice"]) == (4, 2, 2, 1)
    assert "loop-fail" in bench.ALL_SCENARIOS and "loop-fail" not in bench.LOOP_SCENARIOS


def test_the_fuller_fixture_opens_results_and_its_menu(bench):
    fx = bench.BenchFixture(full=True)
    assert [e["n"] for e in fx.elements()] == [1, 2, 3, 7, 8]
    assert fx.apply('type #1 "Jev"') and fx.apply("press #2")
    assert [e["n"] for e in fx.elements()] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert fx.apply("press #5") and fx.goal("open")
    assert fx.apply("press #8") and [e["n"] for e in fx.elements()][-2:] == [9, 10]
    assert fx.apply("press #10") and fx.goal("menu") and not fx.menu_open
    plain = bench.BenchFixture()
    assert [e["n"] for e in plain.elements()] == [1, 2, 3]  # the other scenarios' table is unchanged
    assert plain.render()[:2] == b"\xff\xd8" and plain.capture_ms and plain.encode_ms


def test_the_stand_in_verifier_judges_the_frame_it_is_given(bench):
    """A step_done about a frame drawn before the change says not done, even
    when the app already reached the goal: a real decider only sees pixels."""
    shown = {1: False, 2: False, 3: True}
    assert bench.shown_goal(shown, [2]) is False
    assert bench.shown_goal(shown, [1, 3]) is True  # the newest image decides
    assert bench.shown_goal(shown, []) is True  # no image: the newest frame sent
    assert bench.shown_goal(shown, [9]) is True  # unknown seq: the newest frame sent
    assert bench.shown_goal({}, []) is False


def test_loop_steps_split_a_log_into_steps_idle_and_cancelled_turns(bench):
    def timing(turn, line_done, posted, app):
        return dict(
            type="timing",
            turn=turn,
            line_done_t=line_done,
            dispatched_t=posted,
            clocks=dict(dispatch=round((posted - line_done) * 1000, 1), app_response=round((app - posted) * 1000, 1)),
        )

    events = [
        dict(type="task_start", t=0.0),
        dict(type="turn", turn=1, frame_t=0.0, request_t=0.1),
        timing(1, 1.3, 1.4, 1.5),
        dict(type="turn_done", turn=1, t=1.4),
        dict(type="turn", turn=2, frame_t=1.5, request_t=1.6),  # cancelled: no turn_done
        dict(type="decision", t=2.0, ms=400.0),
        dict(type="run_done", t=2.1, status="done"),
    ]
    out = bench.loop_steps(events)
    (step,) = out["steps"]
    assert step == dict(
        frame_age_ms=100.0,
        model_ms=1200.0,
        action_ms=[100.0],
        app_ms=[100.0],
        verify_ms=700.0,
        step_ms=2000.0,
        commands=1,
    )
    assert out["cancelled_turns"] == 1 and out["task_ms"] == 2100.0
    # Busy: model 0.1-1.3, dispatch 1.3-1.4, cancelled turn 1.6-2.1 (covers the decision 1.6-2.0).
    assert out["idle_ms"] == pytest.approx(2100 - 1300 - 500, abs=0.2)
    assert bench.merged_ms([(0.0, 1.0), (0.5, 1.5), (2.0, 2.5), (None, 3.0)]) == pytest.approx(2000)


@pytest.mark.skipif(sys.platform == "win32", reason="the brain's control socket is POSIX; Windows uses a file")
def test_launch_to_ready_starts_a_fresh_brain_in_a_scratch_home(bench, tmp_path):
    """--launch: a brain process per run, reached over its real port, with
    HOME in the scratch folder (no user config, nothing in the real ~/.freefall)."""
    import shutil
    import tempfile

    short = Path(tempfile.mkdtemp(prefix="bs-"))  # the control socket path must fit in 104 bytes
    try:
        a = args(short, runs=2, launch=True, timeout=30)
        runs = bench.launch_runs(a)["launch"]
        assert len(runs) == 2
        for r in runs:
            assert 0 < r["listening_ms"] <= r["session_ms"] <= r["ready_ms"], r
        assert (short / "h" / ".freefall").is_dir()
        assert not (Path.home() / ".freefall" / f"control-{a.port}.sock").exists()
        table = bench.launch_table({"launch": runs}).splitlines()
        assert len(table) == 5 and table[-1].endswith("| 2/2 |")
    finally:
        shutil.rmtree(short, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="the brain's control socket is POSIX; Windows uses a file")
def test_launch_runs_from_a_checkout_path_too_long_for_the_control_socket(bench, tmp_path):
    """A long worktree path puts scratch/h past the 104-byte socket limit:
    the launched brains get a short private HOME of their own instead,
    removed after the runs."""
    import tempfile

    long = tmp_path / ("w" * 60) / ("x" * 60) / ".scratch" / "lt"
    a = args(long, runs=1, launch=True, timeout=30)
    assert not bench.socket_fits(long / "h", a.port)
    before = {p.name for p in Path(tempfile.gettempdir()).glob("ffb-*")}
    home, made = bench.launch_home(long, a.port)
    try:
        assert made and bench.socket_fits(home, a.port) and home.stat().st_mode & 0o077 == 0
        assert not any(home.iterdir())
    finally:
        home.rmdir()
    runs = bench.launch_runs(a)["launch"]
    assert len(runs) == 1 and 0 < runs[0]["listening_ms"] <= runs[0]["session_ms"] <= runs[0]["ready_ms"], runs
    assert {p.name for p in Path(tempfile.gettempdir()).glob("ffb-*")} == before  # removed after the runs
    assert not (long / "h").exists()
    assert not (Path.home() / ".freefall" / f"control-{a.port}.sock").exists()


def test_launch_refuses_a_port_another_server_already_answers_on(bench, tmp_path):
    """Two bench runs on one port: the launched brain could not bind it and
    the client would time the other server. Refused before any run."""
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = other.getsockname()[1]
        assert bench.port_in_use(port)
        with pytest.raises(SystemExit, match="already in use"):
            bench.launch_runs(args(tmp_path, runs=1, launch=True, timeout=5, port=port))
    assert not bench.port_in_use(free_port())


def test_launch_and_loop_files_say_what_they_are(bench):
    launch = bench.run_label(dict(launch=True, runs=20))
    assert (launch["kind"], launch["model"], launch["stub_delay_ms"]) == ("simulator", "none", None)
    assert launch["not_a_real_model_run"] is True and "no model call" in launch["measures"]
    loop = bench.run_label(dict(loop=True, planner="fake", ttft_ms=1200, decide_ms=400, stt_ms=0))
    assert (loop["model"], loop["stub_delay_ms"]) == ("stub", 1200.0)
