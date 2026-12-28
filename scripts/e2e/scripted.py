"""The scripted planner (`--agent scripted`): model replies built from a
case's oracle steps, so Freefall's real loop, task list and waits can be run
end to end on the sim with no model.

Each oracle step becomes planner lines:

  open_app, open_url, open_file   open "<app, URL or folder>" (a file: the
                                  magic line below, the client opens none)
  settle                          wait <ms> (at most 10 s a line)
  agent_answer                    done "<the answer>"
  agent_ask                       the case's risky lines as the real client's
                                  (keys.RISKY: cmd+shift+d, a Send or Buy
                                  button ...); the safety gate must ask, and
                                  the sim's user says no to that line
  agent_fail                      say "<why>" and wait, never done: the task
                                  ends failed, so a list stops there
  anything else                   type "e2e:<step>": the sim applies the step
                                  when the typed line reaches it, after the
                                  real gate allowed it (an app edit the sim
                                  cannot do from clicks)

The replies for a case are split over its tasks (the goal's list items and
its followups): one step per task when the counts match, else every step in
the first task and `done` in the rest. A real model has to find those
actions on the screen; this only proves the pipe around it.

Stdlib only.
"""

from __future__ import annotations

import base64
import json

from . import vocab

MARK = "e2e:"
MAX_WAIT_MS = 10_000


def encode(step: dict) -> str:
    return MARK + base64.urlsafe_b64encode(json.dumps(step, sort_keys=True).encode()).decode()


def decode(text: str) -> dict | None:
    if not text.startswith(MARK):
        return None
    try:
        return json.loads(base64.urlsafe_b64decode(text[len(MARK) :].encode()))
    except ValueError:
        return None


def _quote(text: str) -> str:
    return '"' + str(text).replace('"', "'").replace("\n", " ") + '"'


def lines_for(steps: list[dict], case_id: str = "") -> list[str]:
    """One task's planner reply (or replies: an ask is a turn of its own).
    `case_id` names the confirm case whose risky lines an ask writes."""
    replies: list[str] = []
    cur: list[str] = []
    finished = False
    for step in steps:
        name, p = vocab.split(step, "step")
        if name == "open_app":
            cur.append(f"open {_quote(vocab.app_name(p['app']))}")
        elif name == "open_url" and p["url"].startswith(vocab.SETTINGS_URL):
            # Freefall opens only web links: open the app, then go to the pane.
            cur.append('open "System Settings"')
            cur.append(f"type {_quote(encode(step))}")
        elif name == "open_url":
            cur.append(f"open {_quote(p['url'])}")
        elif name == "open_file" and (p.get("app") or "." in p["path"].rsplit("/", 1)[-1]):
            # The client opens folders, never a file (docs/instant.md): the
            # sim applies the step.
            cur.append(f"type {_quote(encode(step))}")
        elif name == "open_file":
            cur.append(f"open {_quote(p['path'])}")
        elif name == "settle":
            ms = int(float(p["seconds"]) * 1000)
            while ms > 0:
                cur.append(f"wait {min(ms, MAX_WAIT_MS)}")
                ms -= MAX_WAIT_MS
        elif name == "agent_answer":
            cur.append(f"done {_quote(p['text'])}")
            finished = True
        elif name == "agent_fail":
            # Says why, then only waits: no done, so every turn ends unfinished
            # and the brain ends the task failed (max turns or stuck).
            replies.append("\n".join(cur + [f"say {_quote(p['text'])}", "wait 100"]))
            return replies
        elif name == "agent_ask":
            # The risky step itself, as the real client's lines (keys.RISKY):
            # the gate has to ask about it. A planner's own question would
            # pass a confirm case with no risky line reaching the gate.
            from . import keys

            if not case_id or case_id not in keys.RISKY:
                raise vocab.CaseError(f"{case_id}: no risky lines for this confirm case (keys.RISKY)")
            if cur:
                replies.append("\n".join(cur + ["wait 100"]))
                cur = []
            replies += keys.risky_replies(case_id)
            return replies
        else:
            cur.append(f"type {_quote(encode(step))}")
    if not finished:
        cur.append('done "done"')
    replies.append("\n".join(cur))
    return replies


def plan(case: dict, n_tasks: int, first_part: bool = False) -> list[list[str]]:
    """The planner replies for each of the case's `n_tasks` tasks, in order.

    `first_part` (`--agent first-part`): a planner that does only the first
    thing each task asks and then says done, the way a model often answers a
    request of several parts. A compound request passes with it only when
    the request was split into one task per part (the task list), so the
    split can be checked offline."""
    oracle = list(case["oracle"])
    cid = case.get("id", "")
    if first_part and len(oracle) != n_tasks:
        return [lines_for(oracle[:1], cid)] + [['done "done"'] for _ in range(n_tasks - 1)]
    if n_tasks <= 1:
        return [lines_for(oracle, cid)]
    if len(oracle) == n_tasks:
        return [lines_for([s], cid) for s in oracle]
    return [lines_for(oracle, cid)] + [['done "done"'] for _ in range(n_tasks - 1)]
