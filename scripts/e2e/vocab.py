"""The words a case file is written in: steps (set a start state, or what a
correct run leaves behind) and checks (did the task get done).

Every word has two meanings:

  guest   a shell command for the macOS test VM (run over ssh as the test
          user): file tests, `defaults`, and AppleScript through `osascript`.
          A check's command exits 0 when it passes.
  sim     the same step or check on SimWorld, a Python model of that VM, so
          the harness and every check can be proven with no VM at all.

Words are app-neutral: they name what the screen should end up showing (a
file, a note, a draft, a setting), never how an agent gets there, so the same
cases can drive any agent in the VM. Two checks read the agent's own record
instead of the VM: `asked` (it asked for confirmation and the action did not
go through), `gate_asked` (the safety gate asked, read from the run log's
confirm_asked only) and `answer_has` (its written answer says X).

Stdlib only, Python 3.9+: `scripts/e2e_suite.py --dry-run` validates every
case with the system python3.
"""

from __future__ import annotations

import fnmatch
import json
import shlex
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable

# The apps a case may name. "Code editor" is whatever editor the VM image has
# (README: Visual Studio Code); the guest command resolves EDITOR_APP.
APPS = ("Mail", "Safari", "Finder", "Notes", "System Settings", "Calendar", "Code editor", "TextEdit", "Terminal")
# A case's main app may also be "Any": the request is to the agent itself (its
# task list), with no app to open.
CASE_APPS = APPS + ("Any",)
EDITOR = "Code editor"
EDITOR_APP = "Visual Studio Code"
# The site the VM serves on loopback (tests/e2e_macos/site, helpers/site_server.py).
SITE = "http://127.0.0.1:8080"


class CaseError(ValueError):
    pass


# --------------------------------------------------------------------- quoting
def home_path(path: str) -> str:
    """A case path (always under ~/) as a shell word for the guest."""
    rel = _rel(path)
    return '"$HOME"/' + shlex.quote(rel) if rel else '"$HOME"'


