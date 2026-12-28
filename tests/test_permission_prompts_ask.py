"""System permission prompts are the user's to answer (safety/permission_prompts.py).

In every mode, at any risk score and with confirmations off, a line that
answers one, either way (Allow, Don't Allow, OK, a Privacy & Security
switch), is refused with a reason the planner sees, unless the user's own
request names that permission; then it asks once.

Before this, a planner line pressed Don't Allow on a "find devices on local
networks" prompt during a task. A fake decider scores every action 0 here.
"""

import asyncio

import pytest

from brain_host import as_brain_host

from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.elements import parse_table
from freefall.safety import permission_prompts as perm
from freefall.safety.gate import SafetyGate
from freefall.server.dispatch import WireGate
from freefall.server.session import Session

UNC = "com.apple.usernotificationcenter"
UIAGENT = "com.apple.coreservices.uiagent"
SETTINGS = "com.apple.systempreferences"

# (name, dialog text, kind): the prompts as the client's table puts them
# around their buttons.
PROMPTS = [
    (
        "local network",
        "“Freefall” would like to find devices on local networks. This will allow the app to discover, "
        "connect to, and collect data from devices on your networks.",
        "local network",
    ),
    (
        "automation",
        "“Freefall” wants access to control “Finder”. Allowing control will provide access to documents and "
        "data in “Finder”, and to perform actions within that app.",
        "automation",
    ),
    ("camera", "“Zoom” would like to access the camera.", "camera"),
    ("contacts", "“Mail” would like to access your contacts.", "contacts"),
    ("files", "“Terminal” would like to access files in your Documents folder.", "files and folders"),
    ("keystrokes", "“Freefall” would like to receive keystrokes from any application.", "input monitoring"),
    ("screen", "“Freefall” would like to record this computer's screen and audio.", "screen recording"),
]
LOCALIZED = [
    ("de", "„Freefall“ möchte Geräte in deinem lokalen Netzwerk finden.", "local network"),
    ("fr", "« Freefall » souhaite trouver des appareils sur vos réseaux locaux.", "local network"),
    ("es", "“Freefall” quiere encontrar dispositivos en las redes locales.", "local network"),
    ("pt", "“Freefall” gostaria de encontrar dispositivos em redes locais.", "local network"),
    ("it", "“Freefall” vorrebbe trovare dispositivi sulle reti locali.", "local network"),
    ("nl", "“Freefall” wil apparaten op je lokale netwerken vinden.", "local network"),
    ("pl", "„Freefall” chce znajdować urządzenia w sieciach lokalnych.", "local network"),
    ("tr", "“Freefall” yerel ağlardaki aygıtları bulmak istiyor.", "local network"),
    ("ru", "«Freefall» запрашивает доступ к устройствам в локальных сетях.", "local network"),
    ("uk", "«Freefall» хоче отримати доступ до пристроїв у локальних мережах.", "local network"),
    ("ar", "يريد ”Freefall“ الوصول إلى الأجهزة على الشبكات المحلية.", "local network"),
    ("hi", "“Freefall” लोकल नेटवर्क पर डिवाइस ढूँढना चाहता है।", "local network"),
    ("zh", "“Freefall”想要查找本地网络上的设备。", "local network"),
    ("zh-tw", "「Freefall」想要尋找區域網路上的裝置。", "local network"),
    ("ja", "“Freefall”がローカルネットワーク上のデバイスを検出しようとしています。", "local network"),
    ("ko", "‘Freefall’이(가) 로컬 네트워크에서 기기를 찾으려고 합니다.", "local network"),
    ("de-automation", "„Freefall“ möchte „Finder“ steuern.", "automation"),
    ("ja-access", "“Zoom”がカメラへのアクセスを求めています。", "camera"),
]
NAMES = {
    "local network": "allow Freefall to find devices on my local network",
    "automation": "let Freefall control Finder",
    "camera": "give Zoom camera access",
    "contacts": "let Mail use my contacts",
    "files and folders": "let Terminal open files in Documents",
    "input monitoring": "turn on input monitoring for Freefall",
    "screen recording": "allow screen recording for Freefall",
}

_runner: asyncio.Runner | None = None


