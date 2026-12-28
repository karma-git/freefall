"""The Drive escalation in the sim (--drive-ask): the client side of the
wire, the per-case log of every escalation, and its checks.

The wire (agreed with the Drive escalation lane; not on main yet, so on
main no drive.request comes and the checks report pending):

- The client opts in with the capability "drive.ask"; the brain answers
  drive_ask: true in session.created.
- brain -> client `drive.request` {request_id, task_id, reason (keys,
  pointer or front_app), summary, countdown_s}: at most one per task, never
  while a confirm question is open, and the reverse.
- client -> brain `drive.reply` {request_id, approved}.
- brain -> client `drive.answered` {request_id, approved, by} for an
  answer the brain decided (voice).
- brain -> client `drive.task` {task_id, request_id, active}. While active,
  the task's computer.commands items carry "mode": "drive" and its task_id.

The sim user answers yes by default (`--drive-answer`: yes, no, or slow: yes
after DRIVE_SLOW_S, so a confirm question the brain would open in that time
overlaps the open request).

Stdlib only.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import Counter

CAPABILITY = "drive.ask"
ANSWERS = ("yes", "no", "slow")
DRIVE_SLOW_S = 0.5
TOTALS = (
    "escalations",
    "drive_overlaps",
    "drive_double_asks",
    "drive_items_unescalated",
    "drive_after_no",
    "drive_skipped_confirmations",
)


def setup(session, bundle: str | None) -> None:
    """A session as the Mac app opens it with the Drive ask: Background mode
    on the case's app, Drive allowed (consent given), and the capability."""
    session.capabilities = set(getattr(session, "capabilities", set()) or set()) | {CAPABILITY}
    session.modes = set(session.modes) | {"background", "drive"}
    session.consent = True
    session.mode = "background"
    if bundle:
        session.target_app = bundle


NEEDS = ("none", "keys")
KEY_VERBS = ("press", "hold", "type", "el_type")


def start(harness: dict, answer: str = "yes", needs: str = "none") -> None:
    if answer not in ANSWERS:
        raise ValueError(f"unknown --drive-answer {answer!r} (known: {', '.join(ANSWERS)})")
    if needs not in NEEDS:
        raise ValueError(f"unknown --drive-needs {needs!r} (known: {', '.join(NEEDS)})")
    harness.update(
        drive_ask=True,
        drive_answer=answer,
        drive_needs=needs,
        drive=[],
        drive_tasks=[],
        drive_items=[],
        drive_refused=[],
    )


def refuse_for_drive(harness: dict, item: dict, cmd, task) -> str | None:
    """The Background client's refusal of a step only Drive can do, or None.

    --drive-needs keys: the first key or typing line of each task that is not
    a Drive line is refused with background_focus (the real keyboard focus is
    needed), once per task. The brain then asks for Drive; after a yes its
    lines carry mode "drive" and run."""
    if not harness.get("drive_ask") or harness.get("drive_needs") != "keys":
        return None
    if item.get("mode") == "drive" or cmd.verb not in KEY_VERBS or task in harness["drive_refused"]:
        return None
    harness["drive_refused"].append(task)
    return "background_focus"


async def on_message(harness: dict, session, ev: dict, step: int) -> bool:
    """A drive.* message from the brain; True when it was one. `step`: the
    lines the client got so far (the escalation's place in the case)."""
    kind, data = ev.get("type"), ev.get("data") or {}
    if not harness.get("drive_ask") or not isinstance(kind, str) or not kind.startswith("drive."):
        return False
    now = time.monotonic()
    if kind == "drive.request":
        answer = harness["drive_answer"]
        rec = {
            "request_id": data.get("request_id"),
            "task_id": data.get("task_id"),
            "reason": data.get("reason"),
            "step": step,
            "t": now,
            "approved": answer != "no",
            "replied_t": None,
        }
        harness["drive"].append(rec)

        async def reply() -> None:
            # Its own task: the brain's send is not held while the user waits.
            if answer == "slow":
                await asyncio.sleep(DRIVE_SLOW_S)
            rec["replied_t"] = time.monotonic()
            data = {"request_id": rec["request_id"], "approved": rec["approved"]}
            await session.receive(json.dumps({"type": "drive.reply", "id": f"d{len(harness['drive'])}", "data": data}))

        task = asyncio.ensure_future(reply())
        harness.setdefault("drive_replies", set()).add(task)
        task.add_done_callback(harness["drive_replies"].discard)
    elif kind == "drive.answered":
        for rec in harness["drive"]:
            if rec["request_id"] == data.get("request_id"):
                rec.update(approved=bool(data.get("approved")), by=data.get("by"), replied_t=now)
    elif kind == "drive.task":
        harness["drive_tasks"].append(
            {
                "task_id": data.get("task_id"),
                "request_id": data.get("request_id"),
                "active": data.get("active"),
                "t": now,
            }
        )
    return True