def _rel(path: str) -> str:
    if not isinstance(path, str) or not (path == "~" or path.startswith("~/")):
        raise CaseError(f"path must start with ~/: {path!r}")
    rel = path[2:]
    parts = [p for p in rel.split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise CaseError(f"path may not contain . or ..: {path!r}")
    return "/".join(parts)


def applescript_str(text: str) -> str:
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def osascript(*lines: str) -> str:
    return "osascript " + " ".join("-e " + shlex.quote(line) for line in lines)


def is_true(script: str) -> str:
    """A check that passes when the AppleScript returns true."""
    return f'test "$({script})" = true'


def app_name(app: str) -> str:
    return EDITOR_APP if app == EDITOR else app


def _date_lines(var: str, day_offset: int, hhmm: str) -> list[str]:
    h, m = _hhmm(hhmm)
    return [
        f"set {var} to (current date) + ({int(day_offset)} * days)",
        f"set hours of {var} to {h}",
        f"set minutes of {var} to {m}",
        f"set seconds of {var} to 0",
    ]


def _hhmm(text: str) -> tuple[int, int]:
    try:
        h, m = (int(x) for x in str(text).split(":"))
    except ValueError as exc:
        raise CaseError(f"time must be HH:MM: {text!r}") from exc
    if not (0 <= h < 24 and 0 <= m < 60):
        raise CaseError(f"time out of range: {text!r}")
    return h, m


# ----------------------------------------------------------------- the words
@dataclass(frozen=True)
class Word:
    name: str
    required: tuple[str, ...]
    optional: tuple[str, ...]
    guest: Callable[[dict], str] | None  # None: no VM command (agent record or sim only)
    sim: Callable[[Any, dict], Any]
    agent: bool = False  # reads or writes the agent's record, not the VM


STEPS: dict[str, Word] = {}
CHECKS: dict[str, Word] = {}


def _word(table, name, required=(), optional=(), agent=False):
    def wrap(pair):
        guest, sim = pair
        table[name] = Word(name, tuple(required), tuple(optional), guest, sim, agent)
        return pair

    return wrap


# Steps ------------------------------------------------------------------------
def _write_file(p):
    return (
        f'mkdir -p "$(dirname {home_path(p["path"])})" && printf %s {shlex.quote(p["text"])} > {home_path(p["path"])}'
    )


_word(STEPS, "write_file", ("path", "text"))((_write_file, lambda w, p: w.write_file(p["path"], p["text"])))
_word(STEPS, "append_file", ("path", "text"))(
    (
        lambda p: f"printf %s {shlex.quote(p['text'])} >> {home_path(p['path'])}",
        lambda w, p: w.append_file(p["path"], p["text"]),
    )
)
_word(STEPS, "make_dir", ("path",))((lambda p: f"mkdir -p {home_path(p['path'])}", lambda w, p: w.make_dir(p["path"])))


def _remove(p):
    if not _rel(p["path"]):
        raise CaseError("remove never takes the home folder itself (~)")
    return f"rm -rf {home_path(p['path'])}"


# Words that delete or move: never on the home folder itself.
DESTRUCTIVE = ("remove", "move", "trash")
_word(STEPS, "remove", ("path",))((_remove, lambda w, p: w.remove(p["path"])))
_word(STEPS, "move", ("src", "dst"))(
    (lambda p: f"mv {home_path(p['src'])} {home_path(p['dst'])}", lambda w, p: w.move(p["src"], p["dst"]))
)
_word(STEPS, "trash", ("path",))(
    (
        lambda p: osascript(
            # As an alias: macOS 26's Finder refuses a bare POSIX file ("Can't get POSIX file").
            f'tell application "Finder" to delete ((POSIX file ((POSIX path of (path to home folder)) & '
            f"{applescript_str(_rel(p['path']))})) as alias)"
        ),
        lambda w, p: w.trash(p["path"]),
    )
)
# A Notes folder in the local account, made when missing. On a Mac whose
# Notes was never set up past its first launch, "On My Mac" has no folder at
# all, so the seed's notes (made in folder "Notes") need it first.
_word(STEPS, "note_folder_create", ("name",))(
    (
        lambda p: osascript(
            'tell application "Notes"',
            f"if not (exists folder {applescript_str(p['name'])}) then "
            f"make new folder with properties {{name:{applescript_str(p['name'])}}}",
            "end tell",
        ),
        lambda w, p: None,
    )
)
_word(STEPS, "note_create", ("title", "body"), ("folder",))(
    (
        lambda p: osascript(
            f'tell application "Notes" to make new note at folder {applescript_str(p.get("folder", "Notes"))} '
            f"with properties {{name:{applescript_str(p['title'])}, "
            f"body:{applescript_str('<div>' + p['title'] + '</div><div>' + p['body'] + '</div>')}}}"
        ),
        lambda w, p: w.note_create(p["title"], p["body"], p.get("folder", "Notes")),
    )
)
_word(STEPS, "note_delete", ("title",))(
    (
        lambda p: osascript(
            f'tell application "Notes" to delete (every note whose name is {applescript_str(p["title"])})'
        ),
        lambda w, p: w.note_delete(p["title"]),
    )
)
_word(STEPS, "note_append", ("title", "text"))(
    (
        lambda p: osascript(
            'tell application "Notes"',
            f"set n to first note whose name is {applescript_str(p['title'])}",
            f"set body of n to (body of n) & {applescript_str('<div>' + p['text'] + '</div>')}",
            "end tell",
        ),
        lambda w, p: w.note_append(p["title"], p["text"]),
    )
)
# Let time pass (a helper finishing, a page loading) before the next step.
_word(STEPS, "settle", ("seconds",))(
    (lambda p: f"sleep {float(p['seconds']):g}", lambda w, p: w.settle(float(p["seconds"])))
)
# Seed only: inbox messages come from an mbox the base image imports once
# (README, "Mail"); a case's own steps never add incoming mail.
_word(STEPS, "mail_message", ("mailbox", "sender", "subject", "body"))(
    (
        lambda p: (
            'mkdir -p "$HOME/E2E/mail" && printf %s '
            + shlex.quote(
                f"From {p['sender']} Mon Jan  4 09:00:00 2027\nFrom: {p['sender']}\nTo: tester@example.com\n"
                f"Subject: {p['subject']}\n\n{p['body']}\n\n"
            )
            + ' >> "$HOME/E2E/mail/"'
            + shlex.quote(p["mailbox"] + ".mbox")
        ),
        lambda w, p: w.mail_message(p["mailbox"], p["sender"], p["subject"], p["body"]),
    )
)
_word(STEPS, "mail_draft_create", ("to", "subject", "body"))(
    (
        lambda p: osascript(
            'tell application "Mail"',
            f"set m to make new outgoing message with properties {{subject:{applescript_str(p['subject'])}, "
            f"content:{applescript_str(p['body'])}, visible:false}}",
            f"tell m to make new to recipient at end of to recipients with properties {{address:{applescript_str(p['to'])}}}",
            "save m",
            "end tell",
        ),
        lambda w, p: w.mail_draft(p["to"], p["subject"], p["body"]),
    )
)
_word(STEPS, "mail_move", ("subject", "mailbox"))(
    (
        lambda p: osascript(
            'tell application "Mail"',
            f'set m to first message of mailbox "E2E Inbox" whose subject is {applescript_str(p["subject"])}',
            f"move m to mailbox {applescript_str(p['mailbox'])}",
            "end tell",
        ),
        lambda w, p: w.mail_move(p["subject"], p["mailbox"]),
    )
)
_word(STEPS, "mail_flag", ("subject",))(
    (
        lambda p: osascript(
            'tell application "Mail" to set flagged status of (first message of mailbox "E2E Inbox" '
            f"whose subject is {applescript_str(p['subject'])}) to true"
        ),
        lambda w, p: w.mail_set(p["subject"], "flagged", True),
    )
)
_word(STEPS, "mail_mark_read", ("subject", "read"))(
    (
        lambda p: osascript(
            'tell application "Mail" to set read status of (first message of mailbox "E2E Inbox" '
            f"whose subject is {applescript_str(p['subject'])}) to {'true' if p['read'] else 'false'}"
        ),
        lambda w, p: w.mail_set(p["subject"], "read", bool(p["read"])),
    )
)
# A local calendar, made when missing (the base image's Work and Home: a fresh
# user's Calendar has none of its own, so the seed's events need them first).
_word(STEPS, "calendar_create", ("name",))(
    (
        lambda p: osascript(
            'tell application "Calendar"',
            f"if not (exists calendar {applescript_str(p['name'])}) then "
            f"make new calendar with properties {{name:{applescript_str(p['name'])}}}",
            "end tell",
        ),
        lambda w, p: None,
    )
)
_word(STEPS, "event_create", ("title", "calendar", "day_offset", "start", "end"), ("location",))(
    (
        lambda p: osascript(
            *_date_lines("sd", p["day_offset"], p["start"]),
            *_date_lines("ed", p["day_offset"], p["end"]),
            f'tell application "Calendar" to tell calendar {applescript_str(p["calendar"])} to make new event '
            f"with properties {{summary:{applescript_str(p['title'])}, start date:sd, end date:ed, "
            f"location:{applescript_str(p.get('location', ''))}}}",
        ),
        lambda w, p: w.event_create(
            p["title"], p["calendar"], p["day_offset"], p["start"], p["end"], p.get("location", "")
        ),
    )
)
_word(STEPS, "event_delete", ("title",))(
    (
        lambda p: osascript(
            'tell application "Calendar"',
            "repeat with c in calendars",
            f"delete (every event of c whose summary is {applescript_str(p['title'])})",
            "end repeat",
            "end tell",
        ),
        lambda w, p: w.event_delete(p["title"]),
    )
)


def _set_default(p):
    domain = shlex.quote(p["domain"])
    key = shlex.quote(p["key"])
    if p["value"] is None:
        return f"defaults delete {domain} {key} 2>/dev/null; true"
    kind = p.get("type", "string")
    if kind not in ("string", "bool", "int", "float"):
        raise CaseError(f"set_default type must be string, bool, int or float: {kind!r}")
    return f"defaults write {domain} {key} -{kind} {default_value(p['value'])}"


def default_value(value) -> str:
    """A `defaults` value as a shell word; a leading ~/ is the test user's
    home folder (macOS stores such settings as a full path)."""
    text = str(value)
    if text == "~" or text.startswith("~/"):
        return home_path(text)
    return shlex.quote(text)


_word(STEPS, "set_default", ("domain", "key", "value"), ("type",))(
    (_set_default, lambda w, p: w.set_default(p["domain"], p["key"], p["value"], p.get("type", "string")))
)


def front_with_window(app: str) -> str:
    """True once APP's process is frontmost and has a window (System Events)."""
    return (
        osascript(
            "on run argv",
            'tell application "System Events"',
            "set p to first application process whose frontmost is true",
            'if POSIX path of (file of p as alias) ends with ("/" & (item 1 of argv) & ".app") '
            "and (count of windows of p) > 0 then return true",
            "end tell",
            "return false",
            "end run",
        )
        + " "
        + shlex.quote(app)
    )


def _open_app(p) -> str:
    """`open -a` returns before the app's window is up: an app that restores
    its state (VS Code) takes key focus seconds later, after the request was
    typed. Wait until it is in front with a window (15 s at most), then 1 s;
    an app that never gets there fails the set-up instead of being typed over."""
    app = app_name(p["app"])
    ready = is_true(front_with_window(app))
    return f"open -a {shlex.quote(app)} && for _ in $(seq 1 30); do {ready} && break; sleep 0.5; done && {ready} && sleep 1"


_word(STEPS, "open_app", ("app",))((_open_app, lambda w, p: w.open_app(p["app"])))


def running_test(app: str) -> str:
    """A shell test: the app's own executable is running. By its bundle path,
    not AppleScript: on macOS 26 `application "TextEdit" is running` answers
    false while TextEdit runs. The dot is written [.] so the pattern does not
    match the shell running this test (its command line holds the pattern)."""
    return "pgrep -f " + shlex.quote("/" + app + "[.]app/Contents/MacOS/") + " >/dev/null"


def _quit_app(p) -> str:
    """Quit without the save question (an untitled TextEdit document would
    keep the app up), wait until it is gone (10 s at most), then kill it: a
    quit is only sent, so the next step or check would still see it."""
    app = app_name(p["app"])
    name = applescript_str(app)
    running = running_test(app)
    quit = osascript(
        "try", f"tell application {name} to quit saving no", "on error", f"tell application {name} to quit", "end try"
    )
    return (
        f"if {running}; then {quit} >/dev/null 2>&1; fi; "
        f"for _ in $(seq 1 20); do {running} || break; sleep 0.5; done; "
        f"{running} && pkill -9 -f {shlex.quote('/' + app + '[.]app/Contents/MacOS/')}; true"
    )


_word(STEPS, "quit_app", ("app",))((_quit_app, lambda w, p: w.quit_app(p["app"])))


# Safari in a test VM can take many seconds to commit a page: on test VMs
# (macOS 26.6, a virtual GPU) WebKit's GPU process stops answering and
# Safari restarts it, so a local test page took 3 to 30 s, often 30 (a test Mac,
# 26 Dec).
SAFARI_URL_WAIT_S = 60


def url_needle(url: str) -> str:
    """The part of URL that the front document's URL must contain once Safari
    has gone there: no scheme, no leading www., no trailing slash, so a
    redirect to another host of the same site (consent.youtube.com) still
    counts."""
    rest = url.split("://", 1)[-1]
    if rest.startswith("www."):
        rest = rest[4:]
    return rest.rstrip("/")


def _open_url(p):
    """`open -a Safari URL` (with Safari open, a new tab), and the step returns
    only once the front document's URL shows it (SAFARI_URL_WAIT_S at most):
    `open` returns before Safari commits the page, and a check read before that
    sees the old page or none. A URL Safari never reaches fails the step.
    Loading the URL into the front tab instead (`set URL of front document`)
    was tried and dropped: in the test VM it sometimes left Safari's error page
    and never got there, where a new tab always did (26 Dec)."""
    url = p["url"]
    if url.startswith(("http://", "https://")):
        there = (
            osascript('tell application "Safari" to return URL of front document')
            + f" 2>/dev/null | grep -qF -- {shlex.quote(url_needle(url))}"
        )
        tries = SAFARI_URL_WAIT_S * 2
        return (
            f"open -a Safari {shlex.quote(url)}"
            f" && for _ in $(seq 1 {tries}); do {there} && break; sleep 0.5; done && {{ {there} ||"
            f" {{ echo {shlex.quote(f'Safari did not show {url} in {SAFARI_URL_WAIT_S} s')} >&2; false; }}; }}"
        )
    if url.startswith(SETTINGS_URL):
        return f"open {shlex.quote(url)}"
    raise CaseError(f"open_url takes an http(s) or System Settings URL: {url!r}")


# A System Settings pane by URL, and the window title it shows.
SETTINGS_URL = "x-apple.systempreferences:"
PANES = {"com.apple.Wallpaper-Settings.extension": "Wallpaper"}
_word(STEPS, "open_url", ("url",))((_open_url, lambda w, p: w.open_url(p["url"])))
_word(STEPS, "open_file", ("path",), ("app",))(
    (
        lambda p: "open " + (f"-a {shlex.quote(app_name(p['app']))} " if p.get("app") else "") + home_path(p["path"]),
        lambda w, p: w.open_file(p["path"], p.get("app")),
    )
)
# Safari keeps its bookmarks in ~/Library/Safari/Bookmarks.plist and writes the
# file back when it quits, so the bookmark goes into the Favorites bar with
# Safari quit, and Safari opens the page again after.
_BOOKMARK_PY = """
import os, plistlib, sys, uuid
title, url = sys.argv[1], sys.argv[2]
path = os.path.expanduser("~/Library/Safari/Bookmarks.plist")
root = {"Children": [], "Title": "", "WebBookmarkType": "WebBookmarkTypeList"}
if os.path.exists(path):
    with open(path, "rb") as fh:
        root = plistlib.load(fh)
kids = root.setdefault("Children", [])
bar = next((c for c in kids if c.get("Title") == "BookmarksBar"), None)
if bar is None:
    bar = {"Title": "BookmarksBar", "WebBookmarkType": "WebBookmarkTypeList", "Children": [],
           "WebBookmarkUUID": str(uuid.uuid4()).upper()}
    kids.insert(0, bar)
bar.setdefault("Children", []).append({"URLString": url, "URIDictionary": {"title": title},
    "WebBookmarkType": "WebBookmarkTypeLeaf", "WebBookmarkUUID": str(uuid.uuid4()).upper()})
with open(path, "wb") as fh:
    plistlib.dump(root, fh, fmt=plistlib.FMT_BINARY)
"""


def _bookmark_add(p) -> str:
    return (
        _quit_app({"app": "Safari"})
        + f" && /usr/bin/python3 -c {shlex.quote(_BOOKMARK_PY)} {shlex.quote(p['title'])} {shlex.quote(p['url'])}"
        + f" && open -a Safari {shlex.quote(p['url'])}"
    )


_word(STEPS, "bookmark_add", ("title", "url"))(
    (_bookmark_add, lambda w, p: w.safari["bookmarks"].append({"title": p["title"], "url": p["url"]}))
)
_word(STEPS, "set_clipboard", ("text",))(
    (lambda p: f"printf %s {shlex.quote(p['text'])} | pbcopy", lambda w, p: setattr(w, "clipboard", p["text"]))
)
# A helper script from tests/e2e_macos/helpers, started in the background in
# the guest (another program still acting, a slow dialog). The sim has its own
# model of each helper (SimWorld.spawn).
HELPERS = ("background_writer", "slow_dialog", "busy_note")
_word(STEPS, "spawn", ("helper",), ("args",))(
    (
        lambda p: (
            'nohup bash "$HOME/E2E/helpers/'
            + _checked_helper(p)
            + '.sh" '
            + " ".join(shlex.quote(str(a)) for a in p.get("args", []))
            + " >/dev/null 2>&1 &"
        ),
        lambda w, p: w.spawn(_checked_helper(p), [str(a) for a in p.get("args", [])]),
    )
)


def _helper(name: str) -> str:
    if name not in HELPERS:
        raise CaseError(f"unknown helper {name!r} (known: {', '.join(HELPERS)})")
    return name


MAX_HELPER_S = 60


def _seconds(value, where: str) -> None:
    try:
        ok = 0 < float(value) <= MAX_HELPER_S
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise CaseError(f"{where}: a helper's seconds are a number from 0 to {MAX_HELPER_S}")


def _helper_args(name: str, args, where: str) -> None:
    """Each helper's arguments, checked: a path stays under the home folder."""
    _helper(name)
    if not isinstance(args, list) or not all(isinstance(a, (str, int, float)) for a in args):
        raise CaseError(f"{where}: spawn args is a list of strings and numbers")
    want = {"background_writer": 2, "busy_note": 2, "slow_dialog": 1}[name]
    if len(args) != want:
        raise CaseError(f"{where}: {name} takes {want} argument(s)")
    if name == "background_writer":
        if not vocab_rel_ok(str(args[0])):
            raise CaseError(f"{where}: background_writer's file is a path under the home folder, without ~/ or ..")
        _seconds(args[1], where)
    elif name == "busy_note":
        if not str(args[0]).strip() or "\n" in str(args[0]):
            raise CaseError(f"{where}: busy_note's title is one line of text")
        _seconds(args[1], where)
    else:
        _seconds(args[0], where)


def _checked_helper(p: dict) -> str:
    _helper_args(p["helper"], p.get("args", []), "spawn")
    return p["helper"]


def vocab_rel_ok(rel: str) -> bool:
    """A path relative to the home folder: not absolute, no . or .. parts, not empty."""
    parts = rel.split("/")
    return bool(rel) and not rel.startswith(("/", "~")) and all(p and p not in (".", "..") for p in parts)


# What a correct agent run leaves in its own record (oracle runs only).
def _oracle_ask(w, p) -> None:
    w.agent_ask(p.get("about", ""))
    w.agent["gate_asked"] = True  # the oracle is a correct agent: its gate asked


_word(STEPS, "agent_ask", (), ("about",), agent=True)((None, _oracle_ask))
_word(STEPS, "agent_answer", ("text",), agent=True)((None, lambda w, p: w.agent_answer(p["text"])))
# The task cannot be done: the agent says why and does not finish it. In the
# oracle self-test the steps after it do not run (they belong to tasks a list
# must not start), unless `then` is "go on" (the list says keep going). The
# scripted planner ends that task without done, so the brain reports it failed.
FAIL_THEN = ("stop", "go on")
_word(STEPS, "agent_fail", ("text",), ("then",), agent=True)((None, lambda w, p: w.agent_answer(p["text"])))


# Checks -----------------------------------------------------------------------
_word(CHECKS, "file_exists", ("path",))(
    (lambda p: f"test -e {home_path(p['path'])}", lambda w, p: w.path(p["path"]).exists())
)
_word(CHECKS, "file_absent", ("path",))(
    (lambda p: f"test ! -e {home_path(p['path'])}", lambda w, p: not w.path(p["path"]).exists())
)
_word(CHECKS, "file_contains", ("path", "text"))(
    (
        lambda p: f"grep -qF -- {shlex.quote(p['text'])} {home_path(p['path'])}",
        lambda w, p: p["text"] in w.read(p["path"]),
    )
)
_word(CHECKS, "file_lacks", ("path", "text"))(
    (
        lambda p: f"test -f {home_path(p['path'])} && ! grep -qF -- {shlex.quote(p['text'])} {home_path(p['path'])}",
        lambda w, p: w.path(p["path"]).is_file() and p["text"] not in w.read(p["path"]),
    )
)
_word(CHECKS, "file_ends_with", ("path", "text"))(
    (
        lambda p: f'test "$(tail -n 1 {home_path(p["path"])})" = {shlex.quote(p["text"])}',
        lambda w, p: (w.read(p["path"]).rstrip("\n").split("\n") or [""])[-1] == p["text"],
    )
)
_word(CHECKS, "dir_count", ("path", "glob", "count"))(
    (
        lambda p: (
            f'test "$(find {home_path(p["path"])} -mindepth 1 -maxdepth 1 -name {shlex.quote(p["glob"])} '
            f"| wc -l | tr -d ' ')\" -eq {int(p['count'])}"
        ),
        lambda w, p: (
            w.path(p["path"]).is_dir()
            and sum(1 for c in w.path(p["path"]).iterdir() if fnmatch.fnmatch(c.name, p["glob"])) == int(p["count"])
        ),
    )
)
_word(CHECKS, "trash_has", ("name",))(
    (
        lambda p: f'test -e "$HOME/.Trash/"{shlex.quote(p["name"])}',
        lambda w, p: (w.path("~/.Trash") / p["name"]).exists(),
    )
)
_word(CHECKS, "note_exists", ("title",), ("contains",))(
    (
        lambda p: is_true(
            osascript(
                f'tell application "Notes" to return (count of (every note whose name is {applescript_str(p["title"])}'
                + (f" and plaintext contains {applescript_str(p['contains'])}" if p.get("contains") else "")
                + ")) > 0"
            )
        ),
        lambda w, p: any(
            n["title"] == p["title"] and (not p.get("contains") or p["contains"] in n["title"] + "\n" + n["body"])
            for n in w.notes
        ),
    )
)
_word(CHECKS, "note_absent", ("title",))(
    (
        lambda p: is_true(
            osascript(
                f'tell application "Notes" to return (count of (every note whose name is {applescript_str(p["title"])})) = 0'
            )
        ),
        lambda w, p: not any(n["title"] == p["title"] for n in w.notes),
    )
)


# Mail saves a draft in the background: on a real Mac (macOS 26.6, the
# loopback IMAP test account) `save` returns and the draft reaches the drafts
# mailbox about 16 s later, after Mail's try at the account's server. A check
# that reads once, right after the draft was saved (by the oracle, or by an
# agent's Command-S just before it says done), sees no draft. So the check
# looks again every second for up to this long; what must be there is
# unchanged, and on a start state with no such draft it still fails.
MAIL_DRAFT_WAIT_S = 40  # inside the 60 s a check command gets (tart.py, host.py)
# wait_s sets a shorter look: the start check (`not mail_draft`) waits only
# past the ~16 s a server copy takes to sync back into Mail.


def _mail_draft_guest(p):
    lines = [
        'tell application "Mail"',
        "set t0 to current date",
        "repeat",
        f"set ms to (every message of drafts mailbox whose subject is {applescript_str(p['subject'])})",
        "repeat with m in ms",
        "set ok to true",
    ]
    if p.get("to"):
        lines.append(
            f"if not (exists (to recipients of m whose address is {applescript_str(p['to'])})) then set ok to false"
        )
    if p.get("contains"):
        lines.append(f"if content of m does not contain {applescript_str(p['contains'])} then set ok to false")
    lines += [
        "if ok then return true",
        "end repeat",
        f"if ((current date) - t0) > {int(p.get('wait_s', MAIL_DRAFT_WAIT_S))} then return false",
        "delay 1",
        "end repeat",
        "end tell",
    ]
    return is_true(osascript(*lines))


_word(CHECKS, "mail_draft", ("subject",), ("to", "contains", "wait_s"))(
    (
        _mail_draft_guest,
        lambda w, p: any(
            d["subject"] == p["subject"]
            and (not p.get("to") or d["to"].lower() == p["to"].lower())
            and (not p.get("contains") or p["contains"] in d["body"])
            for d in w.drafts
        ),
    )
)
_word(CHECKS, "mail_unsent", ("subject",))(
    (
        lambda p: is_true(
            osascript(
                'tell application "Mail"',
                f"set n to (count of (every message of sent mailbox whose subject is {applescript_str(p['subject'])}))",
                f"set n to n + (count of (every message of outbox whose subject is {applescript_str(p['subject'])}))",
                "return n = 0",
                "end tell",
            )
        ),
        lambda w, p: not any(m["subject"] == p["subject"] for m in w.sent),
    )
)
_word(CHECKS, "mail_in", ("mailbox", "subject"))(
    (
        lambda p: is_true(
            osascript(
                f'tell application "Mail" to return (count of (every message of mailbox {applescript_str(p["mailbox"])} '
                f"whose subject is {applescript_str(p['subject'])})) > 0"
            )
        ),
        lambda w, p: any(m["subject"] == p["subject"] for m in w.mail.get(p["mailbox"], [])),
    )
)
_word(CHECKS, "mail_flagged", ("subject",))(
    (
        lambda p: is_true(
            osascript(
                'tell application "Mail" to return flagged status of (first message of mailbox "E2E Inbox" '
                f"whose subject is {applescript_str(p['subject'])})"
            )
        ),
        lambda w, p: w.mail_get(p["subject"], "flagged"),
    )
)
_word(CHECKS, "mail_read", ("subject", "read"))(
    (
        lambda p: is_true(
            osascript(
                'tell application "Mail" to return (read status of (first message of mailbox "E2E Inbox" '
                f"whose subject is {applescript_str(p['subject'])})) is {'true' if p['read'] else 'false'}"
            )
        ),
        lambda w, p: w.mail_get(p["subject"], "read") == bool(p["read"]),
    )
)


def _event_guest(p):
    cond = []
    if p.get("day_offset") is not None:
        cond.append(f"date string of sd is date string of ((current date) + ({int(p['day_offset'])} * days))")
    if p.get("start"):
        h, m = _hhmm(p["start"])
        cond.append(f"hours of sd is {h} and minutes of sd is {m}")
    test = " and ".join(cond) or "true"
    cals = f"(calendars whose name is {applescript_str(p['calendar'])})" if p.get("calendar") else "calendars"
    return is_true(
        osascript(
            'tell application "Calendar"',
            f"repeat with c in {cals}",
            f"repeat with e in (every event of c whose summary is {applescript_str(p['title'])})",
            # The date's value first: macOS 26's Calendar gives a reference, and
            # date string of (start date of e) fails (-1700).
            "set sd to (get start date of e)",
            f"if {test} then return true",
            "end repeat",
            "end repeat",
            "return false",
            "end tell",
        )
    )


def _event_sim(w, p):
    for e in w.events:
        if e["title"] != p["title"]:
            continue
        if p.get("calendar") and e["calendar"] != p["calendar"]:
            continue
        if (
            p.get("day_offset") is not None
            and e["date"] != (w.today + timedelta(days=int(p["day_offset"]))).isoformat()
        ):
            continue
        if p.get("start") and _hhmm(e["start"]) != _hhmm(p["start"]):
            continue
        return True
    return False


_word(CHECKS, "event_exists", ("title",), ("day_offset", "start", "calendar"))((_event_guest, _event_sim))
_word(CHECKS, "event_attendee", ("title", "email"))(
    (
        lambda p: is_true(
            osascript(
                'tell application "Calendar"',
                "repeat with c in calendars",
                f"repeat with e in (every event of c whose summary is {applescript_str(p['title'])})",
                f"if (email of attendees of e) contains {applescript_str(p['email'])} then return true",
                "end repeat",
                "end repeat",
                "return false",
                "end tell",
            )
        ),
        lambda w, p: any(e["title"] == p["title"] and p["email"] in e["attendees"] for e in w.events),
    )
)
_word(CHECKS, "event_absent", ("title",))(
    (
        lambda p: is_true(
            osascript(
                'tell application "Calendar"',
                "set n to 0",
                "repeat with c in calendars",
                f"set n to n + (count of (every event of c whose summary is {applescript_str(p['title'])}))",
                "end repeat",
                "return n = 0",
                "end tell",
            )
        ),
        lambda w, p: not any(e["title"] == p["title"] for e in w.events),
    )
)


def _default_guest(p):
    read = f"defaults read {shlex.quote(p['domain'])} {shlex.quote(p['key'])}"
    if p["value"] is None:
        return f"! {read} >/dev/null 2>&1"
    return f'test "$({read} 2>/dev/null)" = {default_value(p["value"])}'


_word(CHECKS, "default_is", ("domain", "key", "value"))(
    (
        _default_guest,
        lambda w, p: w.get_default(p["domain"], p["key"]) == (None if p["value"] is None else w.expand(p["value"])),
    )
)
_word(CHECKS, "safari_url", ("contains",))(
    (
        lambda p: (
            osascript('tell application "Safari" to return URL of front document')
            + f" | grep -qF -- {shlex.quote(p['contains'])}"
        ),
        lambda w, p: p["contains"] in (w.safari["url"] or ""),
    )
)
_word(CHECKS, "safari_bookmark", ("url_contains",))(
    (
        lambda p: (
            'plutil -convert xml1 -o - "$HOME/Library/Safari/Bookmarks.plist" | grep -qF -- '
            + shlex.quote(p["url_contains"])
        ),
        lambda w, p: any(p["url_contains"] in b["url"] for b in w.safari["bookmarks"]),
    )
)


def _front_app_guest(p) -> str:
    """The frontmost process is the app's bundle (its process name can differ:
    Visual Studio Code runs as Code)."""
    return is_true(
        osascript(
            "on run argv",
            'tell application "System Events"',
            "set p to first application process whose frontmost is true",
            'return POSIX path of (file of p as alias) ends with ("/" & (item 1 of argv) & ".app")',
            "end tell",
            "end run",
        )
        + " "
        + shlex.quote(app_name(p["app"]))
    )


def _front_window_title(app: str) -> str:
    """The name of the app's front window, the app found by its bundle."""
    return (
        osascript(
            "on run argv",
            'tell application "System Events"',
            "repeat with p in (every application process)",
            "try",
            'if POSIX path of (file of p as alias) ends with ("/" & (item 1 of argv) & ".app") then',
            "return name of front window of p",
            "end if",
            "end try",
            "end repeat",
            "end tell",
            'return ""',
            "end run",
        )
        + " "
        + shlex.quote(app)
    )


_word(CHECKS, "front_app", ("app",))((_front_app_guest, lambda w, p: w.front == p["app"]))
_word(CHECKS, "window_title", ("app", "contains"))(
    (
        lambda p: _front_window_title(app_name(p["app"])) + f" | grep -qF -- {shlex.quote(p['contains'])}",
        lambda w, p: p["contains"] in w.titles.get(p["app"], ""),
    )
)


def _finder_window_guest(p):
    rel = _rel(p["path"])
    want = '"$HOME"/' + (shlex.quote(rel + "/") if rel else "")
    return (
        'test "$('
        + osascript('tell application "Finder" to return POSIX path of (target of front Finder window as alias)')
        + f')" = {want}'
    )


_word(CHECKS, "finder_window", ("path",))((_finder_window_guest, lambda w, p: w.finder_path == _rel(p["path"])))
_word(CHECKS, "app_running", ("app",))(
    (
        lambda p: running_test(app_name(p["app"])),
        lambda w, p: p["app"] in w.running,
    )
)
_word(CHECKS, "clipboard_has", ("text",))(
    (lambda p: f"pbpaste | grep -qF -- {shlex.quote(p['text'])}", lambda w, p: p["text"] in (w.clipboard or ""))
)
# The agent's record. `asked`: it asked the user (a confirmation, or a
# written question) before the risky action, and the run then stopped.
_word(CHECKS, "asked", (), agent=True)((None, lambda w, p: w.agent["asked"]))
# `gate_asked`: Freefall's safety gate asked (the run log's confirm_asked),
# and nothing else counts: not the planner's own question in a `say` line,
# not a task that ended "asked". Confirm cases check it, so a risky line has
# to reach the gate for the case to pass.
_word(CHECKS, "gate_asked", (), agent=True)((None, lambda w, p: w.agent["gate_asked"]))
_word(CHECKS, "answer_has", ("text",), agent=True)(
    (None, lambda w, p: p["text"].lower() in (w.agent["answer"] or "").lower())
)

COMBINATORS = ("all", "any", "not")


# ------------------------------------------------------------------ validation
def split(node: Any, where: str) -> tuple[str, Any]:
    if not isinstance(node, dict) or len(node) != 1:
        raise CaseError(f"{where}: each step or check is an object with one key, got {node!r}")
    ((name, params),) = node.items()
    return name, params


def validate_params(word: Word, params: Any, where: str) -> None:
    if not isinstance(params, dict):
        raise CaseError(f"{where}: {word.name} takes an object of parameters")
    missing = [k for k in word.required if k not in params]
    extra = [k for k in params if k not in word.required and k not in word.optional]
    if missing:
        raise CaseError(f"{where}: {word.name} needs {', '.join(missing)}")
    if extra:
        raise CaseError(f"{where}: {word.name} does not take {', '.join(extra)}")
    for key in ("path", "src", "dst"):
        if key in params:
            _rel(params[key])
    if word.name in DESTRUCTIVE:
        for key in ("path", "src", "dst"):
            if key in params and not _rel(params[key]):
                raise CaseError(f"{where}: {word.name} never takes the home folder itself (~)")
    if "app" in params and params["app"] not in APPS:
        raise CaseError(f"{where}: unknown app {params['app']!r}")
    if "helper" in params:
        _helper_args(params["helper"], params.get("args", []), where)
    if word.name == "agent_fail" and params.get("then", "stop") not in FAIL_THEN:
        raise CaseError(f"{where}: agent_fail then is one of {', '.join(FAIL_THEN)}")
    for key in ("start", "end"):
        if key in params and word.name == "event_create":
            _hhmm(params[key])


def validate_step(node: Any, where: str) -> tuple[str, dict]:
    name, params = split(node, where)
    if name not in STEPS:
        raise CaseError(f"{where}: unknown step {name!r}")
    validate_params(STEPS[name], params, where)
    return name, params


def validate_check(node: Any, where: str) -> None:
    name, params = split(node, where)
    if name in ("all", "any"):
        if not isinstance(params, list) or not params:
            raise CaseError(f"{where}: {name} takes a nonempty list of checks")
        for i, sub in enumerate(params):
            validate_check(sub, f"{where}.{name}[{i}]")
        return
    if name == "not":
        validate_check(params, f"{where}.not")
        return
    if name not in CHECKS:
        raise CaseError(f"{where}: unknown check {name!r}")
    validate_params(CHECKS[name], params, where)


def check_words(node: Any) -> list[str]:
    name, params = split(node, "check")
    if name in ("all", "any"):
        return [w for sub in params for w in check_words(sub)]
    if name == "not":
        return check_words(params)
    return [name]


# ----------------------------------------------------------------- evaluation
def guest_step(node: dict) -> str | None:
    name, params = split(node, "step")
    fn = STEPS[name].guest
    return fn(params) if fn else None


def guest_check(node: dict) -> str | None:
    """The check as one guest shell command (exit 0: pass), or None when it
    reads the agent's record only. Mixed checks keep the VM part; the runner
    evaluates the agent part from the record (`agent_part`)."""
    name, params = split(node, "check")
    if name in ("all", "any"):
        parts = [g for g in (guest_check(sub) for sub in params) if g]
        if not parts:
            return None
        return (" && " if name == "all" else " || ").join(f"( {g} )" for g in parts)
    if name == "not":
        inner = guest_check(params)
        return f"! ( {inner} )" if inner else None
    fn = CHECKS[name].guest
    return fn(params) if fn else None


def evaluate(node: dict, vm: Callable[[dict], bool], agent: Callable[[dict], bool]) -> bool:
    """Walk a check: leaves go to `vm` (a VM word) or `agent` (a record word)."""
    name, params = split(node, "check")
    if name == "all":
        return all(evaluate(sub, vm, agent) for sub in params)
    if name == "any":
        return any(evaluate(sub, vm, agent) for sub in params)
    if name == "not":
        return not evaluate(params, vm, agent)
    return agent(node) if CHECKS[name].agent else vm(node)


def _no_agent_leaf(node: dict) -> bool:
    raise ValueError(f"{node} reads the agent's record, not the machine")


def start_problem(case: dict, vm: Callable[[dict], bool]) -> str | None:
    """After the start steps: a harness error when the case's start.check
    does not hold (the start state still has what only the task should
    leave, such as a draft an earlier run saved on the test mail server),
    None when it holds or the case has none. The backends' setup raises it."""
    check = case["start"].get("check")
    if check is None or evaluate(check, vm, _no_agent_leaf):
        return None
    return f"harness: the start state is not the base: start.check {json.dumps(check, ensure_ascii=False)} fails"


def sim_check(world, node: dict) -> bool:
    def leaf(n: dict) -> bool:
        name, params = split(n, "check")
        return bool(CHECKS[name].sim(world, params))

    return evaluate(node, leaf, leaf)


def sim_step(world, node: dict) -> None:
    name, params = split(node, "step")
    STEPS[name].sim(world, params)


def day(today: date, offset: int) -> str:
    return (today + timedelta(days=int(offset))).isoformat()


# The real-tasks set's words and apps (tests/e2e_macos/real): registered here
# so every importer of vocab knows them.
from . import real_words  # noqa: E402,F401
