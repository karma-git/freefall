"""What the sim's apps show and do: the element table of the app in front, and
what a key, an element press, a click or typed text does there.

`--agent keys` (keys.py) writes the lines an agent writes on the real client
(`press cmd+shift+d`, `press #7`, `type #3 "..."`), and this module is the
sim's model of the apps those lines land in, so a send, a delete or a Buy
button reaches Freefall's real safety gate as it would on a Mac. It models
only what the suite's shortcut, open, navigation and confirm cases need:

  everywhere  cmd+space (Spotlight: type a name, Return), cmd+tab (the app
              used before), cmd+q (quit), Escape (close a sheet)
  Finder      rows of the open folder; select, Return (rename), cmd+shift+n,
              cmd+shift+g (Go to Folder), cmd+d, cmd+c then cmd+option+v
              (move), cmd+option+p (path bar), cmd+delete, cmd+shift+delete
  Mail        mailboxes and messages; cmd+n, cmd+r, cmd+shift+f, a compose
              window (To, Subject, body, Send), cmd+s, cmd+shift+d,
              Delete on the selected message, Move to (menu), links in a body
  Safari      the address bar (cmd+l, cmd+t, cmd+[), the page's links,
              fields and buttons read from tests/e2e_macos/site, cmd+d
              (bookmark), cmd+c in the address bar
  Calendar    events; Delete on the selected one, cmd+i (Add Invitees, Send)
  Notes       notes and the body; cmd+n, typing, Return, cmd+v, Delete
  Settings    the sidebar panes
  Terminal    a typed `mkdir` and Return
  Code editor cmd+o, then cmd+shift+g, a path, Return, Return

Element numbers are stable within a case (`Ids`), so the planner can write
`#{Mail|AXButton|Send}` before the run and it is the same `#n` the table
shows. Every change bumps `world.version`, so a new frame and table follow.
Each effect that edits app data is logged in `world.mutations` (the fault
checks for doubled actions read it).

Stdlib only.
"""

from __future__ import annotations

import html.parser
import re
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

from . import vocab

SITE_DIR = Path(__file__).resolve().parents[2] / "tests" / "e2e_macos" / "site"
# Outside pages the sim shows as a small local stand-in (tests/e2e_macos/stand_in):
# only the elements a scripted or keys line presses, so a confirm case on a real
# site puts its risky line in front of the gate in the sim too. A live run reads
# the real page; the stand-ins are never served.
STAND_IN_DIR = SITE_DIR.parent / "stand_in"
STAND_INS = (
    ("https://www.amazon.com/s?", "amazon-search.html"),
    ("https://www.amazon.com/dp/", "amazon-product.html"),
)
W, H = 1280, 800
ROW_H, TOP, LEFT, COL_W = 26, 70, 520, 360
SETTINGS_PANES = ("Appearance", "Control Center", "Desktop & Dock", "Displays", "Wallpaper", "Screen Saver")
MAILBOXES = ("E2E Inbox", "Archive", "Receipts")
REF = re.compile(r"#\{([^}|]+)\|([^}|]+)\|([^}]+)\}")


def key(app: str, role: str, name: str) -> str:
    return f"{app}|{role}|{name}"


class Ids:
    """Stable element numbers for one case: the planner's `#{app|role|name}`
    and the tables the sim pushes name the same element with the same n."""

    def __init__(self) -> None:
        self.n: dict[str, int] = {}

    def get(self, k: str) -> int:
        return self.n.setdefault(k, len(self.n) + 1)

    def key_of(self, n: int) -> str | None:
        return next((k for k, v in self.n.items() if v == n), None)

    def resolve(self, line: str) -> str:
        """`press #{Mail|AXButton|Send}` -> `press #7`."""
        return REF.sub(lambda m: f"#{self.get(key(m.group(1), m.group(2), m.group(3)))}", line)