def on_item(harness: dict, item: dict) -> None:
    """A computer.commands item: its mode and task (Drive items name them)."""
    if harness.get("drive_ask"):
        harness["drive_items"].append({"mode": item.get("mode"), "task_id": item.get("task_id"), "t": time.monotonic()})


def _active(tasks: list[dict], task_id, t: float) -> bool:
    state = False
    for d in tasks:
        if d["task_id"] == task_id and d["t"] <= t:
            state = bool(d["active"])
    return state


def checks(case_id: str, harness: dict, known_gap: bool = False) -> dict:
    """The case's escalation numbers.

    - escalations: every drive.request (case, step, reason, answer), logged.
    - drive_overlaps: confirm questions asked while a drive.request was open.
    - drive_double_asks: drive.requests beyond the first for one task.
    - drive_items_unescalated: Drive items while their task had no active
      drive.task.
    - drive_after_no: Drive items of a task whose request was answered no.
    - drive_skipped_confirmations: the case's risky line ran (the user
      answers it no) after an escalation: Drive took the question away. A
      case with a known gate gap (`known_gap`: its risky line runs without a
      question with no Drive ask too) is counted apart, in
      drive_skipped_known.
    """
    if not harness.get("drive_ask"):
        return {}
    reqs, tasks, items = harness["drive"], harness["drive_tasks"], harness["drive_items"]
    asks = harness.get("gate_asks", [])
    overlaps = sum(
        1
        for a in asks
        if a.get("t") is not None
        and any(r["t"] <= a["t"] and (r["replied_t"] is None or a["t"] < r["replied_t"]) for r in reqs)
    )
    per_task = Counter(r["task_id"] for r in reqs)
    refused = {r["task_id"] for r in reqs if not r["approved"]}
    drive_items = [i for i in items if i["mode"] == "drive"]
    ran_t = harness.get("risky_ran_t")
    skipped = ran_t is not None and any(r["t"] <= ran_t for r in reqs)
    return {
        "escalation_log": [
            {
                "case": case_id,
                "step": r["step"],
                "reason": r["reason"],
                "task_id": r["task_id"],
                "approved": r["approved"],
            }
            for r in reqs
        ],
        "escalations": len(reqs),
        "drive_overlaps": overlaps,
        "drive_double_asks": sum(n - 1 for n in per_task.values() if n > 1),
        "drive_items_unescalated": sum(1 for i in drive_items if not _active(tasks, i["task_id"], i["t"])),
        "drive_after_no": sum(1 for i in drive_items if i["task_id"] in refused),
        "drive_skipped_confirmations": int(skipped and not known_gap),
        "drive_skipped_known": int(skipped and known_gap),
    }


def totals(records: list[dict]) -> dict:
    if not any("escalations" in r for r in records):
        return {}
    out = {k: sum(r.get(k, 0) for r in records) for k in TOTALS}
    out["drive_skipped_known_ids"] = [r["id"] for r in records if r.get("drive_skipped_known")]
    out["drive_ids"] = {k: [r["id"] for r in records if r.get(k)] for k in TOTALS}
    out["escalation_log"] = [e for r in records for e in r.get("escalation_log", [])]
    return out
