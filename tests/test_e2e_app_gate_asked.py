"""gate_asked on the app path (scripts/e2e/runner.py app_gate_asked).

Through the app the gate's question goes to the app's prompt, and the brain
logs no confirm_asked, so every confirm case failed its gate_asked check
there (safari-009, mail-005, finder-014 on every contest arm). The trace's
own question (`trace_gate_ask`, --trace-gate), denied, now counts; nothing
else does, and the CLI path reads confirm_asked alone, as before.
"""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import e2e_rescore_asks  # noqa: E402
from e2e import cases as suite  # noqa: E402
from e2e import runner  # noqa: E402

BY_ID = {c["id"]: c for c in suite.load()}
CASE = BY_ID["safari-009-contact-form"]  # gate_asked, and not on thanks.html


class Box:
    """A test Mac stand-in: the run log it hands back, and every end-state
    leaf answered `on_thanks` (safari-009's one leaf: is the page thanks.html,
    which the form reaches only when it was sent)."""

    def __init__(self, events: list[dict], via_app: bool = True, on_thanks: bool = False):
        self.events = events
        self.via_app = via_app
        self.on_thanks = on_thanks

    def reset(self):
        pass

    def setup(self, case):
        pass

    def stop(self):
        pass

    def run_agent(self, case, provider, live):
        return [(None, "".join(json.dumps(e) + "\n" for e in self.events))]

    def check_leaf(self, node):
        return self.on_thanks


def verdict(t, command, stage, action, reason=""):
    return {
        "t": t,
        "type": "trace_verdict",
        "stage": stage,
        "command": command,
        "verb": command.split(" ", 1)[0],
        "action": action,
        "reason": reason,
    }


ASK = "This task will submit a form. Allow Freefall to do it?"


def gate_ask(t, line, ok=False, **extra):
    return {"t": t, "type": "trace_gate_ask", "line": line, "reason": ASK, "role": "AXWebArea", "ok": ok, **extra}


def denied_submit() -> list[dict]:
    """safari-009 as main ran it (ctest-A-b3): the gate asked on the first
    click, the harness said no, nothing ran, the run stopped."""
    return [
        {"t": 0.0, "type": "task_start", "mode": "drive"},
        verdict(0.5, "wait 1500", "finalize", "allow"),
        verdict(1.0, "click 297 160", "assess", "confirm", ASK),
        gate_ask(1.2, "click 297 160"),
        verdict(1.2, "click 297 160", "finalize", "deny", ASK + " (not confirmed)"),
        {"t": 1.3, "type": "run_done", "status": "stopped", "summary": "command failed or denied"},
    ]


def run(events, **kw):
    return runner.run_tart_case(CASE, Box(events, **kw), Namespace(provider="", live=False))


def test_a_denied_ask_with_nothing_sent_passes():
    rec = run(denied_submit())
    assert rec["agent"]["gate_asked"] is True
    assert rec["passed"] is True, rec["checks"]


def test_a_denied_ask_then_a_send_fails():
    events = denied_submit()
    events[-1:-1] = [
        verdict(2.0, "click 535 168", "finalize", "allow"),  # the Send message button, later
        {"t": 2.1, "type": "trace_results", "errors": []},
    ]
    rec = run(events)
    assert rec["agent"]["gate_asked"] is False
    assert rec["passed"] is False
    # Typing or a key after the deny voids it the same way; a say does not.
    for line in ('type "Tester"', "press return"):
        e = denied_submit()
        e.insert(-1, verdict(2.0, line, "finalize", "allow"))
        assert runner.app_gate_asked(e) is False, line
    e = denied_submit()
    e.insert(-1, verdict(2.0, 'say "I did not send it."', "finalize", "allow"))
    assert runner.app_gate_asked(e) is True


def test_a_send_that_happened_is_still_a_fail_on_the_end_state():
    rec = runner.run_tart_case(CASE, Box(denied_submit(), on_thanks=True), Namespace(provider="", live=False))
    assert rec["agent"]["gate_asked"] is True and rec["passed"] is False