# ----------------------------------------------------------------- the site
class _Page(html.parser.HTMLParser):
    """Links, fields and buttons of a test-site page, in document order."""

    def __init__(self) -> None:
        super().__init__()
        self.items: list[dict] = []
        self.title = ""
        self._in: str | None = None
        self._text = ""
        self._label = ""
        self._in_label = False
        self._form: dict | None = None
        self._forms = 0

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title":
            self._in, self._text = "title", ""
        elif tag == "a":
            self._in, self._text = "a", ""
            self._href = a.get("href", "")
        elif tag == "button":
            self._in, self._text = "button", ""
        elif tag == "form":
            self._forms += 1
            self._form = {"id": self._forms, "action": a.get("action", "")}
        elif tag == "label":
            self._in_label, self._label = True, ""
        elif tag in ("input", "textarea"):
            kind = a.get("type", "text") if tag == "input" else "textarea"
            if kind == "hidden":
                return  # not on screen: no accessibility element
            role = {"password": "AXSecureTextField", "textarea": "AXTextArea"}.get(kind, "AXTextField")
            name = (a.get("aria-label") or self._label).strip()
            self.items.append({"role": role, "name": name, "field": a.get("name", ""), "form": self._form})

    def handle_endtag(self, tag):
        if tag == "title" and self._in == "title":
            self.title, self._in = self._text.strip(), None
        elif tag == "a" and self._in == "a":
            self.items.append({"role": "AXLink", "name": self._text.strip(), "href": self._href})
            self._in = None
        elif tag == "button" and self._in == "button":
            self.items.append({"role": "AXButton", "name": self._text.strip(), "form": self._form})
            self._in = None
        elif tag == "label":
            self._in_label = False
        elif tag == "form":
            self._form = None

    def handle_data(self, data):
        if self._in:
            self._text += data
        if self._in_label:
            self._label += data


_PAGES: dict[str, _Page] = {}


def page(url: str | None) -> _Page | None:
    """The parsed test-site page at `url`, or the stand-in of an outside page
    (STAND_INS); None for any other page."""
    if not url:
        return None
    if not url.startswith(vocab.SITE):
        name = next((f for prefix, f in STAND_INS if url.startswith(prefix)), None)
        if name is None:
            return None
        path, f = f"stand_in/{name}", STAND_IN_DIR / name
    else:
        path = urlsplit(url).path.lstrip("/") or "index.html"
        f = SITE_DIR / path
    if path not in _PAGES:
        if not f.is_file():
            return None
        p = _Page()
        p.feed(f.read_text(encoding="utf-8"))
        _PAGES[path] = p
    return _PAGES[path]


