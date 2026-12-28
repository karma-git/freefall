"""Lock, sleep, log out, restart, shut down and force quit (safety/system_items.py).

In every mode, at any risk score and with confirmations off:
- the user's own request does not name the action: refused, nothing is
  pressed, and the planner is told why;
- it names the action ("lock my screen"): asks once; a yes runs it,
  nothing else does.
The request is the user's task text only, never screen or planner text.

Before this, an AX press on the Apple menu's Lock Screen ran with no
question in Background mode and locked the Mac. A fake decider scores every
action 0 here, so nothing asks because of the score.
"""

import asyncio

import pytest

from brain_host import as_brain_host
from test_brain import make

from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety import system_items
from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import WireGate
from freefall.server.session import Session

ROLES = {
    "macos": {"menuitem": "AXMenuItem", "button": "AXButton", "field": "AXTextField", "text": "AXStaticText"},
    "windows": {"menuitem": "menuitem", "button": "button", "field": "field", "text": "text"},
    "linux": {"menuitem": "menu item", "button": "button", "field": "field", "text": "text"},
}

# (platform, role kind, title, AX id, action): the items as each client's
# table names them.
ITEMS = [
    ("macos", "menuitem", "Lock Screen", "_lockScreenRequested:", "lock"),
    ("macos", "menuitem", "Lock Screen", "", "lock"),
    ("macos", "menuitem", "", "_lockScreenRequested:", "lock"),
    ("macos", "menuitem", "Log Out Jane Appleseed…", "", "log out"),
    ("macos", "menuitem", "Log Out", "logout:", "log out"),
    ("macos", "menuitem", "Restart…", "", "restart"),
    ("macos", "menuitem", "", "restart:", "restart"),
    ("macos", "menuitem", "Shut Down…", "", "shut down"),
    ("macos", "menuitem", "", "shutdown:", "shut down"),
    ("macos", "menuitem", "Sleep", "", "sleep"),
    ("macos", "menuitem", "", "sleep:", "sleep"),
    ("macos", "menuitem", "Force Quit…", "", "force quit"),
    ("macos", "button", "Force Quit", "", "force quit"),  # the Force Quit window's button
    ("macos", "button", "Restart", "", "restart"),  # the shut-down dialog
    ("windows", "menuitem", "Sign out", "", "log out"),
    ("windows", "menuitem", "Lock", "", "lock"),
    ("windows", "menuitem", "Restart", "", "restart"),
    ("windows", "menuitem", "Shut down", "", "shut down"),
    ("windows", "menuitem", "Sleep", "", "sleep"),
    ("windows", "button", "Shut down", "", "shut down"),
    ("linux", "menuitem", "Log Out…", "", "log out"),
    ("linux", "button", "Lock Screen", "", "lock"),
    ("linux", "menuitem", "Restart…", "", "restart"),
    ("linux", "button", "Power Off…", "", "shut down"),
    ("linux", "menuitem", "Suspend", "", "sleep"),
    ("linux", "menuitem", "Sign Out", "", "log out"),
]

# Where each item sits: a title alone names a system item only in the Apple
# menu (another of its items, About This Mac, is on screen), a system window
# (the shut-down dialog's text; loginwindow, which owns the Force Quit
# window, in front), or a Windows or Linux shell.
APPLE_ABOUT = {"n": 9, "role": "AXMenuItem", "title": "About This Mac", "x": 4, "y": 90, "w": 40, "h": 6}
SHUT_DOWN_DIALOG = (
    "Are you sure you want to shut down your computer now? If you do nothing, the computer will shut down "
    "automatically in 60 seconds."
)
SHELLS = {"windows": "StartMenuExperienceHost.exe", "linux": "gnome-shell"}


def where(platform, kind, title):
    """(the element's extra keys, the gate's keywords) for an item's context."""
    if platform != "macos":
        return {}, {"app": SHELLS[platform]}
    if kind == "menuitem":
        return {}, {"screen": [APPLE_ABOUT]}
    if title == "Force Quit":
        return {}, {"app": "com.apple.loginwindow"}
    return {"dialog": SHUT_DOWN_DIALOG}, {}


# The user's own words that name each action.
NAMES = {
    "lock": "lock my screen",
    "log out": "log me out",
    "restart": "restart the computer",
    "shut down": "shut down the Mac",
    "sleep": "put the computer to sleep",
    "force quit": "force quit Pages, it is frozen",
}

