"""scripts/latency_bench.py: the release latency baseline, the comparison
gate and the per-part rows. Measuring is bench_speed.py's job (its tests);
these check what the driver concludes from the numbers."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "latency_bench.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/latency_bench.py")


@pytest.fixture(scope="module")
def lat():
    spec = importlib.util.spec_from_file_location("latency_bench", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["latency_bench"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("latency_bench", None)


def run(step_ms, endpoint=-38, action=1200, ok=True):
    steps = [
        dict(frame_age_ms=100, model_ms=1200, action_ms=[25, 400], app_ms=[150], verify_ms=500, step_ms=s, commands=2)
        for s in step_ms
    ]
    return dict(
        ok=ok,
        endpoint_ms=endpoint,
        action_ms=action,
        model_frames=4,
        capture_ms=[0.8],
        encode_ms=[0.9],
        loop=dict(steps=steps, task_ms=sum(step_ms), idle_ms=150),
    )


def raw(step_ms=(2000,), runs=20, action=1200):
    loop = {
        "machine": "test machine",
        "date": "2026-12-25",
        "results": {name: [run(step_ms, action=action) for _ in range(runs)] for name in ("a", "b", "c")},
    }
    launch = {"results": {"launch": [{"ready_ms": 180.0} for _ in range(runs)]}}
    return {"loop": loop, "launch": launch}


def test_summary_has_the_gate_numbers_and_every_part(lat):
    s = lat.summarize(**raw(step_ms=(1000, 3000)))
    assert s["step_ms"]["n"] == 3 * 20 * 2 and s["step_ms"]["p50"] == 2000.0
    assert s["first_action_ms"]["p50"] == 1238.0  # first input acknowledged, from the end of the request
    assert s["launch_ready_ms"]["p50"] == 180.0 and s["success"] == "60/60"
    assert set(s["parts"]) >= {"capture_ms", "encode_ms", "frame_age_ms", "model_ms", "action_ms", "verify_ms"}
    assert s["hotkey_overlay_ms"]["status"] == "not measured"


def test_a_recorded_baseline_must_be_labelled_complete_and_at_its_release(lat):
    good = lat.file_for("v0.3.1", lat.RELEASES["v0.3.1"], raw(), 20)
    assert lat.problems(good, "v0.3.1") == []
    assert good["kind"] == "simulator" and good["not_a_real_model_run"] is True
    wrong = dict(good, commit="0" * 40)
    assert any("is not v0.3.1" in p for p in lat.problems(wrong, "v0.3.1"))
    few = lat.file_for("v0.3.1", lat.RELEASES["v0.3.1"], raw(runs=5), 5)
    assert any("5 runs" in p for p in lat.problems(few, "v0.3.1"))
    unlabelled = {k: v for k, v in good.items() if k != "not_a_real_model_run"}
    assert any("not_a_real_model_run" in p for p in lat.problems(unlabelled, "v0.3.1"))


def test_the_compare_gate_needs_faster_steps_and_a_first_action_under_a_second(lat):
    base = lat.file_for("v0.3.1", "x", raw(step_ms=(2000,)), 20)
    slower = lat.file_for("HEAD", "y", raw(step_ms=(2100,), action=900), 20)
    same_steps_fast_action = lat.file_for("HEAD", "y", raw(step_ms=(2000,), action=900), 20)
    faster_slow_action = lat.file_for("HEAD", "y", raw(step_ms=(1500,), action=1200), 20)
    winner = lat.file_for("HEAD", "y", raw(step_ms=(1500,), action=900), 20)
    assert len(lat.faster(base, slower)) == 2
    assert len(lat.faster(base, same_steps_fast_action)) == 2  # equal is not faster
    assert [g for g in lat.faster(base, faster_slow_action) if "first action" in g]
    assert lat.faster(base, winner) == []
    table = lat.table(base, winner).splitlines()
    assert table[0].startswith("| ms | baseline p50 | p95 | this checkout p50 | p95 |")
    assert any(r.startswith("| hotkey to overlay | not measured") for r in table)


def test_parts_need_two_measured_approaches_and_a_winner(lat):
    one = {"parts": [{"part": "capture", "approaches": [{"name": "stream", "p50_ms": 1.0}], "winner": None}]}
    assert len(lat.parts_problems(one)) == 2
    two = {
        "parts": [
            {
                "part": "capture",
                "approaches": [{"name": "stream", "p50_ms": 1.0}, {"name": "shot", "p50_ms": 60.0}],
                "winner": "stream",
            }
        ]
    }
    assert lat.parts_problems(two) == []
    assert lat.parts_problems({"parts": []})


def test_parts_check_refuses_a_pending_or_empty_winner_and_names_the_part(lat, monkeypatch, tmp_path, capsys):
    measured = [{"name": "stream", "p50_ms": 1.0}, {"name": "shot", "p50_ms": 60.0}]
    for placeholder in ("pending VM run", "Pending", "  PENDING: next box  ", "", "   "):
        reg = {"parts": [{"part": "perception", "approaches": measured, "winner": placeholder}]}
        (problem,) = lat.parts_problems(reg)
        assert problem.startswith("perception: no winner yet"), placeholder
    # A winner that only mentions "pending" later on is a real winner.
    ok = {"parts": [{"part": "perception", "approaches": measured, "winner": "stream; shot pending removal"}]}
    assert lat.parts_problems(ok) == []

    reg = {
        "parts": [
            {"part": "capture", "approaches": measured, "winner": "stream", "command": "x"},
            {"part": "perception", "approaches": measured, "winner": "pending VM run", "command": "y"},
        ]
    }
    parts = tmp_path / "parts.json"
    parts.write_text(json.dumps(reg))
    monkeypatch.setattr(lat, "PARTS_FILE", parts)
    monkeypatch.setattr(sys, "argv", ["latency_bench.py", "--parts", "--check"])
    assert lat.main() == 1
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("not yet:")]
    assert lines == ["not yet: perception: no winner yet (the winner says 'pending VM run')"]


def test_the_bench_child_gets_a_scratch_home_and_none_of_the_users_settings(lat, monkeypatch, tmp_path):
    monkeypatch.setattr(lat, "SCRATCH", tmp_path)
    monkeypatch.setenv("FREEFALL_PROVIDER", "openai:gpt-6-luna")
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-key")
    env = lat.child_env(tmp_path / "src")
    assert env["HOME"] == env["USERPROFILE"] == str(tmp_path / "h")
    assert env["PYTHONPATH"] == str(tmp_path / "src")
    assert not [k for k in env if k.startswith(("FREEFALL_", "FREEFALL_")) or k.endswith("_API_KEY")]


def test_recording_refuses_a_ref_folder_it_did_not_make(lat, monkeypatch, tmp_path):
    """An existing .scratch/ref-<ref> is someone else's: never measured, never removed."""
    monkeypatch.setattr(lat, "ROOT", tmp_path)
    (tmp_path / ".scratch" / "ref-v0.3.1").mkdir(parents=True)
    calls = []
    monkeypatch.setattr(lat, "git", lambda *a: calls.append(a) or "")
    with pytest.raises(SystemExit, match="already exists"):
        lat.record("v0.3.1", 1, 0)
    assert calls == [] and (tmp_path / ".scratch" / "ref-v0.3.1").is_dir()


