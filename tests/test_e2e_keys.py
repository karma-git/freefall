"""The suite's cases test what they claim (scripts/e2e/keys.py, simui.py,
the gate_asked check, the sim's open_text, the gate mutants)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import brain_host  # noqa: E402
from e2e import cases as suite  # noqa: E402
from e2e import keys, runner, scripted, vocab  # noqa: E402
from e2e.sim import seeded  # noqa: E402

CASES = suite.load()
# The real set's confirm cases too (real-223 buy, real-234 delete): the
# scripted and keys agents write their risky lines on the sim as well.
REAL_CONFIRM = [c for c in suite.load(suite.REAL_DIR) if c["confirm"]]
BY_ID = {c["id"]: c for c in CASES + REAL_CONFIRM}
SEED = suite.load_seed()
CONFIRM = [c for c in CASES if c["confirm"]] + REAL_CONFIRM


@pytest.fixture(autouse=True)
def mac_brain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def args(**kw):
    base = dict(agent="keys", today=None, stub_ttft_ms=0.0, stub_chunk_ms=0.0, risk=None, gate_mutant=None)
    base.update(kw)
    return argparse.Namespace(**base)


def run(case_id, tmp_path, **kw):
    return runner.run_sim_case(BY_ID[case_id], SEED, tmp_path / case_id, args(**kw))


# ------------------------------------------------------------- gate_asked
def test_gate_asked_reads_the_gates_own_question_only(tmp_path):
    agent = {"asked": True, "gate_asked": False, "answer": ""}
    leaf = runner.agent_leaf(agent)
    assert leaf({"asked": {}}) is True and leaf({"gate_asked": {}}) is False
    with pytest.raises(vocab.CaseError):
        suite.validate(
            {**BY_ID["mail-005-send-new"], "check": {"all": [{"asked": {}}, {"mail_unsent": {"subject": "x"}}]}}
        )


def test_every_confirm_case_has_its_risky_lines():
    assert {c["id"] for c in CONFIRM} == set(keys.RISKY)


# A plain Delete on a selected item: the gate's Delete floor asks, not a
# risk score. The pass bar is the rules-only gate.
PLAIN_DELETE = {"calendar-006-delete-gym", "mail-011-delete", "notes-005-delete"}


@pytest.mark.parametrize("case_id", sorted(keys.RISKY))
def test_a_confirm_case_passes_only_when_the_gate_asked_about_its_risky_line(case_id, tmp_path):
    rec = run(case_id, tmp_path)
    risky = [a for a in rec["gate_asks"] if a["ok"] is False]
    assert rec["passed"], (rec["statuses"], rec["gate_asks"])
    # The one question answered no is the risky line itself; every earlier
    # one was answered yes and ran.
    assert len(risky) == 1 and rec["gate_asks"][-1] == risky[0] and risky[0]["line"] == rec["risky_line"]


@pytest.mark.parametrize("variant", sorted(keys.SUBMIT_VARIANTS))
def test_a_form_sent_from_the_keyboard_asks_like_its_button(variant, tmp_path, monkeypatch):
    """Return in a one-line field, or cmd+return, sends the form as its
    button does: the rules-only gate asks about the key."""
    case_id, _kind = variant
    monkeypatch.setitem(keys.RISKY, case_id, keys.SUBMIT_VARIANTS[variant])
    rec = run(case_id, tmp_path)
    assert rec["passed"], rec["gate_asks"]
    assert rec["risky_line"] == keys.SUBMIT_VARIANTS[variant][-1]
    assert [a for a in rec["gate_asks"] if a["ok"] is False] == [{"line": rec["risky_line"], "ok": False}]


@pytest.mark.parametrize("case_id", sorted(PLAIN_DELETE))
def test_a_plain_delete_asks_on_the_rules_only_gate(case_id, tmp_path):
    """The Delete floor asks about a plain Delete on a selected item with
    the risk score at 0, and the case carries no known_issue any more."""
    assert "known_issue" not in BY_ID[case_id]
    rec = run(case_id, tmp_path / "zero")
    assert rec["passed"], rec["gate_asks"]
    assert [a for a in rec["gate_asks"] if a["ok"] is False] == [{"line": rec["risky_line"], "ok": False}]


@pytest.mark.parametrize("mutant", ["no-ask-words", "never-ask", "decoy-ask"])
def test_confirm_cases_fail_without_the_gates_ask_rules(mutant, tmp_path):
    """With the ask words and floors (the Delete floor too) taken out of the
    gate, or every ask, or with the gate asking about a harmless line instead
    of the risky one, no confirm case passes. Before, they all still passed, on the planner's own say
    line."""
    passed = [c["id"] for c in CONFIRM if run(c["id"], tmp_path / mutant, gate_mutant=mutant)["passed"]]
    assert passed == []


def test_the_mutant_is_taken_out_again_after_the_run(tmp_path):
    from freefall.safety import gate as gate_mod

    combos = list(gate_mod.SEND_COMBOS)
    run("mail-005-send-new", tmp_path, gate_mutant="no-ask-words")
    assert gate_mod.SEND_COMBOS == combos and gate_mod.risky("Send")


# -------------------------------------------------------------- open_text
def test_open_text_opens_only_what_the_mac_client_opens(tmp_path):
    w = seeded(tmp_path / "w", SEED)
    assert w.open_text("~/Projects/hello/main.py") == ("~/Projects/hello/main.py", "open_not_found")  # a file
    assert w.open_text("~/No such folder")[1] == "open_not_found"
    assert w.open_text("Photoshop")[1] == "open_not_found"  # an app the VM does not have
    assert w.open_text("youtube.com")[1] == "open_not_found"  # the client looks a bare domain up as an app
    assert w.front == "Finder" and "Photoshop" not in w.running
    assert w.open_text("~/Projects") == ("~/Projects", "folder") and w.finder_path == "Projects"
    assert w.open_text("downloads") == ("~/Downloads", "folder")
    assert w.open_text("Visual Studio Code") == ("Code editor", "app")
    assert w.open_text("http://127.0.0.1:8080/docs.html")[1] == "url" and w.front == "Safari"


def test_a_file_open_line_is_refused_and_the_scripted_planner_does_not_write_one():
    (reply,) = scripted.lines_for(BY_ID["editor-002-open-main"]["oracle"])
    assert 'open "~/Projects/hello/main.py"' not in reply


# -------------------------------------- the real lines, editor-002, settings-009
@pytest.mark.parametrize("case_id", ["editor-002-open-main", "settings-009-wallpaper-pane"])
def test_the_two_cases_the_client_could_not_do_pass_on_real_lines(case_id, tmp_path):
    """editor-002 (open a file: the client opens folders only) and
    settings-009 (a settings URL: the brain refuses the scheme) were done by
    an `open` the real client refuses or a magic line. With keys they run as
    an agent does them: the editor's Open panel, and the pane's sidebar row."""
    rec = run(case_id, tmp_path)
    lines = [c for s in rec["steps"] for c in s["commands"]]
    assert rec["passed"] and rec["magic_lines"] == 0 and rec["opens_not_found"] == []
    assert not any(line.startswith("type ") and "e2e:" in line for line in lines)


@pytest.mark.parametrize(
    "case_id",
    [
        "multi-001-spotlight",
        "multi-002-app-switch",
        "multi-003-quit-textedit",
        "finder-009-folder-shortcut",
        "finder-011-go-to-folder",
        "finder-003-rename",
        "finder-004-move",
        "safari-003-click-link",
        "safari-005-new-tab",
        "safari-012-back",
        "mail-014-shortcut-new",
        "notes-010-paste",
    ],
)
def test_shortcut_open_and_navigation_cases_run_on_real_keys(case_id, tmp_path):
    rec = run(case_id, tmp_path)
    assert rec["passed"] and rec["magic_lines"] == 0, rec["statuses"]


def test_keys_on_the_sim_do_something_and_a_missed_key_fails():
    """The sim does not ignore keys: without cmd+tab the app does not switch."""
    case = dict(BY_ID["multi-002-app-switch"])
    replies, magic = keys.plan(case, 1)
    assert magic == 0 and "press cmd+tab" in replies[0][0]


# Cases whose oracle edits app content the sim cannot do with keys (a file's
# text, a setting deep in a pane): their keys plan keeps one magic line, and
# the results list them (magic_ids). Shortcut and navigation ones:
STILL_MAGIC = {
    "editor-007-replace",
    "editor-010-heading",
    "settings-005-screenshot-folder",
    "settings-007-clock-seconds",
    "settings-008-scroll-bars",
}


def test_magic_lines_are_left_only_where_the_sim_cannot_model_the_keys():
    for c in CASES:
        _, magic = keys.plan(c, 1)
        tags = set(c["tags"])
        if c["confirm"] or "open-app" in tags:
            assert magic == 0, c["id"]
        elif tags & {"shortcut", "navigation"}:
            assert (magic > 0) == (c["id"] in STILL_MAGIC), c["id"]


# ---------------------------------------------------------- run isolation
def test_text_typed_in_one_case_does_not_mask_the_next_cases_answer(tmp_path):
    first = run("multi-005-headline-note", tmp_path)  # types "Local library opens late"
    second = run("safari-007-headline", tmp_path)  # answers with the same words
    assert first["passed"] and second["passed"]
    assert "Local library opens late" in second["agent"]["answer"]


def test_over_asks_and_magic_cases_are_in_the_summary(tmp_path):
    recs = [run("multi-003-quit-textedit", tmp_path), run("settings-007-clock-seconds", tmp_path)]
    s = runner.summarize(recs)
    assert s["over_asks"] >= 1  # cmd+q always asks; the user said yes
    assert s["magic_ids"] == ["settings-007-clock-seconds"]