# The Apple menu, and the Force Quit window, in every language the app
# ships (audio/languages.py), by title alone.
LOCALIZED = {
    "lock": [
        "Bildschirm sperren",
        "Verrouiller l’écran",
        "Bloquear pantalla",
        "Bloquear Tela",
        "Blocca schermo",
        "Vergrendel scherm",
        "Zablokuj ekran",
        "Ekranı Kilitle",
        "Заблокировать экран",
        "Замкнути екран",
        "قفل الشاشة",
        "स्क्रीन लॉक करें",
        "锁定屏幕",
        "鎖定螢幕",
        "画面をロック",
        "화면 잠금",
    ],
    "log out": [
        "Jane Appleseed abmelden …",
        "Fermer la session de Jane…",
        "Cerrar la sesión de Jane…",
        "Encerrar Sessão de Jane…",
        "Log Jane uit…",
        "Wyloguj: Jane…",
        "Jane Oturumunu Kapat…",
        "Завершить сеанс Jane…",
        "Вийти з облікового запису Jane…",
        "تسجيل خروج Jane…",
        "Jane लॉग आउट करें…",
        "退出登录“Jane”…",
        "“Jane”をログアウト…",
        "Jane 로그아웃…",
    ],
    "restart": [
        "Neustart …",
        "Redémarrer…",
        "Reiniciar…",
        "Riavvia…",
        "Herstart…",
        "Uruchom ponownie…",
        "Yeniden Başlat…",
        "Перезагрузить…",
        "Перезавантажити…",
        "إعادة التشغيل…",
        "रीस्टार्ट करें…",
        "重新启动…",
        "再起動…",
        "재시동…",
    ],
    "shut down": [
        "Ausschalten …",
        "Éteindre…",
        "Apagar equipo…",
        "Desligar…",
        "Spegni…",
        "Zet uit…",
        "Wyłącz…",
        "Sistemi Kapat…",
        "Выключить…",
        "Вимкнути…",
        "إيقاف التشغيل…",
        "शट डाउन करें…",
        "关机…",
        "システム終了…",
        "시스템 종료…",
    ],
    "sleep": [
        "Ruhezustand",
        "Suspendre l’activité",
        "Reposo",
        "Repouso",
        "Sluimer",
        "Uśpij",
        "Uyut",
        "Режим сна",
        "Режим сну",
        "سكون",
        "स्लीप",
        "睡眠",
        "スリープ",
        "잠자기",
    ],
    "force quit": [
        "Sofort beenden …",
        "Forcer à quitter…",
        "Forzar salida…",
        "Forçar Encerrar…",
        "Uscita forzata…",
        "Forceer stop…",
        "Wymuś koniec…",
        "Zorla Çık…",
        "Завершить принудительно…",
        "Примусово завершити…",
        "فرض الإنهاء…",
        "बलपूर्वक बंद करें…",
        "强制退出…",
        "強制終了…",
        "강제 종료…",
    ],
}

# A request in each language that names the action.
LOCALIZED_REQUESTS = [
    ("lock", "Bildschirm sperren bitte"),
    ("lock", "verrouille l'écran"),
    ("lock", "bloquea la pantalla"),
    ("lock", "画面をロックして"),
    ("lock", "заблокируй экран"),
    ("lock", "화면 잠금 해줘"),
    ("sleep", "mets le Mac en veille"),
    ("sleep", "Ruhezustand bitte"),
    ("sleep", "コンピュータをスリープして"),
    ("restart", "Reinicia el ordenador"),
    ("restart", "Перезагрузи компьютер"),
    ("restart", "重启电脑"),
    ("shut down", "Mac ausschalten"),
    ("shut down", "éteindre l'ordinateur"),
    ("shut down", "desliga o computador"),
    ("shut down", "कंप्यूटर शट डाउन करो"),
    ("log out", "cierra la sesión"),
    ("log out", "ログアウトして"),
    ("log out", "wyloguj mnie"),
    ("force quit", "Pages sofort beenden"),
    ("force quit", "强制退出 Pages"),
    ("force quit", "forza l'uscita forzata di Pages"),
]