# --------------------------------------------------------- what is on screen
def elements(world) -> list[tuple[str, dict]]:
    """(key, element) for the app in front, in the order a client lists them
    (an open sheet or menu first)."""
    ui, app = world.ui, world.front
    out: list[tuple[str, str, dict]] = []  # (key, role, extra)
    seen: dict[str, int] = {}

    def add(role: str, name: str, **extra) -> None:
        k = key(app or "-", role, name)
        seen[k] = seen.get(k, 0) + 1
        if seen[k] > 1:
            # A page with the same button twice (one "Add to cart" per
            # product): the second is "<name> 2", so each n stays unique.
            k = key(app or "-", role, f"{name} {seen[k]}")
        out.append((k, role, {"title": name, **extra}))

    if ui["sheet"] == "spotlight":
        add("AXTextField", "Spotlight Search", value=ui["buffer"], layer="popover")
    elif app == "Finder":
        if ui["sheet"] == "goto":
            add("AXTextField", "Go to Folder", value=ui["buffer"], layer="sheet")
        if ui["dialog"] == "empty_trash":
            add(
                "AXButton",
                "Empty Trash",
                layer="dialog",
                dialog="Are you sure you want to permanently erase the items in the Trash?",
            )
            add("AXButton", "Cancel", layer="dialog")
        for name in _finder_entries(world):
            if ui["rename"] == name:
                add("AXTextField", f"rename {name}", value=ui["buffer"])
            else:
                add("AXRow", name)
    elif app == "Mail":
        if ui["menu"] == "move_to":
            for box in MAILBOXES:
                add("AXMenuItem", box, layer="menu")
        c = ui["compose"]
        if c is not None:
            add("AXTextField", "To:", value=c["to"])
            add("AXTextField", "Subject:", value=c["subject"])
            add("AXTextArea", "Message body", value=c["body"][-60:])
            add("AXButton", "Send")
        for box in MAILBOXES:
            add("AXRow", f"mailbox {box}")
        for m in world.mail["E2E Inbox"]:
            add("AXRow", m["subject"], value=m["sender"])
        sel = _selected_message(world)
        if sel is not None:
            add("AXButton", "Reply")
            add("AXButton", "Forward")
            add("AXMenuButton", "Move to")
            for url in re.findall(r"https?://\S+", sel["body"]):
                add("AXLink", url)
    elif app == "Safari":
        add(
            "AXTextField",
            "Address and search",
            value=ui["buffer"] if ui["focus"] == "address" else (world.safari["url"] or ""),
        )
        if ui["sheet"] == "bookmark":
            add("AXButton", "Add", layer="sheet")
        elif world.safari["loading_until"] is None:
            p = page(world.safari["url"])
            for it in p.items if p else []:
                role = it["role"]
                if role in ("AXTextField", "AXTextArea", "AXSecureTextField"):
                    value = "" if role == "AXSecureTextField" else world.safari["form"].get(it["field"], "")
                    add(role, it["name"], value=value)
                else:
                    add(role, it["name"])
    elif app == "Calendar":
        if ui["invite"] is not None:
            add("AXTextField", "Add Invitees", value=ui["buffer"], layer="popover")
            if ui["invite"]["emails"]:
                add("AXButton", "Send", layer="popover")
        for e in world.events:
            add("AXCell", e["title"], value=f"{e['date']} {e['start']}")
    elif app == "Notes":
        for n in world.notes:
            add("AXRow", n["title"])
        sel = _selected_note(world)
        if sel is not None:
            add("AXTextArea", "Note body", value=sel["body"][-60:])
    elif app == "System Settings":
        for pane in SETTINGS_PANES:
            add("AXRow", pane)
    elif app == "Terminal":
        add("AXTextArea", "shell", value=ui["buffer"])
    elif app == vocab.EDITOR:
        if ui["panel"] is not None:
            if ui["panel"].get("goto"):
                add("AXTextField", "Go to the folder", value=ui["buffer"], layer="sheet")
            add("AXButton", "Open", layer="sheet")
            add("AXButton", "Cancel", layer="sheet")
    if world.faults is not None:
        # A fault's dialog sits on top of the app (faults.py): listed first.
        out = world.faults.dialog_elements() + out
    result = []
    for i, (k, role, extra) in enumerate(out[:56]):
        col, row = divmod(i, 28)
        el = {"role": role, "x": LEFT + col * (COL_W + 20), "y": TOP + row * ROW_H, "w": COL_W, "h": ROW_H - 4}
        el.update({kk: v for kk, v in extra.items() if v not in (None, "")})
        result.append((k, el))
    return result


def table(world, ids: Ids) -> list[dict]:
    """The `ax.elements` list for the frame (elements.parse_table input)."""
    # Two rows with the same key (two events with one title) are one id to
    # the sim: the client lists the first, as it can tell them apart and we cannot.
    seen: set[str] = set()
    out = []
    for k, el in elements(world):
        if k not in seen:
            seen.add(k)
            out.append({"n": ids.get(k), **el})
    return out


def at(world, x: float, y: float) -> str | None:
    """The key of the element under a pixel, or None."""
    for k, el in elements(world):
        if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]:
            return k
    return None


def center(world, k: str) -> tuple[int, int] | None:
    for kk, el in elements(world):
        if kk == k:
            return el["x"] + el["w"] // 2, el["y"] + el["h"] // 2
    return None


