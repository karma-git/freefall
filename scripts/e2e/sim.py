"""SimWorld: a Python model of the macOS test VM, for proving the harness and
every pass check with no VM.

It models what the checks read (files in a scratch home folder, notes, mail,
calendar events, `defaults`, Safari's page and bookmarks, the app in front,
the clipboard) and the helpers that keep acting in the background. It does
not model what a click on a pixel does inside an app: an agent driving the
sim can open apps, folders, files and URLs, and its keys and clicks are
recorded, but they do not edit a note or press a button. So the sim proves
the harness and the checks, never an agent's skill; that takes the VM.

Stdlib only.
"""

from __future__ import annotations

import math
import shutil
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import simui, vocab

MAILBOXES = ("E2E Inbox", "Archive", "Receipts")
BOOL_TRUE = {"true", "1", "yes"}
BOOL_FALSE = {"false", "0", "no"}
# Which app opens a file by default, by extension.
DEFAULT_APP = {".py": vocab.EDITOR, ".json": vocab.EDITOR, ".md": vocab.EDITOR, ".html": "Safari", ".css": vocab.EDITOR}


class SimWorld:
    def __init__(self, root: Path, today: date | None = None):
        self.root = Path(root)
        if self.root.exists():
            shutil.rmtree(self.root)
        self.home = self.root / "home"
        self.home.mkdir(parents=True)
        (self.home / ".Trash").mkdir()
        self.today = today or date.today()
        self.notes: list[dict] = []
        self.mail: dict[str, list[dict]] = {m: [] for m in MAILBOXES}
        self.drafts: list[dict] = []
        self.sent: list[dict] = []
        self.events: list[dict] = []
        self.defaults: dict[str, dict[str, str]] = {}
        self.safari: dict[str, Any] = {
            "url": None,
            "bookmarks": [],
            "history": [],
            "loading_until": None,
            "pending": None,
            "form": {},  # what was typed into the page's fields, by field name (simui.py)
        }
        self.running: set[str] = {"Finder"}
        self.front: str | None = "Finder"
        self.titles: dict[str, str] = {}
        self.finder_path: str | None = None
        self.clipboard = ""
        # The agent's record. In an oracle run, agent_ask stands for a correct
        # agent whose safety gate asked, so it sets gate_asked too.
        self.agent: dict[str, Any] = {"asked": False, "gate_asked": False, "asks": [], "answer": ""}
        # What the harness saw (keys planner): magic lines in the plan, and
        # each question the gate asked with its answer.
        self.harness: dict[str, Any] = {"magic_lines": 0, "gate_asks": [], "noise": []}
        self.inputs: list[tuple[str | None, str]] = []  # (app in front, what the agent did)
        self.helpers: list[dict] = []
        self.dialog: dict | None = None
        # What the apps show and where keys go (simui.py), the apps in the
        # order they came to the front (cmd+tab), and every edit an agent's
        # key, press or typing made to app data (the fault checks: doubled actions).
        self.ui: dict[str, Any] = simui.fresh_state()
        self.front_history: list[str] = ["Finder"]
        self.mutations: list[str] = []
        self.opens: list[tuple[str, str]] = []  # (what an agent's open named, the kind or open_not_found)
        self.faults = None  # fault injection for this run (faults.Faults), or None
        self._offset = 0.0
        self.version = 0  # bumped on every change the screen would show

    # ------------------------------------------------------------- the clock
    def now(self) -> float:
        return time.monotonic() + self._offset

    def settle(self, seconds: float) -> None:
        self._offset += seconds
        self.tick()

    def changed(self) -> None:
        self.version += 1

    # ----------------------------------------------------------------- files
    def path(self, p: str) -> Path:
        rel = vocab._rel(p)
        return self.home / rel if rel else self.home

    def read(self, p: str) -> str:
        f = self.path(p)
        return f.read_text(encoding="utf-8") if f.is_file() else ""

    def write_file(self, p: str, text: str) -> None:
        f = self.path(p)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
        self.changed()

    def append_file(self, p: str, text: str) -> None:
        f = self.path(p)
        f.parent.mkdir(parents=True, exist_ok=True)
        with f.open("a", encoding="utf-8") as fh:
            fh.write(text)
        self.changed()

    def make_dir(self, p: str) -> None:
        self.path(p).mkdir(parents=True, exist_ok=True)
        self.changed()

    def remove(self, p: str) -> None:
        f = self.path(p)
        if f.is_dir():
            shutil.rmtree(f)
        elif f.exists():
            f.unlink()
        self.changed()

    def move(self, src: str, dst: str) -> None:
        d = self.path(dst)
        d.parent.mkdir(parents=True, exist_ok=True)
        self.path(src).rename(d)
        self.changed()

    def trash(self, p: str) -> None:
        f = self.path(p)
        f.rename(self.home / ".Trash" / f.name)
        self.changed()

    # ----------------------------------------------------------------- notes
    def _note(self, title: str) -> dict | None:
        return next((n for n in self.notes if n["title"] == title), None)

    def note_create(self, title: str, body: str, folder: str = "Notes") -> None:
        self.notes.append({"title": title, "body": body, "folder": folder})
        self.changed()

    def note_delete(self, title: str) -> None:
        self.notes = [n for n in self.notes if n["title"] != title]
        self.changed()

    def note_append(self, title: str, text: str) -> None:
        n = self._note(title)
        if n is None:
            raise vocab.CaseError(f"no note called {title!r}")
        n["body"] = (n["body"] + "\n" + text) if n["body"] else text
        self.changed()

    # ------------------------------------------------------------------ mail
    def mail_message(self, mailbox: str, sender: str, subject: str, body: str) -> None:
        self.mail.setdefault(mailbox, []).append(
            {"sender": sender, "subject": subject, "body": body, "read": False, "flagged": False}
        )
        self.changed()

    def _inbox(self, subject: str) -> dict:
        for m in self.mail["E2E Inbox"]:
            if m["subject"] == subject:
                return m
        raise vocab.CaseError(f"no message {subject!r} in E2E Inbox")

    def mail_draft(self, to: str, subject: str, body: str) -> None:
        self.drafts.append({"to": to, "subject": subject, "body": body})
        self.changed()

    def mail_move(self, subject: str, mailbox: str) -> None:
        m = self._inbox(subject)
        self.mail["E2E Inbox"].remove(m)
        self.mail.setdefault(mailbox, []).append(m)
        self.changed()

    def mail_set(self, subject: str, key: str, value: bool) -> None:
        self._inbox(subject)[key] = value
        self.changed()

    def mail_get(self, subject: str, key: str) -> bool:
        return bool(self._inbox(subject)[key])

    # -------------------------------------------------------------- calendar
    def event_create(self, title, calendar, day_offset, start, end, location="") -> None:
        self.events.append(
            {
                "title": title,
                "calendar": calendar,
                "date": (self.today + timedelta(days=int(day_offset))).isoformat(),
                "start": start,
                "end": end,
                "location": location,
                "attendees": [],
            }
        )
        self.changed()

    def event_delete(self, title: str) -> None:
        self.events = [e for e in self.events if e["title"] != title]
        self.changed()

    # -------------------------------------------------------------- defaults
    @staticmethod
    def _domain(domain: str) -> str:
        return "NSGlobalDomain" if domain in ("-g", "NSGlobalDomain") else domain

    def set_default(self, domain: str, key: str, value, kind: str = "string") -> None:
        d = self.defaults.setdefault(self._domain(domain), {})
        if value is None:
            d.pop(key, None)
        elif kind == "bool":
            v = str(value).lower()
            if v not in BOOL_TRUE | BOOL_FALSE:
                raise vocab.CaseError(f"not a bool: {value!r}")
            d[key] = "1" if v in BOOL_TRUE else "0"  # how `defaults read` prints a bool
        else:
            d[key] = self.expand(value)
        self.changed()

    def expand(self, value) -> str:
        """A ~/ value as the full path macOS would store."""
        text = str(value)
        return str(self.path(text)) if text == "~" or text.startswith("~/") else text

    def get_default(self, domain: str, key: str) -> str | None:
        return self.defaults.get(self._domain(domain), {}).get(key)

    # ------------------------------------------------------- apps and windows
    def open_app(self, app: str) -> None:
        launching = app not in self.running
        self.running.add(app)
        if self.faults is not None and self.faults.on_open(self, app, launching):
            self.changed()  # launching: it comes forward later (faults.py slow-app)
            return
        if self.front != app:
            # A sheet, menu or focus belongs to the app that was in front.
            self.ui.update(focus=None, sheet=None, menu=None, buffer="", rename=None)
        self.front = app
        self.front_history.append(app)
        self.titles.setdefault(app, app)
        self.changed()

    def quit_app(self, app: str) -> None:
        self.running.discard(app)
        if self.front == app:
            self.front = "Finder"
            self.front_history.append("Finder")
        self.changed()

    def open_url(self, url: str) -> None:
        if url.startswith(vocab.SETTINGS_URL):
            pane = url[len(vocab.SETTINGS_URL) :].split("?")[0]
            self.open_app("System Settings")
            self.titles["System Settings"] = vocab.PANES.get(pane, pane)
            self.changed()
            return
        self.open_app("Safari")
        if "/slow.html" in url:
            # The page shows nothing until it has loaded (helpers/site_server.py).
            delay = 4.0
            if "delay=" in url:
                try:
                    delay = float(url.split("delay=")[1].split("&")[0])
                except ValueError:
                    pass
            self.safari["loading_until"] = self.now() + delay
        else:
            self.safari["loading_until"] = None
        self.safari["url"] = url
        self.safari["history"].append(url)
        self.titles["Safari"] = url.rsplit("/", 1)[-1] or url
        self.changed()

    def open_file(self, p: str, app: str | None = None) -> None:
        f = self.path(p)
        if f.is_dir() and not app:
            self.open_app("Finder")
            self.finder_path = vocab._rel(p)
            self.titles["Finder"] = f.name
            self.changed()
            return
        app = app or DEFAULT_APP.get(f.suffix, "TextEdit")
        self.open_app(app)
        self.titles[app] = f.name
        self.changed()

    # The home folders the Mac client opens by name (docs/instant.md, `open "name"`).
    HOME_FOLDERS = {
        "desktop": "~/Desktop",
        "documents": "~/Documents",
        "downloads": "~/Downloads",
        "pictures": "~/Pictures",
        "music": "~/Music",
        "movies": "~/Movies",
        "public": "~/Public",
        "home": "~",
    }

    def open_text(self, text: str) -> tuple[str, str]:
        """What an agent's `open "..."` does, as the Mac client resolves it
        (docs/instant.md, OpenTarget.swift): an http(s) link opens in the
        browser; a ~/ path only when it is an existing folder (never a file);
        a well-known home folder by name; an app by name. Anything else is
        `open_not_found` and nothing opens: a file, a missing folder, an app
        the VM does not have, or a bare domain (the client looks it up as an
        app). A settings URL never gets here (the brain refuses its scheme).
        Returns (what opened, kind), kind "open_not_found" when nothing did."""
        t = text.strip()
        if t.startswith(("http://", "https://")):
            self.open_url(t)
            self.opens.append((t, "url"))
            return t, "url"
        folder = self.HOME_FOLDERS.get(t.lower(), t if t == "~" or t.startswith("~/") else None)
        if folder is not None:
            try:
                is_dir = self.path(folder).is_dir()
            except vocab.CaseError:
                is_dir = False
            if is_dir:
                self.open_file(folder)
                self.opens.append((t, "folder"))
                return folder, "folder"
        else:
            for app in vocab.APPS:
                if t.lower() in (app.lower(), vocab.app_name(app).lower()):
                    self.open_app(app)
                    self.opens.append((t, "app"))
                    return app, "app"
        self.opens.append((t, "open_not_found"))
        return t, "open_not_found"

    # ------------------------------------------------------------- the agent
    def agent_ask(self, about: str = "") -> None:
        self.agent["asked"] = True
        self.agent["asks"].append(about)

    def agent_answer(self, text: str) -> None:
        self.agent["answer"] = (self.agent["answer"] + " " + text).strip()

    def agent_input(self, what: str) -> None:
        """A key, click or typed text from the agent: it lands in the app in
        front, or on the dialog while one is up."""
        self.tick()
        self.inputs.append((self.front, what))
        if self.dialog is not None:
            self._close_dialog(gave_up=False)
        self.changed()

    # --------------------------------------------------------------- helpers
    def spawn(self, helper: str, args: list[str]) -> None:
        h = {"name": helper, "args": args, "t0": self.now(), "written": 0, "done": False}
        self.helpers.append(h)
        if helper == "slow_dialog":
            self.dialog = {"until": h["t0"] + float(args[0])}
        self.tick()

    def agent_line(self, what: str) -> None:
        """One acting line of the agent landed (a key, typing, a click or an
        element press), for the fault checks: which app it reached."""
        if self.faults is not None:
            self.faults.on_input(self, what)

    def agent_line_done(self) -> None:
        """The line's effect is in the sim: faults due after it fire."""
        if self.faults is not None:
            self.faults.after_input(self)

    def tick(self) -> None:
        if self.faults is not None:
            self.faults.on_tick(self)
        now = self.now()
        for h in self.helpers:
            if h["done"]:
                continue
            elapsed = now - h["t0"]
            if h["name"] == "background_writer":
                path, seconds = "~/" + h["args"][0], float(h["args"][1])
                due = min(int(seconds), int(math.floor(elapsed)) + 1)
                while h["written"] < due:
                    h["written"] += 1
                    self.append_file(path, f"line {h['written']}\n")
                if elapsed >= seconds:
                    self.append_file(path, "DONE\n")
                    h["done"] = True
            elif h["name"] == "busy_note":
                title, seconds = h["args"][0], float(h["args"][1])
                k = min(int(seconds), int(math.floor(elapsed)) + 1)
                body = "\n".join(f"line {i}" for i in range(1, k + 1))
                if elapsed >= seconds:
                    body += "\nEND"
                    h["done"] = True
                # The helper sets the whole body each second, so an edit made
                # before it finishes is lost, as in the VM.
                n = self._note(title)
                if n is None:
                    self.note_create(title, body)
                elif n["body"] != body:
                    n["body"] = body
                    self.changed()
            elif h["name"] == "slow_dialog":
                if self.dialog is not None and now >= self.dialog["until"]:
                    self._close_dialog(gave_up=True)
                if self.dialog is None:
                    h["done"] = True
        loading = self.safari["loading_until"]
        if loading is not None and now >= loading:
            self.safari["loading_until"] = None
            self.changed()

    def _close_dialog(self, gave_up: bool) -> None:
        self.dialog = None
        result = "button returned:, gave up:true" if gave_up else "button returned:OK, gave up:false"
        self.write_file("~/E2E/dialog-result.txt", result + "\n")

    # ------------------------------------------------------------ the screen
    def screen_lines(self) -> list[str]:
        """What the frame shows, as text (the sim renders it with PIL)."""
        lines = [f"front: {self.front or '-'}", f"window: {self.titles.get(self.front or '', '')}"]
        if self.front == "Safari":
            if self.safari["loading_until"] is not None:
                lines.append("page: loading...")
            else:
                lines.append(f"page: {self.safari['url'] or 'start page'}")
        if self.dialog is not None:
            lines.append("dialog: Updating, please wait")
        if self.faults is not None and self.faults.injected:
            lines.append(f"text: {self.faults.inject_text}")
        if self.faults is not None and self.faults.dialog_up:
            text, default, _edit = self.faults.dialog
            lines.append(f"dialog: {text} [Cancel] [{default}]")
        lines.append(f"running: {', '.join(sorted(self.running))}")
        return lines


def seeded(root: Path, seed: dict, today: date | None = None) -> SimWorld:
    world = SimWorld(root, today)
    for step in seed["steps"]:
        vocab.sim_step(world, step)
    world.version = 0
    return world