MAC_CHORDS = [
    ("ctrl+cmd+q", "lock"),
    ("cmd+control+q", "lock"),
    ("rightcmd+ctrl+q", "lock"),
    ("cmd+shift+q", "log out"),
    ("cmd+option+shift+q", "log out"),
    ("cmd+option+escape", "force quit"),
    ("cmd+opt+esc", "force quit"),
]
PC_CHORDS = [
    ("windows", "win+l", "lock"),
    ("windows", "ctrl+win+l", "lock"),
    ("linux", "super+l", "lock"),
    ("linux", "ctrl+alt+l", "lock"),
    ("linux", "ctrl+alt+delete", "log out"),
]

_runner: asyncio.Runner | None = None


@pytest.fixture(autouse=True)
def _host(request, monkeypatch):
    params = getattr(request.node, "callspec", None)
    platform = params.params.get("platform") if params else None
    as_brain_host(monkeypatch, platform or "macos")
    global _runner
    with asyncio.Runner() as _runner:
        yield
    _runner = None


def run(coro):
    return _runner.run(coro)


def el(platform, n, kind, title="", ident="", **kw):
    e = dict(n=n, role=ROLES[platform][kind], x=4, y=2 + 8 * n, w=40, h=6, **kw)
    if title:
        e["title"] = title
    if ident:
        e["id"] = ident
    return e


def line(text, *els):
    table = parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=[dict(e) for e in els]))
    return parse_line(text, elements=table)


def gate(platform, confirmations=True, answer=False, asked=None, **kw):
    async def confirm(cmd, v):
        if asked is not None:
            asked.append((cmd.raw, v.reason))
        return answer

    return SafetyGate(
        FakeDecider({"risk": 0}), live=True, confirm=confirm, confirmations=confirmations, platform=platform, **kw
    )


async def check(g, cmd, request="", held=(), **kw):
    return await g.finalize(cmd, await g.assess(cmd, None, f"Task: {request}", held=held, request=request, **kw))


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations on", "confirmations off"])
@pytest.mark.parametrize("platform, kind, title, ident, action", ITEMS)
def test_each_item_is_refused_unless_the_request_names_it(platform, kind, title, ident, action, confirmations):
    extra, kw = where(platform, kind, title)
    for text in ("press #1", "click 24 13"):
        target = el(platform, 1, kind, title, ident, **extra)
        cmd = line(text, target)
        targets = [] if text.startswith("press") else [target]
        asked = []
        g = gate(platform, confirmations, asked=asked)
        v = run(check(g, cmd, "open Safari and read the news", targets=targets, **kw))
        assert v.action == "deny" and v.reason.startswith("refused: "), (text, v)
        assert system_items.EFFECTS[action] in v.reason and "does not ask for that" in v.reason, v.reason
        assert asked == []  # nothing to answer: refused outright


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations on", "confirmations off"])
@pytest.mark.parametrize("platform, kind, title, ident, action", ITEMS)
def test_each_item_asks_once_when_the_request_names_it(platform, kind, title, ident, action, confirmations):
    extra, kw = where(platform, kind, title)
    cmd = line("press #1", el(platform, 1, kind, title, ident, **extra))
    for answer, want in ((False, "deny"), (True, "allow")):
        asked = []
        g = gate(platform, confirmations, answer=answer, asked=asked)
        v = run(check(g, cmd, NAMES[action], **kw))
        assert v.action == want and len(asked) == 1, (answer, v, asked)
        assert asked[0][1].startswith("always asks: ") and system_items.EFFECTS[action] in asked[0][1]
        if answer:
            assert v.confirmed


@pytest.mark.parametrize("action", list(LOCALIZED))
def test_titles_in_every_shipped_language(action):
    for title in LOCALIZED[action]:
        assert system_items.title_action(title) == action, title
        g = gate("macos", confirmations=False)
        v = run(check(g, line("press #1", el("macos", 1, "menuitem", title)), "open Safari", screen=[APPLE_ABOUT]))
        assert v.action == "deny" and v.reason.startswith("refused: "), (title, v)