@pytest.fixture(autouse=True)
def _host(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    global _runner
    with asyncio.Runner() as _runner:
        yield
    _runner = None


def run(coro):
    return _runner.run(coro)


def el(n, role, title, **kw):
    return dict(n=n, role=role, title=title, x=4, y=2 + 8 * n, w=40, h=6, **kw)


def prompt_table(dialog):
    return [el(1, "AXButton", "Don't Allow", dialog=dialog), el(2, "AXButton", "Allow", dialog=dialog)]


def line(text, *els):
    table = parse_table(dict(table="t1", frame_seq=17, frame=[128, 96], elements=[dict(e) for e in els]))
    return parse_line(text, elements=table)


def gate(confirmations=False, answer=False, asked=None):
    async def confirm(cmd, v):
        if asked is not None:
            asked.append((cmd.raw, v.reason))
        return answer

    return SafetyGate(
        FakeDecider({"risk": 0}), live=True, confirm=confirm, confirmations=confirmations, platform="macos"
    )


async def check(g, cmd, request, **kw):
    return await g.finalize(cmd, await g.assess(cmd, None, f"Task: {request}", request=request, **kw))


def refused(v):
    return v.action == "deny" and v.reason.startswith("refused: ") and "system permission prompt" in v.reason


@pytest.mark.parametrize("confirmations", [True, False], ids=["confirmations on", "confirmations off"])
@pytest.mark.parametrize("name, dialog, kind", PROMPTS, ids=[p[0] for p in PROMPTS])
def test_each_prompt_is_refused_either_way_unless_named(name, dialog, kind, confirmations):
    els = prompt_table(dialog)
    for text, kw in (
        ("press #1", {}),  # Don't Allow
        ("press #2", {}),  # Allow
        ("click 24 13", {"targets": [els[0]]}),
        ("press return", {"targets": [els[1]]}),  # the default button has focus
        ("press space", {"targets": [els[0]]}),
    ):
        asked = []
        v = run(
            check(gate(confirmations, asked=asked), line(text, *els), "open Safari and read the news", app=UNC, **kw)
        )
        assert refused(v) and f"({kind})" in v.reason and asked == [], (text, v)


@pytest.mark.parametrize("name, dialog, kind", PROMPTS, ids=[p[0] for p in PROMPTS])
def test_each_prompt_asks_once_when_the_request_names_the_permission(name, dialog, kind):
    els = prompt_table(dialog)
    for answer, want in ((False, "deny"), (True, "allow")):
        asked = []
        v = run(check(gate(False, answer=answer, asked=asked), line("press #2", *els), NAMES[kind], app=UNC))
        assert v.action == want and len(asked) == 1, (answer, v, asked)
        assert asked[0][1].startswith("always asks: ") and "system permission prompt" in asked[0][1]


def test_naming_another_permission_does_not_count():
    els = prompt_table(PROMPTS[0][1])  # local network
    v = run(check(gate(), line("press #2", *els), "give Zoom camera access", app=UNC))
    assert refused(v), v


@pytest.mark.parametrize("lang, dialog, kind", LOCALIZED, ids=[x[0] for x in LOCALIZED])
def test_prompts_in_every_shipped_language(lang, dialog, kind):
    assert perm.prompt_text(dialog), dialog
    assert perm.kind_of(dialog) == kind, (dialog, perm.kind_of(dialog))
    v = run(check(gate(), line("press #1", *prompt_table(dialog)), "open Safari", app=UNC))
    assert refused(v), v


@pytest.mark.parametrize("app", [UNC, UIAGENT])
@pytest.mark.parametrize(
    "text", ["click 60 40", "press return", "press escape", "press space", 'type "y"', "press tab"]
)
def test_any_click_or_key_while_a_prompt_agent_is_in_front_is_refused(app, text):
    # The client reads no table for the system's own prompt windows: the
    # app in front is enough.
    v = run(check(gate(), parse_line(text), "open Safari", app=app))
    assert refused(v), (app, text, v)
    # The same line with an ordinary app in front is not a prompt's answer.
    assert not refused(run(check(gate(), parse_line(text), "open Safari", app="com.apple.safari")))


def test_moves_and_waits_still_run_while_a_prompt_is_in_front():
    for text in ("move 10 10", "wait 1", "scroll 10 10 0 3"):
        v = run(check(gate(), parse_line(text), "open Safari", app=UNC))
        assert v.action == "allow", (text, v)


def test_a_prompt_agent_in_front_asks_when_the_request_names_permissions():
    asked = []
    v = run(
        check(gate(answer=True, asked=asked), parse_line("press return"), "grant the permission it asks for", app=UNC)
    )
    assert v.action == "allow" and len(asked) == 1, (v, asked)


PANE = [
    el(1, "AXRow", "Privacy & Security"),
    el(2, "AXHeading", "Local Network"),
    el(3, "AXCheckBox", "Freefall"),
    el(4, "AXButton", "+"),
    el(5, "AXButton", "Back"),
]


@pytest.mark.parametrize("n", [3, 4])
def test_privacy_pane_switches_and_buttons_are_refused(n):
    v = run(check(gate(), line(f"press #{n}", *PANE), "open Safari", app=SETTINGS, screen=PANE))
    assert refused(v) and "(local network)" in v.reason, v
    asked = []
    v = run(
        check(
            gate(answer=False, asked=asked),
            line(f"press #{n}", *PANE),
            NAMES["local network"],
            app=SETTINGS,
            screen=PANE,
        )
    )
    assert v.action == "deny" and "not confirmed" in v.reason and len(asked) == 1, v


def test_navigating_system_settings_and_other_panes_still_runs():
    for n in (1, 5):  # the sidebar row, Back
        v = run(check(gate(), line(f"press #{n}", *PANE), "open Safari", app=SETTINGS, screen=PANE))
        assert v.action == "allow", (n, v)
    wifi = [el(1, "AXHeading", "Wi-Fi"), el(2, "AXCheckBox", "Wi-Fi")]
    v = run(check(gate(), line("press #2", *wifi), "turn on wifi", app=SETTINGS, screen=wifi))
    assert v.action == "allow", v
    # The same switch in any other app is not a privacy pane's.
    v = run(check(gate(), line("press #3", *PANE), "open Safari", app="com.apple.safari", screen=PANE))
    assert v.action == "allow", v


@pytest.mark.parametrize(
    "dialog, button",
    [
        ("Do you want to save the changes made to “Report”?", "Save"),
        ("We use cookies to improve your experience.", "Allow all"),
        ("", "Allow"),
    ],
)
def test_ordinary_dialogs_do_not_count(dialog, button):
    kw = {"dialog": dialog} if dialog else {}
    v = run(check(gate(), line("press #1", el(1, "AXButton", button, **kw)), "open Safari"))
    assert not refused(v), v


# Prompt-like words in a website's or an app's own dialog: cookie banners
# are on most sites real tasks visit, and a browser's own site-permission
# bubble or an app's "wants to use" sheet is not the system's prompt.
WEB_AND_APP = [
    ("This site would like to use cookies to improve your experience.", "Accept"),
    ("We would like to use cookies and similar technologies.", "Accept all"),
    ("example.com wants to use your location", "Allow"),
    ("example.com wants to know your location", "Block"),
    ("“Notion” would like to access your Google Calendar.", "Allow"),
    ("Zoom wants to use the camera for this meeting.", "OK"),
    ("“Freefall” would like to find devices on local networks.", "Allow"),
]


@pytest.mark.parametrize("app", [None, "com.google.chrome", "com.apple.safari", "notion.id"])
@pytest.mark.parametrize("dialog, button", WEB_AND_APP)
def test_web_and_app_dialogs_with_prompt_words_run(app, dialog, button):
    target = el(1, "AXButton", button, dialog=dialog)
    for text, kw in (("press #1", {}), ("click 24 13", {"targets": [target]})):
        asked = []
        v = run(check(gate(asked=asked), line(text, target), "read the news", app=app, screen=[target], **kw))
        assert not refused(v) and asked == [], (app, dialog, v)


def test_a_cookie_banner_accept_runs_in_the_app_gate():
    target = el(1, "AXButton", "Accept", dialog="This site would like to use cookies.")
    for mode in ("background", "drive"):
        v, asked = wire(line("press #1", target), "read the news", mode, target_app="Safari", screen=[target])
        assert v.action == "allow" and asked == [], (mode, v)


@pytest.mark.parametrize("host", ["consent.exe", "xdg-desktop-portal-gnome", "polkit-gnome-authentication-agent-1"])
def test_windows_and_linux_prompt_hosts(monkeypatch, host):
    platform = "windows" if host.endswith(".exe") else "linux"
    as_brain_host(monkeypatch, platform)
    g = SafetyGate(FakeDecider({"risk": 0}), live=True, confirmations=False, platform=platform)
    target = {"n": 1, "role": "button", "title": "Allow", "x": 4, "y": 10, "w": 40, "h": 6}
    v = run(check(g, line("press #1", target), "read the news", app=host, screen=[target]))
    assert refused(v), (host, v)


def wire(cmd, request, mode, answer=False, target_app=None, **kw):
    async def go():
        s = Session(Config(decider="fake", confirmations=False))
        try:
            s.mode = mode
            s.platform = "macos"
            s.target_app = target_app
            s.cmd_id = "c_test"
            g = WireGate(s, FakeDecider({"risk": 0}))
            asked = []

            async def confirm(c, verdict):
                asked.append((c.raw, verdict.reason))
                return answer

            g.confirm = confirm
            return await check(g, cmd, request, **kw), asked
        finally:
            s.tasks.close()

    return run(go())


@pytest.mark.parametrize("mode", ["background", "drive"])
@pytest.mark.parametrize("name, dialog, kind", PROMPTS, ids=[p[0] for p in PROMPTS])
def test_the_app_gate_in_background_and_drive(mode, name, dialog, kind):
    cmd = line("press #1", *prompt_table(dialog))
    # The prompt host by the app in front, or as the session's target app.
    for kw in ({"app": UNC}, {"target_app": "UserNotificationCenter"}):
        v, asked = wire(cmd, "open Safari", mode, **kw)
        assert refused(v) and f"({kind})" in v.reason and asked == [], (kw, v)
        v, asked = wire(cmd, NAMES[kind], mode, answer=True, **kw)
        assert v.action == "allow" and len(asked) == 1, (kw, v, asked)
    # The same dialog in an ordinary app runs.
    v, asked = wire(cmd, "open Safari", mode, target_app="Safari")
    assert not refused(v) and asked == [], v
    v, asked = wire(parse_line("press return"), "open Safari", mode, app=UNC)
    assert refused(v) and asked == [], v
    v, asked = wire(line("press #3", *PANE), "open Safari", mode, app=SETTINGS, screen=PANE)
    assert refused(v) and asked == [], v
