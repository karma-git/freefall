"""The simulator on the brain's real wire stack (scripts/e2e/wire.py): the
sim app talks to server.Hub.websocket with the app's messages only, so a
request goes through Session.start, and the named scenarios change what the
app sends or what its client can do."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import brain_host  # noqa: E402
from e2e import agent_sim, cases, runner, wire  # noqa: E402
from e2e.sim import seeded  # noqa: E402

from freefall.commands import parse_line  # noqa: E402

CASES = {c["id"]: c for c in cases.load()}
SEED = cases.load_seed()


def run(case_id, tmp_path, monkeypatch, *extra):
    brain_host.as_brain_host(monkeypatch, "macos")
    args = runner.build_parser().parse_args(["--agent", "keys", "--stack", "wire", *extra])
    rec = runner.run_sim_case(CASES[case_id], SEED, tmp_path, args)
    events = [json.loads(line) for line in Path(rec["run_log"]).read_text().splitlines()]
    return rec, events


def one(events, kind):
    found = [e for e in events if e.get("type") == kind]
    assert len(found) == 1, (kind, found)
    return found[0]


def test_a_request_goes_through_the_session_the_app_talks_to(tmp_path, monkeypatch):
    rec, events = run("notes-002-new-note", tmp_path, monkeypatch)

    assert rec["passed"]
    # The session's own start of the task (Session.plan), not the harness's.
    assert any(e.get("type") == "task_start" and e.get("mode") == "drive" for e in events)
    sent = one(events, "wire")
    assert sent["target_app"] == "Notes" and sent["capture"] == "app" and sent["tables"] > 0
    assert sent["statuses"] == ["done"]


def test_screen_mode_without_a_target_app_sends_no_element_table(tmp_path, monkeypatch):
    _rec, events = run("notes-002-new-note", tmp_path, monkeypatch, "--scenario", "screen-no-target")

    sent = one(events, "wire")
    assert sent["target_app"] is None and sent["capture"] == "screen" and sent["tables"] == 0


def client(profile, mode="drive", tmp_path=None):
    world = seeded(tmp_path, SEED)
    c = wire.wire_client(agent_sim.SimClient)(world, None, None, None, wire.PROFILES[profile], {"mode": mode})
    return world, c


def line(text):
    return parse_line(text, width=agent_sim.W, height=agent_sim.H)


@pytest.mark.parametrize(
    "profile, refused", [("macos", None), ("windows", "open_not_found"), ("linux", "open_not_found")]
)
def test_only_the_mac_client_opens_an_app_that_is_not_running(profile, refused, tmp_path):
    world, c = client(profile, tmp_path=tmp_path)
    assert "Notes" not in world.running

    assert c.refuse(line('open "Notes"')) == refused
    assert c.refuse(line('open "Finder"')) is None  # running: every client binds it


def test_linux_background_acts_on_elements_only(tmp_path):
    _world, c = client("linux", "background", tmp_path)

    assert c.refuse(line("press cmd+n")) == wire.LINUX_BACKGROUND_REFUSAL
    assert c.refuse(line("click 10 10")) == wire.LINUX_BACKGROUND_REFUSAL
    assert c.refuse(line("wait 100")) is None
    _world, drive = client("linux", "drive", tmp_path / "drive")
    assert drive.refuse(line("press cmd+n")) is None


def test_a_late_focus_report_comes_after_the_result_and_names_its_command(tmp_path):
    world, c = client("macos", tmp_path=tmp_path)
    c.spec = {"focus_lag_s": 0.01}
    posted = []
    c.post = posted.append
    c.session = SimpleNamespace(clock=None)

    asyncio.run(c.answer({"cmd_id": "c_000000000007"}, {"cmd_id": "c_000000000007", "ok": True}))

    assert [m["type"] for m in posted] == ["computer.command.results", "client.state"]
    assert posted[1]["data"]["ax_focus"]["after_cmd"] == "c_000000000007"


def test_the_one_frame_judge_takes_any_part_for_the_whole():
    check = {"all": [{"note_exists": {"title": "A"}}, {"any": [{"x": {}}, {"all": [{"y": {}}, {"z": {}}]}]}]}

    assert wire.judge_any(check) == {
        "any": [{"note_exists": {"title": "A"}}, {"any": [{"x": {}}, {"any": [{"y": {}}, {"z": {}}]}]}]
    }


def test_every_scenario_says_what_it_does_and_how_the_bug_shows():
    for name, spec in wire.SCENARIOS.items():
        assert spec["what"] and spec["fails"], name
        assert spec.get("profile", "macos") in wire.PROFILES, name


def test_the_runner_labels_its_numbers_as_simulator_numbers(tmp_path, monkeypatch, capsys):
    brain_host.as_brain_host(monkeypatch, "macos")
    out = tmp_path / "out"
    rc = runner.main(["--id", "notes-002-new-note", "--agent", "keys", "--stack", "wire", "--out", str(out)])

    text = capsys.readouterr().out
    assert rc == 0
    assert "no number below is from a real run" in text and "simulator pass rate 1/1" in text
    meta = json.loads((out / "results.json").read_text())["meta"]
    assert meta["evidence"] == "simulator" and meta["stack"] == "wire"


def test_a_scenario_fails_on_what_it_breaks_against_the_same_case_without_it(tmp_path, monkeypatch, capsys):
    brain_host.as_brain_host(monkeypatch, "macos")
    out = tmp_path / "out"
    argv = ["--id", "calendar-006-delete-gym", "--agent", "keys", "--stack", "wire", "--out", str(out)]
    rc = runner.main([*argv, "--scenario", "screen-no-target"])

    text = capsys.readouterr().out
    assert rc == 1
    assert "simulator scenario screen-no-target: FAIL: 1 cases broken (0/1 pass, 1 without it)" in text
    summary = json.loads((out / "results.json").read_text())["summary"]
    assert summary["scenario_broken_ids"] == ["calendar-006-delete-gym"]