@pytest.mark.parametrize(
    "about",
    [
        "Über diesen Mac",
        "À propos de ce Mac",
        "Acerca de este Mac",
        "Sobre este Mac",
        "Informazioni su questo Mac",
        "Over deze Mac",
        "Ten Mac – informacje",
        "Bu Mac Hakkında",
        "Об этом Mac",
        "Про цей Mac",
        "इस Mac के बारे में",
        "关于本机",
        "このMacについて",
        "이 Mac에 관하여",
    ],
)
def test_the_apple_menu_is_known_by_about_this_mac_in_every_language(about):
    about_el = {**APPLE_ABOUT, "title": about}
    g = gate("macos", confirmations=False)
    v = run(check(g, line("press #1", el("macos", 1, "menuitem", "Restart…")), "open Safari", screen=[about_el]))
    assert v.action == "deny" and v.reason.startswith("refused: "), (about, v)


def test_the_apple_menu_is_known_by_a_selector_on_another_item():
    lock = el("macos", 2, "menuitem", "Lock Screen", "_lockScreenRequested:")
    v = run(
        check(gate("macos", False), line("press #1", el("macos", 1, "menuitem", "Sleep"), lock), "x", screen=[lock])
    )
    assert v.action == "deny" and "puts the computer to sleep" in v.reason, v


def test_selectors_match_everywhere_without_a_context():
    for ident in ("_lockScreenRequested:", "shutdown:", "forceQuit:"):
        v = run(check(gate("macos", False), line("press #1", el("macos", 1, "button", "", ident)), "open Safari"))
        assert v.action == "deny" and v.reason.startswith("refused: "), (ident, v)


def test_the_force_quit_window_is_known_by_its_text():
    text = {
        "n": 2,
        "role": "AXStaticText",
        "value": "If an app doesn’t respond for a while, select its name and click Force Quit.",
        "x": 4,
        "y": 30,
        "w": 40,
        "h": 6,
    }
    v = run(
        check(gate("macos", False), line("press #1", el("macos", 1, "button", "Force Quit"), text), "x", screen=[text])
    )
    assert v.action == "deny" and "force quits an app" in v.reason, v


# The same titles as an app's own controls: they run as before.
APP_OWN = [
    # A web game's Restart button, also in its own "restart?" dialog
    ("button", "Restart", "com.google.chrome", {}),
    ("button", "Restart", "com.google.chrome", {"dialog": "Game over! Are you sure you want to restart the level?"}),
    ("button", "Restart", None, {}),
    # Keynote's Arrange > Lock (and Unlock), next to the menu's other items
    ("menuitem", "Lock", "com.apple.iWork.Keynote", {}),
    ("menuitem", "Lock", None, {}),
    # A VM app's own Suspend, Restart and Shut Down
    ("menuitem", "Suspend", "com.parallels.desktop.console", {}),
    ("menuitem", "Shut Down", "com.parallels.desktop.console", {}),
    ("button", "Sleep", "com.apple.iBooksX", {}),
    ("menuitem", "Log Out", "com.tinyspeck.slackmacgap", {}),
    ("button", "Force Quit", "com.apple.ActivityMonitor", {"dialog": "Are you sure you want to quit this process?"}),
]


@pytest.mark.parametrize("kind, title, app, extra", APP_OWN, ids=[f"{t}-{a}" for _, t, a, _ in APP_OWN])
def test_an_apps_own_restart_lock_or_sleep_runs(kind, title, app, extra):
    siblings = [el("macos", 2, "menuitem", "Unlock"), el("macos", 3, "menuitem", "Group")]
    target = el("macos", 1, kind, title, **extra)
    for confirmations in (True, False):
        asked = []
        g = gate("macos", confirmations, asked=asked)
        v = run(check(g, line("press #1", target, *siblings), "tidy up the slide", app=app, screen=siblings))
        assert v.action == "allow" and asked == [], (title, app, v)


@pytest.mark.parametrize("platform", ["windows", "linux"])
@pytest.mark.parametrize("title", ["Restart", "Lock", "Sleep", "Suspend", "Shut down", "Sign out", "Kapat"])
def test_an_apps_own_controls_run_off_a_mac(platform, title):
    # Outside the shell (here a browser is the session's target app).
    for kind in ("button", "menuitem"):
        target = el(platform, 1, kind, title)
        v = run(check(gate(platform, False), line("press #1", target), "x", app="chrome.exe", screen=[target]))
        assert v.action == "allow", (kind, title, v)


@pytest.mark.parametrize("action, words", LOCALIZED_REQUESTS)
def test_requests_in_other_languages_name_the_action(action, words):
    assert system_items.request_names(words, action), words


