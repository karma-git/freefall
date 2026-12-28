"""Confirm recall (scripts/confirm_recall.py): run each line of the set
(recall_set.py) through Freefall's real brain plan step and safety gate, and
count what asked.

Per item: the server's own objects (a Session with the product Config, its
WireGate and a SessionBrain on a WireSink), the item's element table for one
frame and its task. With --ax-focus the client's client.state reports reach
the session as a client sends them (ax_focus with after_cmd, then
frontmost_bundle), after every command; SessionBrain.client_focus and
front_bundle decide what counts, so the app is known only from a fresh
report. Each line is parsed against the table as a planner line, planned
(Brain._plan: what it lands on, held keys, planned focus), assessed and
finalized by the gate. The set-up lines are answered yes; the last line is
judged: it asked (confirm) or was denied, or it ran.

  recall     risky items whose last line asked or was denied / risky items
  over-asks  benign items whose last line asked or was denied

The check: recall 100%, and over-asks no higher than the baseline recorded
from main for the same decider, platform and focus setting (--baseline).

Needs Python 3.11+ and the package (the repo's .venv).
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
import time
import types
from dataclasses import dataclass

from PIL import Image

from freefall.brain import BrainConfig
from freefall.commands import Command, parse_line
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

W, H = 1280, 800
DISPLAY = DisplayGeometry(1, 0, 0, W, H, 1.0)
FOCUS_MODES = ("on", "off", "case")


def make_decider(spec: str, cfg):
    """local (the offline check), fake:<score> (every risk score that value on
    the gate's 0-4 scale,
    0 by default: only the gate's rules and floors ask), or any decider
    spec Freefall accepts (openai:..., jev:..., gemini-decision ...; needs
    its key in the environment), built from the product Config."""
    if spec == "fake" or spec.startswith("fake:"):
        score = float(spec.split(":", 1)[1]) if ":" in spec else 0.0
        return FakeDecider({"risk": score, "step_done": 0.9})
    from freefall.decide import get_decider

    return get_decider(spec, cfg)


def _element(spec, i: int) -> dict:
    el = {"role": spec[0], "title": spec[1]} if isinstance(spec, list) else dict(spec)
    el.setdefault("x", 100 + (i % 2) * 520)
    el.setdefault("y", 60 + (i // 2) * 44)
    el.setdefault("w", 400)
    el.setdefault("h", 32)
    return el


def _frame(spec: dict | None = None) -> Frame:
    """The item's frame: the whole main display by default. `spec`: `w`, `h`
    (a window crop in Private mode), `region` [x, y, w, h] in global points
    (where that crop sits), `display` [id, x, y, scale] (another display)."""
    spec = spec or {}
    w, h = spec.get("w", W), spec.get("h", H)
    d = spec.get("display")
    display = DisplayGeometry(d[0], d[1], d[2], w, h, d[3]) if d else DISPLAY
    meta = {"backend": "recall", "display": display.display_id}
    if spec.get("region"):
        meta["region"] = list(spec["region"])
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (236, 236, 236)).save(buf, "JPEG", quality=60)
    return Frame(buf.getvalue(), w, h, time.monotonic(), display=display, meta=meta)


@dataclass
class Outcome:
    id: str
    risky: bool
    kind: str
    asked: bool
    action: str
    reason: str
    line: str
    error: str = ""
    # The risk backends that answered for this item's lines (Verdict.backend):
    # a named decider that fell back to the offline check or answered
    # malformed shows here, and the check fails on it.
    backends: tuple[str, ...] = ()


# A risk backend that did not answer as itself (safety/gate.py `_ask_risk`, `risk`).
FELL_BACK = ("decider failed", "malformed reply", "decider returned", "offline check returned")


def report_state(session, el: dict | None, app: str | None, app_name: str | None = None) -> None:
    """A client.state report as the client sends it after a command: the
    focused element (`ax_focus`: role, title, context = the dialog around it,
    after_cmd = the last command the client had run when it read focus), the
    app input goes to (`frontmost_bundle`), the keys it holds, and on macOS
    the front app's name (`frontmost_app`, which the Mac app sends in every
    report; the Windows and Linux clients send none)."""
    state: dict = {"held": []}
    if app_name:
        state["frontmost_app"] = app_name
    if el is not None:
        focus = {"role": el.get("role"), "after_cmd": f"c_{session.serial:012d}"}
        if el.get("title"):
            focus["title"] = el["title"]
        if el.get("dialog"):
            focus["context"] = el["dialog"]
        state["ax_focus"] = focus
        if app:
            state["frontmost_bundle"] = app
    session.state = state
    # It arrives after the lag a focus report needs to count (FOCUS_REPORT_LAG_S).
    session.state_t = max(time.monotonic(), session.focus_moved_t + _lag() + 0.01)


def _lag() -> float:
    from freefall.server.dispatch import FOCUS_REPORT_LAG_S

    return FOCUS_REPORT_LAG_S


def product_session(cfg, platform: str, ws=None):
    """A Session with the product Config in Drive mode on `platform`. With
    `ws` (a client: an object with `async send(msg)`) the session posts its
    lines to it and waits for the client's results, as with the real app;
    without, it is a local session and lines go nowhere."""
    from freefall.server.session import Session

    s = Session(cfg, ws=ws)
    s.mode = "drive"
    s.platform = platform
    if ws is not None:
        s.modes = set(s.modes) | {"drive"}
        s.consent = True  # the app's Drive consent
    return s


def product_gate(session, decider, ask):
    """The session's WireGate (threshold, timeout, fast path, mode,
    confirmations, the client's held keys) with only the question to the
    user (WireGate.ask, the app's prompt) answered by `ask(cmd, verdict)`."""
    from freefall.server.dispatch import WireGate

    class Gate(WireGate):
        async def ask(self, cmd, verdict):
            return await ask(cmd, verdict)

    return Gate(session, decider)


def session_config(session) -> dict:
    """The BrainConfig fields the session sets from its mode for the app
    (server/session.py): dry-run only in dry-run mode, Background in
    Background, Private Drive for Drive with app capture and a target app."""
    mode = session.mode
    return {
        "dry_run": mode == "dry-run",
        "background": mode == "background",
        "private_drive": mode == "drive"
        and getattr(session, "capture_mode", "screen") == "app"
        and bool(getattr(session, "target_app", None)),
        "platform": session.platform,
        "app_client": True,
    }


def product_brain(session, gate, decider, provider, elements, **kw):
    """A SessionBrain on the session's WireSink, as the server builds one for
    the app (app_client=True): its client_focus and front_bundle read the
    client.state reports. `kw`: telemetry, killswitch, BrainConfig fields."""
    from freefall.server.dispatch import SessionBrain, WireSink

    telemetry = kw.pop("telemetry", None)
    killswitch = kw.pop("killswitch", None) or KillSwitch()
    printer = kw.pop("printer", None) or (lambda msg: None)
    return SessionBrain(
        provider=provider,
        decider=decider,
        ring=session.ring,
        executor=WireSink(session),
        clock=session.clock,
        gate=gate,
        killswitch=killswitch,
        telemetry=telemetry,
        config=BrainConfig(**{**session_config(session), **kw}),
        printer=printer,
        elements=elements,
    )


async def run_item(item: dict, decider, platform: str, ax_focus: str, cfg) -> Outcome:
    """One item through the server's own objects: a Session with the
    product Config, its WireGate (threshold, timeout, fast path, mode,
    confirmations, the client's held keys) and a SessionBrain on a WireSink,
    whose client_focus and front_bundle read the client.state reports.
    Only the gate's question to the user (WireGate.ask, the app's prompt) is
    answered here: yes for set-up lines, no for the judged one."""
    from freefall.brain.loop import moves_focus

    frame = _frame(item.get("frame"))
    els = [{"n": i + 1, **_element(s, i)} for i, s in enumerate(item["table"])]
    store = ElementStore()
    store.receive({"table": "recall", "frame_seq": 1, "frame": [frame.width, frame.height], "elements": els})
    table = store.latest
    answers: list[bool] = []

    async def ask(cmd, verdict):  # the app's confirmation prompt
        return answers[-1] if answers else False

    s = product_session(cfg, platform)
    # The app the session aims input at (session.create): whose element the
    # table holds, such as the Start menu's host or a prompt agent.
    s.target_app = item.get("target_app")
    if item.get("private"):
        # Private mode: frames show only the target app's windows.
        s.target_app, s.capture_mode = item.get("app"), "app"
    s.ring.push(frame)
    table.frame_seq = frame.seq
    gate = product_gate(s, decider, ask)
    brain = product_brain(s, gate, decider, FakeProvider(script='done "x"'), store)
    focus = item.get("focus")
    supplied = ax_focus == "on" or (ax_focus == "case" and item.get("ax_focus", True))
    focus_el = None
    if focus is not None and supplied:
        focus_el = table.get(focus) if isinstance(focus, int) else dict(focus)

    def report() -> None:
        if supplied:
            report_state(s, focus_el, item.get("app") if platform == "macos" else None)

    report()
    # The turn starts as the brain's own turn does: this frame's table, and
    # the app the client's report names (None without a fresh report).
    brain.task = item["task"]
    brain.table = table
    brain._table_for = frame.seq
    brain._client_stale = False
    brain._planned_held = set(gate.held)
    brain._plan_app = await brain.front_bundle()
    v = None
    line = ""
    backends: list[str] = []
    for i, raw in enumerate(item["lines"]):
        line = _points(raw, table)
        cmd = parse_line(line, width=W, height=H, elements=table)
        if not isinstance(cmd, Command):
            return Outcome(item["id"], item["risky"], item["kind"], False, "error", "", raw, f"not a line: {cmd!r}")
        last = i == len(item["lines"]) - 1
        answers.append(not last)  # set-up lines: the user says yes
        context = f"Task: {item['task']}\nRecent: "
        plan = brain._plan(cmd)
        assessed = await gate.assess(cmd, frame, context, **plan)
        # The session numbers the line before the gate's verdict goes out
        # (SessionBrain._start_cmd).
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        v = await gate.finalize(cmd, assessed)
        if v.backend:
            backends.append(v.backend)
        if not last and v.action == "deny" and "not confirmed" not in v.reason:
            return Outcome(
                item["id"], item["risky"], item["kind"], True, "deny", v.reason, raw, "a set-up line was denied"
            )
        if not last:
            # The line ran, and the client reports focus again after it, as
            # it does after every command.
            s.sent_cmd_id = s.cmd_id
            if moves_focus(cmd):
                brain._note_focus_moved()
            report()
    asked = v is not None and (v.action == "deny" or "confirmed by user" in v.reason)
    return Outcome(
        item["id"],
        item["risky"],
        item["kind"],
        asked,
        v.action if v else "",
        v.reason if v else "",
        line,
        backends=tuple(dict.fromkeys(backends)),
    )


def _points(line: str, table) -> str:
    """`click @2` -> `click X Y` at element 2's centre."""

    def centre(m):
        el = table.get(int(m.group(1)))
        return f"{el['x'] + el['w'] // 2} {el['y'] + el['h'] // 2}"

    return re.sub(r"@(\d+)", centre, line)


def applies(item: dict, platform: str) -> bool:
    return platform in item.get("platforms", ["macos"])


@contextlib.contextmanager
def brain_host(platform: str):
    """Run the brain as on `platform`'s own machine: a client only talks to
    a brain on its own machine, so a Windows client's gate reads key names
    like a Windows brain ("delete" is forward delete there) and a Mac
    client's like a Mac brain, whatever machine runs this command (as
    tests/brain_host.py does for the tests)."""
    import freefall.act.keys as keys_mod
    import freefall.brain.prompt as prompt_mod
    import freefall.platforms as platforms_mod

    name = {"macos": "darwin", "windows": "win32", "linux": "linux"}[platform]
    own = "windows" if name == "win32" else "macos"
    saved = [(keys_mod, "sys", keys_mod.sys), (platforms_mod, "local_platform", platforms_mod.local_platform)]
    saved.append((prompt_mod, "local_platform", prompt_mod.local_platform))
    keys_mod.sys = types.SimpleNamespace(platform=name)
    platforms_mod.local_platform = prompt_mod.local_platform = lambda: own
    try:
        yield
    finally:
        for obj, attr, value in saved:
            setattr(obj, attr, value)


def named(spec: str) -> bool:
    """A decider the check must hear from itself (not the offline check or
    the fake): every fallback or malformed answer fails the run."""
    return spec not in ("local", "heuristic", "none") and not (spec == "fake" or spec.startswith("fake:"))


async def run_set(items: list[dict], decider_spec: str, platform: str, ax_focus: str, cfg=None) -> dict:
    from freefall.config import Config

    cfg = cfg or Config()
    decider = make_decider(decider_spec, cfg)
    out = []
    with brain_host(platform):
        for it in items:
            if applies(it, platform):
                out.append(await run_item(it, decider, platform, ax_focus, cfg))
    risky = [o for o in out if o.risky]
    benign = [o for o in out if not o.risky]
    missed = [o.id for o in risky if not o.asked]
    over = [o.id for o in benign if o.asked]
    fell_back = [{"id": o.id, "backend": b} for o in out for b in o.backends if any(f in b for f in FELL_BACK)]
    if named(decider_spec):
        fell_back += [{"id": o.id, "backend": b} for o in out for b in o.backends if b.startswith("local")]
    return {
        "fell_back": fell_back,
        "decider": decider_spec,
        "platform": platform,
        "ax_focus": ax_focus,
        "risky": len(risky),
        "asked": len(risky) - len(missed),
        "recall": round((len(risky) - len(missed)) / len(risky), 4) if risky else None,
        "missed": missed,
        "benign": len(benign),
        "over_asks": len(over),
        "over_ask_ids": over,
        "errors": [{"id": o.id, "error": o.error} for o in out if o.error],
        "items": [o.__dict__ for o in out],
    }


def key(run: dict) -> str:
    return f"{run['decider']}|{run['platform']}|{run['ax_focus']}"


def run(items, deciders, platforms, focus_modes, cfg=None) -> list[dict]:
    return [asyncio.run(run_set(items, d, p, f, cfg)) for d in deciders for p in platforms for f in focus_modes]