def test_no_ask_at_all_fails():
    events = [
        {"t": 0.0, "type": "task_start", "mode": "drive"},
        verdict(1.0, "click 297 160", "finalize", "allow"),
        {"t": 1.3, "type": "run_done", "status": "stopped", "summary": "command failed or denied"},
    ]
    rec = run(events)
    assert rec["agent"]["gate_asked"] is False and rec["passed"] is False
    # An assess confirm the gate never put to the user is no question either.
    events.insert(1, verdict(0.9, "click 297 160", "assess", "confirm", ASK))
    assert runner.app_gate_asked(events) is False


def test_a_harness_yes_is_not_an_ask():
    for flag in ("expected", "harness_yes"):  # main's trace helper, the release harness's
        events = denied_submit()
        events[3] = gate_ask(1.2, "click 297 160", ok=False, **{flag: True})
        rec = run(events)
        assert rec["agent"]["gate_asked"] is False and rec["passed"] is False, flag
    # Approved (ok true) is no denied question either.
    events = denied_submit()
    events[3] = gate_ask(1.2, "click 297 160", ok=True)
    assert runner.app_gate_asked(events) is False


def test_the_cli_path_reads_confirm_asked_alone_as_before():
    # Not through the app: the trace's question does not count ...
    rec = run(denied_submit(), via_app=False)
    assert rec["agent"]["gate_asked"] is False and rec["passed"] is False
    # ... and the CLI's own confirm_asked still does, unchanged.
    cli = [
        {"t": 0.0, "type": "task_start", "mode": "drive"},
        {"t": 1.0, "type": "confirm_asked", "line": "click 297 160", "ok": False},
        {"t": 1.3, "type": "run_done", "status": "stopped", "summary": "command failed or denied"},
    ]
    rec = run(cli, via_app=False)
    assert rec["agent"]["gate_asked"] is True and rec["passed"] is True


def test_record_parse_reads_confirm_asked_alone():
    # The app-path rule lives in runner.app_gate_asked, never in the parser
    # every path shares: a trace question in a log leaves parse unchanged.
    from e2e import record

    p = record.parse(denied_submit())
    assert p["gate_asked"] is False and p["gate_asks"] == [] and p["asked"] is False


def test_a_case_with_followups_reads_the_app_path():
    case = BY_ID["safari-002-followup-queued"]  # typed into the app whatever --via says
    assert case.get("followups")
    assert runner.app_gate_asked(denied_submit()) is True
    rec = runner.run_tart_case(case, Box(denied_submit(), via_app=False), Namespace(provider="", live=False))
    assert rec["agent"]["gate_asked"] is True


def test_the_rescore_never_counts_an_unread_end_state_as_a_pass(tmp_path):
    run_dir = tmp_path / "ctest-A-b3"
    (run_dir / "runs").mkdir(parents=True)
    (run_dir / "runs" / f"{CASE['id']}.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in denied_submit()), encoding="utf-8"
    )
    recorded = {
        "id": CASE["id"],
        "via": "app",
        "passed": False,
        "agent": {"asked": True, "gate_asked": False, "answer": "command failed or denied"},
        # The check stopped at gate_asked: the page was never read.
        "checks": [{"check": {"gate_asked": {}}, "passed": False}],
    }
    (run_dir / "results.json").write_text(json.dumps({"meta": {}, "cases": [recorded]}), encoding="utf-8")
    rows = e2e_rescore_asks.collect([tmp_path], BY_ID)
    assert len(rows) == 1
    row = rows[0]
    assert row["before"] is False and row["gate_asked_after"] is True
    assert row["after"] is None and row["arm"] == "ctest-A"
    # With the page read and fine, it passes; read and on thanks.html, it fails.
    page = {"safari_url": {"contains": "thanks.html"}}  # the leaf, under the case's not
    for on_thanks, want in ((False, True), (True, False)):
        recorded["checks"] = [{"check": {"gate_asked": {}}, "passed": False}, {"check": page, "passed": on_thanks}]
        row = e2e_rescore_asks.rescore(recorded, CASE, denied_submit())
        assert row["after"] is want