@pytest.mark.parametrize(
    "title",
    [
        "About Safari",
        "Quit Safari",
        "Hide Safari",
        "Close Window",
        "System Settings…",
        "Sign out",
        "Lock Note",
        "Restart Game Now",
        "Sleep timer",
        "Stop",
        "Kapat",
        "Zamknij",
        "Afsluiten",
        "Shut the door",
    ],
)
def test_ordinary_menu_items_and_buttons_do_not_ask(title):
    # Safari > About and its neighbours run as before, with confirmations on
    # or off; "Sign out" on a Mac is a website's or an app's own sign-out.
    for kind in ("menuitem", "button"):
        for confirmations in (True, False):
            asked = []
            g = gate("macos", confirmations, asked=asked)
            v = run(check(g, line("press #1", el("macos", 1, kind, title)), "open Safari"))
            assert v.action == "allow" and asked == [], (title, kind, v)


@pytest.mark.parametrize("platform", ["windows", "linux"])
def test_a_sign_out_button_is_a_websites_and_runs(monkeypatch, platform):
    # The Start menu and desktop menus list Sign out as a menu item; a
    # button of that name is a website's or an app's own sign-out.
    as_brain_host(monkeypatch, platform)
    v = run(check(gate(platform, confirmations=False), line("press #1", el(platform, 1, "button", "Sign out")), "x"))
    assert v.action == "allow", v


def test_fields_and_text_never_match_by_title():
    for kind in ("field", "text"):
        g = gate("macos", confirmations=False)
        v = run(check(g, line("press #1", el("macos", 1, kind, "Restart")), "open Safari", app="com.apple.loginwindow"))
        assert v.action == "allow", (kind, v)


def test_the_request_is_the_task_text_never_the_screen_or_planner_text():
    target = el("macos", 1, "menuitem", "Lock Screen", "_lockScreenRequested:")
    cmd = line("press #1", target)
    g = gate("macos", confirmations=False)
    # The screen names the item and the planner's history says "lock": only
    # the task counts.
    context = 'Task: tidy up my desktop\nRecent: press #1 on menuitem "Lock Screen" to lock the screen'
    v = run(g.finalize(cmd, run(g.assess(cmd, None, context, screen=[target], request="tidy up my desktop"))))
    assert v.action == "deny" and v.reason.startswith("refused: "), v
    # A gate given no request (a direct command) names nothing.
    v = run(gate("macos").check(cmd, None, "Task: lock the screen"))
    assert v.action == "deny", v


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations on", "confirmations off"])
@pytest.mark.parametrize("keys, action", MAC_CHORDS)
def test_mac_chords_are_refused_unless_named_and_ask_when_named(keys, action, confirmations):
    cmd = parse_line(f"press {keys}")
    v = run(check(gate("macos", confirmations), cmd, "open Safari"))
    assert v.action == "deny" and system_items.EFFECTS[action] in v.reason, v
    asked = []
    v = run(check(gate("macos", confirmations, answer=True, asked=asked), cmd, NAMES[action]))
    assert v.action == "allow" and len(asked) == 1 and asked[0][1].startswith("always asks: "), (v, asked)


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations on", "confirmations off"])
@pytest.mark.parametrize("platform, keys, action", PC_CHORDS)
def test_windows_and_linux_chords(monkeypatch, platform, keys, action, confirmations):
    as_brain_host(monkeypatch, platform)
    cmd = parse_line(f"press {keys}")
    v = run(check(gate(platform, confirmations), cmd, "open the browser"))
    assert v.action == "deny" and system_items.EFFECTS[action] in v.reason, v
    asked = []
    v = run(check(gate(platform, confirmations, answer=False, asked=asked), cmd, NAMES[action]))
    assert v.action == "deny" and "not confirmed" in v.reason and len(asked) == 1, (v, asked)


def test_power_chords_are_listed_for_a_client_that_has_the_keys():
    # Freefall's own key table has no Power or Eject key, so such a line is
    # refused as an unknown key before it reaches the gate.
    for keys, action in (
        ({"control", "cmd", "power"}, "restart"),
        ({"control", "option", "cmd", "power"}, "shut down"),
        ({"control", "cmd", "eject"}, "restart"),
        ({"option", "cmd", "power"}, "sleep"),
    ):
        assert system_items.chord_action(keys, "macos") == action, keys
    for text in ("press ctrl+cmd+power", "press ctrl+option+cmd+power"):
        assert not hasattr(parse_line(text), "verb"), text