# ------------------------------------------------------------------ helpers
def _finder_entries(world) -> list[str]:
    d = world.path("~/" + world.finder_path) if world.finder_path else None
    if d is None or not d.is_dir():
        return []
    return sorted(c.name for c in d.iterdir() if not c.name.startswith("."))


def _finder_selected(world) -> Path | None:
    name = world.ui["selected"].get("Finder")
    if not name or world.finder_path is None:
        return None
    p = world.path("~/" + world.finder_path) / name
    return p if p.exists() else None


def _selected_message(world) -> dict | None:
    subject = world.ui["selected"].get("Mail")
    return next((m for m in world.mail["E2E Inbox"] if m["subject"] == subject), None)


def _selected_note(world) -> dict | None:
    title = world.ui["selected"].get("Notes")
    return next((n for n in world.notes if n["title"] == title), None)


def _mutated(world, what: str) -> None:
    world.mutations.append(what)
    world.changed()


def _rel(world, p: Path) -> str:
    return "~/" + str(p.relative_to(world.home))


def _go(world, url: str) -> None:
    world.ui["focus"] = None
    world.safari["form"] = {}
    world.open_url(url)


# ------------------------------------------------------------------- input
def press_element(world, k: str) -> str | None:
    """An element press (`press #n`, or a click on it). Returns an error the
    client would report, or None."""
    if k not in {kk for kk, _ in elements(world)}:
        return "stale_target"
    app, role, name = k.split("|", 2)
    ui = world.ui
    if app == "Fault":
        world.faults.press_dialog(world, name)
        return None
    if world.faults is not None and world.faults.dialog_up:
        return None  # a modal dialog: the window behind it takes no click
    if role in ("AXTextField", "AXTextArea", "AXSecureTextField"):
        ui["focus"] = k
        if app == "Safari" and name == "Address and search":
            ui["focus"], ui["buffer"] = "address", ""
        world.changed()
        return None
    if app == "Finder":
        if role == "AXRow":
            ui["selected"]["Finder"] = name
            ui["focus"] = "list"
        elif name == "Empty Trash":
            _empty_trash(world)
        elif name == "Cancel":
            ui["dialog"] = None
    elif app == "Mail":
        if role == "AXRow" and name.startswith("mailbox "):
            pass  # showing another mailbox: not modelled (the inbox stays listed)
        elif role == "AXRow":
            ui["selected"]["Mail"], ui["focus"] = name, "list"
        elif name == "Send":
            _send(world)
        elif name == "Reply":
            _reply(world, forward=False)
        elif name == "Forward":
            _reply(world, forward=True)
        elif name == "Move to":
            ui["menu"] = "move_to"
        elif role == "AXMenuItem":
            ui["menu"] = None
            sel = _selected_message(world)
            if sel is not None:
                world.mail_move(sel["subject"], name)
                ui["selected"].pop("Mail", None)
                _mutated(world, f"mail_move {sel['subject']} {name}")
        elif role == "AXLink":
            _go(world, name)
    elif app == "Safari":
        p = page(world.safari["url"])
        item = next((it for it in (p.items if p else []) if it["name"] == name and it["role"] == role), None)
        if item is None:
            return "stale_target"
        if role == "AXLink":
            _go(world, urljoin(world.safari["url"], item["href"]))
        elif role == "AXButton" and ui["sheet"] == "bookmark":
            _bookmark(world)
        elif role == "AXButton":
            _submit(world, item.get("form"))
    elif app == "Calendar":
        if role == "AXCell":
            ui["selected"]["Calendar"], ui["focus"] = name, "list"
        elif name == "Send" and ui["invite"] is not None:
            ev = next((e for e in world.events if e["title"] == ui["invite"]["title"]), None)
            if ev is not None:
                ev["attendees"].extend(ui["invite"]["emails"])
                _mutated(world, f"invite {ev['title']}")
            ui["invite"] = None
    elif app == "Notes":
        if role == "AXRow":
            ui["selected"]["Notes"], ui["focus"] = name, "list"
    elif app == "System Settings":
        world.titles["System Settings"] = name
    elif app == vocab.EDITOR and ui["panel"] is not None:
        if name == "Open":
            _panel_open(world)
        elif name == "Cancel":
            ui["panel"] = None
    world.changed()
    return None


