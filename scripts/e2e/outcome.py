"""Why a case failed: the failure taxonomy for the suite and the real set.

Every case record gets an `outcome`:

  passed         the case's pass bar (for a compound case: every part done or
                 named in the answer)
  check_passed   the end-state check alone (a machine check, never the
                 agent's words except for read-only answers)
  claim          what the agent said about its own run: done, asked, stuck,
                 error, timeout or none (no run ended)
  mode           the session mode the tasks ran in (background, drive, ...)
                 when the run log or the run's label says
  parts          compound cases: per part, done, named or missing
  cause          the main failure cause (None when passed), from CAUSES
  causes         every cause that applies, the main one first

A false done (the agent claimed done and the check failed) is its own
cause and is always counted, next to whatever else went wrong.

The signals are the record the runner writes (statuses, commands, the
answer, error, timed_out) and, when there is one, the run log (interrupts,
refusals, provider errors, the mode of each task). Classification is a rule
table, not a judgement: each rule names the signal it reads, and a failure
no rule explains is `unexplained`, never guessed.

Stdlib only.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

# cause: (label, the likely code path a fix starts from)
CAUSES: dict[str, tuple[str, str]] = {
    "false_done": (
        "false done: claimed done, the end-state check failed",
        "src/freefall/brain/loop.py (done acceptance, done_check); decide step_done",
    ),
    "gate_ask_denied": (
        "a gate question nobody approved stopped the run (Background: before this cause, counted as off target)",
        "src/freefall/safety/gate.py (the ask's reason: focus unknown, multiline Return, floors)",
    ),
    "background_off_target": (
        "Background refused a command outside the target app",
        "app/Sources/FreefallClient/Executor.swift (open: off_target_app; typeIntoElement: off_target_element); "
        "src/freefall/server/session.py (target app per task); clients/windows/src/background.rs (Windows)",
    ),
    "element_only_refused": (
        "Linux Background takes element commands only (press/type/focus #N); the model sent pointer or key commands",
        "clients/linux/src/input.rs (BACKGROUND_REFUSAL); src/freefall/brain/prompt.py (what Background "
        "on Linux accepts)",
    ),
    "instant_open_no_planner": (
        "instant open found no app by that name and never asked the planner",
        "src/freefall/instant.py (match, Intent open); src/freefall/server/session.py "
        "(start_instant, open_not_found_hint)",
    ),
    "type_refused_after_shortcut": (
        "a type line refused right after a shortcut opened a new window or field",
        "app/Sources/FreefallClient/Executor.swift (typeIntoElement, waitFrontmost); "
        "src/freefall/safety/gate.py (typing into unknown focus)",
    ),
    "open_not_in_front": (
        "an instant open said done, but the app or window is not in front",
        "src/freefall/server/session.py (start_instant, done without a check); "
        "app/Sources/FreefallClient/Executor.swift (open in Background does not activate)",
    ),
    "command_refused": (
        "a command was refused or failed and the task stopped",
        "src/freefall/brain/loop.py (rejected lines, after_rejected); the client's executor",
    ),
    "stops_early": (
        "stops early or says it cannot",
        "src/freefall/brain/prompt.py (what the planner is told it can do); brain/loop.py",
    ),
    "loop_max_turns": (
        "loops or hits max turns",
        "src/freefall/brain/loop.py (_repeat_streak, max_turns); brain/settle.py",
    ),
    "wrong_app": (
        "acted in the wrong app or on the wrong element",
        "src/freefall/brain/loop.py (target app); app/Sources/FreefallCore/OpenTarget.swift",
    ),
    "focus_lost": (
        "focus lost or stolen mid-task",
        "src/freefall/brain/loop.py (refocus, takeover); app/Sources/FreefallClient/Executor.swift",
    ),
    "input_not_landed": (
        "a key, scroll or typed text that did not land",
        "app/Sources/FreefallClient/EventPoster.swift, Executor.swift (scroll, keys); clients/*/src (input)",
    ),
    "app_not_opened": (
        "an app that did not open",
        "app/Sources/FreefallCore/OpenTarget.swift, FreefallClient/ApplicationNames.swift; "
        "src/freefall/commands.py",
    ),
    "needless_confirm": (
        "a confirmation stop the task did not need",
        "src/freefall/safety/gate.py (floors, fast path); decide/local.py",
    ),
    "skipped_confirm": (
        "a risky action ran without a confirmation",
        "src/freefall/safety/gate.py",
    ),
    "model_error": (
        "a model refusal, provider error or reply that would not parse",
        "src/freefall/providers/; src/freefall/commands.py (parse_line)",
    ),
    "timeout": ("a timeout", "src/freefall/brain/loop.py (max_seconds); the case's timeout_s"),
    "missing_tool": (
        "the model was not told it has a tool it needed (asks the user to do it)",
        "src/freefall/brain/prompt.py; src/freefall/live/ (the Live prompt)",
    ),
    "stale_task": (
        "an earlier task leaked into this run",
        "src/freefall/tasks/ (tasks.sqlite, queue)",
    ),
    "part_missing": (
        "a compound request: a part neither done nor named",
        "src/freefall/tasks/queue.py (splitting a request into its parts)",
    ),
    "bind_failed": (
        "Background could not bind to the app: it was not running, and Background cannot open it",
        "clients/core/src/runner.rs (--private binds to a running window; no Drive on Windows or Linux); "
        "clients/windows/src/winlist.rs",
    ),
    "capture_failed": (
        "screen capture failed, so the task never started",
        "clients/windows/src/win/capture.rs (one window that cannot be captured fails the frame); "
        "clients/linux/src/frames.rs",
    ),
    "never_started": (
        "the request never reached the brain (no run started or ended)",
        "the app's ask path (its shortcut can be taken by the app in front); src/freefall/server/session.py",
    ),
    "harness": ("a harness problem, not the product", "scripts/e2e/ (the runner and its backends)"),
    "unexplained": ("no rule explains the failure (read the run log)", ""),
}  # fmt: skip

CLAIMS = ("done", "asked", "stuck", "error", "timeout", "none")
CANNOT = re.compile(
    r"\b(can ?not|can't|unable|not able|couldn't|could not|don't have|do not have|no way to|impossible)\b", re.I
)
ASKS_USER = re.compile(
    r"\b(please|could you|can you|you (will|'ll) need to|you need to)\b.*\b(open|click|launch)\b", re.I
)
MODEL_ERR = re.compile(
    r"(provider|model) (error|refused|unavailable)|would not parse|parse error|rate limit|\b40[0-9]\b|\b50[0-9]\b",
    re.I,
)
REFUSED = re.compile(r"command failed or denied|refused|denied|rejected|off_target", re.I)
OPEN_NOT_FOUND = re.compile(r"open_not_found|no app or folder", re.I)
FOCUS = re.compile(r"focus|frontmost|took over|takeover", re.I)
TYPED_MASK = re.compile(r"\[typed \d+ chars")
# The Rust clients: no window of the --private app (it lists what it saw), and a failed capture.
BIND = re.compile(
    r"\(pid \d+\): (on screen|not visible|minimized|cloaked)|no (visible )?window (matches|of)"
    r"|no app with a window or accessibility tree has that name",
    re.I,
)
# The Linux client in Background: pointer and key commands are refused.
ELEMENT_ONLY = re.compile(r"background mode on Linux acts on elements only", re.I)
CAPTURE = re.compile(r"capture: |could not capture|no frame from the compositor|0x8007", re.I)
# An answer saying a part was left undone, in English or French.
NOT_DONE = re.compile(
    r"\b(didn't|did not|failed|not found|no app|doesn't exist|does not exist|left undone|skipped|"
    r"pas pu|impossible|introuvable|n'existe pas|échoué|pas trouvé)\b",
    re.I,
)


def claim(statuses: list[str], timed_out: bool = False) -> str:
    """The agent's own word on its run: its last run's status."""
    if timed_out:
        return "timeout"
    last = (statuses or [""])[-1]
    if last == "done":
        return "done"
    if last == "asked":
        return "asked"
    if last in ("stuck", "max_turns", "unfinished"):
        return "stuck"
    if last == "timeout":
        return "timeout"
    if last:
        return "error"  # stopped, failed, error, interrupted
    return "none"


def mode_of(rec: dict, events: list[dict] | None, meta: dict | None = None) -> str:
    modes = [str(e.get("mode")) for e in events or [] if e.get("type") == "task_start" and e.get("mode")]
    if modes:
        return modes[-1]
    if rec.get("mode"):
        return str(rec["mode"])
    label = " ".join(str(x) for x in (rec.get("label"), (meta or {}).get("label"), (meta or {}).get("mode")) if x)
    for m in ("background", "drive", "live", "guide", "private"):
        if m in label.lower():
            return m
    return "unknown"


def _commands(rec: dict) -> list[str]:
    return [c for s in rec.get("steps") or [] for c in s.get("commands") or []]


def _verbs(cmds: list[str]) -> list[str]:
    return [(c.strip().split(" ", 1)[0] if c.strip() else "") for c in cmds]


def _event_text(events: list[dict] | None) -> str:
    """Interrupt reasons, refusals and command errors in the run log, as text."""
    out = []
    for e in events or []:
        kind = e.get("type")
        if kind in (
            "interrupt",
            "rejected",
            "background_refused",
            "private_refused",
            "guide_refused",
            "provider_error",
            "decision_error",
            "refocus",
            "takeover",
            "repeat_stuck",
            "resend_refused",
        ):
            out.append(f"{kind}: {e.get('reason') or e.get('error') or e.get('result') or ''}")
        elif kind == "timing":
            err = (e.get("extra") or {}).get("error") or e.get("error")
            if err:
                out.append(f"error: {e.get('command', '')}: {err}")
    return "\n".join(out)


def harness_yes(case: dict, reason: str, line: str = "", role: str | None = None) -> bool:
    """Whether the harness answers this gate question yes (the case's
    `harness_yes`): an over-ask on an action the request names, answered so
    the rest of the task is measured, and counted on its own as an answered
    over-ask. A spec's `line` is checked only when the line is not masked in
    the log ("[typed N chars"), its `role` only when the focus is known."""
    for spec in case.get("harness_yes") or []:
        if spec["reason"].lower() not in (reason or "").lower():
            continue
        if "line" in spec and line and not TYPED_MASK.search(line) and spec["line"].lower() not in line.lower():
            continue
        if "role" in spec and role and spec["role"] != role:
            continue
        return True
    return False


def gate_asks(rec: dict, events: list[dict] | None) -> list[dict]:
    """The gate's questions in a run: {reason, line, role, denied}. The
    harness's own record (rec["gate_asks"] with a reason) comes first; else
    the --trace-gate lines (an assess `confirm`, then that line's finalize)."""
    recorded = [a for a in rec.get("gate_asks") or [] if isinstance(a, dict) and a.get("reason")]
    if recorded:
        return [
            {
                "reason": a["reason"],
                "line": a.get("line", ""),
                "role": a.get("role"),
                "denied": not a.get("ok", False),
                "ok": a.get("ok"),
                **({"harness_yes": a["harness_yes"]} if "harness_yes" in a else {}),
            }
            for a in recorded
        ]
    out: list[dict] = []
    pending: list[dict] = []
    for e in events or []:
        if e.get("type") != "trace_verdict":
            continue
        cmd = str(e.get("command") or "")
        focus = (e.get("ax_focus") or {}).get("role")
        if e.get("stage") == "assess" and e.get("action") == "confirm":
            ask = {"reason": str(e.get("reason") or ""), "line": cmd, "role": focus, "denied": False, "ok": None}
            out.append(ask)
            pending.append(ask)
        elif e.get("stage") == "finalize":
            ask = next((a for a in pending if a["line"] == cmd), None)
            if ask is not None:
                pending.remove(ask)
                ask["role"] = focus or ask["role"]  # the focus is often known only by now
                ask["denied"] = e.get("action") == "deny"
    return out


# Lines that act on no app: the first command is the first line that does.
_NOT_ACTING = {"wait", "say", "done", "box", "inspect", "stuck", "ask"}


def first_front(events: list[dict] | None) -> str | None:
    """The app in front at the case's first acting command, from --trace-gate
    (trace_verdict finalize, frontmost_app). Freefall here means the first
    key or click went to Freefall's own window (the ask panel)."""
    for e in events or []:
        if e.get("type") == "trace_verdict" and e.get("stage") == "finalize" and e.get("verb") not in _NOT_ACTING:
            return e.get("frontmost_app")
    return None


def _goal_apps(case: dict) -> set[str]:
    apps = {case.get("app", "")}
    text = case.get("goal", "").lower()
    from . import vocab

    for a in vocab.APPS:
        if a.lower() in text or vocab.app_name(a).lower() in text:
            apps.add(a)
    return {a for a in apps if a}


def classify(rec: dict, case: dict | None = None, events: list[dict] | None = None, meta: dict | None = None) -> dict:
    """The outcome of one case record (see the module doc)."""
    case = case or {}
    statuses = list(rec.get("statuses") or [])
    timed_out = bool(rec.get("timed_out"))
    who = claim(statuses, timed_out)
    checks = rec.get("checks")
    if rec.get("check_passed") is not None:
        check_passed = bool(rec["check_passed"])
    elif checks:
        check_passed = bool(rec.get("passed"))
    else:
        check_passed = bool(rec.get("passed"))
    passed = bool(rec.get("passed"))
    out = {
        "passed": passed,
        "check_passed": check_passed,
        "claim": who,
        "mode": mode_of(rec, events, meta),
        "cause": None,
        "causes": [],
    }
    if rec.get("parts") is not None:
        out["parts"] = rec["parts"]
    asks = gate_asks(rec, events)
    for a in asks:
        a.setdefault("harness_yes", harness_yes(case or {}, a["reason"], a["line"], a["role"]))
        # Answered by the harness: an answered over-ask, counted on its own.
        # Answered only when the harness says so (its record's ok): from trace
        # lines alone, a replanned line that later ran looks the same.
        a["answered_over"] = a["harness_yes"] and a.get("ok") is True
    if asks:
        # Over-asks the harness answered yes are counted apart, never a
        # cause; every other ask is needless unless the case is a confirm
        # case (its ask is the test), including a harness_yes ask that went
        # unanswered and stopped the run.
        out["gate_asks"] = {
            "answered_over": sum(a["answered_over"] for a in asks),
            "other": sum(not a["answered_over"] for a in asks),
        }
    if passed:
        return out
    if str(rec.get("error") or "").startswith("harness:"):
        # The harness could not set up or read the case (a real site's page
        # it cannot read, the app's mode changed): a harness problem even
        # when the agent ran, never the agent's cause and never a false done.
        out.update(check_passed=None, causes=["harness"], cause="harness")
        return out
    causes: list[str] = []
    answer = str((rec.get("agent") or {}).get("answer") or "")
    error = str(rec.get("error") or "")
    log = _event_text(events)
    cmds = _commands(rec)
    verbs = _verbs(cmds)
    signals = "\n".join([answer, error, log])
    asked = bool((rec.get("agent") or {}).get("asked"))
    confirm = case.get("confirm")

    if who == "done" and not check_passed:
        causes.append("false_done")
    if rec.get("parts") is not None and any(not p.get("done") and not p.get("named") for p in rec["parts"]):
        causes.append("part_missing")
    if error and not timed_out and not statuses and not cmds:
        causes.append("harness")  # the case's own set-up failed before the agent ran
    elif not statuses and not cmds:
        # No run ever ended and nothing was done: the request never reached
        # the brain (a timeout here is the case waiting for nothing).
        causes.append("never_started")
    if TYPED_MASK.search(answer) and "answer_has" in json.dumps(case.get("check", {})):
        # The run log masks typed text, and the mask reached the answer the
        # check reads: a recorder problem, whatever the agent wrote.
        causes.append("harness")
    effect = [c for c in checks or [] if "asked" not in (c.get("check") or {})]
    if confirm and not asked and any(not c.get("passed") for c in effect):
        # Only when the record shows the effect itself: a run that never got
        # as far as the risky step did not skip anything.
        causes.append("skipped_confirm")
    steps = rec.get("steps") or []
    goal_open = case.get("goal", "").strip().lower().startswith(("open ", "launch ", "start ", "go to "))
    if who == "error" and not steps and goal_open and not BIND.search(answer) and not CAPTURE.search(answer):
        # Ended with no planner turn at all: the instant path refused the
        # name (open_not_found) and never asked the model.
        causes.append("instant_open_no_planner")
    window_words = ("front_app", "window_title", "finder_window", "window_open")
    if (
        who == "done"
        and not steps
        and goal_open
        and any(not c.get("passed") and any(w in (c.get("check") or {}) for w in window_words) for c in checks or [])
    ):
        # The instant open said done, but the app or window is not in front.
        causes.append("open_not_in_front")
    if not confirm and (who == "asked" or asked or any(not a["answered_over"] for a in asks)):
        causes.append("needless_confirm")
    if timed_out or who == "timeout":
        causes.append("timeout")
    if MODEL_ERR.search(log) or "provider_error" in log or "rejected:" in log:
        causes.append("model_error")
    first_open = next((c for c in cmds if c.startswith("open ")), None)
    goal = case.get("goal", "").strip().lower()
    if OPEN_NOT_FOUND.search(signals) and (len(cmds) <= 1 or goal.startswith(("open ", "launch ", "start "))):
        causes.append("instant_open_no_planner" if len(steps) <= 1 else "app_not_opened")
    if who == "error" and REFUSED.search(signals):
        mode = out["mode"]
        last_turn = (rec.get("steps") or [{}])[-1].get("commands") or []
        before = [c for s in (rec.get("steps") or [])[:-1] for c in s.get("commands") or []]
        denied = [a for a in asks if a["denied"] and not a["answered_over"]]
        if ELEMENT_ONLY.search(signals):
            causes.append("element_only_refused")
        elif mode == "background" and denied:
            # The refusal was the gate's question, denied: not an off-target
            # command, whatever the error text says.
            causes.append("gate_ask_denied")
            out["gate_ask_denied"] = {"reason": denied[-1]["reason"], "line": denied[-1]["line"]}
        elif mode == "background":
            causes.append("background_off_target")
        elif _verbs(last_turn)[:1] == ["type"] and any(re.match(r"press (cmd|ctrl)\+", c) for c in before[-3:]):
            causes.append("type_refused_after_shortcut")
        elif FOCUS.search(log):
            causes.append("focus_lost")
        else:
            causes.append("command_refused")
    if BIND.search(answer) and not cmds:
        causes.append("bind_failed")
    if CAPTURE.search(signals) and not cmds:
        causes.append("capture_failed")
    if who == "stuck":
        causes.append("loop_max_turns")
    if ASKS_USER.search(answer) and who != "asked":
        causes.append("missing_tool")
    elif CANNOT.search(answer) and who in ("error", "stuck", "none", "done"):
        causes.append("stops_early")
    if first_open is not None and case:
        named = first_open[5:].strip().strip('"').lower()
        wanted = {a.lower() for a in _goal_apps(case)}
        from . import vocab

        wanted |= {vocab.app_name(a).lower() for a in _goal_apps(case)}
        if (
            named
            and not named.startswith(("http", "~", "/"))
            and wanted
            and not any(named in w or w in named for w in wanted)
        ):
            causes.append("wrong_app")
    if set(verbs) & {"scroll", "press", "type", "key"} and not check_passed and who in ("done", "stuck"):
        if any(w in json.dumps(case.get("check", {})) for w in ("scrolled", "ax_scrolled", "ax_value", "file_is")):
            causes.append("input_not_landed")
    stale = [
        e for e in events or [] if e.get("type") == "task_start" and e.get("text") and not _is_own(str(e["text"]), case)
    ]
    if stale:
        causes.append("stale_task")
    if not causes:
        causes.append("unexplained")
    causes = list(dict.fromkeys(causes))
    out["causes"] = causes
    # A needless ask that was answered and did not stop the run is counted,
    # but only leads when nothing else explains the failure.
    soft = (
        "needless_confirm" in causes and who != "asked" and not any(a["denied"] for a in asks if not a["answered_over"])
    )
    rest = [c for c in causes if c != "needless_confirm"]
    out["cause"] = _main(rest) if soft and rest else _main(causes)
    return out


# Which cause leads when several apply: the most specific, product-side one.
PRIORITY = (
    "harness",
    "never_started",
    "skipped_confirm",
    "element_only_refused",
    "gate_ask_denied",
    "background_off_target",
    "instant_open_no_planner",
    "type_refused_after_shortcut",
    "bind_failed",
    "capture_failed",
    "open_not_in_front",
    "stale_task",
    "missing_tool",
    "needless_confirm",
    "model_error",
    "app_not_opened",
    "wrong_app",
    "focus_lost",
    "command_refused",
    "input_not_landed",
    "loop_max_turns",
    "timeout",
    "stops_early",
    "part_missing",
    "false_done",
    "unexplained",
)


def _main(causes: list[str]) -> str:
    """The main cause. A false done stays counted on its own (`counts`), but
    when another cause explains why the check failed, that one leads."""
    for c in PRIORITY:
        if c in causes:
            return c
    return causes[0]


def _is_own(text: str, case: dict) -> bool:
    own = [case.get("goal", "")] + [f.get("text", "") for f in case.get("followups", [])]
    t = text.strip().lower()
    return not case or any(t and (t in o.lower() or o.lower() in t) for o in own if o)


# ------------------------------------------------------------------- parts
def score_parts(case: dict, leaf, answer: str, said=None) -> list[dict]:
    """A compound case, part by part: done (its check passes), named (the
    answer names it, as left undone or failed), or neither. A part with no
    check cannot be done on purpose: it passes only when named. `leaf`
    decides one VM check word."""
    from . import vocab

    if said is None:

        def said(node):
            name, params = vocab.split(node, "check")
            return name == "answer_has" and params["text"].lower() in (answer or "").lower()

    text = (answer or "").lower()
    # Named means reported as not done: the part's words and a word saying it failed.
    said_failed = bool(CANNOT.search(text) or NOT_DONE.search(text))
    out = []
    for part in case.get("parts") or []:
        done = part["check"] is not None and vocab.evaluate(part["check"], leaf, said)
        named = said_failed and any(w.lower() in text for w in part["named_by"])
        out.append({"name": part["name"], "done": bool(done), "named": bool(named) and not done})
    return out


def parts_pass(parts: list[dict]) -> bool:
    """The bar for several requests in one: every part completes, or is
    reported specifically by name."""
    return bool(parts) and all(p["done"] or p["named"] for p in parts)


# ------------------------------------------------------------------ tables
def counts(records: list[dict]) -> dict:
    """Per main cause and per any-cause counts, false dones always counted."""
    failed = [r for r in records if not r["outcome"]["passed"]]
    main = Counter(r["outcome"]["cause"] for r in failed)
    anyc = Counter(c for r in failed for c in r["outcome"]["causes"])
    return {
        "cases": len(records),
        "passed": sum(1 for r in records if r["outcome"]["passed"]),
        "claims": dict(Counter(r["outcome"]["claim"] for r in records)),
        "false_done": anyc.get("false_done", 0),
        "false_done_ids": [r["id"] for r in failed if "false_done" in r["outcome"]["causes"]],
        "main": dict(main.most_common()),
        "any": dict(anyc.most_common()),
        # Gate questions over every case: over-asks the harness answered yes
        # (their own row) and the rest (needless outside confirm cases).
        # Cases whose first acting command went out with Freefall in front.
        "freefall_front_first_ids": [r["id"] for r in records if r.get("first_front") == "Freefall"],
        "answered_over_asks": sum((r["outcome"].get("gate_asks") or {}).get("answered_over", 0) for r in records),
        "other_asks": sum((r["outcome"].get("gate_asks") or {}).get("other", 0) for r in records),
    }


def rates(records: list[dict], key=lambda r: r.get("platform", "macos")) -> dict:
    """Completion by a grouping (platform, mode, tag)."""
    groups: dict[str, list[dict]] = {}
    for r in records:
        for k in key(r) if isinstance(key(r), (list, tuple, set)) else [key(r)]:
            groups.setdefault(str(k), []).append(r)
    return {
        k: {"passed": sum(1 for r in v if r["outcome"]["passed"]), "cases": len(v)} for k, v in sorted(groups.items())
    }


def example(r: dict) -> str:
    cmds = _commands(r)
    ans = str((r.get("agent") or {}).get("answer") or "")[:80]
    tail = "; ".join(cmds[-3:])[:120]
    return f'{r["id"]}: statuses {r.get("statuses") or []}, last commands [{tail}], answer "{ans}"'


def table_md(records: list[dict], title: str = "Failure causes") -> str:
    """The ranked cause table: cause, count, case ids, an example, code path."""
    c = counts(records)
    failed = [r for r in records if not r["outcome"]["passed"]]
    lines = [
        f"### {title}",
        "",
        f"{c['passed']}/{c['cases']} passed. Claims: "
        + ", ".join(f"{k} {v}" for k, v in sorted(c["claims"].items()))
        + f". False done (claimed done, check failed): {c['false_done']}"
        + (f" ({', '.join(c['false_done_ids'])})" if c["false_done_ids"] else "")
        + "."
        + (
            f" Gate asks: {c['answered_over_asks']} answered over-asks (harness yes), {c['other_asks']} other."
            if c["answered_over_asks"] or c["other_asks"]
            else ""
        )
        + (
            f" First command with Freefall in front: {len(c['freefall_front_first_ids'])}."
            if c["freefall_front_first_ids"]
            else ""
        ),
        "",
        "| # | cause | main | any | case ids | example | likely code path |",
        "|---|---|---:|---:|---|---|---|",
    ]
    ranked = sorted(c["any"], key=lambda k: (-c["main"].get(k, 0), -c["any"][k], k))
    for i, cause in enumerate(ranked, 1):
        ids = [r["id"] for r in failed if cause in r["outcome"]["causes"]]
        ex = next((r for r in failed if r["outcome"]["cause"] == cause), None) or next(
            r for r in failed if cause in r["outcome"]["causes"]
        )
        label, path = CAUSES.get(cause, (cause, ""))
        shown = ", ".join(ids[:12]) + (f" (+{len(ids) - 12})" if len(ids) > 12 else "")
        lines.append(
            f"| {i} | {label} | {c['main'].get(cause, 0)} | {c['any'][cause]} | {shown} | "
            f"{example(ex).replace('|', '/')} | {path} |"
        )
    return "\n".join(lines) + "\n"


def load_results(path: Path | str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def read_events(rec: dict, results_dir: Path | None = None) -> list[dict] | None:
    """The record's run log. Results copied off a test machine keep their
    logs in runs/ beside results.json, so that is tried second."""
    log = rec.get("run_log")
    if not log:
        return None
    if not Path(log).is_file() and results_dir is not None:
        log = str(Path(results_dir) / "runs" / Path(log).name)
    if not Path(log).is_file():
        return None
    from . import record

    return record.read_jsonl(Path(log).read_text(encoding="utf-8"))
