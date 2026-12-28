"""An unacknowledged line is unknown: it is never sent again, and it is never
passed off as done or as not run.

The line went to the app and no answer came back (or the app disconnected
and `Session.close` ended the wait). It may have run. Two things must hold
for every path that reads the outcome:

- No resend. The line is posted once. The batch stops there, the fast path's
  "AX focus failed, send it again the normal way" branch does not fire, and
  neither the planner's recovery hints nor a routine replay treat it as a
  refusal the app never acted on.
- Not hidden. It never reads as ok (MCP act, Live act, Insert), it is not
  recorded as an acted line, a confirmation ended by a disconnect is a no,
  and what the planner and the user read says it may have run.

Offline: a fake session, a synthetic frame, `s.request` stubbed. No client.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.brain import loop
from freefall.commands import parse_line
from freefall.config import Config
from freefall.live.agent import act_failed
from freefall.safety.gate import AX_FOCUS_FAILED, Verdict
from freefall.server.dispatch import RECOVERY_HINTS, WireGate, recoverable
from freefall.server.session import Session
from freefall.types import Frame

UNKNOWN = "sent, no acknowledgement: it may have run"
# Read this way so the file runs against the old brain too: the no-resend
# tests hold there as well, the wording tests are what changed.
NO_ACKNOWLEDGEMENT = getattr(loop, "NO_ACKNOWLEDGEMENT", "no acknowledgement")


@asynccontextmanager
async def session(mode="drive"):
    s = Session(Config(provider="fake", decider="fake"), ws=object())
    s.emit = AsyncMock()
    s.modes = {"dry-run", "background", "drive"}
    s.mode = mode
    s.consent = True
    s.ring.push(Frame(b"\xff\xd8jpeg", 64, 40, s.clock.now()))
    try:
        yield s
    finally:
        await s.close()


def counting(s, reply):
    """Stub s.request: every computer.commands post is counted, then answered with `reply`."""
    posted = []

    async def request(key, kind, timeout, **data):
        if kind == "computer.commands":
            posted.extend(item["line"] for item in data.get("cmds", []))
            return reply(len(posted)) if callable(reply) else reply
        return None

    s.request = request
    return posted


# ------------------------------------------------------------- no resend
@pytest.mark.usefixtures("unnamed_points_run")
@pytest.mark.parametrize("mode", ["drive", "background"])
def test_an_unacknowledged_line_is_posted_once_and_the_batch_stops(mode):
    async def run():
        async with session(mode) as s:
            posted = counting(s, None)
            out = await s.call("act", lines=["click 10 10", "click 20 20", "click 30 30"])
            return out, posted, list(s.acted)

    out, posted, acted = asyncio.run(run())
    assert posted == ["click 10 10"]  # once, and nothing after it
    assert out == [f"click 10 10 ({UNKNOWN})"]
    assert acted == []  # not recorded as an acknowledged action either


def test_the_fast_path_does_not_send_an_unacknowledged_line_again(monkeypatch):
    # The fast path re-sends a line only when the client says AX focus failed
    # (it posted nothing). An unknown outcome must not take that branch.
    async def fast(self, cmd, frame, context, allow_fast=True, **plan):
        return Verdict("allow", "fast path", risk=0.0, decision_ms=0.0, backend="test", fast=allow_fast)

    monkeypatch.setattr(WireGate, "assess", fast)

    async def run(reply):
        async with session() as s:
            posted = counting(s, reply)
            await s.call("act", lines=["click 10 10"])
            return posted

    assert asyncio.run(run(None)) == ["click 10 10"]

    # The same harness does see a resend when the client reports AX focus
    # failed on the first post: the count above is not blind to one.
    def refused_then_ok(n):
        return {"ok": False, "error": f"{AX_FOCUS_FAILED}: no focus"} if n == 1 else {"ok": True}

    assert asyncio.run(run(refused_then_ok)) == ["click 10 10", "click 10 10"]


def test_no_recovery_or_fast_path_branch_reads_unknown_as_not_run():
    assert not NO_ACKNOWLEDGEMENT.startswith(AX_FOCUS_FAILED)
    assert NO_ACKNOWLEDGEMENT.split(":")[0].strip() not in RECOVERY_HINTS
    # Planner recovery and routine replay hand a refusal back only through
    # recoverable(): an unknown outcome stops the run in every mode.
    for mode in ("dry-run", "background", "drive", "guide"):
        assert recoverable(NO_ACKNOWLEDGEMENT, mode) is None


# ------------------------------------------------------------ not hidden
def test_unknown_never_reads_as_ok_to_live_act_or_insert():
    status = f"click 10 10 ({UNKNOWN})"
    assert act_failed(status)  # a Live batch stops at it
    assert not status.endswith(" (ok)")  # Insert reports it did not run as asked


@pytest.mark.usefixtures("unnamed_points_run")
def test_the_planner_and_the_stop_reason_say_it_may_have_run():
    async def run():
        async with session() as s:
            counting(s, None)
            brain = s.brain()
            await brain.raw(["click 10 10"])
            return brain

    brain = asyncio.run(run())
    assert brain.timings[-1].extra["error"] == NO_ACKNOWLEDGEMENT
    assert brain.confirmed[-1] == f"click 10 10 ({UNKNOWN})"
    assert any("may have run" in line and "Check the screen" in line for line in brain.feedback)


def test_a_confirmation_ended_by_a_disconnect_is_a_no():
    # close() answers every pending wait with None; for a confirmation that
    # must read as "not approved", never as a yes.
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=object())
        s.emit = AsyncMock()
        s.label = AsyncMock()
        s.cmd_id = "c_000000000001"
        gate = SimpleNamespace(s=s, held=set())
        cmd = parse_line("click 10 10", width=64, height=40)
        asked = asyncio.create_task(WireGate.ask(gate, cmd, Verdict("confirm", "target is button")))
        await asyncio.sleep(0.05)
        assert s.pending, "the confirmation is waiting"
        await s.close()
        return await asyncio.wait_for(asked, 1.0)

    assert asyncio.run(run()) is False