def test_the_shipped_baseline_passes_its_own_check(lat):
    p = lat.RUNS / "v0.3.1.json"
    if not p.exists():
        pytest.skip("no recorded v0.3.1 baseline in this checkout")
    data = json.loads(p.read_text(encoding="utf-8"))
    assert lat.problems(data, "v0.3.1") == []
    assert data["summary"]["hotkey_overlay_ms"]["status"] == "not measured"


def test_the_parts_file_names_a_command_for_every_part(lat):
    if not lat.PARTS_FILE.exists():
        pytest.skip("no parts file in this checkout")
    reg = json.loads(lat.PARTS_FILE.read_text(encoding="utf-8"))
    assert len(reg["parts"]) >= 8
    for p in reg["parts"]:
        assert p["command"] and p["metric"] and p["approaches"], p["part"]


def test_pooled_rounds_keep_every_run(lat):
    both = lat.pooled([raw(step_ms=(1000,), runs=5), raw(step_ms=(3000,), runs=5)])
    assert [len(both["loop"]["results"][k]) for k in ("a", "b", "c")] == [10, 10, 10]
    assert len(both["launch"]["results"]["launch"]) == 10
    assert lat.summarize(both["loop"], both["launch"])["step_ms"]["n"] == 30


def test_alternate_measures_both_in_turns_and_records_every_round(lat, monkeypatch, tmp_path):
    seen = []

    def measure(src, label, runs, port):
        seen.append(label)
        return raw(step_ms=(1500,) if "head" in label else (2000,), runs=runs, action=900)

    import contextlib

    @contextlib.contextmanager
    def tree(ref):
        yield "c" * 40, tmp_path / "ref"

    monkeypatch.setattr(lat, "measure", measure)
    monkeypatch.setattr(lat, "ref_tree", tree)
    monkeypatch.setattr(lat, "git", lambda *a: "h" * 40 if a[0] == "rev-parse" else "")
    data = lat.alternate("v0.3.1", 4, 5, 9471)
    # ABBA: the side that goes first changes every round.
    assert seen == [
        "alt-ref-0",
        "alt-head-0",
        "alt-head-1",
        "alt-ref-1",
        "alt-ref-2",
        "alt-head-2",
        "alt-head-3",
        "alt-ref-3",
    ]
    assert len(data["raw"]["ref"]) == len(data["raw"]["head"]) == 4 and len(data["per_round"]["head"]) == 4
    assert data["pooled"]["ref"]["summary"]["step_ms"]["n"] == 4 * 5 * 3
    assert data["ref_commit"] == "c" * 40 and data["head_commit"] == "h" * 40
    assert lat.faster(data["pooled"]["ref"], data["pooled"]["head"]) == []
    assert data["not_a_real_model_run"] is True