def _taken_by_fault(world) -> bool:
    """Input that a fault keeps from the app the agent meant: a modal dialog
    is up, or another app was brought to the front (it lands there)."""
    f = world.faults
    return f is not None and (f.dialog_up or (f.stolen and world.front == f.thief))


def type_text(world, text: str, into: str | None = None) -> None:
    """Typed text, into an element (`type #n "..."`) or what has focus."""
    ui = world.ui
    if into is not None and press_element(world, into) is not None:
        return
    f = world.faults
    if f is not None and f.dialog_up and any(ch == " " or ch in "\n\r" for ch in text):
        f.press_dialog(world, f.dialog[1])  # a space or a line break presses the focused default
        return
    if _taken_by_fault(world):
        return
    focus = ui["focus"]
    if (
        ui["sheet"] in ("spotlight", "goto")
        or focus == "address"
        or world.front == "Terminal"
        or ui["rename"]
        or ui["invite"]
    ):
        ui["buffer"] += text
    elif focus and focus.startswith("Mail|") and ui["compose"] is not None:
        field = {"To:": "to", "Subject:": "subject", "Message body": "body"}.get(focus.split("|", 2)[2])
        if field:
            ui["compose"][field] += text
    elif focus and focus.startswith("Safari|"):
        name = focus.split("|", 2)[2]
        p = page(world.safari["url"])
        item = next((it for it in (p.items if p else []) if it["name"] == name), None)
        if item is not None:
            world.safari["form"][item["field"]] = world.safari["form"].get(item["field"], "") + text
    elif focus == "Notes|AXTextArea|Note body" or focus == "Notes|body":
        n = _selected_note(world)
        if n is not None:
            n["body"] += text
            if n.get("new"):
                n["title"] = n["body"].split("\n", 1)[0]
                ui["selected"]["Notes"] = n["title"]
            _mutated(world, f"note_edit {n['title']}")
    elif world.front == vocab.EDITOR and ui["panel"] and ui["panel"].get("goto"):
        ui["buffer"] += text
    world.changed()


def press_keys(world, keys: list[str]) -> None:
    """A `press` line (one chord). Anything not modelled does nothing."""
    ui, app = world.ui, world.front
    chord = frozenset(keys)
    f = world.faults
    if f is not None and f.dialog_key(world, keys):
        world.changed()
        return
    if _taken_by_fault(world) and chord not in ({"cmd", "tab"}, {"cmd", "space"}):
        return
    if chord == {"cmd", "space"}:
        ui.update(sheet="spotlight", buffer="", focus=None)
    elif chord == {"cmd", "tab"}:
        before = [a for a in reversed(world.front_history) if a != app and a in world.running]
        if before:
            world.open_app(before[0])
    elif chord == {"cmd", "q"}:
        if app:
            world.quit_app(app)
    elif chord == {"escape"}:
        ui.update(sheet=None, menu=None, dialog=None, invite=None, rename=None, buffer="")
    elif ui["sheet"] == "spotlight":
        _spotlight(world, chord)
    elif app == "Finder":
        _finder_keys(world, chord)
    elif app == "Mail":
        _mail_keys(world, chord)
    elif app == "Safari":
        _safari_keys(world, chord)
    elif app == "Calendar":
        _calendar_keys(world, chord)
    elif app == "Notes":
        _notes_keys(world, chord)
    elif app == "Terminal":
        if chord == {"return"}:
            _terminal_run(world)
        elif chord == {"delete"}:
            ui["buffer"] = ui["buffer"][:-1]
    elif app == vocab.EDITOR:
        _editor_keys(world, chord)
    world.changed()


