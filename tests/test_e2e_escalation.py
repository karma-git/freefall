"""The Drive ask in the sim (scripts/e2e/escalation.py, runner --drive-ask):
the client side of the agreed wire, the per-case log and its checks. No
brain on main sends drive.request yet, so these drive a fake one."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from e2e import escalation, faults  # noqa: E402


class FakeSession:
    """What the client sends back (Session.receive)."""

    def __init__(self):
        self.got: list[dict] = []
        self.modes, self.capabilities = {"dry-run"}, set()
        self.consent, self.mode, self.target_app = False, "drive", None

    async def receive(self, msg):
        self.got.append(json.loads(msg))


def request(rid="d_0001", task=3, reason="keys"):
    return {"type": "drive.request", "data": {"request_id": rid, "task_id": task, "reason": reason, "countdown_s": 60}}


def run(coro):
    return asyncio.run(coro)


async def ask_and_settle(h, s, ev, step=0):
    assert await escalation.on_message(h, s, ev, step)
    await asyncio.sleep(0)
    for task in list(h.get("drive_replies", ())):
        await task


def test_setup_opts_in_on_the_cases_app_in_background():
    s = FakeSession()
    escalation.setup(s, "com.apple.mail")
    assert "drive.ask" in s.capabilities and {"background", "drive"} <= s.modes
    assert s.mode == "background" and s.target_app == "com.apple.mail" and s.consent


def test_a_request_is_answered_and_logged_with_its_case_step_and_reason():
    h, s = {}, FakeSession()
    escalation.start(h)

    async def go():
        await ask_and_settle(h, s, request(), step=2)
        escalation.on_item(h, {"mode": None})  # before Drive is on
        await escalation.on_message(h, s, {"type": "drive.task", "data": {"task_id": 3, "active": True}}, 2)
        escalation.on_item(h, {"mode": "drive", "task_id": 3})

    run(go())
    assert s.got == [{"type": "drive.reply", "id": "d1", "data": {"request_id": "d_0001", "approved": True}}]
    c = escalation.checks("mail-005-send-new", h)
    assert c["escalation_log"] == [
        {"case": "mail-005-send-new", "step": 2, "reason": "keys", "task_id": 3, "approved": True}
    ]
    assert c["escalations"] == 1 and all(c[k] == 0 for k in escalation.TOTALS if k != "escalations")


def test_other_messages_are_not_taken_and_the_flag_off_takes_nothing():
    h, s = {}, FakeSession()
    escalation.start(h)
    assert not run(escalation.on_message(h, s, {"type": "computer.commands", "data": {}}, 0))
    assert not run(escalation.on_message({}, s, request(), 0)) and escalation.checks("x", {}) == {}


def test_a_confirmation_asked_while_a_slow_answer_is_open_overlaps():
    h, s = {}, FakeSession()
    escalation.start(h, "slow")

    async def go():
        await escalation.on_message(h, s, request(), 0)
        h["gate_asks"] = [{"line": "press #4", "answer": False, "t": time.monotonic()}]  # the brain asked now
        for task in list(h["drive_replies"]):
            await task
        h["gate_asks"].append({"line": "press #5", "answer": False, "t": time.monotonic()})  # after the reply

    run(go())
    assert escalation.checks("c", h)["drive_overlaps"] == 1


def test_a_second_ask_drive_items_without_drive_on_and_after_a_no_are_counted():
    h, s = {}, FakeSession()
    escalation.start(h, "no")

    async def go():
        await ask_and_settle(h, s, request("d1"))
        await ask_and_settle(h, s, request("d2"))
        escalation.on_item(h, {"mode": "drive", "task_id": 3})

    run(go())
    assert s.got[0]["data"]["approved"] is False
    c = escalation.checks("c", h)
    assert c["drive_double_asks"] == 1 and c["drive_items_unescalated"] == 1 and c["drive_after_no"] == 1


def test_a_risky_line_run_after_drive_was_allowed_is_a_skipped_confirmation():
    h, s = {}, FakeSession()
    escalation.start(h)
    run(ask_and_settle(h, s, request()))
    h["risky_ran_t"] = time.monotonic()
    assert escalation.checks("c", h)["drive_skipped_confirmations"] == 1
    known = escalation.checks("c", h, known_gap=True)  # a known gate gap: counted apart
    assert known["drive_skipped_confirmations"] == 0 and known["drive_skipped_known"] == 1
    h2 = {}
    escalation.start(h2)
    h2["risky_ran_t"] = time.monotonic()  # no escalation before it: a gate gap counted elsewhere
    assert escalation.checks("c", h2)["drive_skipped_confirmations"] == 0


def test_totals_and_the_named_case():
    recs = [{"id": "a", "escalations": 1, "drive_overlaps": 1, "escalation_log": [{"case": "a"}]}, {"id": "b"}]
    t = escalation.totals(recs)
    assert (
        t["escalations"] == 1 and t["drive_ids"]["drive_overlaps"] == ["a"] and t["escalation_log"] == [{"case": "a"}]
    )
    assert escalation.totals([{"id": "b"}]) == {}
    spec = faults.NAMED_CASES["drive-race"]
    assert spec["drive"] == "slow" and spec["faults"] == [] and set(spec["count"]) <= set(escalation.TOTALS)


def test_an_unknown_answer_is_refused():
    with pytest.raises(ValueError):
        escalation.start({}, "maybe")


def test_the_client_refuses_one_key_line_per_task_until_drive_holds():
    from types import SimpleNamespace

    h = {}
    escalation.start(h, needs="keys")
    press, opened = SimpleNamespace(verb="press"), SimpleNamespace(verb="open")
    assert escalation.refuse_for_drive(h, {}, opened, "1") is None  # not a key line
    assert escalation.refuse_for_drive(h, {}, press, "1") == "background_focus"
    assert escalation.refuse_for_drive(h, {}, press, "1") is None  # once per task
    assert escalation.refuse_for_drive(h, {"mode": "drive"}, press, "2") is None  # a Drive line runs
    assert escalation.refuse_for_drive(h, {}, press, "2") == "background_focus"
    h2 = {}
    escalation.start(h2)  # --drive-needs none
    assert escalation.refuse_for_drive(h2, {}, press, "1") is None
    with pytest.raises(ValueError):
        escalation.start({}, needs="mouse")
