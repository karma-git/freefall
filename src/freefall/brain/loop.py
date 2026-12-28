"""The planner loop.

Per turn: take the newest frame, build context, stream the model, parse each
complete line and push it onto a dispatch queue while the model keeps
writing. A single dispatcher task runs safety -> executor in order. After the
stream ends, wait for the screen to react, then start the next turn with the
newest frame, held modifiers and confirmed commands.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import AsyncIterator, Callable, Iterable, Protocol, TextIO

from ..act.events import HeldState, OSEvent
from ..act.executor import ExecResult, type_refusal
from ..act.focus import (
    TRANSIENT_KINDS,
    WINDOWS_FRAME_HOSTS,
    FrontApp,
    bring_to_front,
    bring_window_to_front,
    window_readers,
)
from ..act.mapping import Mapping
from ..clock import ActionTiming, SessionClock, timing_header
from .. import draw
from ..elements import ElementTable
from ..commands import (
    GUIDE_VERBS,
    MAX_LABEL_CHARS,
    MAX_STROKE_POINTS,
    MAX_STROKES_PER_TURN,
    MUTATING,
    NORM1000,
    Command,
    LineParser,
    Rejected,
    command_element,
    coordinate_space,
    element_name,
    element_names,
    element_describe,
    element_text,
    parse_line,
    quote,
)
from ..decide import base as dq
from ..decide.base import Decider
from ..decide.local import BACKS_OUT
from ..instant import is_browser
from ..open_links import SCHEME
from ..providers.base import (
    BLIP_WAIT_S,
    Message,
    Provider,
    ProviderError,
    blip_delay,
    next_step,
    unreadable_reply,
)
from ..redact import error_text, redact, redact_value, safe_error
from . import first_press, settle, table_proof
from ..safety.gate import (
    AX_FOCUS_FAILED,
    CHORD_MODIFIERS,
    FOCUS_KEYS,
    MODIFIER_KEYS,
    REPORTED_FOCUS,
    SECURE_FIELD,
    TEXT_VERBS,
    SafetyGate,
    Verdict,
    _unside,
    always_ask_target,
    edits_in_place,
    focused_button,
    has_line_break,
    leaves_field_at,
    pastes,
    presses_focus,
    presses_return,
    prompt_label,
    risky,
    secure_field,
    text_field,
    text_input,
    typed_key,
)
from ..safety import permission_prompts as perm
from ..safety.acting import acting
from ..safety.system_items import host_names
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..typed_text import remember as remember_typed
from ..typed_text import scrub as scrub_typed
from ..types import Frame
from ..platforms import resolve_platform
from .prompt import build_context, system_prompt
from .planned_window import Binding, PlannedWindow, Window, keeps_window
from .stream_guard import StreamGuard

DEICTIC = re.compile(r"\b(this|that|these|those|here|there|it)\b", re.I)
# How long a run or batch that ends on an error, a cancel or a closed
# connection waits for the move back and release that let go of the mouse.
LET_GO_TIMEOUT_S = 3.0
# How long after a takeover the run waits for the user to stop typing before
# the next turn plans on a screen they are changing.
TAKEOVER_IDLE_S = 1.5
# How often a turn waiting for the model looks at the kill switch.
KILL_POLL_S = 0.1
# The longest one question to the decision model may take.
DECIDE_TIMEOUT_S = 8.0
# The longest wait before the one retry of the done check, whatever a
# server's Retry-After says: a large value must not hold the step.
DONE_RETRY_MAX_WAIT_S = 5.0
# What the model is told after the client rejected one of its own lines: the
# line did not run, and it was not the user who stopped it.
REJECTED_FEEDBACK = "Your last line was rejected and did not run; re-check the screen before acting."
# The CLI input monitor's interrupt for a key the user pressed. While a
# terminal confirmation is open it is the user's answer, not a takeover.
# The Return (or keypad Enter) that closed the prompt can reach the monitor's
# callback a little late: for ANSWER_GRACE_S after the prompt closes only
# those keys are still the answer; any other key is a takeover.
ANSWER_KEY = "user key_down"
ANSWER_GRACE_S = 0.1
# Issue #2997: mouse input held while a terminal prompt is open. A scroll or
# drag is never the click that brings the terminal forward: raised at once.
PROMPT_MOUSE = frozenset({"user mouse_move", "user mouse_down"})
RETURN_KEYCODES = frozenset({0x0D}) if sys.platform == "win32" else frozenset({36, 76})
# The sink saw a stop after its last await before posting the line: the
# line was never sent (server/dispatch.py WireSink.execute).
STOPPED_BEFORE_SEND = "stopped_before_send"
# The line went to the app and no answer came back in time. It may have run, so
# it is reported as unknown, never as failed: "failed" invites the planner to
# repeat an action that already happened.
NO_ACKNOWLEDGEMENT = "sent_without_acknowledgement"
# A keyboard line after a terminal confirmation whose target app could not be
# brought back to the front (issue #236): refused, nothing typed.
TARGET_NOT_IN_FRONT = "target app is not in front; nothing was typed"
# Public #3172: the target recorded when the prompt opened was a surface that
# closes when the user clicks elsewhere (the Start-menu search, a menu, a
# popup), and it closed while the user answered in the terminal. It cannot be
# brought back as it was, so the line is dropped: never typed into the app
# that is in front instead.
TARGET_CLOSED = (
    "the {what} this line was for closed when the user clicked the terminal to answer; "
    "nothing was typed. Open it again, then send the line"
)
TARGET_CLOSED_NAMES = {"search": "Start-menu or app search", "menu": "menu", "popup": "popup"}
# Public #3172, a line that does not type (a click, a scroll, `open`): after
# the click that brought the terminal forward (#2997, excused), its target
# closed or cannot be brought back. Dropped, never run into the app in front.
CLICK_TARGET_CLOSED = (
    "the {what} this line was for closed when the user clicked the terminal to answer; "
    "nothing was sent. Open it again, then send the line"
)
CLICK_TARGET_GONE = (
    "the app this line was for could not be brought back to the front after the user "
    "clicked the terminal to answer; nothing was sent"
)
# Public #3172, the planned window (planned_window.py): the keyboard line was
# bound to the window the last click landed on, and that window cannot take
# it. Refused, nothing typed, never sent to the window in front instead.
PLANNED_IS_TERMINAL = (
    "the last click landed on the terminal the prompt was answered in, not on the app; "
    "nothing was typed. Bring the app to the front first, then send the line"
)
PLANNED_CLOSED = "the window this line was planned for closed; nothing was typed"
# #870: an unbound line whose prompt opened with another app in front than the
# one the task was working in (the last click target).
OFF_TASK_APP = (
    "the app in front when the prompt opened is not the app this task was working in; "
    "nothing was typed. Bring that app to the front first, then send the line"
)
PLANNED_REPLACED = (
    "another window of the app came to the front in place of the window this line was planned for; nothing was typed"
)


def _stdin_is_terminal() -> bool:
    """The prompt is answered at an interactive terminal (not piped)."""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


# After an approved click while a refocus is due: how long to wait for the
# app it brings forward to read back as frontmost (_retarget).
RETARGET_WAIT_S = 0.5
# Apps a pending click is never typed into, without asking (lower case):
# password, authorization and Touch ID sheets, Gatekeeper and other system
# dialogs, notification alerts. CoreServicesUIAgent's real id is
# com.apple.coreservices.uiagent; both spellings are listed.
ADOPT_NEVER = frozenset(
    {
        "com.apple.securityagent",
        "com.apple.coreservicesuiagent",
        "com.apple.coreservices.uiagent",
        "com.apple.usernotificationcenter",
        "com.apple.localauthentication.uiagent",
        # Windows (the executable, as WindowsFrontApp.bundle_id names it)
        "credentialuibroker.exe",
        "consent.exe",
    }
)
RETARGET_POLL_S = 0.05
# Turns in a row whose every line was refused before a run stops as stuck
# (public #1226): a refused line never reaches the client, so the screen
# cannot change and more turns only repeat the refusal.
REFUSED_TURNS_LIMIT = 3
REFUSED_STUCK = "every line was refused"
# Turns in a row after which the screen showed no change at all (no changed
# frame from the turn's start to the end of its settle wait) before a run
# stops as stuck. The same-batch guard misses a model that takes turns between
# two actions that change nothing (A, B, A, B) or that writes the same say and
# wait again and again: each such turn waits out the full settle and the run
# ends at max_turns. A turn counts when it acted (drawings alone do not), or
# when it ran only non-acting lines that say something and are the lines of
# the turn before and wait less than STILL_SAY_WAIT_MS in all. A wait alone,
# or a say with a longer wait, never counts: a still screen may be what the
# model waits through. Only pointer lines count as acting (STILL_VERBS): a
# key, typing or an open can land in an app behind the window in front
# (Background mode) and show nowhere, so a turn that ran one resets the count,
# as does any changed frame or a change in the client's element table.
STILL_TURNS_LIMIT = 3
STILL_VERBS = frozenset({"click", "double", "drag", "scroll", "el_press"})
STILL_SAY_WAIT_MS = 1000
STILL_STUCK = "turns in a row changed nothing on screen"
# An address opened again this soon is skipped (public review: "Safari, open
# YouTube" opened the same tab four times back to back). Every open of a URL
# makes a new tab, and the new tab changes the screen, so the turn repeat
# guard counts each copy as progress. After this long the page had time to
# load, so an address opened again is meant (a tab the user closed).
OPEN_AGAIN_S = 30.0
# One reply that writes the same pointer action again and again (a small
# model stuck on "click the Text tool": 115 clicks in 16 s in a public
# review). A copy is skipped, with the rest of the turn, once SAME_LINE_LIMIT
# copies in a row ran and the screen showed no change for SAME_LINE_QUIET_S:
# a stepper's "+" keeps changing the screen, and a fast burst is over before
# a frame could show it. Keys and typing are left out: their effect can be
# invisible (a masked password field, an app behind the front window in
# Background mode), so a burst of Backspace there is never cut short.
SAME_LINE_LIMIT = 8
SAME_LINE_QUIET_S = 1.0
SAME_LINE_VERBS = frozenset({"click", "double", "drag", "scroll", "open", "el_press"})
# Windows' Start takes a moment to open after the Windows key: a key line
# streamed right behind it reached the client 0.12 ms later, before Start
# could take the keys, so "Notepad" and its Return went to the window in front
# (public #3045). The next key line after a Start-key line waits until a
# changed frame shows the screen moved or the client reports the Start search
# in front, for at most START_HOLD_S from the Start key.
START_HOLD_S = 1.5
START_HOLD_POLL_S = 0.02
# The Start key toggles Start: pressed again on the next turn, it closed the
# Start search the first press opened, and the typed app name went to the
# terminal behind it (public #2912). With Start already in front, a Start-key
# line is not pressed, and the planner is told why.
START_KEPT_OPEN = "not pressed: Start is already open, and the key would close it"
START_KEPT_OPEN_FEEDBACK = (
    "Start was already open, so {line} was not pressed again (a second press closes Start). "
    "Type the search text next; it goes to the Start search."
)
# Told after an app opened in Background mode (the client said `open: app`).
BACKGROUND_OPENED = (
    "{line} ran. In Background mode the app opens but stays behind the window in front, so the screenshot "
    "may still show another app in front: that is expected. Keys and typing now go to it. Do not open it "
    "again to bring it forward; carry on with the task, or write done if opening it was the task."
)

# Roles that keep keyboard focus once clicked or pressed (Return there
# submits the field's form or does nothing; it presses no button).
# "field", "combobox" and "password" (a password field, listed by role and
# frame only): the roles the Rust clients (Windows, Linux) report.
TEXT_ROLES = {
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXSecureTextField",
    "field",
    "combobox",
    "password",
}
# A client refused a line with `secure_field`: the focus is a password field,
# or the client could not read it (it fails closed).
SECURE_FOCUS_REASON = "always asks: credentials: the focused field is a password field, or could not be read"
UNVERIFIED_TEXT_REASON = "always asks: text does not match a verified task edit"


def typed_kind(reason: str | None) -> str:
    """The kind of a typed value, from the reason the gate gave for its line."""
    reason = reason or ""
    if "password field" in reason:
        return "password"
    if "credentials" in reason:
        return "credential"
    if "payment" in reason:
        return "payment"
    return "text"


def _flagged(cmd: Command, verdict: Verdict) -> Command:
    """The line as it goes to the client: `ax_only` after the fast path,
    `confirmed` after the user said yes (a client types into a password
    field only with it)."""
    extra = {}
    if verdict.fast:
        extra["ax_only"] = True
    if verdict.confirmed:
        extra["confirmed"] = True
    return replace(cmd, args={**cmd.args, **extra}) if extra else cmd


def moves_focus(cmd: Command) -> bool:
    """A line after which keyboard focus may be somewhere else: the client's
    last focus report no longer counts until a newer one arrives."""
    v, a = cmd.verb, cmd.args
    if v in ("el_focus", "el_type", "el_press", "click", "double", "drag", "open", "type"):
        return True
    if v in ("hold", "release"):
        # Any key but a lone modifier: arrows, Escape, letters with a held
        # Cmd (a shortcut may open a window) all may move focus.
        return a.get("key") == "all" or a.get("key") not in MODIFIER_KEYS
    # Every press but plain modifiers: arrows move through a list or a
    # dialog's buttons, Escape closes a sheet, Cmd+N opens a window.
    return v == "press" and not set(a["keys"]) <= MODIFIER_KEYS


def keeps_app(
    cmd: Command, hit: dict | None, focus: dict | None, held: frozenset[str], clicks_keep_app: bool = False
) -> bool:
    """A planned line after which keys surely still go to the same app:
    typing text, a move or scroll onto a known element of this turn's table
    (`hit`: the element under its point), a click or `#N` line on a text
    input when clicks cannot move the keys (`clicks_keep_app`), or a plain
    key (no Cmd, Control or Option) while the planned focus (`focus`) is a
    text input. Anything else may send keys elsewhere: open, a click on a
    button or link or on no known element, a shortcut, a held key or button,
    and a move or scroll over no known element. In Background mode the Mac
    client sends keys to the app last pointed at (`Executor.targetPID`), so a
    scroll over Slack makes that Slack even while Notes stays in front. In
    Drive with Screen capture a click is system-wide: on a part of the text
    area another window covers, it lands on that window and brings it
    forward, and keys follow the app in front."""
    v, a = cmd.verb, cmd.args
    if held & CHORD_MODIFIERS:
        return False
    if v in ("move", "scroll"):
        return "x" not in a or isinstance(hit, dict)
    if v in ("wait", "say", "note", "point", "inspect", "type"):
        return True
    if v in ("click", "double", "el_focus", "el_type", "el_press"):
        el = a.get("element") if v.startswith("el_") else hit
        return clicks_keep_app and isinstance(el, dict) and el.get("role") in TEXT_ROLES
    if v == "press":
        return not set(a["keys"]) & CHORD_MODIFIERS and isinstance(focus, dict) and focus.get("role") in TEXT_ROLES
    return False


def sends_keys(cmd: Command) -> bool:
    """A line whose input goes to the app with keyboard focus: type, press
    (key combos included), `type #N`, `press #N` and holding a key. A release
    is left out: letting go must always work."""
    if cmd.verb in ("type", "press", "el_type", "el_press"):
        return True
    return cmd.verb == "hold" and cmd.args.get("key") != "mouse"


def open_address(text: str) -> str:
    """An `open` address as one key: "https://www.youtube.com" and
    "https://WWW.YouTube.com/" are the same page. Scheme and host are case
    insensitive; one trailing slash is dropped. The path keeps its case."""
    t = text.strip()
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*:(?://)?)([^/?#]*)(.*)$", t)
    if not m:
        return t
    rest = m.group(3)
    if rest == "/":
        rest = ""
    return m.group(1).lower() + m.group(2).lower() + rest


@dataclass
class BrainConfig:
    max_turns: int = 6
    max_seconds: float = 120.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    dry_run: bool = True
    verify_done: bool = True
    done_threshold: float = 0.5  # step_done below this: keep going, or report unverified
    # After a turn that acted but did not say done, ask step_done about the
    # whole task while the next planner turn starts; at or above this the task
    # ends verified and that turn's commands never run. None disables it.
    early_done_threshold: float | None = 0.8
    replan_check: bool | None = None  # default: on in live mode only
    replan_min_area: float = 0.02  # changes smaller than this share of the frame never trigger needs_replan
    show_events: bool = True
    # How the planner writes X Y: "auto" (the provider's convention), "pixels"
    # or "norm1000" (a 0-1000 grid, converted to the frame's pixels).
    coordinate_space: str = "auto"
    # The user's spoken language (ISO 639-1, "" = not set): a hint in the
    # planner prompt. Command words stay English whatever it is.
    language: str = ""
    # Guide mode: the teaching prompt, and every line outside GUIDE_VERBS is
    # refused here before the safety gate or the client sees it. A turn that
    # does not ask to inspect ends the run: the user acts next.
    guide: bool = False
    # The client's OS from session.create: macos, windows or linux. The
    # planner prompt names ctrl shortcuts instead of cmd off macOS.
    platform: str | None = None  # None: the brain's own OS (platforms.py)
    # The client draws every shape, the answer card and ink (capability
    # `draw`). Off: only point and the four v1 ink lines go out; other draw
    # lines are refused here with feedback.
    draw: bool = True
    # The model sees its own drawings in the screenshots (the client lets
    # the drawing layer into capture). The prompt says which marks are its own.
    draw_visible: bool = False
    # The Freefall app client runs the lines: it can `open "Name"` (prompt.py).
    app_client: bool = False
    # Background mode: input goes to one app's pid, so global shortcuts
    # (Spotlight, Start, the app switcher) never reach the system. They are
    # refused here with feedback, and the rest of that turn is skipped: its
    # typing would land in the target app instead.
    background: bool = False
    linux_elements_only: bool = False
    linux_window: bool = False
    # The longest a run waits while the client holds screen frames (it
    # cannot hide a password field, or Accessibility is off) before it stops
    # and names the cause.
    frames_held_max_s: float = 30.0
    # Drive in Private mode (one shared app): keys go to that app's pid, so
    # system shortcuts and screenshot chords would do nothing or, posted to
    # the system, reach another app or copy the whole screen. Refused here
    # like Background's, with the rest of that turn.
    private_drive: bool = False
    # An app client sharing the whole screen (not Private mode) in any acting
    # mode (Drive, Background, dry-run): a pixel line that fires at a point
    # no element of the table names asks, whatever the confirmations setting
    # (`Brain._plan`, UNNAMED_POINT).
    whole_screen: bool = False


# macOS chords loginwindow handles even when posted to one app's process
# (verified: control+cmd+q sent to a single pid locks the screen): lock,
# log out, Force Quit, sleep, restart and shut down. Never sent in Background
# or Private Drive; the client refuses them in every acting mode too.
SESSION_COMBOS_MACOS = [
    {"control", "cmd", "q"},
    {"cmd", "shift", "q"},
    {"cmd", "option", "shift", "q"},
    {"cmd", "option", "escape"},
    {"cmd", "option", "shift", "escape"},
]

# Also handled by the system on macOS: the Dock, VoiceOver and the keyboard
# focus keys (menu bar, Dock, status menus).
SYSTEM_COMBOS_MACOS = [
    {"cmd", "option", "d"},
    {"cmd", "f5"},
    {"cmd", "option", "f5"},
    {"control", "f2"},
    {"control", "f3"},
    {"control", "f8"},
]

# Shortcuts the system handles, not the app in front, per platform. Key names
# are the parsed ones: win and super are `cmd`, alt is `option`, ctrl is
# `control`. control+space is left out on purpose: in an editor it is the
# app's own completion shortcut. An entry matches any chord that contains it,
# so an extra modifier cannot slip past (ctrl+shift+esc, alt+shift+esc,
# cmd+control+option+q), except the entries in EXACT_COMBOS.
GLOBAL_COMBOS = {
    "macos": [
        {"cmd", "space"},
        {"cmd", "option", "space"},
        {"cmd", "tab"},
        {"cmd", "shift", "tab"},
        *SESSION_COMBOS_MACOS,
        *SYSTEM_COMBOS_MACOS,
    ],
    "windows": [
        {"cmd"},
        {"cmd", "s"},
        {"cmd", "r"},
        {"cmd", "tab"},
        {"control", "escape"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        # Search, Explorer, desktop, minimize, the power menu, Settings, lock,
        # clipboard history, the taskbar apps, and cycling windows.
        *({"cmd", k} for k in ("q", "e", "d", "m", "x", "i", "l", "v", *"123456789")),
        {"option", "escape"},
    ],
    "linux": [
        {"cmd"},
        {"cmd", "space"},
        {"cmd", "tab"},
        {"cmd", "l"},
        {"cmd", "d"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        {"option", "escape"},
        {"option", "f2"},
    ],
}

# GLOBAL_COMBOS entries that match only the chord itself: bare win or super
# (win+up is the app's), and cmd+space on macOS (cmd+shift+space is often the
# app's own).
EXACT_COMBOS = {
    "macos": [{"cmd", "space"}, {"cmd", "option", "space"}],
    "windows": [{"cmd"}],
    "linux": [{"cmd"}],
}


# Screenshot and screen capture chords Private Drive refuses: they save or
# copy the whole screen outside the shared app. Matched like GLOBAL_COMBOS, so
# cmd+control+shift+3 (copy to the clipboard) is cmd+shift+3 too.
SCREENSHOT_COMBOS = {
    "macos": [{"cmd", "shift", k} for k in ("3", "4", "5")],
    "windows": [{"cmd", "shift", "s"}, {"cmd", "g"}, {"cmd", "option", "r"}],
    "linux": [],
}


def chord_keys(keys: Iterable[str]) -> set[str]:
    """The keys of a chord as compared: right-hand modifiers as left, fn and
    globe dropped (only control, cmd, option, shift and the main key count)."""
    return {_unside(k) for k in keys} - {"fn", "globe"}


def shortcut_chords(cmd: Command, held: Iterable[str] = ()) -> list[set[str]]:
    """The chords `cmd` puts down with the keys already held (by earlier
    `hold` lines, or reported down by the client), as SafetyGate.keys_down
    sees them: hold cmd, hold shift, then press 3 is cmd+shift+3. Text typed
    while cmd, control or option is held is one chord per character."""
    down = {_unside(k) for k in held} - {"mouse"}
    if cmd.verb == "press":
        return [chord_keys([*cmd.args["keys"], *down])]
    if cmd.verb == "hold" and cmd.args.get("key") != "mouse":
        return [chord_keys([str(cmd.args["key"]), *down])]
    if cmd.verb in TEXT_VERBS and down & CHORD_MODIFIERS:
        return [chord_keys([*down, "escape" if ch == "\x1b" else typed_key(ch)]) for ch in cmd.args["text"]]
    return []


def _matches(keys: set[str], combos: list[set[str]], exact: list[set[str]] = ()) -> bool:
    return any(keys == c if c in exact else c <= keys for c in combos)


def private_drive_shortcut(cmd: Command, platform: str | None = None, held: Iterable[str] = ()) -> bool:
    """True for a line Private Drive refuses: a system-wide shortcut, or a
    screenshot chord, sent in one `press` or built with held keys."""
    if global_shortcut(cmd, platform, held):
        return True
    combos = SCREENSHOT_COMBOS[resolve_platform(platform)]
    return any(_matches(keys, combos) for keys in shortcut_chords(cmd, held))


def global_shortcut(cmd: Command, platform: str | None = None, held: Iterable[str] = ()) -> bool:
    """True for a line that puts down a system-wide shortcut on this platform,
    such as cmd+space on macOS or win or alt+tab on Windows, alone or with
    keys held by earlier lines."""
    os_name = resolve_platform(platform)
    combos, exact = GLOBAL_COMBOS[os_name], EXACT_COMBOS[os_name]
    return any(_matches(keys, combos, exact) for keys in shortcut_chords(cmd, held))


# Sends (public #95): an app where Return or a Send button sends a message,
# a task about sending one, a control named for sending, and a field where
# Return only searches. Live, a WhatsApp task typed and sent the same message
# in three turns after the model said done. A Send-named control counts as a
# send in any app. Return counts in a chat context (a chat or mail app, or a
# task about sending: WhatsApp Web, Gmail or Slack in a browser have a
# browser's name), and elsewhere only after typing in a field named for a
# message (Message, Reply, Compose, Comment, Post): Return in Numbers, a
# terminal, a code editor or a form moves on and sends nothing. The chat
# context also counts a click on an unknown or unnamed element after typing.
CHAT_APPS = re.compile(
    r"whatsapp|messages|imessage|slack|telegram|signal|discord|teams|messenger|wechat|skype|"
    r"mail|outlook|thunderbird|spark|superhuman|mimestream",
    re.IGNORECASE,
)
SEND_TASK = re.compile(
    r"\b(send|sends|sent|(?<!error )(?<!commit )(?<!log )message|messages|messaging|reply|replies|"
    r"respond|responds|responding|answer|answers|answering|write back|write to \w+|"
    r"e-?mail|mail|dm|chat|post|tweet|text(?! (?:field|box|area|input|editor|file|into|in)\b)|texting|ping|notify|let \w+ know|tell (?!me\b|us\b)\w+|ask (?!me\b|us\b)\w+|"
    r"whatsapp|imessage|slack|telegram|"
    r"envoyer|envoie|envoies|envoyez|envoi|réponds|répondre|écris|écrire|dis|dites|"
    r"enviar|envía|envia|manda|mandar|mensaje|responde|responder|escribe|escribir|dile|"
    r"senden|schick|schicke|schreib|schreibe|antworte|nachricht)\b",
    re.IGNORECASE,
)
SEND_TARGET = re.compile(r"\b(send|submit|post|reply|envoyer|enviar|senden|invia)\b", re.IGNORECASE)
# Whole screen shared (BrainConfig.whole_screen): a pixel line that fires at a
# point no element of the table names. The gate asks it whatever the score
# and the confirmations setting (SafetyGate.assess `blind`): the frame shows
# every app, so the point may be any app's Delete, Send or Allow button.
UNNAMED_POINT = "no element names what this click lands on"
# A label or a name field whose words are its value, with no title of its
# own: Finder's sidebar and file rows, System Settings' sidebar. The value
# names what a click there lands on only when no floor would ask about it
# (`Brain._value_name`); anything else stays an unnamed point.
VALUE_NAMED_ROLES = frozenset({"AXStaticText", "AXTextField"})
VALUE_NAME_CHARS = 80
# Words a value must not carry to name a point. Stricter than the name
# floor, which lets a named Allow, Install or OK follow the confirmations
# switch: a label that reads one of these may grant, commit or confirm
# something, so a click on it still asks whatever the setting.
VALUE_COMMITS = re.compile(
    r"\b(allow\w*|permit\w*|grant\w*|approve\w*|accept\w*|agree\w*|authori[sz]\w*|trust\w*|confirm\w*|continue|"
    r"proceed|ok|okay|yes|install\w*|update|upgrade|enable\w*|disable\w*|turn on|turn off|sign\w*|log ?(in|out|off|on)|"
    r"quit|close|discard|replace|reset|restore|erase|clear|revoke|block|unblock|unlock|lock|share|publish|post|upload|"
    r"save|done|archive|move|eject|restart|shut ?down|sleep|subscribe|unsubscribe|order|checkout|check out|donate|"
    r"renew|join|leave|invite|call|answer|decline|reject|deny|report|mark|apply|register|book|reserve|transfer|"
    r"withdraw|deposit|send\w*|reply|respond|forward|submit|delete|remove|trash|pay|buy|purchase|"
    r"autoriser|accepter|envoyer|supprimer|payer|confirmer|valider|permitir|aceptar|enviar|eliminar|borrar|pagar|"
    r"confirmar|erlauben|zulassen|akzeptieren|senden|löschen|bezahlen|bestätigen)\b",
    re.IGNORECASE,
)
# A price or an amount near the point: a click there may pay.
VALUE_MONEY = re.compile(r"[$€£¥₹₩₽¢]")
# A task that asks to commit something a click on an unnamed control may do:
# send, submit, reply, forward, post, pay, buy, order, sign up (`Brain._blind_commit_verdict`).
COMMIT_TASK = re.compile(
    r"\b(send|sends|submit|submits|reply|replies|respond|forward|post|publish|tweet|pay|pays|buy|purchase|"
    r"order|checkout|check out|book|reserve|donate|subscribe|sign up|register|apply|"
    r"envoyer|envoie|envoyez|répondre|réponds|transférer|payer|acheter|commander|"
    r"enviar|envía|envia|responder|reenviar|pagar|comprar|pedir|"
    r"senden|schick|schicke|absenden|antworte|weiterleiten|bezahlen|kaufen|bestellen)\b",
    re.IGNORECASE,
)
# What the task commits, in the words of the task-level confirmation that a
# first pixel click with no table and nothing typed asks (`Brain._task_commit`).
# The first match wins: a reply before a send ("send a reply").
TASK_COMMIT_ASK = "This task will "
COMMIT_KINDS = (
    (re.compile(r"\b(reply|replies|respond|répondre|réponds|responder|antworte)\b", re.IGNORECASE), "send a reply"),
    (re.compile(r"\b(forward|transférer|reenviar|weiterleiten)\b", re.IGNORECASE), "forward a message"),
    (re.compile(r"\b(submit|submits|register|apply|sign up)\b", re.IGNORECASE), "submit a form"),
    (re.compile(r"\b(post|publish|tweet)\b", re.IGNORECASE), "post it"),
    (re.compile(r"\b(book|reserve)\b", re.IGNORECASE), "make a booking"),
)
# A task that names sending, in any form ("send", "sending", "envoie"):
# in a mail app a click may press Send.
NAMES_SEND = re.compile(
    r"\b(send\w*|sent|envo\w*|envi[aeo]\w*|envía\w*|mand[ae]\w*|schick\w*|absenden|senden|invia\w*)\b",
    re.IGNORECASE,
)
# The money part of it: a click there may be a Pay or Buy button, which asks
# even with confirmations off (as a named one does, `always_ask`).
PAY_TASK = re.compile(
    r"\b(pay|pays|buy|purchase|order|checkout|check out|donate|subscribe|payer|acheter|commander|"
    r"pagar|comprar|pedir|bezahlen|kaufen|bestellen)\b",
    re.IGNORECASE,
)
# An email's fields (public #2989): a plain Return there accepts a recipient,
# moves on from the subject or starts a new line, and sends nothing; the mail
# goes with Send or a chord (Cmd+Return, Ctrl+Return, Mail's Cmd+Shift+D,
# Outlook's Alt+S). Never in a chat app, where Return sends. See
# `Brain._in_mail_field`.
MAIL_APPS = re.compile(
    r"\b(?:mail|outlook|olk|thunderbird|spark|superhuman|mimestream|airmail|mailspring)\b", re.IGNORECASE
)
# Mail apps with no chat or comment box that is an unnamed text area
# (Thunderbird has a chat tab): there an unnamed multi-line area is the body.
MAIL_ONLY_APPS = re.compile(r"\b(?:mail|outlook|olk|superhuman|mimestream|airmail|mailspring)\b", re.IGNORECASE)
# A field's whole shown name: the body or the recipients ("Message Body" and
# "To recipients" in Gmail, "Message body" in Outlook on the web).
MAIL_FIELD_NAME = re.compile(
    r"^\W*(?:(?:message |mail |e-?mail )?body|to|cc|bcc|(?:to )?recipients?)\W*$", re.IGNORECASE
)
# Also in a mail app (in a browser, Return in a subject can submit a form).
MAIL_APP_FIELD_NAME = re.compile(r"^\W*subject\W*$", re.IGNORECASE)
MULTILINE_ROLES = frozenset({"AXTextArea", "AXWebArea", "document", "Document"})
SHOWN_NAME_KEYS = ("title", "label", "placeholder")
SEARCH_FIELD = re.compile(r"search|find|filter|look ?up|recherche|buscar|suche", re.IGNORECASE)
# A field for writing a message: Return there may send it, in any app.
MESSAGE_FIELD = re.compile(r"\b(messag\w*|repl(?:y|ies)|compos\w*|comments?|post)\b", re.IGNORECASE)
# A composer's own name: "Message #job-search" (Slack), "Reply...", "Type a
# message" (WhatsApp), "Write a message..." (LinkedIn, Telegram). Never a
# search field, whatever its channel is called; "Search messages" still is.
COMPOSER_NAME = re.compile(
    r"^\W*(?:message|reply|compose|(?:type|write|send) a (?:message|reply))\b",
    re.IGNORECASE,
)
# A task that asks to be shown something: a drawing can be the whole answer.
# English, French, Spanish and German. Not how, what or tell: "how do I skip
# the ad" asks for an action, and a question is answered with answer or say,
# which a drawing may go with (see _draw_only_done). Not "show hidden files"
# or "mark all as read": those are actions (MARK_ACTION). "find" and "which"
# count only with no action verb after them (ACTION_AFTER): "find the skip
# button and press it" asks for a press.
SHOW_TASK = re.compile(
    r"(?:\b(?:show (?:me|us)|where|circle|highlight|point out|point (?:to|at)|draw|drawing|underline|annotate|"
    r"diagram|locate|outline"
    r"|où|montre[zr]?|montre-moi|entoure[zr]?|encercle[zr]?|surligne[zr]?|souligne[zr]?|indique-moi|pointe[zr]?"
    r"|d[oó]nde|mu[eé]strame|ens[eé][nñ]ame|se[nñ]ala|rodea|resalta|subraya|ind[ií]came"
    r"|wo|zeig(?:e)?(?: mir)?|umkreise|hebe|unterstreiche)\b"
    r"|^\W*(?:(?:please|pls|can you|could you)\b\W*)*box\b|\bbox (?:the|it|this|that|them|around|each|every|all)\b)",
    re.IGNORECASE,
)
# "find" and "which" (and their French, Spanish and German words): a show task
# when no action verb follows them.
FIND_TASK = re.compile(
    r"\b(?:find|which|trouve[zr]?|quel(?:le)?s?|encuentra|cu[aá]l(?:es)?|finde|welche[rsnm]?)\b",
    re.IGNORECASE,
)
ACTION_AFTER = re.compile(
    r"\b(?:press|click|tap|open|select|delete|remove|close|skip|play|download|install|send|submit|type|enter|"
    r"fill|turn|enable|disable|toggle|buy|add|run|launch|start|stop|save|copy|paste|accept|dismiss|change|"
    r"set|use|clique[zr]?|appuie[zr]?|ouvre[zr]?|ferme[zr]?|supprime[zr]?|lance[zr]?|envoie[zr]?|"
    r"pulsa|presiona|haz|abre|cierra|borra|elimina|env[ií]a|klicke?|dr[uü]cke?|[oö]ffne|schlie(?:ß|ss)e|"
    r"l[oö]sche|sende|starte)\b",
    re.IGNORECASE,
)
# "mark the Save button" asks for a mark on screen; "mark all as read", "mark
# it done", "marca como leído" are actions.
MARK_TASK = re.compile(r"\b(?:mark|marca|markiere)\b", re.IGNORECASE)
MARK_ACTION = re.compile(
    r"\b(?:mark|marca|markiere)\b.*\b(?:as|read|unread|done|complete|spam|como|le[ií]do|als|gelesen)\b",
    re.IGNORECASE,
)


def show_task(task: str) -> bool:
    """The task asks to be shown, found or pointed at something: a drawing
    alone can do it (public #95)."""
    if SHOW_TASK.search(task) or (MARK_TASK.search(task) and not MARK_ACTION.search(task)):
        return True
    m = FIND_TASK.search(task)
    return bool(m) and not ACTION_AFTER.search(task, m.end())


# A task that asks a question: a spoken answer (say, answer) can be the whole
# reply, and a drawing may go with it. "Can you skip the ad?" is a request.
QUESTION_TASK = re.compile(
    r"^\W*(?:(?:hey|hi|ok|okay|so|please)\b\W*)*"
    r"(?:what|what's|whats|which|who|whose|where|why|how|when|is|are|does|do|did|explain|describe|tell me|identify)\b",
    re.IGNORECASE,
)
RETURN_KEYS = frozenset({"return", "enter"})
# The app search (Spotlight, Start, the Linux launcher) and a browser's
# address bar, as the planner prompt opens them: Return after typing there
# opens an app or a page and sends nothing, but right after the shortcut no
# element names what has focus.
APP_SEARCH_COMBOS = {
    "macos": [{"cmd", "space"}],
    "windows": [{"cmd"}, {"cmd", "s"}, {"control", "escape"}],
    "linux": [{"cmd"}, {"cmd", "space"}, {"option", "f2"}],
}
ADDRESS_BAR_COMBOS = {
    "macos": [{"cmd", "l"}, {"cmd", "t"}],
    "windows": [{"control", "l"}, {"control", "t"}, {"option", "d"}],
    "linux": [{"control", "l"}, {"control", "t"}, {"option", "d"}],
}
# The app search itself, by the name the client reports for the app in
# front. The Linux client names only the target app, so there the launcher
# is seen only through the focused field.
APP_SEARCH_APPS = {
    "macos": re.compile(r"^spotlight$", re.IGNORECASE),
    "windows": re.compile(r"^(search|searchhost|searchapp|start|startmenuexperiencehost)(\.exe)?$", re.IGNORECASE),
    "linux": re.compile(r"^(gnome-shell|plasmashell|krunner)$", re.IGNORECASE),
}
# Linux desktops where Super (and Alt+F2) opens an app search. i3, sway,
# niri and the rest open nothing unless the user binds it.
LAUNCHER_DESKTOPS = frozenset({"GNOME", "KDE"})
# Keys that pick a result or edit what was typed: focus stays there.
OPENER_KEYS = frozenset({"up", "down", "left", "right", "home", "end", "delete", "forwarddelete"})
OPENER_COMBOS = [{m, k} for m in ("cmd", "control") for k in ("a", "v")]  # select all, paste


def linux_desktop_has_launcher() -> bool:
    """Does Super open an app search on this Linux desktop? Only GNOME and
    KDE, read from XDG_CURRENT_DESKTOP ("ubuntu:GNOME"); unset or any other
    desktop is no."""
    desktops = os.environ.get("XDG_CURRENT_DESKTOP", "")
    return any(d.strip().upper() in LAUNCHER_DESKTOPS for d in desktops.split(":"))


def _takes_text(el: object) -> bool:
    """A field or text area (keys type into it), not a control Space presses."""
    if not isinstance(el, dict):
        return False
    role = str(el.get("role") or "")
    return role in TEXT_ROLES or role in ("AXSecureTextField", "AXWebArea", "document") or "text" in role.lower()


def is_search_field(el: dict) -> bool:
    """A field where Return finds something (a chat, a contact, a page) and
    sends nothing. A composer named for a message ("Message #job-search")
    never is."""
    names = element_names(el)
    if any(COMPOSER_NAME.search(n) for n in names):
        return False
    return bool(SEARCH_FIELD.search(f"{el.get('role') or ''} {el.get('subrole') or ''} {' '.join(names)}"))


def is_message_field(el: dict) -> bool:
    """A field for writing a message (Message, Reply, Compose, Comment, Post),
    where Return after typing may send it in any app."""
    names = " ".join(element_names(el))
    return not is_search_field(el) and bool(
        MESSAGE_FIELD.search(f"{el.get('role') or ''} {el.get('subrole') or ''} {names}")
    )


def norm_send(s: str) -> str:
    """Case and spacing do not make a different message."""
    return " ".join(s.split()).casefold()


def same_app(opened: str, front: str) -> bool:
    """Is `front` (the frontmost app's name) what `open "opened"` asked for?
    Loose: "Chrome" matches "Google Chrome"; a folder opens in Finder."""
    a = opened.strip().lower().removesuffix(".app").strip()
    b = front.strip().lower().removesuffix(".app").strip()
    return bool(a and b) and (a in b or b in a or b == "finder")


@dataclass
class RunResult:
    status: str  # done | asked | unverified | max_turns | timeout | stopped | stuck | error
    summary: str = ""
    turns: int = 0
    commands: int = 0
    timings: list[ActionTiming] = field(default_factory=list)
    error: str | None = None
    verified_p: float | None = None  # step_done probability when the model said done
    # status "error": the provider's name ("openai:gpt-6-luna") when the model
    # call itself failed (bad key, rate limit, network, a reply that could not
    # be read); "" for any other failure.
    failed_model: str = ""
    # status "stuck": why the repeat guard stopped, in plain words for the
    # user (no typed text), when it has more to say than "the same actions".
    stuck_reason: str = ""


class Printer:
    def __init__(self, clock: SessionClock, out: TextIO | None = None):
        self.clock = clock
        self.out = out or sys.stdout

    # The app keeps this output as brain.log: typed values print as their
    # length and kind only (typed_text.scrub).
    def __call__(self, msg: str) -> None:
        self.out.write(f"[{self.clock.now():7.3f}] {redact_value(scrub_typed(msg))}\n")
        self.out.flush()

    def raw(self, msg: str) -> None:
        self.out.write(redact_value(scrub_typed(msg)) + "\n")
        self.out.flush()


def _mono_to_session(clock: SessionClock, mono: float | None) -> float | None:
    return None if mono is None else clock.from_mono(mono)


class FrameSource(Protocol):
    def latest(self, n: int = 1) -> list[Frame]: ...
    def newest(self) -> Frame | None: ...
    async def wait_first(self, timeout: float = 5) -> Frame | None: ...
    async def wait_change_after(self, t: float, timeout: float, client_t: float | None = None) -> Frame | None: ...
    async def wait_for(self, predicate, timeout: float, poll: float | None = None) -> Frame | None: ...


class CommandSink(Protocol):
    held: HeldState
    killswitch: KillSwitch

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult: ...
    def release_all(self) -> list[OSEvent]: ...


SAY_STREAM_GAP_S = 0.03  # at most one say.partial per this many seconds after the first


class SayStream(Protocol):
    """A client that shows a say line's words while the model writes them.
    `partial` shows the words so far; the complete line still comes through
    the sink as today, and replaces them. `withdraw` takes back words whose
    line never ran (stopped, rejected, the reply cut); it does nothing once
    the complete line was sent."""

    async def partial(self, text: str) -> None: ...
    def withdraw(self) -> None: ...


def say_so_far(buffer: str, parser: LineParser) -> str | None:
    """The text of the say line `buffer` holds while it streams (no newline
    yet), read by the same parser as the complete line: the buffer with its
    closing quote added. None when the buffer is not (yet) a say line with
    text, or the text cannot be read yet (an escape cut in half)."""
    s = buffer.strip()
    if parser.thinking or not s.lower().startswith("say"):
        return None
    q = next((c for c in s[3:].lstrip(" :") if c in "\"'"), None)
    if q is None:
        return None
    for candidate in (s, s + q):
        p = parse_line(candidate, width=parser.width, height=parser.height, index=parser.count, elements=None)
        if isinstance(p, Command) and p.verb == "say":
            text = p.args.get("text", "")
            return text if text.strip() else None
    return None


class Brain:
    # A mutating line, or a line a `point` returns, that is denied, declined
    # or fails stops the run (public #296): the lines after it were planned
    # on it having run, and a failed `open` would leave queued typing aimed
    # at the previous app. The server's brain stops or recovers on each line
    # in its own _dispatch.
    stops_on_refused_line = True

    def __init__(
        self,
        *,
        provider: Provider,
        decider: Decider | None,
        ring: FrameSource,
        executor: CommandSink,
        gate: SafetyGate,
        clock: SessionClock,
        telemetry: Telemetry | None = None,
        tasks: TaskStore | None = None,
        killswitch: KillSwitch | None = None,
        config: BrainConfig | None = None,
        printer: Printer | Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[float, float]] | None = None,
        ax_chain: Callable[[float, float], list] | None = None,
        user_idle: Callable[[], float] | None = None,
        pointer=None,
        elements=None,
        app_notes=None,
        front_app: FrontApp | None = None,
        frames_held: Callable[[], tuple[str, float] | None] | None = None,
        frame_ready: Callable[[Frame], bool] | None = None,
    ):
        self.provider = provider
        # (reason, brain time the hold was reported) while the client holds
        # screen frames, else None (server/session.py). No turn plans on, and
        # no done is judged from, a frame that arrived before the hold.
        self.frames_held = frames_held
        self._verify_held: str | None = None  # why the last done check was not judged
        self.frame_ready = frame_ready
        # Reads and activates the frontmost app (act/focus.py); the CLI sets
        # it in live mode. None: keyboard lines are never refocused.
        self.front_app = front_app
        # Issue #236. When a terminal confirmation opens, the app in front
        # (the target) is recorded; when it closes, the app the user answered
        # in. An approved click after it records the app it brought forward
        # (`_retarget`). Until a keyboard line has been refocused,
        # `_refocus_due` is set.
        self._refocus_due = False
        self._refocus_target: int | None = None
        # Public #3172: the recorded target was a short-lived surface
        # (`FrontApp.transient_front`: "search", "menu", "popup"), else None.
        self._target_kind: str | None = None
        self._answered_in: int | None = None
        # The target this line was refocused to; re-read right before the send.
        self._send_to: int | None = None
        # Public #3172: the window the last approved left click landed on,
        # kept while every line since stayed in it (planned_window.py), and
        # what the last prompt bound its line to (None: the prompt's own
        # record, as before). `_send_to_win`: the window a bound refocus
        # brought back, re-read right before the send.
        self._planned = PlannedWindow()
        self._bound: Binding | None = None
        self._send_to_win: Window | None = None
        # The user types the answer at an interactive terminal, so the app
        # answered in is the terminal. A piped answer never binds a line.
        self._answers_at_terminal: Callable[[], bool] = _stdin_is_terminal
        # #870: the app the task was working in, the owner of the window the
        # last approved left click landed on. None (unknown) before any click,
        # after a click on no app window (the taskbar, the desktop) and after
        # any line that may have brought another app forward. `_off_task`: the
        # last prompt of an unbound keyboard line opened with another app in
        # front; that line is refused (`_refocus`). `_task_win` is that window
        # (its pid is the task app). A Store app's window is a frame of one
        # host process every Store app shares (`WINDOWS_FRAME_HOSTS`): there
        # the task app is the frame window itself, compared by window, and
        # `_unbound_win` is the frame the refocus brings back.
        self._task_win: Window | None = None
        self._unbound_win: Window | None = None
        self._off_task = False
        # An approved click left the app the user answered in (the terminal)
        # in front for the whole retarget wait: the app it brings, if any,
        # is not known yet. The next keyboard line adopts an app that is
        # neither the old target nor the terminal, else it is refused.
        self._target_pending = False
        # The user's per-app notes (app_notes.AppNotes); None = none sent.
        self.app_notes = app_notes
        # Pointer lane for `point "..."` lines; None = not available here.
        self.pointer = pointer
        # Accessibility element tables from the client (elements.ElementStore);
        # None = no tables here, coordinates only.
        self.elements = elements
        self.table = None  # the table shown to the model this turn
        # The user's own spoken command at their pointer runs (Instant,
        # SessionBrain.raw with untasked=False): the user chose the point,
        # so the whole-screen unnamed point floor (UNNAMED_POINT) does not ask.
        self._user_pointed = False
        # Where the pointer and keyboard focus will be once the lines assessed
        # so far have run (safety gate targets, `_plan`), and where the
        # held mouse button went down.
        self._pointer_at: tuple[int, int] | None = None
        self._focus: dict | None = None  # planned keyboard focus, None = unknown
        # When a line last planned focus (monotonic): an app that came to the
        # front since makes that plan unknown (`_focus_unknown_after_switch`).
        self._focus_planned_t = 0.0
        # The text input a run of editing keys (gate.edits_in_place: Backspace,
        # arrows, select all) started in, for the Delete floor only: a key
        # line sets _focus to unknown, so a second Backspace would ask. The
        # Return and Space floors never read it.
        self._edit_focus: list[dict] | None = None
        self._client_stale = False  # a line planned this turn moves focus: the client's report is old
        self._planned_held: set[str] = set()  # keys held once the planned lines have run
        # Bundle id of the app in front when the turn began, until a planned
        # line may bring another forward (`_plan`); None = unknown.
        self._plan_app: str | None = None
        self._hold_points: dict[int, tuple[int, int] | None] = {}  # id(hold mouse line) -> where it presses
        self._held_at: tuple[int, int] | None = None  # where the held mouse button went down
        self._focus_moved_t = 0.0  # monotonic time the last focus-moving line ran
        self._plan_app_lost = False  # a line planned this turn may send keys elsewhere (_plan)
        # The frame this turn's element table should be for (_table_blind).
        self._table_for: int | None = None
        # A client refused typing into a password field the brain could not
        # name: Space and Return there ask until a line moves focus away.
        self._secure_focus = False
        self._releasing = False  # letting go of a held mouse button as a run ends: the stop checks let it through
        self._moving_back = False  # the let-go move back is out and has not finished
        self.decider = decider
        self.ring = ring
        self.space = coordinate_space(provider, (config or BrainConfig()).coordinate_space)
        self.executor = executor
        self.gate = gate
        self.clock = clock
        self.telemetry = telemetry
        self.tasks = tasks or TaskStore()
        self.note_task_id: int | None = None  # the CLI shares its database with other processes
        self.killswitch = killswitch or executor.killswitch
        self.cfg = config or BrainConfig()
        self.print = printer or Printer(clock)
        self.cursor = cursor
        self.ax_chain = ax_chain
        self.user_idle = user_idle
        self.confirmed: list[str] = []
        # The planner's copy of an element line in `confirmed`, by index, with
        # the element it acted on (`_note_element`). Only the planner prompt
        # reads it: the safety checker's context keeps the bare lines.
        self._confirmed_named: dict[int, str] = {}
        self.feedback: list[str] = []
        self.transcript: list[str] = []
        self.hints: list[str] = []
        # Hints that go to the model but stay out of run logs (the user's memory).
        self.private_hints: list[str] = []
        self.timings: list[ActionTiming] = []
        self.extra_images: list[Frame] = []
        self._inspect_source: Frame | None = None
        self._retry_zoom: tuple[Frame, list[Frame]] | None = None
        self.interrupted = asyncio.Event()
        self._reading: asyncio.Timeout | None = None  # the wait for the model's next chunk
        # Why each pending interrupt was raised, in order: a user takeover, the
        # brain's own stale-plan replan (`_replan_watch`) and a line the client
        # rejected (server/dispatch.py) are recovered differently.
        self._interrupt_reasons: list[str] = []
        # A terminal confirmation is open, and when the last one opened and
        # closed (time.monotonic): see ANSWER_KEY and _answers_prompt.
        self._answering = False
        self._asked_t = float("inf")
        self._answered_t = float("-inf")
        # Issue #2997: mouse input while a prompt is open is held
        # here, not raised, until the prompt closes. Pointer moves and ONE
        # click are excused only if that click brought the app the user then
        # answered in (the terminal) to the front; anything else is raised
        # as a takeover when the prompt closes, or at once (a second click,
        # a scroll, a drag).
        self._prompt_mouse: list[str] = []
        self._prompt_click: asyncio.Future | None = None
        self._prompt_clicked = False  # this prompt's first click was held
        self._prompt_click_excused = False
        # Public #3172: the target recorded when the prompt whose click was
        # excused opened; checked before the approved line runs.
        self._focus_click_target: int | None = None
        # User takeovers that were not ignored: the CLI stops a type line
        # when this changes while it types (Executor.user_event_count).
        self.takeovers = 0
        self.task_from_partial = False
        self._done_summary: str | None = None
        self._last_dispatch_t: float | None = None
        self._last_dispatch_client_t: float | None = None  # the client's own clock (ack `at`)
        self._last_posted_client_t: float | None = None  # same, for _last_mutating_cmd only
        self._last_mutating_cmd: Command | None = None
        self._changes_at_mutation: int | None = None  # the ring's change count before that command
        self._seq_at_mutation: int | None = None  # the ring's newest frame seq before that command
        self._watchers: list[asyncio.Task] = []  # app-response clocks, outlive their turn
        self._hold: asyncio.Event | None = None  # set = the next turn's commands may run
        self._turn_mutated = False
        self._model_failed = False  # the last turn ended because the model call failed
        self._turn_commands = 0  # command lines of the current turn handed to the dispatcher
        self._blip_sleep = asyncio.sleep  # the wait before asking a model again after a blip; tests replace it
        # Act or wait (brain/settle.py): who judges whether the screen is
        # ready after each step and for `wait MS` lines. LocalJudge by
        # default (no model call); settle.DecisionJudge(decider) asks the
        # decider instead. `other_acting`: True while the caller knows another
        # agent or model acts on this screen. A hook: nothing sets it yet (a
        # planner run holds the acting lock, so no other run acts meanwhile).
        self.wait_judge: settle.WaitJudge = settle.LocalJudge()
        self.other_acting: Callable[[], bool] = lambda: False
        self.last_wait: settle.StepWait | None = None  # how the last step's wait ended (logs, tests)
        self._step_start_t = float("-inf")  # when this turn (or command batch) began: its own lines count for `wait`
        # The lines still to run after the one dispatching now, when the whole
        # reply or batch is known; None while it is still streaming.
        self._lines_after: Callable[[], list[Command] | None] = lambda: None
        # What the act-or-wait questions asked with the overlapped step_done
        # said (_early_done): why the screen is not ready, or None.
        self._early_wait: str | None = None
        self._early_wait_frame: Frame | None = None
        self._early_answers: list = []
        self._decide_blip: float | None = None  # the last _decide failed with a blip: seconds before asking again
        self.last_point = None  # PointResult of the last `point` line
        self._inspected = False  # guide: this turn asked to inspect, so another turn follows
        self._showed = False  # guide: this turn had a line that was not refused
        self._refused_turn = False  # background: a global shortcut was refused, skip the rest of the turn
        # The client refused a line it may have half done (server/dispatch.py covered): its own
        # feedback says so, and REJECTED_FEEDBACK ("did not run") would say the opposite.
        self._refused_may_have_run = False
        # Mouse drawing this turn (commands.MAX_STROKES_PER_TURN, MAX_STROKE_POINTS):
        # strokes started, move points in the stroke held now, and whether a
        # line went past a limit (the rest of the turn is skipped).
        self._turn_strokes = 0
        self._stroke_points = 0
        self._stroke_capped = False
        self._opened: str | None = None  # name of the last `open "..."` that ran
        # Every input line this run sent to the executor, with its result:
        # whether a task only opened apps (Session.front_after_open_only).
        self.acted: list[tuple[Command, ExecResult]] = []
        # The client's observed.via for the last line in _last_mutating_cmd.
        self._last_mutating_via: str | None = None
        # The address of the last acting line, when it was an open of a URL,
        # and when it ran (OPEN_AGAIN_S); any other acting line clears it.
        self._last_open_url: tuple[str, float] | None = None
        self._open_again_skips = 0  # open-again skips this turn
        self._open_again_streak = 0  # turns in a row whose every action was an open-again skip
        self.said: list[str] = []  # say lines, in order (guide answers, follow-up context)
        # Verbs this turn ran (refused and denied lines included): a turn of
        # only say (and note/task) lines is a question to the user.
        self._turn_verbs: set[str] = set()
        self.draw_budget = draw.DrawBudget()
        # Repeated-step guard: the action lines of this turn and of the last
        # turn that acted, and how many turns in a row repeated them.
        self._turn_actions: list[str] = []
        self._prev_actions: list[str] = []
        self._repeat_streak = 0
        self._refused_streak = 0  # turns in a row that ran nothing because every line was refused
        # No-progress guard (STILL_TURNS_LIMIT): every line this turn
        # dispatched, the lines of the turn before, and the still turns in a row.
        self._turn_lines: list[str] = []
        self._turn_action_verbs: list[str] = []
        self._turn_wait_ms = 0
        self._prev_turn_lines: list[str] | None = None
        self._table0: dict[int, dict] | None = None
        self._still_streak = 0
        self.replans_skipped = 0  # stale-plan checks the element table answered without a frame upload
        # Areas (changed_rect) that changed on their own during this task, not
        # right after an action: a video, a ticker, an animated ad.
        self._changing_areas: list[list[int]] = []
        self._repeat_blocked: list[str] = []  # display lines for the stuck result
        # The same pointer action written again and again in one reply: the
        # line, copies run since the screen last changed, the ring's change
        # count and the time at that point, and the lines skipped this turn
        # (SAME_LINE_LIMIT).
        self._same_line: str | None = None
        self._same_count = 0
        self._same_changes: int | None = None
        self._same_since = 0.0
        self._same_skipped: list[str] = []
        self._repeat_tail: str | None = None  # the line the turn repeat guard skipped last, this turn
        self._prev_done = False  # the last turn that acted also wrote done (and was refused)
        self._turn_typed = False  # this turn has a type line among its actions (type, write, type #N)
        # The text of each type line this turn, and of the last turn that acted.
        self._turn_typed_texts: list[str] = []
        self._prev_typed_texts: list[str] = []
        self._repeat_reworded = False  # the streak was kept through a reworded copy that typed the same text
        self._turn_submits = False  # this turn's last typing was submitted with Return (an installer's "y")
        self._turn_launches = False  # this turn pressed the app search shortcut (Start, Spotlight, the launcher)
        self._retyped = False  # the last turn typed exactly what the turn before typed
        self._turn_no = 0
        # Sends that ran, as (turn, what): a later turn sends again only after
        # the user says yes, and so does the same send to the same target in
        # one turn (public #95). `what` is the line, where it landed and the
        # text typed before it.
        self._sent: list[tuple[int, tuple[str, str, str]]] = []
        self._typed = ""  # text typed since the last Return or send
        self._typed_since_click = ""  # text typed, outside a known search field, since the last click
        # The commits (`_task_commit`) the user allowed in this task at the
        # task-level confirmation; a new task asks again.
        self._commits_allowed: set[str] = set()
        # Keys go to what a shortcut may have opened: "app" (the app search),
        # "address" (a browser's address bar), "" (neither). Only a hint:
        # `_opener_seen` decides whether it is open.
        self._in_opener = ""
        # After a Start-key line on Windows: when it was sent (event-loop time)
        # and the ring's change count before it; the next key line waits for
        # Start (_hold_for_start). None: no hold.
        self._start_key: tuple[float, int] | None = None
        self._focus_at: dict[int, list[dict]] = {}  # what had focus when each streamed line was planned
        self._spoke = False  # a say or answer line ran in this run
        self._answered = False  # an answer line ran since the last refused draw-only done
        self._draw_refused = False  # a done after only drawings was refused in this run
        self._ran_action = False  # an action (click, type, press, ...) ran in this run
        self._drew = False  # a drawing (box, circle, ...) ran in this run
        # Where a say line's words go while the model still writes it (a
        # client that shows them as they stream: `say.partial`); None sends
        # the line only once it is complete. See _say_so_far.
        self.say_stream: SayStream | None = None

    # ------------------------------------------------------------------ utils
    def _log(self, type_: str, **fields) -> None:
        if self.telemetry:
            self.telemetry.event(type_, **fields)

    async def model_called(self, *, turn: int, timing, images: int) -> None:
        """One planner request is over (its lines dispatched). The server's
        brain reports it to an app that keeps an activity log; here, nothing."""

    def _answers_prompt(self, keycode: int | None, at: float) -> bool:
        """Was a key pressed at `at` (time.monotonic, on the monitor's
        thread) part of the answer to a terminal confirmation? The loop may
        handle the key's callback long after it was pressed (it is busy
        posting a typed chunk), so the window is judged by when the key was
        pressed, never by when the loop got to it."""
        if at < self._asked_t:
            # Pressed before the last prompt opened, even when the loop
            # handles it only while that prompt is open: a takeover.
            return False
        if self._answering:
            return True
        # Any key pressed while the prompt was open, or a Return or keypad
        # Enter that came up to ANSWER_GRACE_S after it closed (also one that
        # reads the same time as the close on a 15.6 ms Windows clock). Any
        # other key at or after the close is a takeover.
        return at < self._answered_t or (keycode in RETURN_KEYCODES and at - self._answered_t < ANSWER_GRACE_S)

    def interrupt(self, reason: str = "user input", keycode: int | None = None, at: float | None = None) -> None:
        """Called from the input monitor (on the loop) when the user takes
        over. `at`: time.monotonic when the key was pressed (None: now)."""
        if reason == ANSWER_KEY and self._answers_prompt(keycode, time.monotonic() if at is None else at):
            # The user is typing the answer to a terminal confirmation (y,
            # Return), or its Return arrived late: not a takeover. The kill
            # switch (Esc twice) and a mouse takeover still stop the line.
            self._log("interrupt_ignored", reason=reason)
            return
        if reason in PROMPT_MOUSE and self._holds_prompt_mouse(reason, time.monotonic() if at is None else at):
            return
        self._takeover(reason)

    def _holds_prompt_mouse(self, reason: str, at: float) -> bool:
        """Issue #2997: hold a pointer move or the first click made while the
        prompt is open (see `_settle_prompt_mouse`). False: raise it now."""
        if self.front_app is None or not (self._asked_t <= at and (self._answering or at < self._answered_t)):
            return False
        if not self._answering and not self._prompt_mouse:
            # Handled after the prompt closed and its held input was settled,
            # but made while it was open: a move is excused with the excused
            # click; a click is not.
            if self._prompt_click_excused and reason == "user mouse_move":
                self._log("interrupt_ignored", reason=reason, why="prompt_focus_click")
                return True
            return False
        # The prompt is open, or it closed and the held input is not settled
        # yet (a late-handled move joins it, a late-handled click does not).
        if reason == "user mouse_down":
            if self._prompt_click is not None or self._prompt_clicked:
                self._release_prompt_mouse()  # a second click: the user is acting, not answering
                return False
            if not self._answering:
                return False
            self._prompt_clicked = True
            self._prompt_click = asyncio.ensure_future(asyncio.to_thread(self._front_after_click))
        self._prompt_mouse.append(reason)
        return True

    def _front_after_click(self) -> int | None:
        """The app in front once the click took effect (it may take a moment)."""
        assert self.front_app is not None
        front = None
        for i in range(max(1, round(RETARGET_WAIT_S / RETARGET_POLL_S))):
            if i:
                time.sleep(RETARGET_POLL_S)
            front = self.front_app.front_pid()
            if front is not None and front != self._refocus_target:
                return front
        return front

    def _release_prompt_mouse(self) -> None:
        held, self._prompt_mouse = self._prompt_mouse, []
        if self._prompt_click is not None:
            self._prompt_click.cancel()
        self._prompt_click = None
        for reason in held:
            self._takeover(reason)

    async def _settle_prompt_mouse(self) -> None:
        """The prompt closed: excuse the held mouse input only if exactly one
        click was made, it brought the app the user answered in to the front,
        and that app is not the target recorded when the prompt opened."""
        self._prompt_click_excused = False
        if not self._prompt_mouse:
            self._prompt_clicked = False
            return
        click, self._prompt_click = self._prompt_click, None
        brought = None
        if click is not None:
            try:
                brought = await click
            except Exception:
                brought = None
        self._prompt_clicked = False
        if not self._prompt_mouse:
            return  # a second click handled while waiting raised it all
        target, answered_in = self._refocus_target, self._answered_in
        if click is not None and brought is not None and brought == answered_in and answered_in != target:
            held, self._prompt_mouse = self._prompt_mouse, []
            self._prompt_click_excused = True
            self._focus_click_target = target
            self._log("interrupt_ignored", reason="user mouse_down", why="prompt_focus_click", moves=len(held) - 1)
            return
        self._release_prompt_mouse()

    def _takeover(self, reason: str) -> None:
        if reason.startswith("user"):
            self.takeovers += 1
            # The user's own input may have moved where keys go: no planned
            # window is proven after it (public #3172).
            self._planned.drop()
            self._bound = None
            self._task_win = None
            if self._target_pending:
                # Issue #236: after the user takes over, the app a pending
                # click may bring is never adopted, and the old target is not
                # typed into either: no target until the next prompt records
                # one, so a keyboard line before it is refused (log only).
                self._target_pending = False
                self._refocus_target = None
                self._target_kind = None
                self._log("refocus", line="", result="pending_cleared", reason=reason)
        if not self.interrupted.is_set():
            self._interrupt_reasons = []  # a fresh interrupt: only its own reasons count
        self._interrupt_reasons.append(reason)
        del self._interrupt_reasons[:-8]  # only the reasons still pending are read
        self.interrupted.set()
        self._log("interrupt", reason=reason)

    def add_utterance(self, text: str) -> None:
        """Final transcript. If the task started from a partial, upgrade it.
        The user spoke (a correction, "no, the other one"): turns that
        changed nothing before it no longer count toward STILL_TURNS_LIMIT."""
        self.transcript.append(text)
        self._still_streak, self._prev_turn_lines = 0, None
        if self.task_from_partial and getattr(self, "task", None):
            self.task_from_partial = False
            if text.strip() != self.task.strip():
                self.feedback.append(f"The user finished speaking; full request: {text!r}")
                self.task = text

    def _cursor_px(self, frame: Frame) -> tuple[int, int] | None:
        if not self.cursor or frame.display is None:
            return None
        try:
            gx, gy = self.cursor()
        except Exception:
            return None
        return Mapping.for_frame(frame).to_shot(gx, gy)

    async def _decide(self, questions, *, text: str, images=()) -> list | None:
        self._decide_blip = None
        if self.decider is None:
            return None
        t0 = time.perf_counter()
        try:
            # asyncio.timeout, not wait_for: on Python 3.11 wait_for drops a
            # cancel that lands as the answer arrives (tests/test_no_wait_for.py).
            async with asyncio.timeout(DECIDE_TIMEOUT_S):
                answers = await self.decider.decide(questions, text=text, images=list(images))
        except Exception as exc:
            self._decide_blip = BLIP_WAIT_S if isinstance(exc, TimeoutError) else blip_delay(exc)
            # The provider's text can echo the request (a URL with a key, a
            # header): only the type and a scrubbed message are kept.
            self.print(f"decide {','.join(q.name for q in questions)} failed: {safe_error(exc, 160)}")
            self._log(
                "decision_error",
                questions=[q.name for q in questions],
                error_type=type(exc).__name__,
                error=safe_error(exc),
            )
            table_proof.decision_failed(self)
            return None
        ms = (time.perf_counter() - t0) * 1000
        self._log(
            "decision",
            backend=getattr(self.decider, "name", ""),
            ms=round(ms, 1),
            answers=[{k: v for k, v in a.__dict__.items() if v is not None} for a in answers],
        )
        return answers

    # --------------------------------------------------------------- grounding
    async def ground_target(self, utterance: str, frame: Frame) -> None:
        """Resolve 'this/that' to an AX element near the cursor via `target`."""
        if not DEICTIC.search(utterance) or not self.ax_chain or not self.cursor or frame.display is None:
            return
        try:
            gx, gy = self.cursor()
            chain = self.ax_chain(gx, gy)
        except Exception:
            return
        labels, seen = [], set()
        for el in chain:
            lbl = el.label()
            if lbl not in seen:
                seen.add(lbl)
                labels.append((lbl, el))
        if len(labels) < 2:
            if labels:
                self.hints.append(f"Element under the cursor: {labels[0][0]}")
            return
        answers = await self._decide(
            [dq.target([l for l, _ in labels])], text=f"User said: {utterance}", images=[frame]
        )
        if not answers or answers[0].choice is None:
            return
        el = dict(labels)[answers[0].choice]
        m = Mapping.for_frame(frame)
        center = m.to_shot(el.x + el.w / 2, el.y + el.h / 2) if el.w else None
        if center and self.space == NORM1000:
            center = (round(center[0] * 1000 / frame.width), round(center[1] * 1000 / frame.height))
        where = f" at {center[0]} {center[1]}" if center else ""
        self.hints.append(f"User most likely means: {answers[0].choice}{where}")
        self.print(f"target -> {answers[0].choice}{where}")

    # ---------------------------------------------------------------- dispatch
    def refuses(self, cmd: Command) -> bool:
        """Guide mode never acts: True for every line it does not allow.
        Background and Private Drive: True for system shortcuts (in Private
        Drive, screenshot chords too), alone or built with held keys, and the
        rest of their turn, but never for the move back and release that let
        go of held input. After a refusal skips the rest of a turn, a release
        line still runs: letting go of what is held always does (as
        `_stroke_limit`), so a `hold shift` before the refused line is not
        left down."""
        if self._refused_turn and not self.cfg.guide and self._lets_go(cmd):
            return False
        held = self.gate.held_keys()
        if (
            self.cfg.background
            and not self._releasing
            and (self._refused_turn or global_shortcut(cmd, self.cfg.platform, held=held))
        ):
            return True
        if (
            self.cfg.private_drive
            and not self._releasing
            and (self._refused_turn or private_drive_shortcut(cmd, self.cfg.platform, held=held))
        ):
            return True
        if not self.cfg.guide and not self._releasing and (self._refused_turn or self._type_too_long(cmd)):
            return True  # a type line too long for this backend, and the rest of its turn
        return self.cfg.guide and cmd.verb not in GUIDE_VERBS

    def _lets_go(self, cmd: Command) -> bool:
        """A release that lets go of something: any key, or the mouse while it is held."""
        if cmd.verb != "release":
            return False
        return cmd.args.get("key") != "mouse" or self._held_at is not None or self.gate.mouse_held()

    def _type_too_long(self, cmd: Command) -> str | None:
        """The refusal for a `type` line longer than the backend types in one
        line (Windows: `max_type_chars`, public #1260), else None. Refused here,
        not by the executor, so the run goes on and the model splits the text."""
        limit = getattr(getattr(self.executor, "backend", None), "max_type_chars", None)
        if cmd.verb != "type" or limit is None:
            return None
        return type_refusal(len(cmd.args.get("text", "")), limit)

    def _posted_nothing(self, cmd: Command, error: str) -> bool:
        """The executor refused `cmd` with `error` before posting any input,
        so the app surely did nothing with it. Without a client that says so
        (this base brain), never: a failed line may have run in part."""
        return False

    def _not_run(self, cmd: Command) -> None:
        """A line that did not run (refused, skipped, denied or failed) was
        planned at stream time as if it would: drop the focus it planned."""
        if moves_focus(cmd):
            self._focus = None
        if cmd.verb in MUTATING or cmd.verb in ("move", "release"):
            # Denied and skipped lines too: the task still meant to do them.
            self.acted.append((cmd, ExecResult(cmd, error="not run")))

    def _refuse(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> None:
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        if not self.cfg.guide:
            # Background: never a `done` from a turn whose plan could not run.
            if self._refused_turn:
                self.confirmed.append(f"{cmd.as_written} (skipped: an earlier line was refused)")
            else:
                self._refused_turn = True
                if (why := self._type_too_long(cmd)) is not None:
                    n = len(cmd.args.get("text", ""))
                    self.confirmed.append(f"type ({n} characters) (refused: too long for one type line)")
                    self.feedback.append(f"{why} The rest of that turn was skipped.")
                    self.print(f"  REFUSED type of {n} characters: too long for one type line")
                    self._log("type_too_long", chars=n)
                    self._finish_timing(timing)
                    return
                if self.cfg.private_drive:
                    self.confirmed.append(f"{cmd.as_written} (refused: private mode)")
                    if resolve_platform(self.cfg.platform) == "macos":
                        why = (
                            "in Private mode keys go only to the shared app, so system shortcuts (app search, "
                            "the app switcher) and screenshots do nothing"
                        )
                    else:
                        why = "in Private mode system shortcuts and screenshots are not sent"
                    self.feedback.append(
                        f"{cmd.as_written} refused: {why}. Work inside the shared app. "
                        "The rest of that turn was skipped."
                    )
                    self.print(f"  REFUSED {cmd.raw}: private mode")
                    self._log("private_refused", line=cmd.raw)
                    self._finish_timing(timing)
                    return
                self.confirmed.append(f"{cmd.as_written} (refused: background mode)")
                can_open = self.cfg.app_client and resolve_platform(self.cfg.platform) == "macos"
                how = (
                    'To launch or switch to an app write open "App Name".'
                    if can_open
                    else "Work inside the app you are given, or click inside one of its windows."
                )
                self.feedback.append(
                    f"{cmd.as_written} refused: in Background mode keys reach only the app in front, so system "
                    f"shortcuts (app search, the app switcher) do nothing. {how} The rest of that turn was skipped."
                )
                self.print(f"  REFUSED {cmd.raw}: background mode")
                self._log("background_refused", line=cmd.raw)
            self._finish_timing(timing)
            return
        self.confirmed.append(f"{cmd.as_written} (refused: guide mode never acts)")
        self.feedback.append(
            f"{cmd.as_written} refused: Guide mode never acts. Show it with point, circle or arrow "
            "and let the user do it."
        )
        self.print(f"  REFUSED {cmd.raw}: guide mode")
        self._log("guide_refused", line=cmd.raw)
        self._finish_timing(timing)

    def refuses_draw(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Check a draw line once (capability and limits). True: refused here,
        with feedback for the model; the run goes on (a drawing is not an action)."""
        if cmd.verb not in draw.ALL_DRAW_VERBS:
            return False
        timing.extra["draw_checked"] = True
        why = self._draw_refusal(cmd)
        if why is None:
            return False
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        self.confirmed.append(f"{cmd.as_written} (not drawn: {why})")
        self.feedback.append(f"{cmd.as_written} not drawn: {why}")
        self.print(f"  NOT DRAWN {cmd.raw}: {why}")
        self._log("draw_refused", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def skips_past_stroke_limit(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Count a line against this turn's mouse-drawing limits, once, in
        command order. True: it went past a limit, or an earlier line did, so
        it is skipped. A drawing is otherwise bounded only by the model's
        reply, and the prompt's limit is only text. Not a denial: the run goes
        on, and the model finishes the drawing on the next turn."""
        timing.extra["stroke_checked"] = True
        why = self._stroke_limit(cmd)
        if why is None:
            return False
        first = not self._stroke_capped
        self._stroke_capped = True
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._hold_points.pop(id(cmd), None)
            self._planned_held.discard("mouse")  # the button never goes down
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        timing.extra["stroke_limit"] = True
        self.confirmed.append(f"{cmd.as_written} (skipped: {why})")
        if first:
            self.feedback.append(
                f"{cmd.as_written} and the rest of that turn were skipped: {why}. One turn draws at most "
                f"{MAX_STROKES_PER_TURN} strokes and {MAX_STROKE_POINTS} move points in one stroke; "
                "look at the new screenshot and draw the rest now."
            )
            self.print(f"  SKIPPED {cmd.raw}: {why}")
            self._log("stroke_limit", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def _stroke_limit(self, cmd: Command) -> str | None:
        """Why a line may not run under this turn's drawing limits, or None.
        Counts strokes (`drag`, `hold mouse`) and moves while the button is
        held. Once a line went past, every later line of the turn is skipped,
        except a release: letting go of what is held always runs."""
        held = self._held_at is not None or self.gate.mouse_held()
        if self._stroke_capped:
            if cmd.verb == "release" and (cmd.args.get("key") != "mouse" or held):
                return None
            return "an earlier line went past the drawing limit"
        if cmd.verb == "drag" or (cmd.verb == "hold" and cmd.args.get("key") == "mouse"):
            if self._turn_strokes >= MAX_STROKES_PER_TURN:
                return f"more than {MAX_STROKES_PER_TURN} strokes in one turn"
            self._turn_strokes += 1
            if cmd.verb == "hold":
                self._stroke_points = 0
        elif cmd.verb == "move" and held:
            if self._stroke_points >= MAX_STROKE_POINTS:
                return f"more than {MAX_STROKE_POINTS} move points in one stroke"
            self._stroke_points += 1
        return None

    def _draw_refusal(self, cmd: Command) -> str | None:
        """Why a draw line may not go out (capability, limits), or None."""
        if not self.cfg.draw and not draw.is_legacy(cmd):
            return (
                "this client cannot draw that; use say, point, or plain circle, arrow and highlight "
                "lines without labels, ids or options"
            )
        return self.draw_budget.check(cmd, self.clock.now())

    def draw_event(self, kind: str, ids: list[str] | None = None, by: str = "user") -> None:
        """The client reported something about the drawings (`draw.event`)."""
        if kind == "cleared":
            self.draw_budget.cleared()
        elif kind == "dismissed":
            self.draw_budget.dismissed(ids or [])
        line = draw.feedback_line(kind, ids, by)
        # The same news twice tells the model nothing new (a drawing that
        # settled twice, a repeated pause): keep the first copy.
        if line not in self.feedback:
            self.feedback.append(line)

    def _hit(self, x: int, y: int) -> dict | None:
        """The smallest element of this turn's table under a point, or None."""
        return self._hit_in(self.table, x, y)

    @staticmethod
    def _hit_in(table: ElementTable | None, x: int, y: int) -> dict | None:
        """The smallest element of `table` in view under a point, or None."""
        if table is None:
            return None
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            # A row behind another app's window is not what a point there reaches.
            if not el.get("covered") and el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        return min(hits, key=lambda h: (h[0], h[1]))[2] if hits else None

    def _gate_hits(self, x: int, y: int) -> list[dict | None]:
        """What the gate judges a pixel line at a point by: the smallest
        element in view there (`_hit`, what the click lands on) and, when it
        differs, the smallest one counting those out of view (`offscreen`),
        which is the element main judged. The line asks if either would: a
        collapsed "Delete account" item over a visible "Save" still asks."""
        hit = self._hit(x, y)
        table = self.table
        if table is None or not table.offscreen:
            return [hit]
        hits = [
            (el["w"] * el["h"], i, el)
            for i, el in enumerate([*table.elements.values(), *table.offscreen])
            if not el.get("covered") and el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        pick = min(hits, key=lambda h: (h[0], h[1]))[2] if hits else None
        return [hit] if pick is None or pick is hit else [hit, pick]

    def _note_element(self, cmd: Command, status: str) -> None:
        """Add a line to `confirmed` as written, with its status. An element
        line also gets a planner copy that names its element
        (`press #5 on button "All Clear" (ok)`): the numbers belong to one
        turn's table and can name other elements in the next (Calculator
        renumbers its keys as digits are typed, public #2294), so a number
        alone made the model think it had pressed the wrong keys. The name is
        untrusted app text, quoted and capped as in the table; the safety
        checker never sees this copy."""
        self.confirmed.append(f"{cmd.as_written} ({status})")
        if what := element_text(cmd):
            self._confirmed_named[len(self.confirmed) - 1] = f"{cmd.as_written} on {what} ({status})"

    def _planner_history(self, last: int = 12) -> list[str]:
        """The last `confirmed` lines as the planner prompt shows them."""
        start = max(0, len(self.confirmed) - last)
        return [self._confirmed_named.get(i, c) for i, c in enumerate(self.confirmed[start:], start)]

    def _names_in_history(self, last: int = 12) -> bool:
        """Does that history name any element (app text the prompt marks as untrusted)?"""
        return any(i in self._confirmed_named for i in range(max(0, len(self.confirmed) - last), len(self.confirmed)))

    def _under(self, cmd: Command) -> str:
        """For a pixel click, the smallest element of this turn's table under
        the point (`button "Delete selected"`); "" when there is no table, no
        element there, or the command is not a click."""
        if cmd.verb not in ("click", "double") or "x" not in cmd.args:
            return ""
        el = self._hit(cmd.args["x"], cmd.args["y"])
        return element_describe(el) if el else ""

    def client_focus(self) -> dict | None:
        """The element with keyboard focus as the client last reported it
        (client.state `ax_focus`), as an element dict; None here."""
        return None

    def _note_focus_moved(self) -> None:
        """A line that may have moved keyboard focus just ran: older focus
        reports from the client no longer count."""
        self._focus_moved_t = time.monotonic()

    def focus_due(self) -> bool:
        """A focus report for the last line that ran is on its way and none
        counts yet (SessionBrain); here there are no client reports."""
        return False

    async def await_focus(self) -> None:
        """Wait briefly for a focus report that is due (SessionBrain)."""
        return None

    def needs_focus(self, cmd: Command) -> bool:
        """The gate reads keyboard focus for this line (_plan's focus
        targets): Space or Return (or a chord that submits like it, as
        Control+M does), a typed space or line break, a paste."""
        v, a = cmd.verb, cmd.args
        held = self._planned_held
        if v == "press":
            keys = set(a["keys"])
            return bool(keys & FOCUS_KEYS) or pastes(keys) or presses_return(cmd, held)
        if v == "hold":
            return a.get("key") in FOCUS_KEYS or presses_return(cmd, held)
        return v in ("type", "el_type") and any(c in a["text"] for c in " \n\r")

    def _focused(self) -> list[dict]:
        """What Space or Return would press: the brain's planned focus and,
        unless a line planned since may have moved focus, the client's report
        when it is newer than the last line that did. Both are checked: a
        fresh report of button "Delete selected" asks even when an earlier
        turn planned focus on a text field. [] when neither can be named
        (the gate then asks), and after another app came to the front until
        a report of it counts: the planned focus was in the app before."""
        if self._focus_unknown_after_switch():
            return []
        out = [self._focus] if self._focus is not None else []
        if not self._client_stale and (f := self.client_focus()):
            out.append(f)
        return out

    def _focus_unknown_after_switch(self) -> bool:
        """Another app came to the front after a line last planned focus, and
        no report of the app in front counts yet (SessionBrain)."""
        return False

    def _report_element(self) -> dict | None:
        """The client's last focus report as an element, fresh or not
        (SessionBrain): what a one-word secret check still reads when the
        report is held back after a switch."""
        return None

    def _plan(self, cmd: Command) -> dict:
        """What the safety gate needs about where a line lands, as
        `gate.assess` keywords. Call once per command in command order: it
        also advances the planned pointer, keyboard focus and held keys,
        which streamed lines are assessed against before the earlier lines
        have run.

        targets:
        - click / double: the element under the point; drag: under the drop.
        - hold mouse / release mouse: the element under the pointer (the last
          point a line moved it to), since a button fires where it is
          released.
        - press or hold of Space or Return, and typing a space or line break:
          the focused element (`_focused`).
        held: keys a `hold` line before this one keeps down, so `hold cmd`
        then `press return` is checked as Cmd+Return.
        focus: for a press or key hold, the focused element(s) as planned
        before the line (`_focused`), for the Delete floor.
        app: the bundle id of the app keys went to when the turn began
        (`_plan_app`, read by `front_bundle()`), until a line planned before
        this one may have sent keys elsewhere (`keeps_app`); then None for the
        rest of the turn."""
        v, a = cmd.verb, cmd.args
        held = frozenset(self._planned_held)
        if self._plan_app is None and not self._plan_app_lost:
            # No report named the app keys go to when the turn began (it came
            # just after): one read since names it under the same rule.
            self._plan_app = self.plan_app_now()
        switched = self._focus_unknown_after_switch()
        if switched:
            # Another app came to the front by no line of the brain's: the
            # app the turn began in may no longer get the keys. Unknown for
            # the rest of the turn, which every check reads as stricter.
            self._plan_app = None
            self._plan_app_lost = True
        app, focus_before = self._plan_app, self._focus
        # The gate also reads the names of what is scrolled out of view
        # (`offscreen`): "Card number" up the page makes "Expiry date" ask.
        screen = [*self.table.elements.values(), *self.table.offscreen] if self.table is not None else []
        out: list[dict | None] = []
        focus_key = (
            (v == "press" and bool(set(a["keys"]) & FOCUS_KEYS))
            or (v == "hold" and a.get("key") in FOCUS_KEYS)
            or presses_return(cmd, held)  # Control+M, J or O submit like Return
        )
        if v in ("press", "hold", "type", "el_type"):
            self._focus_at[id(cmd)] = self._focused()
        if v in ("click", "double") and "x" in a:
            out += self._gate_hits(a["x"], a["y"])
        elif v == "drag":
            out += self._gate_hits(a["x2"], a["y2"])
        elif (
            v in ("hold", "release")
            and (a.get("key") == "mouse" or (a.get("key") == "all" and "mouse" in self._planned_held))
            and self._pointer_at is not None
        ):
            out += self._gate_hits(*self._pointer_at)
        elif focus_key or (v == "type" and any(c in a["text"] for c in " \n\r")):
            out += self._focused()
        elif v == "type" or (v == "press" and pastes(set(a["keys"]))):
            # One word typed into a password, sign-in, signature or card
            # field always asks (SafetyGate.always_ask), so that field is
            # the target even without a space to press anything. A paste
            # (cmd+v, control+v) puts text there the same way.
            focused = self._focused()
            # Held back after a switch: the planned focus and the report still
            # count here, as before, so a one-word secret never asks less.
            secret = focused or ([self._focus, self._report_element()] if switched else [])
            out += [f for f in secret if f and always_ask_target(f, screen, weak=True)]
            if not focused:
                # Focus unknown: the paste or the typed word may land in any
                # card or password field on the screen (typed: public #3208).
                out += [e for e in screen if text_field(e) and always_ask_target(e, screen, weak=True)]
        if v in ("type", "el_type") and any(c in a["text"] for c in " \n\r") and not self._client_stale:
            # The client says a button has focus (a dialog's default button):
            # a typed space or line break reaches it, also when the line names
            # a field (an older client types through keys into whatever has focus).
            f = self.client_focus()
            # Held back after a switch: the raw report still counts for the
            # button check, as before, so a spaced line never asks less. It
            # never earns the text-area mark below.
            raw = None if f or not switched else self._report_element()
            if (b := f or raw) and focused_button([b]):
                out.append({**b, REPORTED_FOCUS: True})
            elif f and has_line_break(a["text"]):
                # Marked as the fresh report: the gate lets typed line breaks
                # into a document's text area only on that (_inserts_lines).
                out = [t for t in out if t != f] + [{**f, REPORTED_FOCUS: True}]
        targets = [e for e in out if e]
        blind = ""
        if self.reads_tables():
            # This session reads the screen: a read that failed is no reason
            # to act (SafetyGate.assess `blind`).
            if v in ("click", "double", "drag") or (v in ("hold", "release") and a.get("key") in ("mouse", "all")):
                blind = self._table_blind()
            elif (focus_key or (v == "type" and any(c in a["text"] for c in " \n\r"))) and not targets:
                blind = "the focused element is unknown"  # as the gate words it
            elif v == "type" and not self._focus_at.get(id(cmd)):
                # One word typed where nothing is known to have focus, on a
                # frame whose table could not be read, may go into a password
                # or card field nobody saw (public #3208).
                blind = self._table_blind()
        if not blind and self.cfg.whole_screen and not self._user_pointed:
            blind = self._unnamed_point(cmd)
        # What the client's newest table has at the point, when it was read
        # for a later frame (`_late_name`): the gate judges the line by it
        # too, so a control that appeared there since the turn's table asks
        # by its own name. Only added: the turn's targets still count.
        gate_targets = list(targets)
        if self.cfg.whole_screen and (late := self._late_hit(cmd)) is not None and late not in gate_targets:
            gate_targets.append(late)
        # Planned state after this line.
        if v in ("move", "click", "double", "scroll") and "x" in a:
            self._pointer_at = (a["x"], a["y"])
        elif v == "drag":
            self._pointer_at = (a["x2"], a["y2"])
        if v == "hold" and a.get("key") == "mouse":
            self._hold_points[id(cmd)] = self._pointer_at
            self._planned_held.add("mouse")
        elif v == "hold":
            self._planned_held.add(a["key"])
        elif v == "release" and a.get("key") == "all":
            self._planned_held.clear()
        elif v == "release":
            self._planned_held.discard(a["key"])
        if moves_focus(cmd):
            self._client_stale = True
            self._focus_planned_t = time.monotonic()
            if v in ("el_type", "type") and leaves_field_at(a["text"]) >= 0:
                # A typed Tab, backtab or Escape (any control character but a
                # line break) can move focus to a control the brain cannot
                # name: the next Space, Return or spaced text asks.
                self._focus = None
            elif v in ("el_focus", "el_type"):
                self._focus = a.get("element")
            elif v == "type":
                if has_line_break(a["text"]) and self._focus is not None and is_search_field(self._focus):
                    self._focus = None  # Return in a search field opens what it found
            elif v in ("el_press", "click", "double") or focus_key:
                # A text field keeps focus once clicked; a button may open a
                # dialog whose default button takes it. Return in a search
                # field opens what it found (a chat, whose message field then
                # has focus): focus is unknown after it.
                el = a.get("element") if v == "el_press" else (targets[0] if targets else None)
                keys = set(a["keys"]) if v == "press" else {a.get("key")} if v == "hold" else set()
                searched = bool(keys & RETURN_KEYS) and el is not None and is_search_field(el)
                self._focus = el if el and el.get("role") in TEXT_ROLES and not searched else None
            else:
                self._focus = None
        if v in ("click", "double"):
            hit = targets[0] if targets else None
        elif v in ("move", "scroll") and "x" in a:
            hit = self._hit(a["x"], a["y"])
        else:
            hit = None
        if not keeps_app(cmd, hit, focus_before, held, self.clicks_keep_app()):
            self._plan_app = None
            self._plan_app_lost = True  # keys may go elsewhere: no later report names it this turn
        # A key line's focus as planned before it (a Delete outside a text
        # input asks: gate.deletes_selection). Not a target: the risk
        # question and the name floor stay as they were. When neither the
        # brain nor the client can name it, the text input a run of editing
        # keys is still in counts (`_edit_focus`); any other line ends the run.
        focus: list[dict] = []
        if v in ("press", "hold"):
            # After a switch the editing run's field was in the app before.
            focus = self._focus_at.get(id(cmd)) or ([] if switched else list(self._edit_focus or []))
            keys = {_unside(k) for k in (a["keys"] if v == "press" else [a.get("key", "")])} | set(held)
            in_field = bool(focus) and all(text_input(e) for e in focus)
            self._edit_focus = focus if in_field and edits_in_place(keys - {"mouse"}) else None
        else:
            self._edit_focus = None
        # The user's own request, never screen or planner text: only it can
        # let a lock, sleep, log out, restart, shut down or force quit ask
        # instead of being refused (gate.system_check).
        request = getattr(self, "task", "") or ""
        return {
            "targets": gate_targets,
            "held": held,
            "app": app,
            "screen": screen,
            "blind": blind,
            "focus": focus,
            "request": request,
        }

    def _secure_focus_asks(self, cmd: Command, v: Verdict) -> Verdict:
        """Space or Return into a password field the client found (it
        refused typing there) asks, whatever the confirmations setting."""
        if self._secure_focus and v.action != "deny" and presses_focus(cmd):
            if command_element(cmd) is None:
                why = SECURE_FOCUS_REASON
                if v.force:
                    # It asks anyway (a terminal, unknown focus): the
                    # password field is the stronger reason, named first.
                    if v.reason.startswith("always asks: credentials"):
                        return v
                    return replace(v, action="confirm", reason=f"{why}; {v.reason}")
                return Verdict("confirm", why, v.risk, v.decision_ms, v.backend, force=True)
        return v

    def reads_tables(self) -> bool:
        """This session reads element tables from the client (it has sent
        one), so a frame without one is a failed read."""
        # A store that does not count its tables reads them (fail closed).
        return self.elements is not None and getattr(self.elements, "received", 1) > 0

    def _unnamed_point(self, cmd: Command) -> str:
        """UNNAMED_POINT when `cmd` fires at a point (a click, double or
        right click, a drag's drop, a mouse release, also `release all` with
        the mouse held) where no element of this turn's table in view has a
        name of its own; else "". Reads the planned pointer and held keys as
        they are before this line (call it from `_plan` before they move).
        With no table (the whole screen shared, no app table) every such
        point is unnamed.

        A label's value can name the point (`_value_name`). So can the
        client's newest table when it was read for a later frame
        (`_late_name`): a turn's table read while the app was still redrawing
        after the last click (System Settings rebuilding its sidebar, a sheet
        still opening) can miss the row or button the planner then clicks."""
        point = self._fires_at(cmd)
        if point is None:
            return "" if cmd.verb != "release" or not self._releases_mouse(cmd) else UNNAMED_POINT
        hit = self._hit(*point)
        if hit is not None and (element_name(hit) or self._value_name(cmd, hit, point, self.table)):
            return ""
        if self._late_name(cmd, point):
            return ""
        return UNNAMED_POINT

    def _releases_mouse(self, cmd: Command) -> bool:
        a = cmd.args
        return a.get("key") == "mouse" or (a.get("key") == "all" and "mouse" in self._planned_held)

    def _fires_at(self, cmd: Command) -> tuple[int, int] | None:
        """Where a pixel line fires (a click's point, a drag's drop, the
        planned pointer for a mouse release), or None: no such line, or a
        release whose point is unknown."""
        v, a = cmd.verb, cmd.args
        if v in ("click", "double") and "x" in a:
            return (a["x"], a["y"])
        if v == "drag":
            return (a["x2"], a["y2"])
        if v == "release" and self._releases_mouse(cmd):
            return self._pointer_at
        return None

    def _newer_table(self) -> ElementTable | None:
        """The client's newest table when it is not this turn's and was read
        for a later frame of the same size, else None."""
        turn = self.table
        newest = getattr(self.elements, "latest", None) if self.elements is not None else None
        if turn is None or newest is None or newest is turn or not newest.fits(turn.width, turn.height):
            return None
        return newest if newest.frame_seq > turn.frame_seq else None

    def _late_hit(self, cmd: Command) -> dict | None:
        """What the newest table (`_newer_table`) has where `cmd` fires, or None."""
        newer = self._newer_table()
        point = self._fires_at(cmd)
        return self._hit_in(newer, *point) if newer is not None and point is not None else None

    def _late_name(self, cmd: Command, point: tuple[int, int]) -> str:
        """The name the newest table (`_newer_table`) gives the point, or "":
        its element's own name, or its value as `_value_name` reads it, and
        either must clear the same floors a value does (`_clears`), so a late
        Delete, Allow or Sign in never ends the ask. The gate also judges the
        line by that element (`_plan` adds it to the targets)."""
        newer = self._newer_table()
        el = self._hit_in(newer, *point) if newer is not None else None
        if el is None:
            return ""
        own = element_name(el)
        if not own:
            return self._value_name(cmd, el, point, newer)
        names = element_names(el)
        return own if self._clears(cmd, el, el, names, point, newer) else ""

    def _value_name(self, cmd: Command, hit: dict, point: tuple[int, int], table: ElementTable | None) -> str:
        """The value that names `hit` at `point` in `table` for
        `_unnamed_point`, or "". Only a label or name field
        (VALUE_NAMED_ROLES) with no name of its own, a single short line,
        never a password field, and only when it clears the floors
        (`_clears`). The gate still judges the line by the element as the
        table lists it: this only ends the unnamed-point ask."""
        value = hit.get("value")
        if hit.get("role") not in VALUE_NAMED_ROLES or secure_field(hit) or not isinstance(value, str):
            return ""
        if "\n" in value or "\r" in value or not value.strip() or len(value.strip()) > VALUE_NAME_CHARS:
            return ""
        value = value.strip()
        return value if self._clears(cmd, hit, {**hit, "title": value}, [value], point, table) else ""

    def _clears(
        self, cmd: Command, own: dict, named: dict, names: list[str], point: tuple[int, int], table: ElementTable | None
    ) -> bool:
        """`named` (an element with its name, a value given as its title)
        names the point only when the name floors pass on it
        (`SafetyGate.floor`, `always_ask_target`), and its names, the dialog
        around it and every element in view around the point clear a
        stricter word list (VALUE_COMMITS), money (VALUE_MONEY) and the floors
        (a label inside a Delete button). A button that backs out (Cancel,
        No, Not now) is not held to its dialog's words, as in the gate's
        floor. Never in a system prompt or a privacy pane, where a label may
        grant access. `own` is the element as its table lists it."""
        task = getattr(self, "task", "") or ""
        screen = [*table.elements.values()] if table is not None else []

        def clear(text: object) -> bool:
            if not isinstance(text, str) or not text.strip():
                return True
            t = text.strip()
            return not (
                risky(t)
                or VALUE_COMMITS.search(t)
                or VALUE_MONEY.search(t)
                or perm.privacy_pane(t)
                or always_ask_target({"role": "AXButton", "title": t}, (), task, weak=True)
            )

        if SafetyGate.floor(cmd, "", [named]) or always_ask_target(named, screen, task, weak=True):
            return False
        if not all(clear(n) for n in names):
            return False
        backs_out = bool(BACKS_OUT.match(element_name(named)))
        around = ("value", "ancestor") if backs_out else ("value", "dialog", "layer", "context", "ancestor")
        if not all(clear(named.get(k)) for k in around):
            return False
        x, y = point
        for el in screen:
            if (
                el is own
                or el.get("covered")
                or not (el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"])
            ):
                continue
            if not all(clear(t) for t in [*element_names(el), el.get("value"), el.get("dialog")]):
                return False
        listed = table.app if table is not None else None
        target = getattr(self.gate, "target_app", lambda: None)()
        hosts = host_names(listed, self.frontmost_app(), self.notes_app(), self._plan_app, target)
        if hosts & perm.PROMPT_APPS:
            return False
        if hosts & perm.SETTINGS_APPS:
            texts = [t for e in screen for t in [*element_names(e), e.get("value")] if isinstance(t, str)]
            if any(perm.privacy_pane(t) for t in texts):
                return False
        return True

    def _table_blind(self) -> str:
        """Why this turn's table cannot name what a pixel line lands on, or
        "": none fits the frame, or it was read for an older frame."""
        if self.table is None:
            return "the element table for this frame could not be read"
        if self._table_for is not None and self.table.frame_seq < self._table_for:
            return "the element table is older than the frame, so what the line lands on is unknown"
        return ""

    async def _let_go_before_exit(self, why: str) -> None:
        """A run is ending (done, early done, max turns, timeout, an
        interrupt, an error or a cancel) with the mouse button still down.
        Letting go where the pointer is would fire the control under it: move
        back to where the button went down and let go there first, even after
        a stop. Best effort: if the move does not run, the button stays down."""
        if self._held_at is None:
            return
        frame = self.ring.newest()
        release = parse_line("release mouse")
        if frame is None or not isinstance(release, Command):
            return
        now = self.clock.now()
        timing = ActionTiming(0, 0, f"release mouse  [{why}]", frame.t, now, now, now, now)
        self._releasing = True
        try:
            await self._release_where_pressed(release, timing, frame)
        finally:
            self._releasing = False

    async def _let_go_bounded(self, why: str) -> None:
        """`_let_go_before_exit` within LET_GO_TIMEOUT_S, for a run or a
        batch that is ending on an error, a cancel or a closed connection.
        When the move back stalls (a slow client), the release still goes
        out after it: the client runs lines in order, so it lets go where the
        move left the pointer, not over the control the drag ended on."""
        try:
            async with asyncio.timeout(LET_GO_TIMEOUT_S):
                await self._let_go_before_exit(why)
        except BaseException:
            pass  # best effort; held input is released after this either way
        if self._moving_back:
            self._moving_back = False
            try:
                async with asyncio.timeout(1):
                    await self._release_after_stalled_move()
            except BaseException:
                pass

    async def _release_after_stalled_move(self) -> None:
        """Send `release mouse` without waiting for it to run. Commands run
        in this process here, so a move back cannot stall: nothing to do."""

    async def _release_held_keys(self, timing: ActionTiming, frame: Frame) -> None:
        """Release keyboard keys the agent holds after a refused shortcut ends
        the turn, so a split `hold cmd` + refused `press space` never leaves a
        modifier stuck down on the next turn. A held mouse button is left alone
        here (letting go blindly could click whatever is under the pointer)."""
        keys = sorted(self.gate.held - {"mouse"})
        if not keys:
            return
        self._releasing = True
        try:
            for key in keys:
                rel = parse_line(f"release {key}")
                if not isinstance(rel, Command):
                    continue
                done = asyncio.get_running_loop().create_future()
                done.set_result(Verdict("allow", "release held key after refused shortcut"))
                now = self.clock.now()
                t = ActionTiming(
                    timing.turn, timing.index, f"{rel.raw}  [refused shortcut]", timing.frame_t, now, now, now, now
                )
                await self._dispatch(rel, t, frame, done)
                self._planned_held.discard(key)
        finally:
            self._releasing = False

    async def _release_where_pressed(self, release: Command, timing: ActionTiming, frame: Frame) -> None:
        """A refused `release mouse` still leaves the button down, and letting
        go where the pointer is (Stop and Esc twice release every held
        button) would fire the control under it. Move back to where the
        button went down and let go there, only once the move ran: dragging
        off a control before letting go cancels it. Both lines skip the gate:
        they undo a press the gate allowed."""
        at, self._held_at = self._held_at, None
        if at is None:
            return
        back = parse_line(f"move {at[0]} {at[1]}", width=frame.width, height=frame.height)
        if not isinstance(back, Command):
            return
        self._pointer_at = at
        for c in (back, release):
            done = asyncio.get_running_loop().create_future()
            done.set_result(Verdict("allow", "release where pressed (the release was refused)"))
            now = self.clock.now()
            t = ActionTiming(
                timing.turn, timing.index, f"{c.raw}  [release where pressed]", timing.frame_t, now, now, now, now
            )
            self._moving_back = c is back  # stays set if the move stalls and is cancelled
            await self._dispatch(c, t, frame, done)
            self._moving_back = False
            ran = (
                self.timings
                and self.timings[-1] is t
                and t.extra.get("verdict") == "allow"
                and not t.extra.get("error")
            )
            if not ran:
                # Not let go here, where the drag got to: releasing held
                # input (the executor, or the client's own stop) takes the
                # button back to where it went down first.
                self.print(f"  {c.raw} did not run: held input is let go where the button went down")
                return

    def _snap(self, cmd: Command) -> Command:
        """`point X Y` on an element of this turn's table becomes `point #N`:
        the client then flies to the element's exact frame (re-read when it
        runs) instead of the model's pixel guess. The smallest element under
        the point wins; with none, the pixel point stays."""
        table = self.table
        if table is None or cmd.verb != "point_at":
            return cmd
        x, y = cmd.args["x"], cmd.args["y"]
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            # A row behind another app's window is not what a point there reaches.
            if not el.get("covered") and el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        if not hits:
            return cmd
        _, n, el = min(hits, key=lambda h: (h[0], h[1]))
        label = cmd.args.get("label") or element_name(el)[:MAX_LABEL_CHARS]
        line = f"point #{n}" + (f" {quote(cmd.args['label'])}" if cmd.args.get("label") else "")
        return Command(
            "el_point",
            {"el": n, "element": el, "table": table.table, "label": label},
            line,
            cmd.index,
            source=cmd.as_written,
        )

    def _stopping(self) -> bool:
        """The kill switch or an interrupt is set, outside the move back and
        release that let go of a held mouse button (those run after a stop)."""
        return (self.killswitch.stopped or self.interrupted.is_set()) and not self._releasing

    async def _start_retry(self, cmd: Command, frame: Frame) -> None:
        """Prepare a fresh wire attempt before retrying a refused command."""

    def _restore_gate(self, held: set[str], typed_state: tuple[str, bool]) -> None:
        """Undo finalize's held-key and typed-line tracking for a line that never ran."""
        if held != self.gate.held:
            self.gate.held.clear()
            self.gate.held.update(held)
        if hasattr(self.gate, "typed_line"):
            self.gate.typed_line, self.gate.typed_overflow = typed_state

    def _skip_stopped(
        self,
        cmd: Command,
        timing: ActionTiming,
        held: set[str] | None = None,
        typed_state: tuple[str, bool] | None = None,
    ) -> None:
        """The run stopped while this line waited for the gate (the decider,
        or the user's answer): it is not sent. Not a failure or a denial, so
        an interrupt stays an interrupt and does not become a stop. `held` is
        the gate's held keys before this line's finalize."""
        timing.dispatched_t = self.clock.now()
        timing.extra["skipped"] = "interrupted"
        if held is not None and held != self.gate.held:
            # finalize counted a hold (or a release) that never reached the OS.
            self.gate.held.clear()
            self.gate.held.update(held)
        if typed_state is not None and hasattr(self.gate, "typed_line"):
            self.gate.typed_line, self.gate.typed_overflow = typed_state
        if cmd.verb in MUTATING and self._turn_actions and self._turn_actions[-1] == cmd.as_written:
            self._turn_actions.pop()  # _repeats recorded a line that never ran
        if cmd.verb in draw.ALL_DRAW_VERBS:
            self.draw_budget.release(cmd)
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._planned_held.discard("mouse")  # the button never went down
        self._not_run(cmd)
        self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
        self.print(f"  SKIPPED {cmd.raw}: stopped before it was sent")
        self._log("stop_skipped", line=cmd.raw)
        self._finish_timing(timing)

    async def _finalize(self, cmd: Command, assessed: Verdict) -> Verdict:
        """gate.finalize. In the CLI the user answers a confirmation at the
        terminal, and the input monitor sees those keys: while the prompt is
        open they are the answer, not a takeover (`interrupt`)."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client:
            return await self.gate.finalize(cmd, assessed)

        async def answered(c: Command, v: Verdict) -> bool:
            ok = False
            try:
                ok = bool(await self._ask_terminal(confirm, c, v))
                return ok
            finally:
                # The run log says a confirmation was asked and how it was
                # answered (the e2e suite's "asked and stopped" check).
                self._log("confirm_asked", line=c.as_written, ok=ok)

        self.gate.confirm = answered
        try:
            return await self.gate.finalize(cmd, assessed)
        finally:
            self.gate.confirm = confirm

    async def _ask_terminal(self, confirm, c: Command, v: Verdict) -> bool:
        """One terminal confirmation (the gate's, or `_ask_to_adopt`'s). While
        it is open the keys the user types are the answer, not a takeover."""
        self._answering = True
        self._asked_t = time.monotonic()
        self._prompt_click_excused = False
        closed = False
        try:
            if self.front_app is not None:
                # Every prompt records the app in front again (an approved
                # click may have brought another app forward since the
                # last one), unless that is the app the user answered the
                # last prompt in: then the terminal is still in front and
                # the target recorded before stays. Not readable: no
                # target, and the next keyboard line is refused.
                front, kind = await asyncio.to_thread(self._read_front)
                if front is None or front != self._answered_in:
                    self._refocus_target = front
                    self._target_kind = kind
                    self._target_pending = False
                # Public #3172: the line may be bound to the window the last
                # click landed on instead (planned_window.py); unproven, the
                # record above stands.
                self._bound = None
                if front is not None and self._windows_on() and self._answers_at_terminal():
                    win = await asyncio.to_thread(self.front_app.front_window)  # type: ignore[attr-defined]
                    if win is not None and win[1] == front:
                        self._bound = self._planned.at_prompt(win, kind)
                if self._bound is not None and not self._bound.replaced:
                    # The yes is for that window: the prompt names it. A
                    # window that cannot be named is not bound (the record
                    # above stands, as before).
                    into = await asyncio.to_thread(self._window_label, self._bound.window)
                    if into is None:
                        self._bound = None
                        self._log("refocus", line=c.verb, result="bound_unnamed")
                    else:
                        v = replace(v, into=into)
                if self._bound is not None:
                    self._log("refocus", line=c.verb, result="bound", replaced=self._bound.replaced)
                # #870, an unbound keyboard line: its keys go to the app recorded
                # above (main's refocus). The prompt names that app and window,
                # and when it is not the app the task was working in, the line
                # is refused after the answer.
                self._off_task = False
                self._unbound_win = None
                if self._bound is None and sends_keys(c) and front is not None and front == self._refocus_target:
                    win = None
                    if self._windows_on():
                        win = await asyncio.to_thread(self.front_app.front_window)  # type: ignore[attr-defined]
                        if win is None or win[1] != front:
                            win = None
                    task = self._task_win
                    if task is not None:
                        if await asyncio.to_thread(self._frame_host, task[1]):
                            # A Store app: the frame clicked in, not any window
                            # of the host process all Store apps share.
                            self._off_task = win != task
                            if not self._off_task:
                                self._unbound_win = task
                        else:
                            self._off_task = front != task[1]
                        if self._off_task:
                            self._log("refocus", line=c.verb, result="off_task_at_prompt")
                    if win is not None:
                        into = await asyncio.to_thread(self._window_label, win)
                        if into is not None:
                            v = replace(v, into=into)
            ok = await confirm(c, v)
            closed = True
        finally:
            self._answering = False
            self._answered_t = time.monotonic()
            if self.front_app is not None:
                self._refocus_due = True
                self._answered_in = None
            if not closed:
                # Ctrl+C, EOF or a cancel: no answer, so held mouse input
                # (#2997) is a takeover.
                self._prompt_clicked = False
                self._release_prompt_mouse()
        if self.front_app is not None:
            self._answered_in = await asyncio.to_thread(self.front_app.front_pid)
        await self._settle_prompt_mouse()
        return ok

    def _front_kind(self) -> str | None:
        """Public #3172: the short-lived surface in front ("search", "menu",
        "popup"), else None. A reader without `transient_front`, or one that
        fails, reports none."""
        reader = getattr(self.front_app, "transient_front", None)
        if reader is None:
            return None
        try:
            kind = reader()
        except Exception:
            return None
        return kind if kind in TRANSIENT_KINDS else None

    def _read_front(self) -> tuple[int | None, str | None]:
        """The front app's pid and, when it is read, what kind of surface it shows."""
        assert self.front_app is not None
        front = self.front_app.front_pid()
        return front, (self._front_kind() if front is not None else None)

    async def _ask_to_adopt(self, cmd: Command, pid: int) -> str | None:
        """A click is pending and an app that is neither the old target nor
        the terminal is in front: it may be the app the click brought, or one
        that came forward on its own (a Gatekeeper or update dialog). Ask the
        user, through the terminal prompt, before typing into it. Returns None
        on a yes (the prompt re-recorded the target and the app answered in,
        as any prompt does), else the reason the line is refused: no terminal
        prompt here, an unreadable bundle id, a system agent on the floor list
        (`ADOPT_NEVER`, refused without asking), or a no."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client or self.front_app is None:
            return "adopt_cannot_ask"
        bundle = await asyncio.to_thread(self.front_app.bundle_id, pid)
        if bundle is None:
            return "adopt_bundle_unknown"
        if bundle.lower() in ADOPT_NEVER:
            self._log("refocus", line=cmd.verb, result="adopt_never", bundle=bundle)
            return "adopt_never"
        name = await asyncio.to_thread(self.front_app.app_name, pid) or bundle
        verdict = Verdict("confirm", reason=f'the click brought "{name}" ({bundle}) forward; type into it?')
        self._log("refocus", line=cmd.verb, result="adopt_ask", bundle=bundle)
        # The prompt records the app in front when it opens as the target, as
        # every prompt does. Only an explicit yes that still names this app
        # may keep it: on a no, a timeout, EOF, Ctrl+C, an exception, or a
        # yes after the app in front changed (`adopt_changed`), the target
        # is dropped. A refusal can become "skipped: interrupted" (mouse input
        # while answering) and the run goes on: the next keyboard line before
        # a new prompt must then be refused (`no_target`), never sent to it.
        adopted = False
        try:
            if not await self._ask_terminal(confirm, cmd, verdict):
                return "adopt_declined"
            target, answered_in = self._refocus_target, self._answered_in
            if self._target_pending or target != pid or answered_in is None or target == answered_in:
                return "adopt_changed"
            adopted = True
            return None
        finally:
            if not adopted:
                self._refocus_target = None
                self._target_kind = None
                self._target_pending = False
                self._bound = None
                self._log("refocus", line=cmd.verb, result="adopt_target_dropped")

    async def _refocus(self, cmd: Command) -> str | None:
        """Issue #236: before the first keyboard line after a terminal
        confirmation, bring the target app back to the front and check it is
        frontmost. Returns TARGET_NOT_IN_FRONT when it cannot (the line must
        not be sent), else None. Also refused: no target (the frontmost app
        could not be read) and a target that is the app the user answered in
        (the terminal was in front when the prompt opened), since typing
        there is what this guards against; the app the user answered in
        could not be read (the terminal check cannot be made); a third app
        in front, neither the target nor the app the user answered in, when
        no click is pending (a dialog that came forward on its own), or
        unreadable. With a pending target (`_retarget`: a click left the
        terminal in front): the terminal or the old target in front is
        refused (the click brought nothing that can be confirmed), and any
        other app in front is adopted as the target only after the user says
        yes at a terminal prompt (`_ask_to_adopt`; system agents and an
        unreadable bundle id are refused without asking). On success the target is kept in `_send_to`
        for `_still_in_front`."""
        if not self._refocus_due or self.front_app is None or not sends_keys(cmd) or self._stopping():
            return None
        if self._bound is not None and not self._target_pending:
            return await self._refocus_bound(cmd, self._bound)
        target, answered_in = self._refocus_target, self._answered_in
        if target is None or answered_in is None or target == answered_in:
            if target is None:
                result = "no_target"
            elif answered_in is None:
                result = "answered_in_unknown"
            else:
                result = "target_is_terminal"
            return self._refuse_keys(cmd, result)
        if self._off_task and not self._target_pending:
            # #870: the app in front when the prompt opened is not the app the
            # task was working in (the last click target), and nothing proves
            # the line is for it: refused, never typed into that app.
            return self._refuse_keys(cmd, "off_task_app", OFF_TASK_APP)
        front, kind = await asyncio.to_thread(self._read_front)
        if self._target_pending:
            if front is None or front == answered_in:
                return self._refuse_keys(cmd, "pending_terminal_in_front")
            if front == target:
                return self._refuse_keys(cmd, "pending_old_target_in_front")
            why = await self._ask_to_adopt(cmd, front)
            if why is not None:
                return self._refuse_keys(cmd, why)
            if self._stopping():
                return None  # stopped during the ask: the stop check skips the line
            # A yes for this app: the ask recorded it as the target (clearing
            # pending) and the app the user answered in.
            target, answered_in = self._refocus_target, self._answered_in
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front != target and front != answered_in:
                return self._refuse_keys(cmd, "other_app_in_front")
            self._log("refocus", line=cmd.verb, result="adopted")
        elif self._target_kind is not None and (front != target or kind != self._target_kind):
            # Public #3172: the Start-menu search, menu or popup the line was
            # for is no longer in front, so it closed on the click that
            # brought the terminal forward. Activating its process again
            # would bring some other window (or nothing the user can see),
            # so the line is dropped, with the reason the planner reads.
            what = TARGET_CLOSED_NAMES.get(self._target_kind, "window")
            return self._refuse_keys(
                cmd, "transient_target_closed", TARGET_CLOSED.format(what=what), kind=self._target_kind
            )
        elif front != target and front != answered_in:
            return self._refuse_keys(cmd, "other_app_in_front")
        frame = self._unbound_win if self._unbound_win is not None and self._unbound_win[1] == target else None
        if frame is not None:
            # #870, a Store app: its frame, not the host's first window.
            how = await asyncio.to_thread(bring_window_to_front, self.front_app, frame)
        else:
            how = await asyncio.to_thread(bring_to_front, self.front_app, target)
        self._log("refocus", line=cmd.verb, result="ok" if how else "not_in_front", via=how)
        if not how:
            return self._refuse_keys(cmd, None)
        self._refocus_due = False
        self._send_to = target
        self._send_to_win = frame
        return None

    def _frame_host(self, pid: int) -> bool:
        """#870: `pid` is a Store app frame host (Windows), whose windows
        belong to every Store app."""
        try:
            return (self.front_app.bundle_id(pid) or "") in WINDOWS_FRAME_HOSTS  # type: ignore[union-attr]
        except Exception:
            return False

    def _windows_on(self) -> bool:
        """The planned window is tracked (public #3172): a live CLI whose
        front app reader reads windows (Windows, macOS)."""
        return not self.cfg.app_client and window_readers(self.front_app)

    async def _refocus_bound(self, cmd: Command, bound: Binding) -> str | None:
        """Public #3172: `_refocus` for a line the prompt bound to its
        planned window (planned_window.py) instead of the app in front when
        the prompt opened. The line goes to that window or is refused; never
        to the window in front instead. Refused: the app answered in unknown;
        the planned window is the terminal's (the click landed on it); another
        window of its app came forward in its place; it closed; a third app,
        neither the terminal nor what was in front at the prompt, is in front
        (as `_refocus`); it is not read back in front."""
        front_app = self.front_app
        assert front_app is not None
        win, pid = bound.window
        answered_in = self._answered_in
        if answered_in is None:
            return self._refuse_keys(cmd, "answered_in_unknown", bound=True)
        if pid == answered_in:
            return self._refuse_keys(cmd, "target_is_terminal", PLANNED_IS_TERMINAL, bound=True)
        if bound.replaced:
            return self._refuse_keys(cmd, "planned_window_replaced", PLANNED_REPLACED, bound=True)
        if not await asyncio.to_thread(front_app.window_alive, win, pid):  # type: ignore[attr-defined]
            return self._refuse_keys(cmd, "planned_window_closed", PLANNED_CLOSED, bound=True)
        front = await asyncio.to_thread(front_app.front_window)  # type: ignore[attr-defined]
        if front is None:
            return self._refuse_keys(cmd, "other_app_in_front", bound=True)
        if front != bound.window:
            if front[1] == pid:
                return self._refuse_keys(cmd, "planned_window_replaced", PLANNED_REPLACED, bound=True)
            if front[1] not in (answered_in, self._refocus_target):
                return self._refuse_keys(cmd, "other_app_in_front", bound=True)
        how = await asyncio.to_thread(bring_window_to_front, front_app, bound.window)
        self._log("refocus", line=cmd.verb, result="ok" if how else "not_in_front", via=how, bound=True)
        if not how:
            return self._refuse_keys(cmd, None)
        self._refocus_due = False
        self._send_to = pid
        self._send_to_win = bound.window
        return None

    def _window_label(self, window: Window) -> str | None:
        """`App, window title` for the prompt of a bound line (public #3172),
        each part cut by `prompt_label`; `App, untitled window` when it has
        no title. None when the app cannot be named or the window is gone.
        Shown only in the terminal, never logged."""
        front_app = self.front_app
        assert front_app is not None
        win, pid = window
        try:
            # #870: a Store app's frame names the app it hosts, not the frame
            # host every Store app shares.
            hosted = getattr(front_app, "hosted_pid", None)
            app_pid = (hosted(win, pid) if callable(hosted) else None) or pid
            app = prompt_label(front_app.app_name(app_pid) or front_app.bundle_id(app_pid) or "")
            title = front_app.window_title(win, pid)  # type: ignore[attr-defined]
        except Exception:
            return None
        if not app or title is None:
            return None
        return f"{app}, {prompt_label(title) or 'untitled window'}"

    async def _window_under(self, cmd: Command, frame: Frame | None) -> Window | None:
        """The app window an approved left click is about to land on (public
        #3172), read before it is posted; None when unknown."""
        if frame is None:
            return None
        try:
            gx, gy = Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"])
            return await asyncio.to_thread(self.front_app.window_at, gx, gy)  # type: ignore[union-attr]
        except Exception:
            return None

    async def _look_planned(self, cmd: Command) -> None:
        """A keyboard line is about to be sent: the planned window stays
        proven only if it is the window in front (public #3172)."""
        if self._planned.window is None or not sends_keys(cmd) or not self._windows_on():
            return
        self._planned.look(await asyncio.to_thread(self.front_app.front_window))  # type: ignore[union-attr]

    def _track_planned(self, cmd: Command, res: ExecResult, left_click: bool, clicked: Window | None) -> None:
        """After a line ran (public #3172): a left click names the new
        planned window; any line that may bring another window forward, or
        a mutating line that failed, drops it."""
        if not self._windows_on():
            return
        if res.error is not None:
            if cmd.verb in MUTATING:
                self._planned.drop()
                self._task_win = None
        elif left_click:
            self._planned.clicked(clicked)
            self._task_win = clicked  # #870
        else:
            platform = resolve_platform(self.cfg.platform)
            self._planned.ran(cmd, platform)
            if not keeps_window(cmd, platform):
                self._task_win = None  # #870: another app may be in front now

    async def _after_focus_click(self, cmd: Command) -> str | None:
        """Public #3172, a line that does not type (`_refocus` checks the
        others): its prompt was answered after a click that brought the
        terminal forward (#2997, excused). That click may have closed the
        target. A short-lived surface recorded at the prompt (the Start-menu
        search, a menu, a popup) that is no longer in front, or a target that
        cannot be brought back to the front, drops the line and the target
        (the next keyboard line is refused too, until a prompt records a new
        one). Otherwise the target is in front again before the line runs, so
        the line never lands on the terminal. No such click: None."""
        target, self._focus_click_target = self._focus_click_target, None
        if target is None or self.front_app is None or sends_keys(cmd) or self._stopping():
            return None
        kind = self._target_kind
        if kind is not None:
            front, now = await asyncio.to_thread(self._read_front)
            if front == target and now == kind:
                return None  # still open (it was not closed by the click)
            result, why = "transient_target_closed", CLICK_TARGET_CLOSED.format(what=TARGET_CLOSED_NAMES[kind])
        elif how := await asyncio.to_thread(bring_to_front, self.front_app, target):
            self._log("refocus", line=cmd.verb, result="ok_after_click", via=how)
            return None
        else:
            result, why = "gone_after_click", CLICK_TARGET_GONE
        self._refocus_target = None
        self._target_kind = None
        self._target_pending = False
        self._bound = None
        return self._refuse_keys(cmd, result, why, kind=kind)

    async def _still_in_front(self, cmd: Command) -> str | None:
        """Issue #236: right before a refocused keyboard line is sent, read
        the front app once more. Another app may have come forward during or
        after the activation (a late window from an earlier click): refused,
        TARGET_NOT_IN_FRONT. No refocus for this line: None."""
        target = self._send_to
        if target is None or self.front_app is None:
            return None
        if self._send_to_win is not None:
            # A bound refocus (public #3172): that window, not only its app.
            front_win = await asyncio.to_thread(self.front_app.front_window)  # type: ignore[attr-defined]
            if front_win == self._send_to_win:
                return None
            self._refocus_due = True
            return self._refuse_keys(cmd, "moved_before_send", bound=True)
        front = await asyncio.to_thread(self.front_app.front_pid)
        if front == target:
            return None
        self._refocus_due = True
        return self._refuse_keys(cmd, "moved_before_send")

    def _refuse_keys(self, cmd: Command, result: str | None, why: str = TARGET_NOT_IN_FRONT, **fields) -> str:
        if result is not None:
            self._log("refocus", line=cmd.verb, result=result, **fields)
        self.print(f"  REFUSED {cmd.verb} line: {why}")
        return why

    async def _retarget(self, cmd: Command) -> None:
        """Issue #236: an approved line that may bring another app forward (a
        click, `open`) ran after a prompt and before any keyboard line. Wait
        briefly for the front app to change from the one the user answered
        in, and record it as the target, so a keyboard line after the user
        goes back to the terminal is sent to that app, not to the app
        recorded at the prompt. Still the terminal when the wait ends: the
        target is pending (the app the click brings may come later; see
        `_refocus`). Not readable: no target (the keyboard line is refused). The app the
        user answered in unknown: nothing to compare with, so no retarget
        (the keyboard line is refused in `_refocus`)."""
        if not self._refocus_due or self.front_app is None or sends_keys(cmd) or not moves_focus(cmd):
            return
        # The line after this one is for what it brings, not for the window
        # the prompt bound (public #3172): the record below decides.
        self._bound = None
        self._off_task = False
        self._unbound_win = None
        if self._answered_in is None:
            return
        front = await asyncio.to_thread(self._front_after_line)
        if front is None or front != self._answered_in:
            self._refocus_target = front
            self._target_kind = await asyncio.to_thread(self._front_kind) if front is not None else None
            self._target_pending = False
            self._log("refocus", line=cmd.verb, result="retarget" if front is not None else "no_target")
        else:
            # A second click that leaves the terminal in front re-arms pending
            # from this click (log only).
            result = "pending_rearmed" if self._target_pending else "pending"
            self._target_pending = True
            self._log("refocus", line=cmd.verb, result=result)

    def _front_after_line(self) -> int | None:
        assert self.front_app is not None
        front = None
        for i in range(max(1, round(RETARGET_WAIT_S / RETARGET_POLL_S))):
            if i:
                time.sleep(RETARGET_POLL_S)
            front = self.front_app.front_pid()
            if front is not None and front != self._answered_in:
                return front
        return front

    async def _dispatch(
        self,
        cmd: Command,
        timing: ActionTiming,
        frame: Frame,
        assessment: asyncio.Task | None = None,
        plan: dict | None = None,
    ) -> None:
        """Gate and run one line. `plan` is the `_plan(cmd)` the caller made
        for `assessment`; a fast line checked again gets the same keywords."""
        if self._stopping():
            self._not_run(cmd)
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            return
        self._focus_click_target = None  # only this line's own prompt counts
        self._turn_verbs.add(cmd.verb)
        self._turn_lines.append(cmd.as_written)
        if cmd.verb == "wait" and isinstance(ms := cmd.args.get("ms"), (int, float)):
            self._turn_wait_ms += ms
        if self.refuses(cmd):
            first_refusal = not self._refused_turn and not self.cfg.guide
            self._refuse(cmd, timing, assessment)
            if first_refusal:
                await self._release_held_keys(timing, frame)
            return
        if "draw_checked" not in timing.extra and self.refuses_draw(cmd, timing, assessment):
            return
        # Check at dispatch time. An earlier line in this batch may have
        # just added this task. A missing ID would leave the old task active.
        if cmd.verb == "task" and "id" in cmd.args and self.tasks.get(cmd.args["id"]) is None:
            if assessment is not None:
                assessment.cancel()
            error = f"unknown task #{cmd.args['id']}"
            await self.gate.finalize(cmd, Verdict("deny", error))
            timing.dispatched_t = self.clock.now()
            timing.extra.update(verdict="deny", error=error)
            self.confirmed.append(f"{cmd.as_written} (error: {error})")
            self._finish_timing(timing)
            if self.stops_on_refused_line:
                self.killswitch.trigger(error)
            return
        if "stroke_checked" not in timing.extra and self.skips_past_stroke_limit(cmd, timing, assessment):
            return
        if not self._releasing and (cmd.verb in MUTATING or cmd.verb in draw.ALL_DRAW_VERBS) and self._repeats(cmd):
            self._not_run(cmd)
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)
            if assessment is not None:
                assessment.cancel()
            # Close the client's pending check without asking or posting the action.
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._repeat_blocked.append("type [redacted]" if cmd.verb in ("type", "el_type") else cmd.as_written)
            self._repeat_tail = cmd.as_written
            # The lines after a skipped launch were planned for the app search
            # it would have opened: typed into the window in front instead,
            # a new app name lands in the last app (public #2997). The rest of
            # the turn is refused, as after any refused line.
            launch = cmd.verb == "press" and self._opens_app_search(cmd)
            first = launch and not self._refused_turn
            if launch:
                self._refused_turn = True
            self._note_element(
                cmd,
                "skipped: the same action already ran in the last two turns"
                + ("; the rest of the reply was skipped" if launch else ""),
            )
            self.print(f"  SKIPPED {cmd.raw}: repeated")
            self._log("repeat_skipped", line=cmd.raw)
            self._finish_timing(timing)
            if first:
                await self._release_held_keys(timing, frame)
            return
        if cmd.verb == "open" and (opened_ago := self._opened_again(cmd)) is not None:
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._note_element(cmd, f"skipped: this address already opened {opened_ago:.0f} s ago in this task")
            self._open_again_skips += 1
            self.feedback.append(
                f"{cmd.as_written} already ran {opened_ago:.0f} s ago, so it was not opened again: each open "
                "makes a new tab. The page is open (in Background mode it may be behind the window in front) and "
                "may still be loading. If opening it was the task, write done; otherwise go on with the next step."
            )
            self.print(f"  SKIPPED {cmd.raw}: already opened {opened_ago:.0f} s ago")
            self._log("open_again_skipped", seconds=round(opened_ago, 1))
            self._finish_timing(timing)
            return
        if not self._releasing and cmd.verb in SAME_LINE_VERBS and self._same_line_stuck(cmd):
            # The lines after it were planned for a screen these copies were
            # meant to reach (the Return after a burst of clicks): the rest
            # of the turn is refused, as after any refused line.
            first = not self._refused_turn
            self._refused_turn = True
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._same_skipped.append(cmd.as_written)
            self._note_element(
                cmd,
                f"skipped: it already ran {SAME_LINE_LIMIT} times in a row in this reply "
                "and the screen did not change; the rest of the reply was skipped",
            )
            self.print(f"  SKIPPED {cmd.raw}: the same line again, no change on screen")
            self._log("same_line_skipped", line=cmd.raw, turn=self._turn_no)
            self._finish_timing(timing)
            if first:
                await self._release_held_keys(timing, frame)
            return
        self._repeat_tail = None
        self._showed = True
        if cmd.verb == "inspect":
            self._inspected = True
        # Focus as planned when this line streamed in, not after the lines
        # planned since (a later click may already have moved it).
        focused = self._focus_at.pop(id(cmd), None)
        if focused is None:
            focused = self._focused()
        cmd = self._snap(cmd)
        sends = self._send_key(cmd, focused) if self._sends(cmd, focused) else None
        if cmd.verb == "point":
            if assessment is not None:
                assessment.cancel()  # each line the pointer returns is gated on its own
            await self._point(cmd, timing, frame)
            return
        # A note belongs to the task at dispatch, even if the active task
        # changes while we wait for the client to accept the command. A CLI
        # run keeps its notes on its own task (note_task_id).
        note_task_id: int | None = None
        if cmd.verb == "note":
            if self.note_task_id is not None:
                note_task_id = self.note_task_id
            else:
                active = self.tasks.active()
                note_task_id = active.id if active else None
        if cmd.verb == "task":
            self._task_cmd(cmd)
        elif cmd.verb == "say":
            self.print(f'say: "{cmd.args["text"]}"')
            self.said.append(cmd.args["text"])
            self._spoke = True
        elif cmd.verb in ("answer", "el_answer"):
            self.print(f"answer: {len(cmd.args['text'])} chars")
            self.said.append(cmd.args["text"])
            self._spoke = True
            self._answered = True
        elif cmd.verb == "inspect":
            self._inspect(cmd, frame)
        elif cmd.verb == "done":
            self._done_summary = cmd.args["text"] or "done"

        if assessment is None:
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            if not self._client_stale and self.needs_focus(cmd) and self.focus_due():
                await self.await_focus()  # a focus report for the last line that ran is on its way
            plan = self._plan(cmd)
            self._focus_at.pop(id(cmd), None)  # read above, before this line was planned
            assessment = asyncio.ensure_future(self.gate.assess(cmd, frame, context, **plan))
        mouse = cmd.verb in ("hold", "release") and cmd.args.get("key") == "mouse"
        hold_at = self._hold_points.pop(id(cmd), None) if mouse and cmd.verb == "hold" else None
        held = set(self.gate.held)  # restored if a stop skips this line after finalize
        typed_state = (getattr(self.gate, "typed_line", ""), getattr(self.gate, "typed_overflow", False))
        if mouse and cmd.verb == "hold" and hold_at is None:
            # With no known point, a refused release could not move back to
            # where the button went down: refuse the hold instead.
            assessment.cancel()
            verdict = Verdict("deny", "hold mouse needs a move or click first, so a refused release can let go safely")
            self.feedback.append(
                f"{cmd.as_written} refused: move the pointer to the start point first (move X Y), then hold mouse."
            )
        else:
            verdict = await self._finalize(
                cmd,
                self._blind_commit_verdict(
                    cmd, self._resend_verdict(cmd, self._secure_focus_asks(cmd, await assessment), sends)
                ),
            )
        timing.extra["verdict"] = verdict.action
        if cmd.verb in ("type", "el_type"):
            # Name the kind the logs keep for this value (a password, a credential, a payment).
            remember_typed(cmd.args.get("text"), typed_kind(verdict.reason))
        if verdict.fast:
            timing.extra["risk_backend"] = verdict.backend
        if verdict.risk is not None:
            timing.extra["risk"] = round(verdict.risk, 3)
            timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
            timing.extra["risk_backend"] = verdict.backend
        if verdict.action == "deny":
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)
            resend = self._resends(verdict)
            if resend:
                self.feedback.append(
                    f"{cmd.as_written} was not run: it would send again, and the user did not confirm. "
                    "A message was already sent in this task. Do not send it again: write done if it went "
                    "through, or say what went wrong."
                )
                self._log("resend_refused", line=cmd.verb, turn=self._turn_no)
            timing.dispatched_t = self.clock.now()
            self._note_element(cmd, f"denied: {verdict.reason}")
            self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
            self._finish_timing(timing)
            lets_go = cmd.verb == "release" and (
                cmd.args.get("key") == "mouse" or (cmd.args.get("key") == "all" and self._held_at is not None)
            )
            if lets_go:
                await self._release_where_pressed(cmd, timing, frame)
            elif mouse and cmd.verb == "hold":
                self._planned_held.discard("mouse")  # the button never went down
            self._not_run(cmd)  # the planned focus never happened
            why = "not sent again: the user did not confirm a second send" if resend else f"{cmd.verb} denied"
            if resend:
                timing.extra["stop_reason"] = why  # the app's stop says so too
            self._stop_on_refused(cmd, why)  # after the let-go above, which a stop would skip
            return
        self._send_to = None
        self._send_to_win = None
        refocus_error = await self._after_focus_click(cmd) or await self._refocus(cmd)
        if self._stopping():
            # Stopped while the gate ran (a decider call, a confirmation):
            # a stopped run sends nothing more.
            self._skip_stopped(cmd, timing, held, typed_state)
            return
        refocus_error = refocus_error or await self._still_in_front(cmd)
        if not refocus_error:
            await self._look_planned(cmd)
        left_click = cmd.verb in ("click", "double") and cmd.args.get("button", "left") == "left" and "x" in cmd.args
        clicked = (
            await self._window_under(cmd, frame) if left_click and not refocus_error and self._windows_on() else None
        )
        changes0 = getattr(self.ring, "changes", None)  # counted, not timed: see _settle
        seq0 = getattr(self.ring, "seq", None)
        kept_open = False  # a Start-key line not pressed: Start is already open
        if refocus_error:
            self._restore_gate(held, typed_state)
            res = ExecResult(cmd, error=refocus_error)
        elif cmd.verb == "wait":
            res = await self._wait_line(cmd, frame, verdict)
        else:
            await self._hold_for_start(cmd)
            if self._stopping():
                self._skip_stopped(cmd, timing, held, typed_state)  # stopped while Start opened
                return
            start_key = self._starts_windows_search(cmd)
            kept_open = start_key and await self._start_open_now()
            if kept_open:
                res = ExecResult(cmd)  # nothing posted: Start stays open
                self._log("start_kept_open", line=cmd.as_written, turn=self._turn_no)
                self.print(f"  {cmd.raw}: {START_KEPT_OPEN}")
            else:
                res = await self.executor.execute(_flagged(cmd, verdict), frame)
            if start_key and res.error is None and not kept_open:
                self._start_key = (asyncio.get_running_loop().time(), changes0 or 0)
        if res.error == STOPPED_BEFORE_SEND:
            self._skip_stopped(cmd, timing, held, typed_state)  # the sink saw the stop before it posted
            return
        if verdict.fast and res.error and res.error.startswith(AX_FOCUS_FAILED):
            # The fast path assumed AX focus. The field refused it, and the
            # client did not fall back to a click or keys at the element's
            # centre (`ax_only`). Check the line the normal way (the decider,
            # and the user if it asks), then send it without the flag.
            self.print(f"  {cmd.raw}: AX focus failed, checking it the normal way")
            self._log("fast_path_fallback", line=cmd.raw)
            self._restore_gate(held, typed_state)
            await self._start_retry(cmd, frame)
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            again = await self.gate.assess(cmd, frame, context, allow_fast=False, **(plan or {}))
            verdict = await self._finalize(
                cmd,
                self._blind_commit_verdict(cmd, self._resend_verdict(cmd, self._secure_focus_asks(cmd, again), sends)),
            )
            if cmd.verb in ("type", "el_type"):
                remember_typed(cmd.args.get("text"), typed_kind(verdict.reason))
            timing.extra["verdict"] = verdict.action
            timing.extra["risk_backend"] = verdict.backend
            if verdict.risk is not None:
                timing.extra["risk"] = round(verdict.risk, 3)
            if verdict.action == "deny":
                res = ExecResult(cmd, error=f"denied: {verdict.reason}")
            elif self._stopping():
                self._skip_stopped(cmd, timing, held, typed_state)  # stopped during the re-check: no re-send
                return
            elif refocus_error := await self._refocus(cmd):  # the re-check may have asked
                self._restore_gate(held, typed_state)
                res = ExecResult(cmd, error=refocus_error)
            elif self._stopping():
                self._skip_stopped(cmd, timing, held, typed_state)
                return
            elif refocus_error := await self._still_in_front(cmd):
                self._restore_gate(held, typed_state)
                res = ExecResult(cmd, error=refocus_error)
            else:
                res = await self.executor.execute(_flagged(cmd, verdict), frame)
                if res.error == STOPPED_BEFORE_SEND:
                    self._skip_stopped(cmd, timing, held, typed_state)
                    return
        if res.error and res.error.startswith(SECURE_FIELD) and not verdict.confirmed:
            # The client found a password field the brain could not name (it
            # refuses to type there without a yes, and posted nothing). Ask
            # the user, whatever the confirmations setting, then send the
            # line again with the yes.
            remember_typed(cmd.args.get("text"), "password")
            unverified = res.error == "secure_field: unverified_text"
            if unverified:
                self.print("  text does not match a verified task edit, asking first")
            else:
                self.print(
                    f"  {cmd.raw}: the client says the focused field is or may be a password field, asking first"
                )
            self._log("secure_field_ask", line=cmd.raw)
            self._secure_focus = True  # Space and Return there ask too
            self._restore_gate(held, typed_state)
            await self._start_retry(cmd, frame)
            reason = UNVERIFIED_TEXT_REASON if unverified else SECURE_FOCUS_REASON
            verdict = await self._finalize(cmd, Verdict("confirm", reason, force=True))
            timing.extra["verdict"] = verdict.action
            if verdict.action == "deny":
                res = ExecResult(cmd, error=f"denied: {verdict.reason}")
            elif self._stopping():
                self._skip_stopped(cmd, timing, held, typed_state)
                return
            elif refocus_error := await self._refocus(cmd):  # the question took time
                self._restore_gate(held, typed_state)
                res = ExecResult(cmd, error=refocus_error)
            elif self._stopping():
                self._skip_stopped(cmd, timing, held, typed_state)
                return
            elif refocus_error := await self._still_in_front(cmd):
                self._restore_gate(held, typed_state)
                res = ExecResult(cmd, error=refocus_error)
            else:
                res = await self.executor.execute(_flagged(cmd, verdict), frame)
                if res.error == STOPPED_BEFORE_SEND:
                    self._skip_stopped(cmd, timing, held, typed_state)
                    return
        timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
        if moves_focus(cmd):
            self._note_focus_moved()
            if res.error is None and not (cmd.verb in ("type", "el_type") and leaves_field_at(cmd.args["text"]) < 0):
                # Focus may have left the password field (or Return sent it).
                self._secure_focus = False
        self._track_planned(cmd, res, left_click, clicked)
        if res.error is None:
            await self._retarget(cmd)
        if mouse and res.error is None:
            self._held_at = hold_at if cmd.verb == "hold" else None
        elif cmd.verb == "release" and cmd.args.get("key") == "all" and res.error is None:
            self._held_at = None
        if cmd.verb in MUTATING and not kept_open and (res.error is None or not self._posted_nothing(cmd, res.error)):
            # The settle wait is for the last line sent, failed or not, unless
            # the app surely did nothing with it (a refusal before any input):
            # no screen change can follow that, so waiting for one only cost
            # the full reaction window; the wait stays on the line before it.
            # The no-change check is for the last line that succeeded (#263):
            # its post time, seq and change count always describe that line.
            self._last_dispatch_t = timing.dispatched_t
            self._last_dispatch_client_t = res.posted_client_t
            if res.error is None:
                self._last_mutating_cmd, self._changes_at_mutation = cmd, changes0
                self._last_mutating_via = res.via
                self._seq_at_mutation = seq0
                self._last_posted_client_t = res.posted_client_t
        if cmd.verb in MUTATING or cmd.verb in ("move", "release"):
            self.acted.append((cmd, res))
        if cmd.verb in MUTATING or cmd.verb in draw.ALL_DRAW_VERBS:  # for the done check's table proof
            table_proof.record_for(self).note(self._turn_no, cmd, verdict, res.error, self.table, self.task)
        if res.error is None:
            if cmd.verb in MUTATING:
                self._ran_action = True
            elif cmd.verb in draw.ALL_DRAW_VERBS:
                self._drew = True
            self._note_typed(cmd, focused, sends is not None)
            if kept_open:
                self._in_opener = "app"  # not toggled closed: the app search is still what has the keys
        else:
            self._in_opener = ""  # a failed line may have moved focus: the next Return counts
        if sends is not None and (res.error is None or self._may_have_sent(cmd, res.error)):
            self._sent.append((self._turn_no, sends))
        if kept_open:
            status = START_KEPT_OPEN
            self.feedback.append(START_KEPT_OPEN_FEEDBACK.format(line=cmd.as_written))
        elif res.error is None:
            status = "ok"
        elif res.error == NO_ACKNOWLEDGEMENT:
            status = "sent, no acknowledgement: it may have run"
        else:
            status = f"error: {res.error}"
        if self.cfg.dry_run and res.events:
            status = "ok, simulated"
        if verdict.action == "confirm":
            status += ", would ask user" if self.cfg.dry_run else ""
        self._note_element(cmd, status)
        self._report(cmd, res.events, verdict, timing)
        if res.error is None and cmd.verb in MUTATING:
            # Only the same address back to back is a loop: after a click or
            # another open, going back to the page is meant.
            self._last_open_url = None
        if cmd.verb == "note" and res.error is None:
            self.tasks.note_for(note_task_id, cmd.args["text"])
        if cmd.verb == "open" and res.error is None:
            # A URL names a resource, not the browser or mail app that handles it.
            if SCHEME.match(cmd.args["text"].strip()):
                self._opened = None
                self._last_open_url = (open_address(cmd.args["text"]), self.clock.now())
            else:
                self._opened = res.opened_app or cmd.args["text"]
            if self.cfg.background and res.opened_kind == "app":
                # Background never brings an app forward, so the next
                # screenshot still shows the old app in front. Without this a
                # model opened the app again and again ("switch to safari"
                # repeated for 23 s, public benchmark).
                self.feedback.append(BACKGROUND_OPENED.format(line=cmd.as_written))
        if res.error:
            timing.extra["error"] = res.error
            self._not_run(cmd)
            if cmd.verb == "hold" and not self._may_have_sent(cmd, res.error) and cmd.args["key"] not in held:
                # A failed hold never went down: the gate must not count it as
                # held, or later lines are checked against a key that is up.
                # Kept when it may be down: an unacknowledged hold may have
                # run, and a second hold of a key held before this line
                # leaves the first one down.
                self.gate.held.discard(cmd.args["key"])
                self._planned_held.discard(cmd.args["key"])
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)  # not on screen: its kept slot is free
            if res.error == NO_ACKNOWLEDGEMENT:
                self.feedback.append(
                    f"{cmd.as_written} was sent but the app did not acknowledge it, so it may have run. "
                    "Check the screen before repeating it."
                )
                self._stop_on_refused(cmd, f"{cmd.verb}: sent, no acknowledgement (it may have run)")
            else:
                self.feedback.append(f"{cmd.as_written} failed: {res.error}")
                self._stop_on_refused(cmd, f"{cmd.verb} failed: {res.error}")
        self._finish_timing(timing)

    def _may_have_sent(self, cmd: Command, error: str) -> bool:
        """A refused line that may have run partway, so its send counts as
        sent (server/dispatch.py covered). An unacknowledged line went out and
        may have run, so it counts too. Otherwise a refused line posted nothing."""
        return error == NO_ACKNOWLEDGEMENT

    def _stop_on_refused(self, cmd: Command, why: str) -> None:
        # A release counts too: a declined `release mouse` lets go where the
        # button went down, not where the plan dropped it.
        if self.stops_on_refused_line and (cmd.verb in MUTATING or cmd.verb == "release"):
            self.killswitch.trigger(why)

    async def _point(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hand one instruction to the pointer lane; gate and run each line it returns."""
        timing.extra["verdict"] = "allow"
        if self.pointer is None:
            timing.dispatched_t = self.clock.now()
            timing.extra["error"] = "no_pointer"
            self.confirmed.append(f"{cmd.raw} (error: no pointer lane)")
            self.feedback.append(
                "point is unavailable here: it needs FREEFALL_POINTER and a client with a target app. "
                "Use click/move/scroll lines instead."
            )
            self._finish_timing(timing)
            return
        sub_index = 0

        async def dispatch(line: str) -> bool:
            nonlocal sub_index
            if self.killswitch.stopped or self.interrupted.is_set():
                return False
            f = self.ring.newest() or frame
            sub = parse_line(line, width=f.width, height=f.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                return False
            sub_index += 1
            now = self.clock.now()
            t = ActionTiming(timing.turn, timing.index, f"{line}  [point {sub_index}]", f.t, now, now, now, now)
            self.print(f"  point -> {line}")
            try:
                await self._dispatch(sub, t, f)
            except Exception:
                # The pointer lane may swallow it (Dexter's sender does): a
                # line that raised is a failed line, so the run stops.
                if self.stops_on_refused_line:
                    self.killswitch.trigger(f"{line} inside {cmd.raw} failed with an error")
                raise
            last = self.timings[-1] if self.timings else None
            ok = last is t and t.extra.get("verdict") != "deny" and not t.extra.get("error")
            if not ok and self.stops_on_refused_line:
                self.killswitch.trigger(f"{line} inside {cmd.raw} was denied or failed")
            return ok

        instruction = cmd.args["text"]
        self.print(f"point: {instruction!r} -> {self.pointer.name}")
        result = await self.pointer.point(
            instruction,
            frames=self.ring,
            dispatch=dispatch,
            should_stop=lambda: self.killswitch.stopped or self.interrupted.is_set(),
            stop_after_press=self.cfg.dry_run,
        )
        timing.dispatched_t = self.clock.now()
        summary = result.summary()
        self.print(f"  {summary}")
        self.confirmed.append(f"{cmd.raw} ({summary})")
        if result.status not in ("done", "pressed"):
            self.feedback.append(f"{cmd.raw} ended: {result.status} {result.detail}".strip())
        if result.status in ("error", "stopped"):
            timing.extra["error"] = f"point_{result.status}"
        self._log(
            "point",
            instruction=instruction,
            status=result.status,
            detail=result.detail,
            steps=result.steps,
            step_ms=[round(v, 1) for v in result.step_ms],
            inference_ms=[round(v, 1) for v in result.inference_ms],
            setup_ms=round(result.setup_ms, 1),
            first_press_ms=result.first_press_ms,
            lines=result.lines,
        )
        self.last_point = result
        self._finish_timing(timing)

    def _report(self, cmd: Command, events: list[OSEvent], verdict: Verdict, timing: ActionTiming) -> None:
        gate = verdict.action
        if verdict.risk is not None:
            gate += f" risk={verdict.risk:.2f} ({verdict.backend}, {verdict.decision_ms:.0f} ms)"
        if verdict.fast or verdict.action == "confirm":
            gate += f" [{verdict.reason}]"
        evs = " ".join(e.describe() for e in events if e.kind != "sleep")
        if self.cfg.show_events and evs:
            prefix = "would post" if self.cfg.dry_run else "posted"
            self.print(f"  {prefix}: {evs}")
        self.print(f"  gate: {gate} | {timing.format()}")

    def _finish_timing(self, timing: ActionTiming) -> None:
        self.timings.append(timing)

    def _task_cmd(self, cmd: Command) -> None:
        op = cmd.args["op"]
        if op == "add":
            t = self.tasks.add(cmd.args["text"])
            if self.note_task_id is not None and t.status == "active":
                self.note_task_id = t.id
            self.feedback.append(f"task #{t.id} added ({t.status})")
        elif op == "activate":
            ok = self.tasks.activate(cmd.args["id"])
            if self.note_task_id is not None and ok:
                self.note_task_id = ok.id
            self.feedback.append(f"task #{cmd.args['id']} {'activated' if ok else 'not found'}")
        elif op == "done":
            ok = self.tasks.done(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'done' if ok else 'not found'}")

    def _inspect(self, cmd: Command, frame: Frame) -> None:
        """Crop the region from the newest frame for the next turn, plus AX info."""
        from io import BytesIO

        from PIL import Image

        a = cmd.args
        left, top = max(0, a["x"]), max(0, a["y"])
        right, bottom = min(frame.width, a["x"] + a["w"]), min(frame.height, a["y"] + a["h"])
        if right <= left or bottom <= top:
            self.feedback.append("inspect failed: region outside the screenshot")
            return
        box = (left, top, right, bottom)
        try:
            img = Image.open(BytesIO(frame.jpeg))
            crop = img.crop(box)
            scale = min(4.0, 640 / max(crop.width, crop.height, 1))
            if scale > 1:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            buf = BytesIO()
            crop.convert("RGB").save(buf, "JPEG", quality=80)
            self._inspect_source = frame
            self.extra_images.append(
                Frame(jpeg=buf.getvalue(), width=crop.width, height=crop.height, t=frame.t, label=f"inspect {box}")
            )
        except Exception as exc:
            self.feedback.append(f"inspect failed: {exc}")
            return
        if self.ax_chain and frame.display is not None:
            # The right and bottom edges are exclusive. Mapping uses pixel centers.
            gx, gy = Mapping.for_frame(frame).to_global((left + right - 1) / 2, (top + bottom - 1) / 2)
            try:
                chain = self.ax_chain(gx, gy)
            except Exception:
                chain = []
            if chain:
                self.feedback.append(f"AX at inspect {box} center: " + " < ".join(e.label() for e in chain[:3]))

    # -------------------------------------------------------------- app watch
    async def _watch_app_response(self, timing: ActionTiming) -> None:
        if timing.dispatched_t is None:
            return
        f = await self.ring.wait_change_after(timing.dispatched_t, self.cfg.app_response_timeout_s)
        if f is not None:
            timing.app_response_t = f.t
            timing.extra["app_frame_seq"] = f.seq

    # ------------------------------------------------------------------- turn
    async def _next_chunk(self, stream: AsyncIterator[str]) -> str | None:
        """The reply's next chunk, None at its end, "" when the run stops first
        (`_stop_watch`): the read is cancelled, which closes the request."""
        read = asyncio.timeout(None)
        try:
            async with read:
                self._reading = read
                return await anext(stream)
        except StopAsyncIteration:
            return None
        except Exception:
            if not read.expired():
                raise
            return ""
        finally:
            self._reading = None

    async def _stop_watch(self) -> None:
        """Ends the turn's wait for the model when the run stops. A model can
        be silent for seconds (reading the screenshot, a slow local server);
        closing the request makes a local server stop generating, so the next
        turn does not queue behind a reply nobody reads."""
        while not (self.interrupted.is_set() or self.killswitch.stopped):
            # The kill switch is set from other threads, with no event to wait on.
            try:
                async with asyncio.timeout(KILL_POLL_S):
                    await self.interrupted.wait()
            except TimeoutError:
                pass
        if self._reading is not None:
            self._reading.reschedule(0)

    async def _wait_frames(self) -> str | None:
        """While the client holds screen frames, no turn starts: the newest
        frame is from before the hold and may be stale. Once frames flow
        again, wait for one newer than the hold. Returns the reason when the
        run gives up (frames_held_max_s, or a stop)."""
        held = self.frames_held() if self.frames_held else None
        if held is None:
            frame = self.ring.newest()
            if self.frame_ready is None or frame is None or self.frame_ready(frame):
                return None
        reason, since = held or ("waiting for a fresh frame after capture resumed", self.clock.now())
        self.print(f"waiting: the app is holding screen frames ({reason})")
        self._log("frames_held", reason=reason)
        deadline = self.clock.now() + self.cfg.frames_held_max_s
        while self.frames_held and (held := self.frames_held()) is not None:
            reason, since = held
            if self.clock.now() >= deadline or self.killswitch.stopped:
                return reason
            await asyncio.sleep(0.1)
        # A clear just before the deadline still gets a fair wait. A session
        # knows which generation a frame belongs to, even across clock ties
        # or a restarted capture sequence; other callers keep the time check.
        fresh = await self.ring.wait_for(
            lambda f: (
                self.killswitch.stopped
                or (
                    not (self.frames_held and self.frames_held())
                    and (self.frame_ready(f) if self.frame_ready else f.t > since)
                )
            ),
            max(2.0, deadline - self.clock.now()),
            poll=0.1,
        )
        return None if fresh is not None and not self.killswitch.stopped else reason

    def _frames_held_now(self) -> bool:
        frame = self.ring.newest()
        return bool(
            (self.frames_held and self.frames_held() is not None)
            or (self.frame_ready and frame is not None and not self.frame_ready(frame))
        )

    async def _turn(self, turn: int) -> tuple[int, bool]:
        """Run one planner turn. Returns (#commands, stopped_early)."""
        frames = self.ring.latest(self.cfg.frames_per_turn)
        frame = frames[-1]
        # Regenerate zoom labels only if the retry still sees the same frame.
        retry, self._retry_zoom = self._retry_zoom, None
        if retry is not None and frame is retry[0]:
            self.extra_images = retry[1]
        self.draw_budget.new_turn()
        # The element table read for this frame (the client sends it just
        # after the frame); none when the client sends no tables or its newest
        # one is for another frame size.
        self.table = await self.elements.wait_for(frame.seq, frame.width, frame.height) if self.elements else None
        self._table_for = frame.seq
        # A new turn: lines that move focus have run, and client_focus() reads
        # their time against the client's reports instead.
        self._client_stale = False
        self._planned_held = set(self.gate.held)
        self._plan_app = await self.front_bundle()
        self._plan_app_lost = False
        table = self.table
        request_t = self.clock.now()
        obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
        # feedback clock: this request includes the frames that showed earlier effects
        for t in self.timings:
            if (
                t.app_response_t is not None
                and t.feedback_t is None
                and t.extra.get("app_frame_seq", 1 << 30) <= frame.seq
            ):
                t.feedback_t = request_t
        if self.extra_images:
            # The number of full screenshots is only known on this turn.
            zooms = ". ".join(
                f"Image {i} shows {crop.label}" for i, crop in enumerate(self.extra_images, len(frames) + 1)
            )
            self.feedback.append(
                f"Use image {len(frames)} for screen coordinates. "
                f"Zooms from the previous turn use pixel bounds (left, top, right, bottom). {zooms}."
            )
        cursor_px = self._cursor_px(frame)
        a = self.tasks.get(self.note_task_id) if self.note_task_id is not None else self.tasks.active()
        parts = dict(
            task=self.task,
            frame=frame,
            turn=turn,
            max_turns=self.cfg.max_turns,
            held=self.executor.held.describe(),
            confirmed=self._planner_history(),
            confirmed_names=self._names_in_history(),
            feedback=self.feedback,
            tasks_summary=self.tasks.summary(),
            notes=self.tasks.notes(a.id) if a and a.status != "done" else [],  # notes(None) includes every task
            transcript=self.transcript,
            cursor_px=cursor_px,
            hints=self.hints,
            dry_run=self.cfg.dry_run,
            space=self.space,
            elements=table.lines(self.space) if table else None,
            elements_truncated=bool(table and table.truncated),
            elements_app=table.app if table else None,
            guide=self.cfg.guide,
            app_notes=self.app_notes.for_app(self.notes_app(), windows=resolve_platform(self.cfg.platform) == "windows")
            if self.app_notes
            else None,
        )
        context = build_context(**parts)
        # Private hints (the user's memory) and per-app notes reach the model but never the run log.
        logged = build_context(
            **{**parts, "hints": [h for h in self.hints if h not in self.private_hints], "app_notes": None}
        )
        self.feedback = []
        images = list(frames) + self.extra_images
        self.extra_images = []
        prompt = system_prompt(
            self.space,
            pointer=self.pointer is not None and not self.cfg.guide,
            elements=bool(table),
            guide=self.cfg.guide,
            platform=self.cfg.platform,
            language=self.cfg.language,
            app_client=self.cfg.app_client,
            draw=self.cfg.draw,
            draw_visible=self.cfg.draw_visible,
        )
        if self.cfg.background and self.cfg.linux_elements_only:
            allowed = 'press #N on a named button or link and type #N "text" on an editable field'
            if self.cfg.linux_window:
                allowed += ", focus #N in the active window and scroll X Y DX DY on one axis with a unique scrollbar"
            prompt += (
                f"\nLinux Background overrides the general action examples. Use only {allowed}. "
                "Use the current element table. Never click coordinates, send keys, open apps or switch modes. "
                "Check the next frame before another action. If the required control is absent, "
                "say what is missing and stop. Never guess an element or replay an uncertain action."
            )
        messages = [Message("system", prompt), Message("user", context)]
        self.print(
            f"turn {turn}: frame #{frame.seq} age {1000 * (request_t - obs_t):.0f} ms, "
            f"{frame.width}x{frame.height}, {len(frame.jpeg) // 1024} KB -> {self.provider.name}"
        )
        self._log(
            "turn",
            turn=turn,
            frame_seq=frame.seq,
            frame_t=frame.t,
            request_t=request_t,
            context=logged,
            elements=len(table) if table else 0,
            # How long the frame took to grab and to encode, when the capturer
            # measured it (the e2e suite splits a step's observation clock).
            grab_ms=(frame.meta or {}).get("grab_ms"),
            encode_ms=(frame.meta or {}).get("encode_ms"),
        )

        parser = LineParser(width=frame.width, height=frame.height, space=self.space, elements=table if table else None)
        queue: asyncio.Queue = asyncio.Queue()
        n_cmds = 0
        unfinished = 0  # lines queued or dispatching: a streamed say waits for none
        watchers: list[asyncio.Task] = []

        async def dispatcher() -> None:
            nonlocal unfinished
            while True:
                item = await queue.get()
                if item is None:
                    return
                cmd, timing, assessment, plan = item
                try:
                    if self._hold is not None:
                        await self._hold.wait()  # an overlapped step_done may still end the task
                    await self._dispatch(cmd, timing, frame, assessment, plan)
                finally:
                    unfinished -= 1
                if self.killswitch.stopped or timing.extra.get("skipped"):
                    continue  # the lines left in the queue are skipped as interrupted
                if cmd.verb in MUTATING and timing.extra.get("verdict") != "deny":
                    self._turn_mutated = True
                if not self.cfg.dry_run and cmd.verb in MUTATING:
                    w = asyncio.create_task(self._watch_app_response(timing))
                    watchers.append(w)
                    self._watchers.append(w)

        def lines_after() -> list[Command] | None:
            # The lines queued behind the one dispatching, once the reply has
            # ended (its end marker is queued); None while it still streams.
            items = list(getattr(queue, "_queue", ()))
            if None not in items:
                return None
            return [it[0] for it in items if it is not None]

        self._lines_after = lines_after
        assessments = []
        # A task's first turn: its first press guessed from the table, and
        # that line's risk question asked while the planner writes.
        prefetched = turn == 1 and self._prefetch_first_press(frame, table)
        disp_task = asyncio.create_task(dispatcher())
        replan_task = None
        replan = self.cfg.replan_check if self.cfg.replan_check is not None else not self.cfg.dry_run
        if replan and not self.cfg.guide:
            replan_task = asyncio.create_task(self._replan_watch(request_t))
        stream = self.provider.stream(messages, images=images, max_tokens=self.cfg.max_tokens)
        stop_task = asyncio.create_task(self._stop_watch())
        line_start: float | None = None
        stopped = False
        text_parts: list[str] = []

        done_queued = False
        deferred = False  # a line waits for a due focus report: it and the rest plan in the dispatcher
        cut = ""
        # A rejected line stops the rest of its reply: the lines after it were
        # written on the assumption that it ran (`type #7 "..."` refused, then
        # `press return` submits what the field already held). They are
        # skipped like lines after `done`; the turn goes on.
        rejected = False
        skipped: list[str] = []

        def handle(parsed: list, now: float, ls: float | None) -> None:
            nonlocal n_cmds, done_queued, rejected, unfinished, deferred
            pt = getattr(self.provider, "timing", None)
            headers_t = _mono_to_session(self.clock, getattr(pt, "headers_at", None))
            for p in parsed:
                if done_queued:
                    # `done` ends the turn: lines the model wrote after it never run.
                    self.print(f"ignored after done: {p.raw}")
                    self._log("after_done", turn=turn, raw=p.raw)
                    continue
                if rejected:
                    self.print(f"skipped after a rejected line: {p.raw}")
                    self._log("after_rejected", turn=turn, raw=p.raw)
                    skipped.append(p.raw)
                    continue
                if isinstance(p, Rejected):
                    self.print(f"rejected: {p.raw!r} ({p.reason})")
                    self.feedback.append(f"rejected {p.raw!r}: {p.reason}")
                    self._log("rejected", raw=p.raw, reason=p.reason)
                    rejected = True
                    continue
                n_cmds += 1
                self._turn_commands = n_cmds  # a line went to the dispatcher: this turn is never planned again
                t = ActionTiming(
                    turn=turn,
                    index=n_cmds,
                    command=p.raw,
                    frame_t=obs_t,
                    request_t=request_t,
                    headers_t=headers_t,
                    line_start_t=ls if ls is not None else now,
                    line_done_t=now,
                )
                self.print(f"cmd {turn}.{n_cmds}  {p.raw}")
                context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
                if deferred or (not self._client_stale and self.needs_focus(p) and self.focus_due()):
                    # A focus report for the last line that ran is on its way:
                    # the dispatcher waits for it briefly (await_focus), then
                    # plans and assesses this line, and every line after it in
                    # order. Only when assess runs changes, never what it decides.
                    deferred = True
                    unfinished += 1
                    queue.put_nowait((p, t, None, None))
                    if p.verb == "done":
                        done_queued = True  # lines after done are ignored, as when nothing waits
                    continue
                plan = self._plan(p)
                assessment = asyncio.create_task(self.gate.assess(p, frame, context, **plan))
                assessments.append(assessment)
                unfinished += 1
                queue.put_nowait((p, t, assessment, plan))
                if p.verb == "done":
                    done_queued = True

        guard = StreamGuard()
        streamed_say: str | None = None  # the words of the say line streaming now, as last shown
        streamed_any = False  # this reply showed a say line's words before the line was complete
        streamed_at = 0.0  # time.monotonic() of the last words shown
        try:
            while (raw_chunk := await self._next_chunk(stream)) is not None:
                now = self.clock.now()
                if self.killswitch.stopped or self.interrupted.is_set():
                    stopped = True
                    break
                # Each part of the reply once, in order: a repeated or
                # reordered chunk, or a retried reply, never runs a line twice.
                chunk = guard.feed(raw_chunk)
                if guard.diverged is not None:
                    self.print(f"reply not trusted: {guard.diverged}; stopping this turn")
                    self._log("stream_diverged", turn=turn, why=guard.diverged)
                    self.feedback.append(
                        "Your reply started over with different lines after some had already run. "
                        "Look at the new screenshot and plan from there."
                    )
                    stopped = True
                    break
                if not chunk:
                    continue
                text_parts.append(chunk)
                if line_start is None and chunk.strip():
                    line_start = now
                if "\n" in chunk:
                    parsed = parser.feed(chunk)
                    handle(parsed, now, line_start)
                    line_start = now if parser.buffer.strip() else None
                    if streamed_say is not None:
                        # The streamed line is complete. Run as a say line,
                        # it replaces its words when it runs; read as anything
                        # else (rejected, prose), its words go now.
                        first = parsed[0] if parsed else None
                        if not (isinstance(first, Command) and first.verb == "say"):
                            self.say_stream.withdraw()
                        streamed_say = None
                else:
                    parser.feed(chunk)
                if self.say_stream is not None and parser.buffer.strip():
                    # A say line still streaming shows its words at once, but
                    # only when it is the next line to run (every line before
                    # it in this reply has run) and nothing has ended the
                    # reply: the words come in the same order and in the same
                    # cases as the complete line would. Its complete line
                    # still runs as before and replaces them.
                    words = (
                        say_so_far(parser.buffer, parser)
                        if not (unfinished or done_queued or rejected or self._refused_turn)
                        and self._hold is None  # an overlapped step_done may still end the task
                        and not self._stopping()
                        else None
                    )
                    # The first words at once, then at most one update per
                    # SAY_STREAM_GAP_S: the card types on slower than a model
                    # writes, so more would only cost the stream time.
                    if (
                        words is not None
                        and words != streamed_say
                        and (streamed_say is None or time.monotonic() - streamed_at >= SAY_STREAM_GAP_S)
                    ):
                        streamed_say, streamed_at = words, time.monotonic()
                        streamed_any = True
                        await self.say_stream.partial(words)
            else:
                if guard.missing:
                    # A gap that was never filled: the lines after it never run.
                    self.print(f"reply incomplete: {guard.missing} chunk(s) arrived after a gap that never filled")
                    self._log("stream_gap", turn=turn, waiting=guard.missing)
                    self.feedback.append("Part of your reply was lost in transit; the lines after it did not run.")
                elif not guard.text.strip() and not self._stopping():
                    # A stream of role or usage events can end normally. Sending
                    # the screen again with command feedback would waste a turn.
                    raise ProviderError("the planner returned no text")
                elif getattr(getattr(self.provider, "timing", None), "truncated", False) and parser.buffer.strip():
                    # The reply stopped at the token limit in the middle of a
                    # line: `click 640 300` cut to `click 640 3` is a valid
                    # command the model never meant. The finished lines ran.
                    cut = parser.buffer.strip()
                    parser.buffer = ""
                    self.print(f"reply cut at the token limit: {cut[:80]!r} did not run")
                    self._log("reply_cut", turn=turn, raw=cut)
                    self.feedback.append(
                        f"Your reply was cut off at the token limit, so its last line {cut[:80]!r} did not run. "
                        "Resend that command, and keep replies shorter."
                    )
                else:
                    handle(parser.flush(), self.clock.now(), line_start)
            queue.put_nowait(None)
            await disp_task
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(exc, Exception):
                # The dispatcher re-raises its own failures here too; only the
                # stream's are the model's.
                failed = disp_task.done() and not disp_task.cancelled() and disp_task.exception() is exc
                self._model_failed = not failed
                detail = error_text(exc, limit=500)
                self.print(f"provider error: {detail[:300]}")
                self._log("provider_error", error=detail)
            children = [disp_task, *assessments, *watchers]
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            stopped = True  # close the model stream below
            raise
        finally:
            if streamed_any and self.say_stream is not None:
                # Every line of this reply has run or never will: words shown
                # for a say line that did not run go away (a no-op after it ran).
                self.say_stream.withdraw()
            self._lines_after = lambda: None
            stop_task.cancel()
            if replan_task:
                replan_task.cancel()
            if prefetched:
                self.gate.drop_prefetched()  # a guess no line of this reply used
            aclose = getattr(stream, "aclose", None)
            if stopped and aclose:
                try:
                    await aclose()
                except Exception:
                    pass
        pt = getattr(self.provider, "timing", None)
        ttft = None
        if pt is not None and pt.first_token_at is not None:
            ttft = (pt.first_token_at - pt.request_start) * 1000
        self._log(
            "turn_done",
            turn=turn,
            commands=n_cmds,
            text="".join(text_parts),
            prose=parser.prose[-5:],
            ttft_ms=ttft,
            input_tokens=getattr(pt, "input_tokens", None),
            output_tokens=getattr(pt, "output_tokens", None),
            repeated_chunks=guard.repeats,
            reordered_chunks=guard.reordered,
            restarts=guard.restarts,
        )
        await self.model_called(turn=turn, timing=pt, images=len(images))
        if skipped:
            shown = "; ".join(repr(raw[:80]) for raw in skipped[:5]) + ("; ..." if len(skipped) > 5 else "")
            self.feedback.append(
                f"The {len(skipped)} line(s) after the rejected line did not run: {shown}. "
                "Look at the new screenshot and plan from there."
            )
        if n_cmds == 0 and not cut and not skipped and not stopped:
            self.feedback.append("Your last reply had no valid command lines. Reply with commands only.")
            if parser.prose:
                self.print(f"model prose (ignored): {parser.prose[-1][:160]!r}")
        # App-response watchers keep running into the next turn: they only
        # fill in clocks, and the loop waits for the screen to react itself.
        # The dispatcher may have stopped after the provider's last chunk.
        return n_cmds, stopped or self.killswitch.stopped

    def _prefetch_first_press(self, frame: Frame, table) -> bool:
        """Guess the first press of this reply (first_press.py) and have the
        gate ask its risk question now, as it would ask it for that line:
        only for a line the gate would ask the decider about. True when it
        asked."""
        if table is None or self.cfg.guide or not hasattr(self.gate, "prefetch_risk"):
            return False
        n = first_press.guess(self.task, first_press.candidates(table))
        if n is None:
            return False
        cmd = parse_line(f"press #{n}", width=frame.width, height=frame.height, elements=table)
        held = frozenset(self._planned_held)
        context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
        gate = self.gate
        if (
            not isinstance(cmd, Command)
            or gate.rule_check(cmd, held) is not None
            or gate.always_ask(cmd, "", (), context, list(table.elements.values()))
            or not gate.needs_risk_check(cmd, held)
            or gate.fast_allow(cmd, held) is not None
        ):
            return False
        gate.prefetch_risk(cmd, frame, context)
        return True

    def _asked(self) -> bool:
        """This turn said something and did nothing else: no action, no wait,
        no pointing or inspecting, no done."""
        return "say" in self._turn_verbs and self._turn_verbs <= {"say", "note", "task"}

    def _opened_again(self, cmd: Command) -> float | None:
        """Seconds since this `open` line's address opened, when that open
        was the last acting line that ran and it is under OPEN_AGAIN_S; None
        otherwise (an app name, another address, another line ran since, or
        long enough ago). Dry run opens nothing, so it never skips."""
        text = cmd.args.get("text", "")
        if self.cfg.dry_run or not isinstance(text, str) or not SCHEME.match(text.strip()):
            return None
        if self._last_open_url is None or self._last_open_url[0] != open_address(text):
            return None
        at = self._last_open_url[1]
        ago = self.clock.now() - at
        return ago if 0 <= ago < OPEN_AGAIN_S else None

    def _repeats(self, cmd: Command) -> bool:
        """Record an action line; True when it should not run: the last two
        turns ran these same actions and this turn is starting a third copy."""
        i = len(self._turn_actions)
        self._turn_actions.append(cmd.as_written)
        self._turn_action_verbs.append(cmd.verb)
        if cmd.verb in ("type", "el_type"):  # parsed: `write` and `type"x"` count too
            self._turn_typed = True
            text = cmd.args.get("text", "")
            self._turn_typed_texts.append(text)
            self._turn_submits = has_line_break(text) or "\t" in text or "\x19" in text
        elif self._turn_typed and cmd.verb == "press" and (RETURN_KEYS | {"tab"}) & set(cmd.args.get("keys", ())):
            self._turn_submits = True
        if cmd.verb == "press" and self._opens_app_search(cmd):
            self._turn_launches = True
        if self._repeat_streak < 1:
            return False
        # One more copy of the line skipped just before it is part of the same
        # third attempt, even past the end of the last turn's actions: with the
        # in-reply cap (SAME_LINE_LIMIT) the last turn recorded only the copies
        # up to the cap, and the copies after them must not run a new batch.
        return self._turn_actions == self._prev_actions[: i + 1] or self._repeat_tail == cmd.as_written

    def _same_line_stuck(self, cmd: Command) -> bool:
        """True when `cmd` is one more copy of the action line this reply has
        run SAME_LINE_LIMIT times in a row while the screen showed no change
        for SAME_LINE_QUIET_S. A different action line starts a new count; a
        changed frame resets it, so a click that keeps changing the screen (a
        stepper's "+", a game move) runs every time. Dry run and Guide act on
        nothing, and routine steps and instant commands (no model turn) are
        not a model repeating itself, so they never skip here."""
        if self.cfg.dry_run or self.cfg.guide or self._turn_no < 1:
            return False
        changes = getattr(self.ring, "changes", None)
        now = self.clock.now()
        if cmd.as_written != self._same_line or changes != self._same_changes:
            self._same_line, self._same_changes, self._same_since = cmd.as_written, changes, now
            self._same_count = 0
        if self._same_count >= SAME_LINE_LIMIT and now - self._same_since >= SAME_LINE_QUIET_S:
            return True
        self._same_count += 1
        return False

    def _repeats_typing(self) -> bool:
        """This turn types exactly what the last turn that acted typed, with
        the same actions around it. A field that keeps its text holds it once
        more after each copy, so the screen changes: that is no progress, and
        no reason to believe a done (public #1313). Typing that leaves the
        field with Return or Tab (typed or pressed) is not appended to: an
        installer's "y" then Return, or N/A then Tab in field after field of a
        form, is progress when the screen moves."""
        return self._turn_typed and not self._turn_submits and self._turn_actions == self._prev_actions

    def _same_text_typed(self) -> bool:
        """This turn typed the same texts, in the same order, as the last turn
        that acted, whatever the lines around them say."""
        return bool(self._turn_typed_texts) and self._turn_typed_texts == self._prev_typed_texts

    def _opens_app_search(self, cmd: Command) -> bool:
        """`cmd` presses the app search shortcut of this platform (Start,
        Spotlight, the GNOME or KDE launcher). The search drawing itself, and
        the window the Return after it opens, change the screen every time,
        so a turn that launches cannot use a changed screen as a sign of
        progress (public #2997: Start, "Calculator", Return in every turn,
        one more Calculator window each time). Any error is no: the turn is
        then judged as before."""
        try:
            if self.gate.held:
                return False  # another chord than the line says
            platform = resolve_platform(self.cfg.platform)
            if chord_keys(cmd.args.get("keys", ())) not in APP_SEARCH_COMBOS.get(platform, ()):
                return False
            return platform != "linux" or linux_desktop_has_launcher()
        except Exception:
            return False

    def _starts_windows_search(self, cmd: Command) -> bool:
        """`cmd` presses a Start key on Windows (win, win+s, ctrl+esc): the
        Start search opens, but not at once (public #3045)."""
        if cmd.verb != "press" or self.cfg.dry_run:
            return False
        try:
            return resolve_platform(self.cfg.platform) == "windows" and self._opens_app_search(cmd)
        except Exception:
            return False

    @staticmethod
    def _key_line(cmd: Command) -> bool:
        """A line whose keys go wherever keyboard focus is: typing, a key
        press, or holding a key (not the mouse button)."""
        if cmd.verb in ("type", "press"):
            return True
        return cmd.verb == "hold" and cmd.args.get("key") != "mouse"

    def _start_in_front(self, fresh: bool = False) -> bool:
        """The client reports the Start search (SearchHost, Start) in front.
        `fresh`: only from a report read after the last line that moved
        focus (`fresh_front`)."""
        try:
            front = self.fresh_front() if fresh else self.frontmost_app()
            return isinstance(front, str) and bool(APP_SEARCH_APPS["windows"].search(front.strip()))
        except Exception:
            return False

    async def _start_open_now(self) -> bool:
        """Right before a Start-key line: Start or its search is in front, so
        the key would close it (public #2912). Read now: a client report read
        after the last line that moved focus names it (an older one may
        predate a Return that closed Start), or the CLI's own front reader
        sees a Start search window (`transient_front` "search"). Unknown is
        no: the key goes out as before."""
        if self._start_in_front(fresh=True):
            return True
        if self.front_app is None:
            return False
        try:
            return await asyncio.to_thread(self._front_kind) == "search"
        except Exception:
            return False

    async def _hold_for_start(self, cmd: Command) -> None:
        """Right after a Start-key line, hold the next key line until Start
        shows: a changed frame since the Start key, or the Start search in
        front; at most START_HOLD_S after the Start key. Any other action
        line ends the hold: a click picks its own target. Only a wait, a
        drawing or a line that does nothing on screen keeps it for the next
        key line. The line is sent after the cap either way; what it reached
        is judged as before."""
        pending = self._start_key
        if pending is None:
            return
        if not self._key_line(cmd):
            if cmd.verb in MUTATING:
                self._start_key = None
            return
        self._start_key = None
        sent, changes0 = pending
        loop_ = asyncio.get_running_loop()
        deadline = sent + START_HOLD_S

        def shows() -> bool:
            return getattr(self.ring, "changes", 0) > changes0 or self._start_in_front()

        seen = shows()
        while not seen and not self._stopping() and (left := deadline - loop_.time()) > 0:
            await asyncio.sleep(min(START_HOLD_POLL_S, left))
            seen = shows()
        self._log("start_hold", line=cmd.verb, ms=round((loop_.time() - sent) * 1000), seen=seen)

    def _chat_context(self) -> bool:
        """Return or a Send button here may send a message: the app is a chat
        or mail app, or the task is about sending one."""
        apps = (self.notes_app(), self.frontmost_app(), self._opened)
        if any(isinstance(a, str) and CHAT_APPS.search(a) for a in apps):
            return True
        return bool(SEND_TASK.search(getattr(self, "task", "") or ""))

    def _opener_after(self, cmd: Command) -> str:
        """After this line ran, keys may go to the app search ("app") or a
        browser's address bar ("address"): its shortcut was pressed, and
        nothing but typing, picking a result or editing the text came since.
        The shortcut again closes the app search. In a chat app cmd+l is no
        address bar, and with no app known it may be one. On Linux, Super
        opens an app search only on GNOME and KDE. The key alone does not
        show it opened: `_opener_seen` still has to. Fails closed: when it
        cannot tell (an unknown platform or desktop, an app that cannot be
        read, any error), it says "", so the next Return counts as a send."""
        try:
            return self._opener_check(cmd)
        except Exception:
            return ""

    def _opener_check(self, cmd: Command) -> str:
        v, a = cmd.verb, cmd.args
        if v == "type":
            keeps = not has_line_break(a["text"]) and leaves_field_at(a["text"]) < 0
            return self._in_opener if keeps else ""
        if v != "press":
            return self._in_opener if v not in MUTATING else ""
        platform = resolve_platform(self.cfg.platform)
        keys = chord_keys(a["keys"])
        if self.gate.held:
            return ""  # another chord than the line says
        if keys in APP_SEARCH_COMBOS.get(platform, ()):
            if platform == "linux" and not linux_desktop_has_launcher():
                return ""
            return "" if self._in_opener else "app"
        if keys in ADDRESS_BAR_COMBOS.get(platform, ()):
            apps = [
                app for app in (self.notes_app(), self.frontmost_app(), self._opened) if isinstance(app, str) and app
            ]
            return "address" if apps and not any(CHAT_APPS.search(app) for app in apps) else ""
        return self._in_opener if (keys <= OPENER_KEYS or keys in OPENER_COMBOS) else ""

    def _opener_seen(self, focused: list[dict]) -> bool:
        """Is the app search or address bar a shortcut opened (`_in_opener`)
        on screen now? Only when the brain can see it: what has focus (as
        planned, or as the client reports it now) is a search field, such as
        Spotlight's, Start's or a browser's address and search bar, or, for
        the app search, the launcher itself is the app in front. A shortcut
        that opened nothing (Super on i3, cmd+space bound to something else)
        leaves focus in the chat box, where Return sends. Fails closed: any
        error is no."""
        if not self._in_opener:
            return False
        try:
            fields = [f for f in (*focused, *self._focused()) if isinstance(f, dict)]
            if any(is_search_field(f) for f in fields):
                return True
            if self._in_opener != "app":
                return False
            front = self.frontmost_app()
            launcher = APP_SEARCH_APPS.get(resolve_platform(self.cfg.platform))
            return bool(launcher and isinstance(front, str) and launcher.search(front.strip()))
        except Exception:
            return False

    def _return_send(self, cmd: Command, focused: list[dict]) -> tuple[str, list[dict]] | None:
        """For Return (or Enter, held or pressed, with or without modifiers,
        or a typed line break): the text typed before it and the field it
        lands in. None for any other line."""
        v, a = cmd.verb, cmd.args
        if v == "press":
            return (self._typed, focused) if RETURN_KEYS & set(a.get("keys", [])) else None
        if v == "hold":
            return (self._typed, focused) if a.get("key") in RETURN_KEYS else None
        if v in ("type", "el_type"):
            text = a.get("text", "")
            if not has_line_break(text):
                return None
            if v == "el_type" and isinstance(a.get("element"), dict):
                focused = [a["element"]]
            return self._typed + re.split(r"[\r\n]", text, maxsplit=1)[0], focused
        return None

    @staticmethod
    def _presses_focused(cmd: Command) -> bool:
        """Space or Return reaching what has focus: pressed or held (Space
        with Shift at most; Cmd+Space is a shortcut), or typed (a space or a
        line break)."""
        v, a = cmd.verb, cmd.args
        if v == "press":
            keys = set(a["keys"])
            return bool(keys & RETURN_KEYS) or ("space" in keys and keys <= {"space", "shift"})
        if v == "hold":
            return a.get("key") in FOCUS_KEYS or a.get("key") in RETURN_KEYS
        return v == "type" and (" " in a["text"] or has_line_break(a["text"]))

    def _sends(self, cmd: Command, focused: list[dict]) -> bool:
        """This line may send a message. In any app: a click or press on a
        control named Send, Submit, Post or Reply, and Return after typing in
        a field named for a message (Message, Reply, Compose, Comment, Post).
        In a chat context (a chat or mail app, or a task about sending): any
        Return outside a search field, the app search and an address bar
        (`_opener_after`, once `_opener_seen`), and a click on an element
        the brain cannot name (no element table, as in Drive, or an unnamed
        icon) right after typing, which may be the Send button. Return in Numbers, a
        terminal, an editor or a form sends nothing. `focused` is what had
        focus when the line was planned. Space or Return (pressed, held or
        typed) on a focused control named Send presses it, as a click does."""
        v, a = cmd.verb, cmd.args
        if self._presses_focused(cmd) and any(
            SEND_TARGET.search(n) for f in focused if not _takes_text(f) for n in element_names(f)
        ):
            return True
        ret = self._return_send(cmd, focused)
        if ret is not None:
            before, fields = ret
            if fields and all(is_search_field(f) for f in fields):
                return False  # Return in a search field finds a chat, it sends nothing
            chord = (chord_keys(a.get("keys", [])) | self.gate.held) & CHORD_MODIFIERS
            if (
                self._in_opener
                and v != "el_type"
                and not chord
                and not any(is_message_field(f) for f in fields)
                and self._opener_seen(fields)
            ):
                return False  # a plain Return in the app search or an address bar opens an app or a page
            if not chord and self._in_mail_field(fields):
                return False  # a plain Return in an email's fields sends nothing
            if self._chat_context():
                return True
            return bool(before.strip()) and any(is_message_field(f) for f in fields)
        if v in ("click", "double", "el_press"):
            # A pixel click counts by every element the gate judges it by
            # (_gate_hits): a hidden "Send" under a visible row still sends.
            if v == "el_press":
                els = [a.get("element")]
            else:
                els = self._gate_hits(a["x"], a["y"]) if "x" in a else []
            names = [n for el in els if isinstance(el, dict) for n in element_names(el)]
            if any(SEND_TARGET.search(n) for n in names):
                return True
            return not names and bool(self._typed_since_click.strip()) and self._chat_context()
        if v == "press":
            return self._mail_send_shortcut(a.get("keys", []))
        return False

    def _mail_apps(self) -> list[str]:
        """The app names the brain knows here (notes app, app in front)."""
        return [a.strip() for a in (self.notes_app(), self.frontmost_app()) if isinstance(a, str) and a.strip()]

    def _in_mail_field(self, fields: list[dict]) -> bool:
        """Is every focused field one of an email's, where a plain Return
        sends nothing (public #2989)? Never while a chat app is known here.
        A field whose whole shown name (title, label, placeholder) is the body
        or the recipients, in any app (Gmail in a browser). In a mail app also
        the subject, and an unnamed multi-line area (the body) in a mail app
        with no chat tab. A field named for a message ("Comment", "Reply")
        still counts. Fails closed: no field, or any error, is no, so the
        Return still counts as a send."""
        try:
            if not fields or not all(isinstance(f, dict) for f in fields):
                return False
            apps = self._mail_apps()
            known = [*apps, *([self._opened] if isinstance(self._opened, str) else [])]
            if any(CHAT_APPS.search(MAIL_APPS.sub("", a)) for a in known):
                return False  # a chat app (in front, noted or just opened), or one with mail in its name
            in_mail = bool(apps) and all(MAIL_APPS.search(a) for a in apps)
            mail_only = bool(apps) and all(MAIL_ONLY_APPS.search(a) for a in apps)

            def email_field(f: dict) -> bool:
                names = [v.strip() for k in SHOWN_NAME_KEYS if isinstance(v := f.get(k), str) and v.strip()]
                if names and all(MAIL_FIELD_NAME.search(n) for n in names):
                    return True
                if not in_mail or is_message_field(f):
                    return False
                if names:
                    return all(MAIL_APP_FIELD_NAME.search(n) for n in names)
                return mail_only and str(f.get("role") or "") in MULTILINE_ROLES

            return all(email_field(f) for f in fields)
        except Exception:
            return False

    def _mail_send_shortcut(self, keys: list[str]) -> bool:
        """A send chord the gate knows (Mail's Cmd+Shift+D, Outlook's Alt+S),
        pressed while a mail app is in front, counts as a send there. Return
        chords count already. Any error is no: other lines still count."""
        try:
            pressed = chord_keys(keys) | chord_keys(self.gate.held)
            if "return" in pressed or pressed not in getattr(self.gate, "send_combos", ()):
                return False
            apps = self._mail_apps()
            return bool(apps) and all(MAIL_APPS.search(a) for a in apps)
        except Exception:
            return False

    def _note_typed(self, cmd: Command, focused: list[dict], sent: bool) -> None:
        """Keep the text typed since the last Return and since the last click,
        which tell a send from a bare Return or a click."""
        v, a = cmd.verb, cmd.args
        if v in ("type", "el_type"):
            text = a.get("text", "")
            if v == "el_type" and isinstance(a.get("element"), dict):
                focused = [a["element"]]
            parts = re.split(r"[\r\n]", text)
            self._typed = (self._typed + text)[-500:] if len(parts) == 1 else parts[-1]
            in_opener = v == "type" and self._opener_seen(focused)
            if not in_opener and not (focused and all(is_search_field(f) for f in focused)):
                self._typed_since_click = (self._typed_since_click + text)[-500:]
        elif (v == "press" and RETURN_KEYS & set(a.get("keys", []))) or (v == "hold" and a.get("key") in RETURN_KEYS):
            self._typed = ""
        elif v in ("click", "double", "el_press"):
            self._typed_since_click = ""
        if sent:
            self._typed = self._typed_since_click = ""
        self._in_opener = self._opener_after(cmd)

    def _send_key(self, cmd: Command, focused: list[dict]) -> tuple[str, str, str]:
        """What a send sends: how (Return, or the click line), the app and
        element it lands on, and the text typed before it (so Return after a
        contact search and Return after the message are two different
        sends). Press return, press enter, cmd+return, hold return and a
        typed line break are all one Return; case and spacing do not
        count."""
        v, a = cmd.verb, cmd.args
        app = next((x for x in (self.notes_app(), self.frontmost_app(), self._opened) if isinstance(x, str)), "")
        ret = self._return_send(cmd, focused)
        els: list[dict | None]
        if ret is not None:
            how, (typed, els_) = "return", ret
            els = list(els_)
        else:
            how, typed = cmd.as_written, self._typed_since_click
            if v in ("click", "double"):
                els = self._gate_hits(a["x"], a["y"]) if "x" in a else []
            else:
                els = [a.get("element")]
        where = " ".join(element_describe(e) for e in els if isinstance(e, dict))
        return norm_send(how), norm_send(f"{app}: {where}"), norm_send(typed)

    def carry_sends(self, earlier: "Brain") -> None:
        """A routine that hands off to the planner gets a new brain: the
        sends the routine ran count as sent in an earlier turn."""
        self._sent = [(0, key) for _, key in earlier._sent] + self._sent

    def _resend_verdict(self, cmd: Command, v: Verdict, sends: tuple[str, str, str] | None) -> Verdict:
        """A send asks the user first, even with confirmations off, when an
        earlier turn already sent (a model that did not see its message go
        through sends it again, public #95), or when the same send to the
        same target already ran in this task, approved or not. Typing the
        text and then pressing Return in one turn is one send."""
        if sends is None or v.action == "deny":
            return v
        earlier = [t for t, _ in self._sent if t < self._turn_no]
        same = [t for t, key in self._sent if key == sends]
        if not earlier and not same:
            return v
        if same:
            reason = f"sends again: the same message to the same place was already sent in turn {same[0]}"
        else:
            reason = f"sends again: a message was already sent in turn {earlier[0]} of this task"
        self.print(f"  {cmd.raw}: {reason}, asking")
        if v.force:
            # It already always asks (credentials, a signature, a payment):
            # keep that reason first, it is the stronger one.
            return replace(v, action="confirm", reason=f"{v.reason}; {reason}")
        return Verdict("confirm", reason, v.risk, v.decision_ms, v.backend, force=True)

    def _blind_commit_verdict(self, cmd: Command, v: Verdict) -> Verdict:
        """A pixel click the gate cannot name asks when it may send, submit
        or pay. With no element table (Drive, Background with an empty one)
        nothing names what lands under the click, so a decider that scores
        it 0 let a click on Mail's Send arrow or a form's Submit button
        through unasked (prd4; the same on v0.3.1). In a task about paying
        it asks at every such click, as a named Pay button does, even with
        confirmations off. Otherwise it asks once something was typed in this
        task (a message composed, a form filled) and the task commits
        something (COMMIT_TASK) or the app is a chat or mail app or a
        browser; the clicks that open a compose window or a field before
        that run as before. Stricter only: it never lowers a verdict, and it
        stays as a floor once these modes have a table. Apart from paying it
        follows the confirmations switch like a named Send.

        A table names the click only when one of its elements in view is
        under the point (`_hit`). A click where none is (a page's unlabeled
        control, a web area with no AX tree, a row behind another app's
        window) is as blind as one with no table: Background on the whole
        screen has a table in every session, so the floor holds there too."""
        if v.action != "allow" or cmd.verb not in ("click", "double") or "x" not in cmd.args:
            return v
        table = self.table
        named = table is not None and bool(table.elements)
        if named and self._hit(cmd.args["x"], cmd.args["y"]) is not None:
            return v  # a table element is under the click; the gate judged the click by it
        task = getattr(self, "task", "") or ""
        pays = bool(PAY_TASK.search(task))
        if not pays:
            typed_here = getattr(self.gate, "typed_in_task", False) or bool(self._typed_since_click.strip())
            apps = (self.notes_app(), self.frontmost_app(), self._opened)
            commit = None if typed_here else self._task_commit(task, apps)
            allowed = getattr(self, "_commits_allowed", set())
            if commit is not None and commit not in allowed:
                # Nothing typed, so the rule below cannot tell the click
                # that opens a compose window from the one that sends a draft,
                # a filled form or a canned reply. Ask once, about the commit
                # itself: a yes allows it for this task (later clicks follow
                # the rule below), a no stops the task.
                if getattr(self.gate, "confirmations", True) is False:
                    return v
                allowed.add(commit)
                self._commits_allowed = allowed
                reason = f"{TASK_COMMIT_ASK}{commit}. Allow Freefall to do it?"
                self.print(f"  {cmd.raw}: no element table, asking about the task: {reason}")
                return Verdict("confirm", reason, v.risk, v.decision_ms, v.backend)
            in_app = any(isinstance(a, str) and (CHAT_APPS.search(a) or is_browser(a)) for a in apps)
            if not (typed_here and (COMMIT_TASK.search(task) or in_app)):
                return v
        if not pays and getattr(self.gate, "confirmations", True) is False:
            return v
        reason = (
            "no table element at this point: this click may press Send, Submit or Pay"
            if named
            else "no element table: this click may press Send, Submit or Pay"
        )
        self.print(f"  {cmd.raw}: {reason}, asking")
        return Verdict("confirm", reason, v.risk, v.decision_ms, v.backend, force=pays)

    @staticmethod
    def _task_commit(task: str, apps) -> str | None:
        """What the task commits that a pixel click may do, as the task-level
        confirmation words it ("send a message", "submit a form"), or None:
        COMMIT_TASK, or a mail app (front, notes or opened) and a task that
        names sending. COMMIT_TASK's pay words alone name nothing here
        (PAY_TASK asks at every click before this)."""
        if COMMIT_TASK.search(task):
            for words, kind in COMMIT_KINDS:
                if words.search(task):
                    return kind
            return "send a message" if NAMES_SEND.search(task) else None
        if NAMES_SEND.search(task) and any(isinstance(a, str) and MAIL_APPS.search(a) for a in apps):
            return "send a message"
        return None

    @staticmethod
    def _resends(verdict: Verdict) -> bool:
        """The verdict asked because the line would send again."""
        return "sends again: " in verdict.reason

    def _draw_only_done(self) -> bool:
        """Done after a run that only drew (box, circle, ...): a drawing
        changes nothing in the app, so it does not do a task that asks for an
        action (live: `box ... "Skip ad"` then done "Skipped the ad."). A task
        that asks to be shown something (show me, where, circle, highlight)
        may be done by a drawing alone, and a question may be done by a
        drawing with a spoken answer (say or answer). Saying "Skipping the
        ad." does not skip it."""
        if self.cfg.guide or self.cfg.dry_run or not self._drew or self._ran_action:
            return False
        task = getattr(self, "task", "") or ""
        if show_task(task):
            return False
        if self._draw_refused and self._answered:
            # After a refusal the model said, with answer, that the task only
            # asked to show something: the drawing and its answer are the reply.
            return False
        return not (self._spoke and QUESTION_TASK.search(task))

    def _after_repeat(self, changes0: int | None, result: RunResult) -> bool:
        """After a turn: the repeat guards, then the no-progress guard. True
        when the run is stuck."""
        if self._repeat_check(changes0, result):
            self._prev_turn_lines = list(self._turn_lines)
            return True
        return self._still_check(changes0, result)

    def _still_check(self, changes0: int | None, result: RunResult) -> bool:
        """The no-progress guard (STILL_TURNS_LIMIT): True when this was the
        last of that many turns in a row after which the screen showed no
        change at all. Guide acts on nothing, and Dry run's actions change
        nothing by design, so there only the same say again counts. A turn
        whose start count is unknown is never still."""
        lines, prev = list(self._turn_lines), self._prev_turn_lines
        self._prev_turn_lines = lines
        if self.cfg.guide:
            return False
        took_over = self.interrupted.is_set() and any(r.startswith("user") for r in self._interrupted_reasons())
        if took_over or changes0 is None or getattr(self.ring, "changes", changes0) > changes0 or self._table_moved():
            # A takeover during the turn is the user acting: as a change.
            self._still_streak = 0
            return False
        verbs = [v for v in self._turn_action_verbs if v not in draw.ALL_DRAW_VERBS]
        if verbs and self.cfg.dry_run:
            return False  # its actions post nothing: neither counts nor resets
        if any(v not in STILL_VERBS for v in verbs):
            # A key, typing or an open can land in an app behind the window
            # in front (Background mode) and show nowhere: maybe progress.
            self._still_streak = 0
            return False
        # A say and a long wait, again and again, narrate a wait through a
        # still screen (a code mail to come): never counted.
        said_again = (
            not self._turn_actions
            and "say" in self._turn_verbs
            and lines == prev
            and self._turn_wait_ms < STILL_SAY_WAIT_MS
        )
        if not (verbs or said_again):
            return False  # a wait, a look, a drawing or a new question: neither counts nor resets
        self._still_streak += 1
        if self._still_streak >= STILL_TURNS_LIMIT:
            result.status = "stuck"
            # Only pointer lines and drawings reach here as actions; a refused
            # typed line in `lines` stays out of the error, as everywhere.
            what = "; ".join(self._turn_actions) if self._turn_actions else "the same say line again"
            result.error = f"{self._still_streak} {STILL_STUCK}: {what}"[:300]
            result.stuck_reason = (
                f"the last {self._still_streak} turns changed nothing on screen, so the task stopped instead of "
                "trying more of the same. Check the screen, then ask again in other words."
            )
            if self._done_summary is not None:
                # The model said done this turn and it was refused (no change,
                # or step_done): keep its claim, marked unverified, as an
                # unverified run's History note does.
                result.summary = self._done_summary
                claim = " ".join(redact(self._done_summary).split())
                result.stuck_reason = f"{result.stuck_reason} Not verified: {claim}"[:280]
            self._log("still_stuck", turns=self._still_streak, turn=self._turn_no)
            return True
        if self._still_streak == STILL_TURNS_LIMIT - 1:
            self.feedback.append(
                f"Your last {self._still_streak} turns changed nothing on screen. Do something that changes "
                "the screen, write done if the task is already finished, or say what is blocking you. One more "
                "turn that changes nothing ends the task as stuck."
            )
        return False

    def _table_now(self) -> dict[int, dict] | None:
        t = getattr(self.elements, "latest", None)
        return dict(t.elements) if isinstance(getattr(t, "elements", None), dict) else None

    def _table_moved(self) -> bool:
        """The client's element table changed since this turn started: an
        app behind the window in front can change there and not on screen."""
        return self._table0 != self._table_now()

    def _repeat_check(self, changes0: int | None, result: RunResult) -> bool:
        """After a turn: update the repeat streak, warn on the first repeat.
        True when the turn only tried to repeat itself again (every action
        was skipped): the run is stuck. A repeat counts only when the screen
        did not change during the turn: the same click on a wizard's Next, or
        the same scroll down a page, that keeps changing the screen is making
        progress, not stuck. Typing the same text again is never progress,
        whatever the screen does: a field that appends shows the text once
        more after every copy (public #1313). Neither is the same launch from
        the app search: it opens one more window every time (public #2997)."""
        acts = self._turn_actions
        self._retyped = False
        if not acts:
            # A refused line is never recorded as an action, so a planner that
            # keeps writing one (`press win+r` in Background mode) used to burn
            # every turn and end as max_turns with nothing sent (public #1226).
            if self._refused_turn and not self.cfg.guide:
                self._refused_streak += 1
                if self._refused_streak >= REFUSED_TURNS_LIMIT:
                    result.status = "stuck"
                    result.error = f"{REFUSED_STUCK} in {self._refused_streak} turns in a row, so nothing ran"
                    return True
            return False  # a turn without actions (say, wait) neither repeats nor resets
        self._refused_streak = 0
        if self._open_again_skips == len(acts):
            # Every action was an open of the page that just opened: not a
            # repeat of a batch that failed (the page is open), so no repeat
            # warning; twice in a row, the model is not moving on.
            self._open_again_streak += 1
            if self._open_again_streak >= 2:
                result.status = "stuck"
                result.error = (
                    "the page was already open, and opening it again was skipped in 2 turns in a row: "
                    + "; ".join(acts)
                )[:300]
                result.stuck_reason = (
                    "the page was already open, and the model kept asking to open it again instead of finishing."
                )
                return True
            return False
        self._open_again_streak = 0
        # Counted, not timed: a changed frame pushed during the turn can carry
        # the same clock reading as the turn's start where the clock is coarse.
        moved = changes0 is not None and getattr(self.ring, "changes", changes0) > changes0
        # A changed screen does not excuse the same batch when the model said
        # done for it in both turns (a playing video or a sent chat message
        # keeps the screen moving), or when it only draws (a drawing is its
        # own change). One done the verifier refused, then the same click
        # again without done, is a wizard's Next: progress, as on main.
        done = self._done_summary is not None
        drawn_only = all(a.split(" ", 1)[0] in draw.DRAW_VERBS | set(draw.DRAW_ALIASES) for a in acts)
        self._retyped = self._repeats_typing()
        # The same launch again (app search, the same name, Return) opens the
        # search and one more window: the screen moves, but nothing new was done.
        launched = self._turn_launches
        counted = acts == self._prev_actions and (
            not moved or (self._prev_done and done) or drawn_only or self._retyped or launched
        )
        if counted:
            self._repeat_streak += 1
        elif self._repeat_blocked and self._turn_typed and not self._turn_submits and self._same_text_typed():
            # The guard cut this turn short as a third copy, and the model
            # reworded a line around the skip (`press home` became `press
            # ctrl+home`) but typed the same text again: still the same
            # attempt, so the streak stays and a next copy of this turn is
            # skipped. A reset here let a fourth copy run in full (public #95,
            # Run B).
            self._repeat_reworded = True
        else:
            self._repeat_streak = 0
            self._repeat_reworded = False
        self._prev_actions = list(acts)
        self._prev_typed_texts = list(self._turn_typed_texts)
        self._prev_done = done
        if len(self._repeat_blocked) == len(acts):
            result.status = "stuck"
            result.error = ("skipped a third attempt at the same actions: " + "; ".join(self._repeat_blocked))[:300]
            if self._turn_typed and self._repeat_reworded:
                # Copies ran in the reworded turns too: no count to give.
                result.stuck_reason = (
                    "the same text was typed again in several turns, one of them reworded, without finishing the "
                    "task, so it was not typed once more (the field may now hold it more than once). Check the field."
                )
            elif self._turn_typed:
                result.stuck_reason = (
                    "the same text was typed in 2 turns in a row without finishing the task, so it was not "
                    "typed a third time (the field may now hold it twice). Check the field."
                )
            self._log("repeat_stuck", typed=self._turn_typed, turn=self._turn_no)
            return True
        if counted and self._repeat_streak == 1:
            self.feedback.append(
                "You wrote exactly the same actions as last turn: " + "; ".join(acts) + ". They did not finish "
                "the task. Do something different, or say what is blocking you. The same actions again will be "
                "skipped."
            )
        return False

    async def _replan_watch(self, request_t: float) -> None:
        """Mid-stream stale-plan detection: an unexpected screen change (not
        right after our own action) triggers a `needs_replan` question.

        Only a change in the target app's windows (the frontmost app's
        without a target), its alerts or a system prompt counts: a
        notification, another app redrawing or the menu bar clock elsewhere
        on the screen never stops the turn. A change is called outside only
        after a fresh answer from the client that covers every window layer
        (not just normal windows) and shows the same windows as at the start
        of the turn: a dialog opening, moving or closing always counts. In
        Drive mode another app coming to the front always counts, also when
        the front app was not known at the start."""
        checked_seq = 0
        base = self.ring.newest()  # what the planner was shown
        front0 = self.frontmost_app()
        wins0 = await self.target_windows(base) if base is not None else None
        while True:
            await asyncio.sleep(0.1)
            f = self.ring.newest()
            if f is None or not f.changed or f.t <= request_t or f.seq <= checked_seq:
                continue
            if self._last_dispatch_t is not None and f.t - self._last_dispatch_t < 1.0:
                continue
            checked_seq = f.seq
            if self._small_change(f, base):
                continue  # a caret, a counter, the pointer: not a stale plan
            front_moved = not self.cfg.background and self.frontmost_app() != front0
            if not front_moved and wins0 is not None:
                wins = await self.target_windows(f)  # asked again every time: never a stale answer
                if wins is not None and sorted(wins) == sorted(wins0) and self._outside_target(f, base, wins):
                    # A notification, the clock, another app: not this task's windows (#245).
                    self._log("replan_skipped", frame_seq=f.seq, why="outside the target app's windows")
                    continue
            if self._already_changing(f) and await self._same_elements(f, base):
                # The area that changed was already changing (a video, a
                # ticker) and accessibility sees nothing new: the plan still
                # holds, and no frame goes to a model. A change in a new area
                # always gets its frame asked about: a dialog drawn only in
                # pixels, a window of another app or a table past its caps
                # leaves the table as it was.
                self.replans_skipped += 1
                self._log("replan_skipped", frame_seq=f.seq, why="same elements, area already changing")
                continue
            plan = "; ".join(self.confirmed[-6:]) or self.task
            text = f"Task: {self.task}\nPlan so far: {plan}"
            app = self.notes_app()
            if app and not front_moved:
                text += (
                    f'\nThe task works in "{app}". Only a change in its windows can make the plan stale; '
                    "ignore notifications, the menu bar and the clock; a dialog, alert or permission prompt "
                    "over this app still counts."
                )
            answers = await self._decide([dq.needs_replan()], text=text, images=[f])
            if answers and (answers[0].probability or 0) >= 0.6:
                self.print(f"needs_replan p={answers[0].probability:.2f}: stopping this turn")
                self.feedback.append("The screen changed unexpectedly; re-plan from the new screenshot.")
                self.interrupt("needs_replan")
                return

    async def target_windows(self, frame: Frame) -> list[list[int]] | None:
        """Rects ([x, y, w, h] in `frame`'s pixels) of every window that can
        put something in front of the target app (the frontmost app without
        a target): its windows on every layer, its alerts and system prompts.
        None: unknown, or the client reported only normal windows."""
        return None

    @staticmethod
    def _outside_target(f: Frame, base: Frame | None, wins: list[list[int]] | None) -> bool:
        """True when the client's changed rect lies wholly outside the target
        app's windows `wins`. False whenever that is not known for sure: no
        window rects, no changed rect, or, compared with `base`, a window of
        the target app appeared or closed or the captured area changed size."""
        if not wins:
            return False
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        rect = f.meta.get("changed_rect")
        if not (isinstance(rect, list) and len(rect) == 4 and all(type(v) is int for v in rect)):
            return False
        x, y, w, h = rect
        return not any(x < wx + ww and wx < x + w and y < wy + wh and wy < y + h for wx, wy, ww, wh in wins)

    def _already_changing(self, f: Frame, margin: int = 8) -> bool:
        """True when the area that changed in `f` lies inside an area that
        already changed on its own earlier in this task. Records the area
        either way. False for a first change anywhere, or when the client
        did not say where the frame changed."""
        rect = f.meta.get("changed_rect")
        if not (isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect)):
            return False
        x, y, w, h = rect
        known = any(
            x >= ax - margin and y >= ay - margin and x + w <= ax + aw + margin and y + h <= ay + ah + margin
            for ax, ay, aw, ah in self._changing_areas
        )
        if not known:
            self._changing_areas = (self._changing_areas + [list(rect)])[-16:]
        return known

    async def _same_elements(self, f: Frame, base: Frame | None) -> bool:
        """True when the accessibility table read for frame `f` is the one
        this turn planned on: the same elements, names, values, places and
        states. The client reads the tree again after every frame it sends,
        so this costs a short wait (at most 200 ms), not an upload. False
        whenever it cannot tell: no table this turn (full-screen sessions
        send none), no read for this frame yet, a window that opened or
        closed, or a frame of another size."""
        planned = self.table
        if planned is None or self.elements is None or base is None:
            return False
        if f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height):
            return False
        now = await self.elements.wait_for(f.seq, f.width, f.height, timeout=0.2)
        if now is None or now.frame_seq < f.seq:
            return False
        return now is planned or now.table == planned.table or now.elements == planned.elements

    def _small_change(self, f: Frame, base: Frame | None = None) -> bool:
        """True when the client says only a small region changed ([] = none).

        Never small when, compared with `base`, a window appeared or closed
        (the client's window count) or the captured area changed size: a
        dialog or sheet matters however few pixels it covers."""
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        rect = f.meta.get("changed_rect")
        if not isinstance(rect, list):
            return False
        if not rect:
            return True
        if len(rect) != 4:
            return False
        return rect[2] * rect[3] < self.cfg.replan_min_area * f.width * f.height

    def _act_or_wait(self, judge: settle.WaitJudge | None = None) -> settle.ActOrWait:
        def table(frame: Frame):
            return self.elements.for_frame(frame.width, frame.height) if self.elements is not None else None

        return settle.ActOrWait(
            self.ring,
            judge or self.wait_judge,
            self.clock,
            # Only Esc twice (or another stop) ends a wait: a pending interrupt
            # (a refused or rejected line) is handled at the next loop pass,
            # and must not cut the settle short and read as "no change".
            stopped=lambda: self.killswitch.stopped,
            table=table,
            other_acting=self.other_acting,
        )

    def _note_wait(self, kind: str, step: settle.StepWait) -> None:
        self.last_wait = step
        self._log(
            "act_or_wait",
            step=kind,
            judge=self.wait_judge.name,
            waited_ms=round(step.waited_s * 1000),
            reason=step.reason,
            waits=step.waits[:8],
            asks=step.asks,
        )

    async def _wait_line(self, cmd: Command, frame: Frame, verdict: Verdict) -> ExecResult:
        """`wait MS`, the planner's own wait.

        It runs in full, exactly as before (through the executor, so the
        client's own checks and its wait apply), unless every line after it
        in this turn or command batch is known (the reply has ended) and none
        aims at a screen point or a key: element lines (`press #12`, whose
        target the client re-reads and refuses when it changed), and lines
        that post no input. Only then may it end early, once the screen has
        changed twice since the step's last action and then stayed still
        (settle.wait_line_rule), never later than MS. A pixel click or a key
        after a wait always gets the full wait, and with it the stale-target
        check on a frame that old (server/dispatch.py `stale`)."""
        if not settle.may_end_early(self._lines_after()):
            return await self.executor.execute(_flagged(cmd, verdict), frame)
        # The client's checks for the line (mode, frame hold, a stop) run as
        # for any wait; only the time is left to the act-or-wait decision.
        res = await self.executor.execute(_flagged(Command("wait", {"ms": 0}, "wait 0", cmd.index), verdict), frame)
        res.command = cmd
        if res.error:
            return res
        cap = cmd.args["ms"] / 1000
        now = self.clock.now()
        last = self._last_dispatch_t
        since = last if last is not None and last >= self._step_start_t else now
        client_t = self._last_dispatch_client_t if since != now else None
        step = await self._act_or_wait().wait(since, client_t=client_t, **settle.wait_line_rule(cap))
        self._note_wait("wait_line", step)
        if step.reason == "stopped":
            res.error = "stopped by kill switch"
        res.posted_t = self.clock.now()
        return res

    async def _settle(self) -> bool:
        """Wait (bounded) until the screen shows a reaction to our last action.
        True when a click or a Return since the last settle changed nothing on
        screen (public #624): the model is told, and a done written after it
        is not taken as done.

        A client's frame can reach the brain before the action's
        acknowledgement; when the client says when it posted the input and
        when each frame was captured, that frame counts (ring.shows_after).

        Once the screen reacted, one act-or-wait decision (brain/settle.py)
        holds the next observation while a page loads, a sheet slides in or
        another agent acts, at most settle.SETTLE_EXTRA_S past it; when nothing
        is in progress it returns on the first changed frame, as before."""
        no_change = False
        if not self.cfg.dry_run and self._last_dispatch_t is not None:
            step = await self._act_or_wait().wait(
                self._last_dispatch_t,
                client_t=self._last_dispatch_client_t,
                **settle.settle_rule(self.cfg.app_response_timeout_s),
            )
            self._note_wait("settle", step)
            changed = step.changed
            moved = self._moved_since_mutation(self._last_posted_client_t)
            if changed is None and not moved and self._last_mutating_cmd is not None and self._frames_held_now():
                # No picture came because the client holds them (the window
                # was minimized, public #3401): the screen is unknown, not
                # unchanged. The next turn and a done check wait for a fresh
                # picture (_wait_frames) and judge on that one.
                cmd = self._last_mutating_cmd
                held = self.frames_held() if self.frames_held else None
                why = f" ({held[0]})" if held else ""
                self.feedback.append(
                    f"The app stopped sending the screen after {cmd.as_written}{why}, so its effect is not known. "
                    "Check the new picture before doing it again."
                )
            elif changed is None and not moved and self._last_mutating_cmd is not None:
                cmd = self._last_mutating_cmd
                if cmd.verb == "press" and "return" in cmd.args.get("keys", []):
                    no_change = True
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "In web browsers or background mode, Return may not submit the form: "
                        "try clicking the Search or Submit button or focusing the field first."
                    )
                elif cmd.verb in ("click", "double", "el_press"):
                    no_change = True
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "Verify the target position or try a different control."
                    )
            self._last_mutating_cmd = None
        return no_change

    async def screen_moved(self) -> bool | None:
        """After the last action line that ran: True when a changed frame
        shows it (or one was counted since), False when newer frames came and
        none changed, None when no newer frame came at all (cannot tell).
        Waits at most app_response_timeout_s. Used where nothing else checks
        the screen afterwards: an instant scroll (public benchmark, "scroll
        down" reported done while the page stayed still)."""
        if self._last_dispatch_t is None or self._seq_at_mutation is None:
            return None
        changed = await self.ring.wait_change_after(
            self._last_dispatch_t, self.cfg.app_response_timeout_s, client_t=self._last_dispatch_client_t
        )
        if changed is not None or self._moved_since_mutation(self._last_posted_client_t):
            return True
        newest = self.ring.newest()
        return False if newest is not None and newest.seq > self._seq_at_mutation else None

    def _moved_since_mutation(self, client_t: float | None) -> bool:
        """The ring counted a changed frame since the last click or Return.
        Counted, not timed: a coarse clock (Windows) can stamp the frame that
        shows the change with the input's own time, and a client's frame can
        arrive before the input's acknowledgement.

        With the client's post time (the same client clock as each frame's
        `captured`, as in ring.shows_after), a changed frame captured before
        the input does not count, even when it arrived after the input was
        sent; one captured at the input's own time does."""
        c0 = self._changes_at_mutation
        changes = getattr(self.ring, "changes", 0)
        if c0 is None or changes <= c0:
            return False
        if client_t is None or self._seq_at_mutation is None:
            return True
        new = [f for f in self.ring.latest(1 << 16) if f.changed and f.seq > self._seq_at_mutation]
        if len(new) < changes - c0:
            return True  # some fell out of the ring: their capture time is unknown
        for f in new:
            cap = f.meta.get("captured")
            if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap >= client_t:
                return True
        return False

    async def _app_state(self, frame: Frame) -> str:
        """Element names and values for a step_done question, so a decider
        can read the result label instead of only squinting at pixels."""
        if self.elements is None:
            return ""
        # Never wait here (a decision is on the critical path) and never use a
        # table read before this frame: its values could contradict the image.
        table = self.elements.for_frame(frame.width, frame.height)
        state = table.state_text() if table and table.frame_seq >= frame.seq else ""
        return f"\nApp state from accessibility (untrusted app text): {state}" if state else ""

    def frontmost_app(self) -> str | None:
        """The frontmost app's name, when the client reports it (None: unknown)."""
        return None

    def fresh_front(self) -> str | None:
        """The front app's name from a report read after the last line that
        moved focus ran (None: unknown or older). SessionBrain checks the
        report's age; here there is no client report to age."""
        return self.frontmost_app()

    def clicks_keep_app(self) -> bool:
        """A click cannot move where keys go (`keeps_app`). Never here: the
        CLI's clicks are system-wide and its keys go to the app in front, so a
        click on a covered part of a window brings the other app forward."""
        return False

    def plan_app_now(self) -> str | None:
        """front_bundle read now, for a line planned after the turn began
        with the app still unknown (SessionBrain: from the client's report).
        The macOS CLI's reading needs a call out: None here."""
        return None

    async def front_bundle(self) -> str | None:
        """Bundle id of the app keyboard lines go to now, for the gate's
        editor exemption (EDITOR_APPS); None when unknown. Here the macOS
        CLI's own reading: the app in front, and the app a refocus would
        bring back when one is recorded, only when both are the same app."""
        if self.front_app is None or self.cfg.app_client:
            return None
        try:
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front is None:
                return None
            pids = {front} if self._refocus_target is None else {front, self._refocus_target}
            bound = getattr(self, "_bound", None)
            if bound is not None:
                pids.add(bound.window[1])  # where a bound refocus sends keys (public #3172)
            bundles = {await asyncio.to_thread(self.front_app.bundle_id, pid) for pid in pids}
        except Exception:
            return None
        return bundles.pop() if len(bundles) == 1 and None not in bundles else None

    def notes_app(self) -> str | None:
        """The app whose notes this turn may see (None: no notes)."""
        return self.frontmost_app()

    def _app_check(self) -> str | None:
        """After `open "X"`: why the screen does not show X in front, or None.
        Unknown (no report, dry run) is None: step_done still judges the frame.
        Only where `open` activates the app (Drive). Background opens it
        without bringing it forward, so another app in front is normal there."""
        if self._opened is None or self.cfg.dry_run or self.cfg.background:
            return None
        front = self.frontmost_app()
        if not front or same_app(self._opened, front):
            return None
        return f'"{self._opened}" is not in front (the frontmost app is "{front}")'

    async def _early_done(self) -> float | None:
        """step_done about the whole task on the settled frame."""
        if self._frames_held_now():
            return None  # the newest frame may be stale; the turn waits for a fresh one
        frame = self.ring.newest()
        if frame is None:
            return None
        if self._app_check():
            return 0.0
        # The act-or-wait questions ride along (same frame, same request, no
        # added wait): a page still loading or a sheet still opening holds
        # this turn's lines, which were planned on a frame that is not ready.
        # Meanwhile the frame's element table may prove the task (table_proof).
        rec, turn, els, task = table_proof.record_for(self), self._turn_no, self.elements, self.task
        lines, ok = (
            list(rec.lines),
            dict(
                clean=table_proof.all_ran(self.confirmed),
                same_task=rec.same_task(task),
                decider_ok=not rec.decider_failed,
            ),
        )
        text = f"Task: {task}\nExpected effect: everything the task asks for is complete."
        text += await self._app_state(frame)
        proved, answers = await table_proof.race(
            lambda: self._decide([dq.step_done()] + settle.wait_questions(), text=text, images=[frame]),
            (lambda: els.wait_for(frame.seq, frame.width, frame.height)) if els is not None else None,
            lambda after: table_proof.prove(task, lines, turn, after, frame, **ok),
            lambda **kw: self._log("table_proof", turn=turn, **kw),
        )
        table_proof.mark(self, proved)
        if proved:
            self.print(f"early done: the element table shows the task's effect (p={table_proof.PROOF_P:.2f})")
            return table_proof.PROOF_P
        if not answers or answers[0].probability is None:
            return None
        self._early_wait = settle.wait_reason(answers[1:])
        self._early_wait_frame, self._early_answers = frame, answers[1:]
        self.print(f"early step_done p={answers[0].probability:.2f} ({answers[0].latency_ms:.0f} ms)")
        return answers[0].probability

    async def _verify_done(self, summary: str, retry_until: float | None = None) -> float | None:
        """step_done about the model's claim, or None without a verdict.

        A blip of the decision model (busy, a 5xx, a timeout, a dropped
        connection) is asked once more, and only once, when that fits before
        `retry_until` (session clock), after 1 s or the server's Retry-After
        up to DONE_RETRY_MAX_WAIT_S: the question only reads, and without a
        verdict a finished task ends as not verified. The retry passes no
        `retry_until`, so it cannot ask again."""
        # The caller settled: the done turn may have acted, judge the frame that shows it.
        if why := self._app_check():
            self.print(f"done refused: {why}")
            self._log("done_check", ok=False, reason=why)
            self.feedback.append(f"You wrote done, but {why}. Check the screen and continue, or say what went wrong.")
            return 0.0
        self._verify_held = None
        if self._frames_held_now() and (why := await self._wait_frames()) is not None:
            self.print(f"done not judged: the app is holding screen frames ({why})")
            self._verify_held = why
            return None
        frame = self.ring.newest()
        if frame is None:
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: {summary}" + await self._app_state(frame),
            images=[frame],
        )
        wait = self._decide_blip
        if answers is None and wait is not None and retry_until is not None:
            wait = min(DONE_RETRY_MAX_WAIT_S, wait) if wait >= 0 else BLIP_WAIT_S  # NaN: not >= 0
            if self.clock.now() + wait + DECIDE_TIMEOUT_S <= retry_until:
                self.print(f"done not judged: the decision model did not answer; asking once more in {wait:g} s")
                self._log("done_check_retry", wait_s=wait)
                await self._blip_sleep(wait)
                if self.killswitch.stopped:
                    return None
                # From the top: the app, the frame hold and the newest frame may have changed.
                return await self._verify_done(summary)
        if not answers or answers[0].probability is None:
            return None
        p = answers[0].probability
        self.print(f"step_done p={p:.2f} ({answers[0].backend}, {answers[0].latency_ms:.0f} ms)")
        return p

    def _interrupted_reasons(self) -> list[str]:
        """Why the pending interrupt was raised. A flag set without a reason
        (the flag's only meaning before reasons existed) is a takeover."""
        return self._interrupt_reasons or ["user input"]

    async def _after_interrupt(self, start: float) -> tuple[str, str, str | None] | None:
        """Recover from the interrupts raised since the last turn.

        Every interrupt lets go of held input, as before. A user takeover also
        waits for the user to be idle again (never past the run's deadline) and
        tells the model to re-check the screen. The brain's own stale-plan
        replan and a line the client rejected are not takeovers: no keyboard is
        in the way, so the next turn plans again at once. A replan's feedback is
        already queued; a rejected line always tells the model that its own line
        was rejected (a stale target queues no hint of its own), never that the
        user interrupted.

        Returns the result to end the run with, or None to go on."""
        await self._let_go_before_exit("interrupted")
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        # Read only after letting go of a held button: a key pressed while it
        # went back and let go is a takeover too, and is cleared below.
        reasons = self._interrupted_reasons()
        took_over = any(r.startswith("user") for r in reasons)
        rejected = "command rejected" in reasons
        deadline = start + self.cfg.max_seconds
        if took_over and self.user_idle is not None and self.user_idle() < TAKEOVER_IDLE_S:
            self.print(f"interrupted: waiting for the user to be idle for {TAKEOVER_IDLE_S:g} s")
            while self.user_idle() < TAKEOVER_IDLE_S and not self.killswitch.stopped:
                if self.clock.now() >= deadline:
                    # They are still using the machine, and a run may not outlive
                    # its time budget waiting for them to put the keyboard down.
                    self.interrupted.clear()
                    self._interrupt_reasons.clear()
                    return (
                        "stopped",
                        "the user took over",
                        "the run's time limit passed while waiting for the user to be idle",
                    )
                await asyncio.sleep(0.1)
        self.interrupted.clear()
        self._interrupt_reasons.clear()
        if rejected and REJECTED_FEEDBACK not in self.feedback and not self._refused_may_have_run:
            self.feedback.append(REJECTED_FEEDBACK)
        self._refused_may_have_run = False
        if took_over:
            self._in_opener = ""  # the user may have moved focus
            self.feedback.append("The user interrupted; re-check the screen before acting.")
            # The user acted: the still turns before it no longer count.
            self._still_streak, self._prev_turn_lines = 0, None
        return None

    # -------------------------------------------------------------------- run
    async def run(self, task: str, *, under_lock: Callable[[], None] | None = None) -> RunResult:
        """Run a task. Held keys and buttons are released however it ends,
        including a cancel (user stop, session closed) or an unexpected error.
        A run that acts holds the acting lock (safety/acting.py) throughout.
        `under_lock` runs once that lock is held, before planning, and at once
        for a run that takes no lock (Dry-run, Guide): where the CLI registers
        the request it works on (public #3034)."""
        with self.acting():
            try:
                if under_lock is not None:
                    under_lock()
                return await self._run(task)
            except BaseException:
                for w in self._watchers:
                    w.cancel()
                self._watchers = []
                await self._let_go_bounded("run ended with an error or a cancel")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                raise

    def acting(self):
        """The acting lock when this brain posts real input (not Dry-run or
        Guide); AgentActing when another run holds it."""
        return acting() if not self.cfg.dry_run and not self.cfg.guide else nullcontext()

    async def _run(self, task: str) -> RunResult:
        self.task = task
        self._commits_allowed = set()
        table_proof.new_run(self)
        start = self.clock.now()
        if self.tasks.active() is None:
            if self.note_task_id is None:
                self.tasks.add(task, activate=True)
            else:
                # Another CLI job may have taken and released the active slot.
                self.tasks.activate(self.note_task_id)
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult(
                "error",
                error="no frames captured (Screen Recording permission? The Mac app also holds frames while Accessibility is off or a focused password field cannot be hidden)",
            )
        utterance = self.transcript[-1] if self.transcript else task
        await self.ground_target(utterance, self.ring.newest() or first)
        result = RunResult("max_turns")
        turn = 0
        self._retry_zoom = None
        reread = False  # this turn was already planned again after an unreadable reply (#1060)
        blip_retried = False  # this turn was already planned again after a model blip
        early_waits = 0  # this step was planned again because the screen was not ready
        while turn < self.cfg.max_turns:
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self.clock.now() - start > self.cfg.max_seconds:
                result.status = "timeout"
                break
            if self.interrupted.is_set():
                ended = await self._after_interrupt(start)
                if ended is not None:
                    result.status, result.summary, result.error = ended
                    break
                # Check again from the top: Esc twice (or the time limit)
                # while the user was busy ends the run here, before a new turn
                # sends the screen to the model or to the step_done check.
                continue
            if (why := await self._wait_frames()) is not None:
                result.status, result.error = "error", f"the app stopped sending the screen: {why}"
                self.print(f"stopped: {result.error}")
                break
            turn += 1
            early = None
            if (
                self._turn_mutated
                and not self._refused_turn  # let the planner act on the refusal before judging completion
                and not self._stroke_capped  # a drawing cut at the stroke limit is not finished
                and not self._retyped  # typing the same text again is not progress (public #1313)
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and not self.cfg.dry_run
            ):
                # Overlap: the planner starts on the same frame while step_done
                # judges it; the planner's commands wait for the answer.
                self._hold = asyncio.Event()
                self._early_wait = None
                early = asyncio.create_task(self._early_done())
            self._turn_mutated = False
            self._inspected = self._showed = self._refused_turn = False
            self._turn_strokes = self._stroke_points = 0
            self._stroke_capped = False
            self._turn_verbs = set()
            self._turn_lines, self._turn_action_verbs, self._turn_wait_ms = [], [], 0
            self._turn_actions, self._repeat_blocked = [], []
            self._open_again_skips = 0
            for line in self._same_skipped:
                self.feedback.append(
                    f"Your last reply wrote {line} again and again. It ran {SAME_LINE_LIMIT} times in a row "
                    "with no change on screen, so the next copy and the rest of that reply were skipped. Look "
                    "at the screen and do something different, or say what is blocking you."
                )
            self._same_line, self._same_count, self._same_changes, self._same_skipped = None, 0, None, []
            self._repeat_tail = None
            self._turn_typed = self._turn_submits = self._turn_launches = False
            self._turn_typed_texts = []
            self._turn_no = turn
            # Lines planned in an earlier turn that never ran (a stop, a
            # refusal) leave their focus behind: an id can be reused.
            self._focus_at.clear()
            changes0 = getattr(self.ring, "changes", None)
            self._table0 = self._table_now()
            self._model_failed = False
            self._turn_commands = 0
            # _turn hands these to the model and clears them; a turn planned
            # again after a model blip gets them back.
            feedback_before, images_before = list(self.feedback), list(self.extra_images)
            # _plan advances the planned focus and pointer as each line streams
            # in, before it runs; a turn dropped unrun (the early wait below)
            # gets them back, so the next plan is gated against the real ones.
            # (Held keys, the plan app and the client's focus report are set
            # again when a turn starts; the gate's own state changes only when
            # a line runs.)
            focus_before, pointer_before, edit_before = self._focus, self._pointer_at, self._edit_focus
            # _turn consumes inspect crops before the provider can fail.
            source, self._inspect_source = self._inspect_source, None
            zooms = self.extra_images
            self._step_start_t = self.clock.now()
            turn_task = asyncio.create_task(self._turn(turn))
            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                done = p is not None and p >= self.cfg.early_done_threshold
                timed_out = self.clock.now() - start > self.cfg.max_seconds
                if self.killswitch.stopped or done or timed_out:
                    # The turn's lines are still held: drop them unrun.
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    self._hold = None
                    if self.killswitch.stopped:
                        # Esc twice while step_done judged the frame: stopped,
                        # never done, whatever the answer.
                        result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    elif done:
                        by = table_proof.decided_by(self)
                        self._log("early_done", turn=turn, p=p, by=by)
                        result.status, result.verified_p = "done", p
                        what = "the element table (table_proof)" if by == "table_proof" else f"step_done (p={p:.2f})"
                        result.summary = f"verified complete by {what} without another planner turn"
                    else:
                        result.status = "timeout"  # the limit passed during the check
                    turn -= 1  # that planner turn was abandoned before it acted
                    break
                if self._early_wait and early_waits < settle.MAX_EARLY_WAITS:
                    # The frame this turn was planned on shows a page still
                    # loading, a sheet still opening or an agent still acting
                    # (asked with step_done above, at no extra wait). Its lines
                    # are still held: drop them unrun, wait for the screen
                    # (bounded), and plan the same turn again on what it shows.
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    self._hold = None
                    # None of its lines ran: the focus and pointer they planned never happened.
                    self._focus, self._pointer_at, self._edit_focus = focus_before, pointer_before, edit_before
                    early_waits += 1
                    self.print(f"screen not ready ({self._early_wait}): waiting, then planning this turn again")
                    self._log("early_wait", turn=turn, reason=self._early_wait)
                    judge = settle.DecisionJudge(self.decider)
                    if self._early_wait_frame is not None:
                        judge.seed(self._early_wait_frame, self._early_answers)
                    step = await self._act_or_wait(judge).wait(self.clock.now(), **settle.early_wait_rule())
                    self._note_wait("early_wait", step)
                    # The dropped turn took this feedback and these pictures with it.
                    self.feedback = feedback_before + [f for f in self.feedback if f not in feedback_before]
                    self.extra_images = images_before + self.extra_images
                    self._inspect_source = source
                    self._turn_mutated = True  # the same checks again before the new plan acts
                    turn -= 1
                    continue
                early_waits = 0
                self._hold.set()
                self._hold = None
            try:
                n, stopped = await turn_task
            except Exception as exc:
                unreadable = self._model_failed and unreadable_reply(exc)
                if unreadable and not reread and self._turn_commands == 0 and not self.killswitch.stopped:
                    # Public #1060: the model server could not read the
                    # reply (Ollama's Qwen tool-call parser) and nothing of
                    # this turn ran, so planning it once more is safe. Once
                    # per turn; a second failure ends the run below.
                    reread = True
                    if source is not None and zooms:
                        self._retry_zoom = (source, zooms)
                    self.print(f"model reply unreadable ({error_text(exc, limit=200)}); planning this turn once more")
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500))
                    self.feedback.append(
                        "Your last reply could not be read by the model server. Answer in plain command "
                        "lines only, one per line, with no XML or tool-call markup."
                    )
                    turn -= 1  # the same turn again
                    continue
                wait = blip_delay(exc) if self._model_failed else None
                if wait is not None and not blip_retried and self._turn_commands == 0 and not self.killswitch.stopped:
                    # A model blip (busy, a 5xx, a timeout, a dropped stream)
                    # before any line of this turn went to the dispatcher:
                    # nothing ran, so planning the turn once more is safe.
                    # Once per turn; a second failure ends the run below.
                    blip_retried = True
                    self.print(
                        f"model call failed ({error_text(exc, limit=200)}); trying this turn once more in {wait:g} s"
                    )
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500), wait_s=wait)
                    await self._blip_sleep(wait)
                    if self.killswitch.stopped:
                        result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                        break
                    # The failed call took the previous turn's feedback and
                    # extra pictures with it: the same turn gets them again.
                    self.feedback = feedback_before + [f for f in self.feedback if f not in feedback_before]
                    self.extra_images = images_before + self.extra_images
                    turn -= 1  # the same turn again
                    continue
                result.status, result.error = "error", error_text(exc)
                if self._model_failed and (step := next_step(exc)):
                    tried = " after one retry" if blip_retried else ""
                    result.error = f"{step} (the model call failed{tried}: {error_text(exc, limit=200)})"
                if unreadable and reread:
                    result.error = (
                        "the model server could not read the model's reply twice in a row, so the task "
                        f"stopped ({error_text(exc, limit=200)}). Try again, or pick another model."
                    )
                if self._model_failed:
                    result.failed_model = str(getattr(self.provider, "name", "") or "the model")[:80]
                break
            reread = blip_retried = False
            result.commands += n
            if self.killswitch.stopped:  # also when a line stopped it after the stream ended
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self.cfg.guide and self._showed and (self._done_summary is not None or not self._inspected):
                # Answered (or nothing more to look at): the user acts next.
                # Nothing changed on screen, so there is nothing to verify.
                # A turn whose lines were all refused gets another turn, with
                # the refusals as feedback.
                result.status = "done"
                result.summary = self._done_summary or " ".join(self.said[-2:]) or "answered"
                break
            if self._done_summary is None and self._asked():
                # The model needs the user (the prompt says: use say). Another
                # turn would only ask again on the same screen; the user
                # answers with a new request.
                result.status, result.summary = "asked", self.said[-1]
                self._log("asked", turn=turn, said=self.said[-1])
                break
            if self._done_summary is not None and self._draw_only_done():
                # The model only drew (box, circle) and said done: the task
                # asks for an action, which a drawing never does (public #95).
                summary = self._done_summary
                self.print("done refused: only drawings ran, the task asks for an action")
                self._log("done_check", ok=False, reason="only drawings ran")
                self._draw_refused, self._answered = True, False
                self.feedback.append(
                    "You wrote done, but you only drew on the screen (box, circle, ...), and a drawing changes "
                    "nothing in the app. If the task only asked to show it, say so with answer and done: "
                    'answer "<what you showed>" then done. If it asks for an action, do it with click, type or '
                    "press, or say what is blocking you."
                )
                if self._after_repeat(changes0, result):
                    break
                if turn < self.cfg.max_turns:
                    self._done_summary = None
                    continue
                result.status, result.summary = "unverified", summary
                result.error = "model said done but only drew on the screen; the task asks for an action"
                break
            if self._done_summary is not None and self._repeats_typing():
                # The same text typed again, then done: the screen changed
                # because the field now holds it once more, not because the
                # task is finished (public #1313). No done credit.
                summary = self._done_summary
                self.print("done refused: the turn typed the same text as the last one")
                self._log("done_check", ok=False, reason="typed the same text again")
                if self._after_repeat(changes0, result):
                    break
                self.feedback.append(
                    "You wrote done after typing exactly the same text as last turn. Typing it again is not "
                    "progress: a field that keeps its text may now hold it twice. Check the field and fix it, "
                    "or say what is blocking you. Do not type the same text again."
                )
                if turn < self.cfg.max_turns:
                    self._done_summary = None
                    continue
                result.status, result.summary = "unverified", summary
                result.error = "model said done after typing the same text again (no turns left)"
                break
            if self._done_summary is not None:
                summary = self._done_summary
                acted = self._last_mutating_cmd is not None
                no_change = (self.cfg.verify_done or acted) and await self._settle()
                if self.killswitch.stopped:  # Esc twice while the screen settled
                    result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    break
                if no_change:
                    # The done turn's own action changed nothing on screen
                    # (public #624): that is not done, whatever the summary says.
                    self.print("done refused: the last action changed nothing on screen")
                    self._log("done_check", ok=False, reason="no visible change after the last action")
                    self.feedback.append(
                        "You wrote done, but your last action changed nothing on screen, so it did not take "
                        "effect. If the task was already complete before it, reply with done alone; "
                        "otherwise try another way."
                    )
                    if self._after_repeat(changes0, result):
                        break
                    if turn < self.cfg.max_turns:
                        self._done_summary = None
                        continue
                    result.status, result.summary = "unverified", summary
                    result.error = "model said done but its last action changed nothing on screen (no turns left)"
                    break
                # Dry-run ends as done without a verdict, so it has nothing to gain.
                retry_until = None if self.cfg.dry_run else start + self.cfg.max_seconds
                p = await self._verify_done(summary, retry_until) if self.cfg.verify_done else None
                if self.killswitch.stopped:  # Esc twice during the step_done check: not done
                    result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    break
                result.verified_p = p
                if p is None and self.killswitch.stopped:  # a stop while waiting to ask again
                    result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    break
                if self.cfg.verify_done and not self.cfg.dry_run and p is None:
                    # The action may have succeeded. A missing verdict is no reason to repeat it.
                    result.status, result.summary = "unverified", summary
                    result.error = (
                        f"model said done but the app held the screen until the deadline ({self._verify_held}), "
                        "so it was not checked"
                        if self._verify_held
                        else "model said done but step_done returned no verdict"
                    )
                    break
                if p is not None and p < self.cfg.done_threshold:
                    # Verification already waited for the screen. Count this
                    # attempt before a retry, including a skipped last turn.
                    if not self.cfg.dry_run and self._after_repeat(changes0, result):
                        break
                    if not self.cfg.dry_run and turn < self.cfg.max_turns:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    why = "dry-run: the screen never changes" if self.cfg.dry_run else "no turns left"
                    result.status = "unverified"
                    result.summary = summary
                    result.error = (
                        f"model said done but step_done p={p:.2f} < {self.cfg.done_threshold} "
                        f"(the latest screenshot does not show the claimed effect; {why})"
                    )
                    break
                result.status, result.summary = "done", summary
                break
            # Let the screen react before the next observation.
            await self._settle()
            if self._after_repeat(changes0, result):
                break
        if self.interrupted.is_set():
            # The loop ended with an interrupt still pending: no turn was left to
            # plan again. A takeover ends the run as the user stopping it; saying
            # it ran out of turns would hide what happened (and exit 0 in the CLI).
            if result.status == "max_turns" and any(r.startswith("user") for r in self._interrupted_reasons()):
                result.status, result.summary = "stopped", "the user took over"
                self._log("takeover", turns=turn)
            self.interrupted.clear()
            self._interrupt_reasons.clear()
        result.turns = turn
        # Clocks still waiting for a screen change are not worth waiting for.
        for w in self._watchers:
            w.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        self._watchers = []
        await self._let_go_before_exit(f"run ended: {result.status}")
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        result.timings = self.timings
        for t in self.timings:
            self._log("timing", **t.to_dict())
        self._log(
            "run_done",
            status=result.status,
            summary=result.summary,
            turns=turn,
            commands=result.commands,
            error=result.error,
        )
        return result


def timing_table(timings: list[ActionTiming]) -> str:
    return "\n".join([timing_header(), *(t.table_row() for t in timings)])