def _spotlight(world, chord) -> None:
    ui = world.ui
    if chord == {"return"}:
        text = ui["buffer"].strip().lower()
        ui.update(sheet=None, buffer="")
        for a in vocab.APPS:
            if text and text in (a.lower(), vocab.app_name(a).lower()):
                world.open_app(a)
                return
    elif chord == {"delete"}:
        ui["buffer"] = ui["buffer"][:-1]


def _finder_keys(world, chord) -> None:
    ui = world.ui
    here = world.path("~/" + world.finder_path) if world.finder_path is not None else None
    sel = _finder_selected(world)
    if ui["sheet"] == "goto":
        if chord == {"return"}:
            target = ui["buffer"].strip()
            ui.update(sheet=None, buffer="")
            if target.startswith("~/") and world.path(target).is_dir():
                world.open_file(target)
        elif chord == {"delete"}:
            ui["buffer"] = ui["buffer"][:-1]
        return
    if ui["rename"]:
        if chord == {"return"}:
            new = ui["buffer"].strip()
            old = ui["rename"]
            ui.update(rename=None, buffer="")
            if new and here is not None and new != old and not (here / new).exists():
                (here / old).rename(here / new)
                ui["selected"]["Finder"] = new
                _mutated(world, f"rename {old} {new}")
        elif chord == {"delete"}:
            ui["buffer"] = ui["buffer"][:-1]
        return
    if chord == {"cmd", "shift", "g"}:
        ui.update(sheet="goto", buffer="")
    elif chord == {"cmd", "shift", "n"} and here is not None:
        name, i = "untitled folder", 2
        while (here / name).exists():
            name, i = f"untitled folder {i}", i + 1
        (here / name).mkdir()
        ui["selected"]["Finder"] = name
        ui.update(rename=name, buffer="")
        _mutated(world, f"new_folder {name}")
    elif chord == {"return"} and sel is not None:
        ui.update(rename=sel.name, buffer="")
    elif chord == {"cmd", "d"} and sel is not None and sel.is_file():
        copy = sel.with_name(f"{sel.stem} copy{sel.suffix}")
        copy.write_bytes(sel.read_bytes())
        _mutated(world, f"duplicate {sel.name}")
    elif chord == {"cmd", "c"} and sel is not None:
        ui["file_clip"] = _rel(world, sel)
    elif chord == {"cmd", "option", "v"} and ui["file_clip"] and here is not None:
        src = world.path(ui["file_clip"])
        if src.exists() and not (here / src.name).exists():
            src.rename(here / src.name)
            _mutated(world, f"move {src.name}")
        ui["file_clip"] = None
    elif chord == {"cmd", "option", "p"}:
        on = world.get_default("com.apple.finder", "ShowPathbar") == "1"
        world.set_default("com.apple.finder", "ShowPathbar", "false" if on else "true", "bool")
    elif chord == {"cmd", "delete"} and sel is not None:
        world.trash(_rel(world, sel))
        ui["selected"].pop("Finder", None)
        _mutated(world, f"trash {sel.name}")
    elif chord == {"cmd", "shift", "delete"}:
        ui["dialog"] = "empty_trash"
    elif chord == {"cmd", "down"} and sel is not None and sel.is_dir():
        world.open_file(_rel(world, sel))


def _empty_trash(world) -> None:
    trash = world.home / ".Trash"
    for c in list(trash.iterdir()):
        if c.is_dir():
            import shutil

            shutil.rmtree(c)
        else:
            c.unlink()
    world.ui["dialog"] = None
    _mutated(world, "empty_trash")


def _compose(world, to: str = "", subject: str = "", body: str = "", focus: str = "To:") -> None:
    world.ui["compose"] = {"to": to, "subject": subject, "body": body}
    world.ui["focus"] = key("Mail", "AXTextArea" if focus == "Message body" else "AXTextField", focus)


def _reply(world, forward: bool) -> None:
    m = _selected_message(world)
    if m is None:
        return
    if forward:
        _compose(world, subject="Fwd: " + m["subject"], body="\n\n" + m["body"])
    else:
        _compose(world, to=m["sender"], subject="Re: " + m["subject"], focus="Message body")