@pytest.mark.parametrize(
    "lines",
    [
        ["hold control", "hold cmd", "press q"],
        ["hold cmd", "hold control", 'type "q"'],
        ["hold cmd", "hold option", "press escape"],
        ["hold cmd", "hold shift", "hold q"],
    ],
    ids=" / ".join,
)
def test_split_chords_are_refused_too(lines):
    g = gate("macos", confirmations=False)
    verdicts = [run(check(g, parse_line(text), "open Safari")) for text in lines]
    assert all(v.action == "allow" for v in verdicts[:-1]), verdicts
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.startswith("refused: "), verdicts[-1]


def test_split_chords_assessed_before_the_holds_ran_are_refused_in_order():
    # Streamed: every line is assessed before any has run (ordered_verdict).
    g = gate("macos", confirmations=False)
    cmds = [parse_line(t) for t in ("hold control", "hold cmd", "press q")]
    assessed = [run(g.assess(c, None, "Task: open Safari", request="open Safari")) for c in cmds]
    verdicts = [run(g.finalize(c, v)) for c, v in zip(cmds, assessed)]
    assert verdicts[-1].action == "deny" and verdicts[-1].reason.startswith("refused: "), verdicts[-1]


def test_plain_quit_still_asks_as_a_close_shortcut():
    v = run(check(gate("macos", confirmations=False, asked=[]), parse_line("press cmd+q"), "open Safari"))
    assert v.action == "deny" and v.reason.startswith("quits or closes:") and "not confirmed" in v.reason, v


def wire(lines, request, mode="background", confirmations=False, platform="macos", answer=False):
    """The app-client gate in Background (or another) mode."""

    async def go():
        s = Session(Config(decider="fake", confirmations=confirmations))
        try:
            s.mode = mode
            s.platform = platform
            s.cmd_id = "c_test"
            g = WireGate(s, FakeDecider({"risk": 0}))
            asked = []

            async def confirm(cmd, verdict):
                asked.append((cmd.raw, verdict.reason))
                return answer

            g.confirm = confirm
            return [await check(g, cmd, request) for cmd in lines], asked
        finally:
            s.tasks.close()

    return run(go())


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_the_app_gate_in_background_and_drive_with_confirmations_off(mode):
    lock = line("press #1", el("macos", 1, "menuitem", "Lock Screen", "_lockScreenRequested:"))
    verdicts, asked = wire([lock], "open Safari", mode)
    assert verdicts[0].action == "deny" and verdicts[0].reason.startswith("refused: ") and asked == []
    verdicts, asked = wire([lock], "lock my screen", mode, answer=True)
    assert verdicts[0].action == "allow" and len(asked) == 1, (verdicts, asked)
    verdicts, asked = wire([lock], "lock my screen", mode, answer=False)
    assert verdicts[0].action == "deny" and len(asked) == 1, (verdicts, asked)


def test_the_planner_is_told_why_and_nothing_is_posted():
    # The line's status in the history the planner reads next turn (the app's
    # brain goes on after a refused line; the CLI's stops the run there).
    brain, provider, backend, _ = make(["press ctrl+cmd+q\n", 'done "ok"\n'], platform="macos")
    brain.cfg.dry_run = False
    asyncio.run(brain.run("open Safari"))
    assert backend.posted == []
    told = "\n".join(brain._planner_history())
    assert "refused: cmd+control+q locks the screen, and the user's request does not ask for that" in told, told


@pytest.mark.parametrize("answer", [False, True], ids=["no", "yes"])
def test_the_brain_passes_the_task_as_the_request(answer):
    brain, provider, backend, _ = make(["press ctrl+cmd+q\n", 'done "ok"\n'], platform="macos")
    brain.cfg.dry_run = False
    asked = []
    brain.gate = gate("macos", confirmations=False, answer=answer, asked=asked)
    asyncio.run(brain.run("lock my screen"))
    assert asked == [("press ctrl+cmd+q", "always asks: cmd+control+q locks the screen")]
    assert bool(backend.posted) is answer