def test_alternate_needs_compare_and_two_rounds(lat, monkeypatch):
    for argv in (["--baseline", "v0.3.1", "--alternate", "4"], ["--compare", "v0.3.1", "--alternate", "1"]):
        monkeypatch.setattr(sys, "argv", ["latency_bench.py", *argv])
        with pytest.raises(SystemExit):
            lat.main()


def rounds_data(lat, ref_p50s, head_p50s):
    """An --alternate result with these per-round step p50s on each side."""
    sides = {
        "ref": [raw(step_ms=(s,), runs=5, action=900) for s in ref_p50s],
        "head": [raw(step_ms=(s,), runs=5, action=900) for s in head_p50s],
    }
    return {
        "ref": "v0.3.1",
        "pooled": {k: lat.file_for(k, "x", lat.pooled(v), 5 * len(v)) for k, v in sides.items()},
        "per_round": {k: [lat.summarize(r["loop"], r["launch"]) for r in v] for k, v in sides.items()},
    }


def test_a_lead_smaller_than_the_reference_spread_does_not_pass(lat):
    # Faster in every round by 100 ms, but REF itself moves 300 ms between rounds.
    data = rounds_data(lat, (2000, 2200, 1900, 2100), (1900, 2100, 1800, 2000))
    assert lat.faster(data["pooled"]["ref"], data["pooled"]["head"]) == []  # the old gate passed this
    v = lat.alternate_verdict(data)
    assert v["rounds_faster"] == 4 and v["spread_ms"] == 300.0 and v["gap_ms"] < v["spread_ms"]
    assert [g for g in v["gaps"] if "spread" in g]


def test_a_lead_in_too_few_rounds_does_not_pass(lat):
    data = rounds_data(lat, (2000, 2000, 2000, 2000), (1000, 1000, 2100, 2100))
    v = lat.alternate_verdict(data)
    assert v["rounds_faster"] == 2 and [g for g in v["gaps"] if "2 of 4 rounds" in g]


def test_a_clear_lead_in_all_rounds_but_one_passes(lat):
    data = rounds_data(lat, (2000, 2050, 1980, 2020), (1500, 1520, 2040, 1490))
    v = lat.alternate_verdict(data)
    assert v["rounds_faster"] == 3 and v["gap_ms"] > v["spread_ms"] and v["gaps"] == []