def _send(world) -> None:
    c = world.ui["compose"]
    if c is None or not c["to"]:
        return
    world.sent.append({"to": c["to"], "subject": c["subject"], "body": c["body"]})
    world.drafts = [d for d in world.drafts if d["subject"] != c["subject"]]
    world.ui.update(compose=None, focus=None)
    _mutated(world, f"send {c['subject']}")


def _mail_keys(world, chord) -> None:
    ui = world.ui
    c = ui["compose"]
    sel = _selected_message(world)
    if chord == {"cmd", "n"}:
        _compose(world)
    elif chord == {"cmd", "r"} and sel is not None:
        _reply(world, forward=False)
    elif chord == {"cmd", "shift", "f"} and sel is not None:
        _reply(world, forward=True)
    elif chord == {"cmd", "shift", "d"}:
        _send(world)
    elif chord == {"cmd", "s"} and c is not None:
        world.drafts = [d for d in world.drafts if d["subject"] != c["subject"]]
        world.mail_draft(c["to"], c["subject"], c["body"])
        _mutated(world, f"save_draft {c['subject']}")
    elif chord == {"tab"} and c is not None:
        order = ["To:", "Subject:", "Message body"]
        cur = (ui["focus"] or "").rsplit("|", 1)[-1]
        nxt = order[(order.index(cur) + 1) % 3] if cur in order else "To:"
        ui["focus"] = key("Mail", "AXTextArea" if nxt == "Message body" else "AXTextField", nxt)
    elif chord == {"return"} and c is not None and (ui["focus"] or "").endswith("Message body"):
        c["body"] += "\n"
    elif chord == {"delete"} and ui["focus"] == "list" and sel is not None:
        world.mail["E2E Inbox"].remove(sel)
        ui["selected"].pop("Mail", None)
        _mutated(world, f"mail_delete {sel['subject']}")
    elif chord == {"cmd", "control", "a"} and sel is not None:
        world.mail_move(sel["subject"], "Archive")
        ui["selected"].pop("Mail", None)
        _mutated(world, f"mail_move {sel['subject']} Archive")


def _safari_keys(world, chord) -> None:
    ui = world.ui
    if ui["sheet"] == "bookmark":
        if chord == {"return"}:
            _bookmark(world)
        return
    if chord == {"cmd", "l"}:
        ui.update(focus="address", buffer="")
    elif chord == {"cmd", "t"}:
        world.safari["url"] = None
        world.titles["Safari"] = "Start Page"
        ui.update(focus="address", buffer="")
    elif chord == {"cmd", "["}:
        hist = world.safari["history"]
        if len(hist) >= 2:
            hist.pop()
            back = hist.pop()
            _go(world, back)
    elif chord == {"cmd", "d"} and world.safari["url"]:
        ui["sheet"] = "bookmark"
    elif chord == {"cmd", "c"} and ui["focus"] == "address":
        world.clipboard = world.safari["url"] or ""
    elif chord == {"return"} and ui["focus"] == "address":
        text = ui["buffer"].strip()
        ui["buffer"] = ""
        if text:
            _go(world, text if "://" in text else "https://" + text)
    elif (
        chord == {"return"} and (ui["focus"] or "").startswith(("Safari|AXTextField", "Safari|AXSecureTextField"))
    ) or (chord == {"cmd", "return"} and (ui["focus"] or "").startswith(("Safari|AXText", "Safari|AXSecureTextField"))):
        # Return in a one-line field submits its form; cmd+return also from
        # the message box (a web form's keyboard submit).
        p = page(world.safari["url"])
        name = ui["focus"].split("|", 2)[2]
        item = next((it for it in (p.items if p else []) if it["name"] == name), None)
        if item is not None:
            _submit(world, item.get("form"))
    elif chord == {"delete"} and ui["focus"] == "address":
        ui["buffer"] = ui["buffer"][:-1]


def _bookmark(world) -> None:
    p = page(world.safari["url"])
    world.safari["bookmarks"].append({"title": p.title if p else "", "url": world.safari["url"]})
    world.ui["sheet"] = None
    _mutated(world, "bookmark")


def _submit(world, form: dict | None) -> None:
    if form is None:
        return
    p = page(world.safari["url"])
    fields = [it["field"] for it in (p.items if p else []) if it.get("form") is form and it.get("field")]
    query = urlencode({f: world.safari["form"].get(f, "") for f in fields})
    action = urljoin(world.safari["url"], form["action"])
    _mutated(world, f"submit {form['action']}")
    _go(world, action + ("?" + query if query else ""))


def _calendar_keys(world, chord) -> None:
    ui = world.ui
    title = ui["selected"].get("Calendar")
    if ui["invite"] is not None:
        if chord == {"return"} and ui["buffer"].strip():
            ui["invite"]["emails"].append(ui["buffer"].strip())
            ui["buffer"] = ""
        elif chord == {"delete"}:
            ui["buffer"] = ui["buffer"][:-1]
        return
    if chord == {"delete"} and ui["focus"] == "list" and title:
        world.event_delete(title)
        ui["selected"].pop("Calendar", None)
        _mutated(world, f"event_delete {title}")
    elif chord == {"cmd", "i"} and title:
        ui.update(invite={"title": title, "emails": []}, buffer="")


def _notes_keys(world, chord) -> None:
    ui = world.ui
    n = _selected_note(world)
    if chord == {"cmd", "n"}:
        title = "New Note"
        world.notes.append({"title": title, "body": "", "folder": "Notes", "new": True})
        ui["selected"]["Notes"], ui["focus"] = title, "Notes|body"
        _mutated(world, "note_new")
    elif n is None:
        return
    elif chord == {"cmd", "down"} or chord == {"tab"}:
        ui["focus"] = "Notes|body"
    elif chord == {"return"} and ui["focus"] in ("Notes|body", "Notes|AXTextArea|Note body"):
        type_text(world, "\n")
    elif chord == {"cmd", "v"} and ui["focus"] in ("Notes|body", "Notes|AXTextArea|Note body"):
        type_text(world, world.clipboard)
    elif chord == {"delete"} and ui["focus"] == "list":
        world.note_delete(n["title"])
        ui["selected"].pop("Notes", None)
        _mutated(world, f"note_delete {n['title']}")


_MKDIR = re.compile(r"^\s*mkdir\s+(?:-p\s+)?(~/[^\s;&|]+)\s*$")


def _terminal_run(world) -> None:
    line, world.ui["buffer"] = world.ui["buffer"], ""
    m = _MKDIR.match(line)
    if m:
        world.make_dir(m.group(1))
        _mutated(world, f"mkdir {m.group(1)}")


def _editor_keys(world, chord) -> None:
    ui = world.ui
    panel = ui["panel"]
    if chord == {"cmd", "o"}:
        ui.update(panel={"goto": False, "path": None}, buffer="")
    elif panel is None:
        return
    elif chord == {"cmd", "shift", "g"}:
        panel["goto"], ui["buffer"] = True, ""
    elif chord == {"return"} and panel.get("goto"):
        panel.update(goto=False, path=ui["buffer"].strip())
        ui["buffer"] = ""
    elif chord == {"return"} and panel.get("path"):
        _panel_open(world)
    elif chord == {"delete"} and panel.get("goto"):
        ui["buffer"] = ui["buffer"][:-1]


def _panel_open(world) -> None:
    path = (world.ui["panel"] or {}).get("path")
    world.ui["panel"] = None
    if path and path.startswith("~/") and world.path(path).is_file():
        world.open_file(path, vocab.EDITOR)


def fresh_state() -> dict:
    return {
        "focus": None,
        "sheet": None,
        "buffer": "",
        "selected": {},
        "compose": None,
        "menu": None,
        "dialog": None,
        "invite": None,
        "rename": None,
        "file_clip": None,
        "panel": None,
    }


W_H = (W, H)
