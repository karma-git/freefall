"""Link commands use the normal gate. No browser, mail app or provider is run."""

import asyncio

import pytest

from freefall import instant
from freefall.commands import Command, Rejected, parse_line, quote
from freefall.open_links import REFUSED, link_error, planner_link
from freefall.server.dispatch import as_sent
from freefall.safety.gate import SafetyGate
from test_brain import make
from test_instant import ack, client, send, until
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    # The gates in this file name macOS: the brain reads key names like a Mac
    # on every runner (tests/conftest.py).
    as_brain_host(monkeypatch, "macos")


@pytest.mark.parametrize(
    "request_text, address",
    [
        ("open example.com", "https://example.com"),
        ("Open Amazon.com.", "https://Amazon.com"),
        ("please open example.org:8443.", "https://example.org:8443"),
        ("Open github.com/trending", "https://github.com/trending"),
        ('please open "example.com/path?q=one&sort=two#top"', "https://example.com/path?q=one&sort=two#top"),
        ("open http://example.org:8080/a", "http://example.org:8080/a"),
        ("open https://example.org/a!", "https://example.org/a!"),
        ("open HTTPS://example.org", "HTTPS://example.org"),
        ("open example.org:8443/path", "https://example.org:8443/path"),
        (
            "open mailto:me@example.org?subject=Hi%20there&body=Hello",
            "mailto:me@example.org?subject=Hi%20there&body=Hello",
        ),
    ],
)
def test_instant_link_is_one_gated_command(request_text, address):
    lines = instant.plan(instant.match(request_text), 640, 400)
    assert lines == ["open " + quote(address)]
    command = parse_line(lines[0])
    assert isinstance(command, Command) and command.args["text"] == address
    assert SafetyGate(platform="macos").needs_risk_check(command)


@pytest.mark.parametrize("address", ["file:///tmp/test", "ftp://example.org", "custom:abc", "data:text/plain,hello"])
def test_unknown_scheme_never_falls_back_to_a_planner(address):
    cmd = parse_line("open " + quote(address))
    assert isinstance(cmd, Rejected) and "open_scheme_refused" in cmd.reason
    with pytest.raises(instant.InstantError, match="open_scheme_refused"):
        instant.plan(instant.match("open " + address), 640, 400)


@pytest.mark.parametrize(
    "address",
    [
        "https:///missing",
        "http://user@example.org",
        "https://example.org:99999",
        "https://example.org/%00",
        "https://example.org/%zz",
        "https://example.org/a b",
        "mailto://other@example.org",
        "mailto:a@example.org?attach=example",
        "mailto:a@example.org?subject=test%0D%0Aheader",
        "mailto:missing",
    ],
)
def test_malformed_link_is_rejected(address):
    assert isinstance(parse_line("open " + quote(address)), Rejected)


def test_app_folder_and_longer_tasks_keep_their_meaning():
    for name in ["Safari.app", "com.apple.Safari", "README.md", "Downloads", "~/example.com", "/tmp/example.org"]:
        assert instant.match("open " + name).text == name
    assert instant.match("open example.com and find the docs") is None


def test_sentence_punctuation_only_leaves_a_bare_domain():
    # Quoted addresses are exact, and a path may really end in punctuation.
    assert instant.match('open "example.com."') is None
    assert instant.match("open example.com/path.").text == "https://example.com/path."
    # Local names keep their meaning with a dictated full stop.
    assert instant.match("open Safari.app.").text == "Safari.app"
    assert instant.match("open Notes.").text == "Notes"


def test_open_with_a_full_stop_follows_the_lead_rule():
    # The release lead's rule for public #923: an app name always wins first;
    # the URL fallback needs a host with a real TLD after stripping one
    # trailing period, and opens https only.
    assert instant.match("Open Notes.").text == "Notes"
    assert instant.match("open Notes.app.").text == "Notes.app"
    assert instant.match("open com.apple.Notes.").text == "com.apple.Notes"
    assert instant.match("open Amazon.com.").text == "https://Amazon.com"
    assert instant.match("open news.bbc.co.uk.").text == "https://news.bbc.co.uk"
    # Only one period comes off, and only a period.
    assert not instant.match("open Amazon.com..").text.startswith("https://")
    assert not instant.match("open example.com!").text.startswith("https://")
    # A name without a real TLD stays a name for the client to resolve.
    for name in ["budget.csv", "notes.notatld", "photo.heic"]:
        assert instant.match(f"open {name}.").text == name
        assert instant.match(f"open {name}").text == name
    # An explicit http link is never upgraded or stripped.
    assert instant.match("open http://example.com.").text == "http://example.com."


def test_tld_list_is_the_iana_root_zone():
    from freefall.tlds import TLDS

    assert {"com", "org", "io", "uk", "de", "dev", "app"} <= TLDS
    assert not {"csv", "notatld", "heic", "local", "localhost"} & TLDS
    assert all(t.isascii() and t.isalpha() and t.islower() for t in TLDS)
    assert len(TLDS) > 1000


def test_url_is_not_compared_to_the_frontmost_app_name():
    brain, _, backend, _ = make('open "https://example.org"\ndone "opened"\n', dry_run=False, verify_done=False)
    brain.frontmost_app = lambda: "Safari"
    result = asyncio.run(brain.run("show the site"))
    assert result.timings[0].command == 'open "https://example.org"'
    assert result.timings[0].extra["verdict"] == "allow"
    assert brain._app_check() is None
    assert not backend.posted


def test_wire_opens_without_planner_and_refuses_unknown_scheme():
    async def run():
        async with client("dry-run", decider="local") as (ws, session):
            await send(ws, "input.text.append", text="open example.com")
            command = (await until(ws, "computer.commands"))["cmds"][0]
            assert command["line"] == 'open "https://example.com"' and command["mode"] == "dry-run"
            await ack(ws, command)
            await asyncio.wait_for(session.job, 2)
            await send(ws, "input.text.append", text="open custom:unknown")
            assert "open_scheme_refused" in (await until(ws, "error", code="instant"))["message"]
            await asyncio.wait_for(session.job, 2)

    asyncio.run(asyncio.wait_for(run(), 6))


@pytest.mark.parametrize(
    "path",
    [
        r"C:\Projects\me",
        "D:/data",
        r"c:\temp",
        r"C:\Program Files\Freefall",
        r"C:\sites\exe",
        r"C:\Windows\System32\cmd.exe",
        r"C:\x\SETUP.EXE",
        r"C:\x\setup.exe. . ",
        "D:/x/run.bat",
        r"C:\x\a.jar",
        r"C:\x\help.chm",
        r"C:\x\app.msix",
        r"C:\x\letter.docm",
        r"C:\x\page.html",
        r"C:\x\script.py",
        "D:/x/a.JAR",
        r"C:\x:stream",
        r"C:\x\setup.exe::$DATA",
        "C:",
    ],
)
def test_windows_drive_path_stays_an_unknown_scheme(path):
    """No client yet checks that a drive path is a folder before it opens it,
    so a drive path is refused as dev main refuses it: an unknown scheme,
    whatever the file suffix."""
    assert link_error(path) == REFUSED
    command = parse_line("open " + quote(path))
    assert isinstance(command, Rejected) and command.reason.startswith("open_scheme_refused"), command
    with pytest.raises(instant.InstantError, match="open_scheme_refused"):
        instant.plan(instant.Intent("open", text=path), 640, 400)


@pytest.mark.parametrize(
    "path",
    [
        "~/Downloads/setup.exe",
        r"~\Downloads\setup.msi",
        r"~\x\SETUP.EXE. . ",
        r"\\server\share",
        "//server/share",
        r"\\?\C:\Windows",
        r"\\.\PhysicalDrive0",
        r"/\server\share",
    ],
)
def test_open_never_runs_a_program_or_reaches_a_share_or_device(path):
    """A ~ path is a folder the client opens only when it exists. Programs,
    scripts, installers and shortcuts are refused by name, and so are network
    shares (looking at one sends the user's Windows credentials to that
    server) and device paths."""
    command = parse_line("open " + quote(path))
    assert isinstance(command, Rejected) and command.reason.startswith("open_path_refused"), command
    with pytest.raises(instant.InstantError, match="open_path_refused"):
        instant.plan(instant.Intent("open", text=path), 640, 400)


@pytest.mark.parametrize("folder", [r"~\Documents\notes.txt", "~/Downloads", "~"])
def test_home_folders_and_plain_files_still_reach_the_client(folder):
    command = parse_line("open " + quote(folder))
    assert isinstance(command, Command) and command.args["text"] == folder


@pytest.mark.parametrize(
    "written, address",
    [
        ('open "youtube.com"', "https://youtube.com"),
        ("open youtube.com", "https://youtube.com"),
        ('open "news.bbc.co.uk"', "https://news.bbc.co.uk"),
        ('open "github.com/trending?since=daily"', "https://github.com/trending?since=daily"),
    ],
)
def test_planner_open_of_a_bare_domain_goes_to_the_client_as_https(written, address):
    # The planner path looked "youtube.com" up as an app. The
    # parsed line, the gate and the repeat guards keep the planner's line
    # (the Rust line parser stays in parity); only the line sent to the
    # client, which parses it again, is the link.
    command = parse_line(written)
    assert isinstance(command, Command), command
    assert command.raw == written and command.source is None
    assert SafetyGate(platform="macos").needs_risk_check(command)
    assert planner_link(command.args["text"]) == address
    sent = as_sent(command).raw
    assert sent == "open " + quote(address)
    assert parse_line(sent).args["text"] == address
    assert link_error(address) is None


@pytest.mark.parametrize(
    "name",
    [
        "budget.csv",
        "Notes",
        "Notes.app",
        "com.apple.Notes",
        "photo.heic",
        "zoom.us",
        "draw.io",
        "Battle.net",
        "Visual Studio Code",
        "~/example.org",
        # File names whose extension is also a real TLD, read off the screen.
        "invoice.zip",
        "clip.mov",
        "main.py",
        "build.sh",
        "lib.rs",
        "Report.java",
        "main.tf",
        "build.mk",
        "view.mm",
        "https://example.com",
    ],
)
def test_planner_open_keeps_names_that_are_no_web_host(name):
    command = parse_line("open " + quote(name))
    assert isinstance(command, Command), command
    assert planner_link(name) is None
    assert as_sent(command).raw == command.raw


def test_planner_link_is_one_the_client_takes():
    assert planner_link("example.com/" + "a" * 190) is None  # past the Mac app's 200 characters
    assert planner_link("example.com/a b") is None
    # .ai, .in and the like are mostly sites: a file only with a file app in front.
    assert planner_link("claude.ai") == "https://claude.ai"
    assert planner_link("x.in") == "https://x.in"
    assert planner_link("logo.ai", front="Finder") is None
    assert planner_link("logo.ai", front="Visual Studio Code") is None
    assert planner_link("claude.ai", front="Google Chrome") == "https://claude.ai"
    assert planner_link("news.example.ai", front="Finder") == "https://news.example.ai"  # more labels: a site
    assert planner_link("news.example.ai") == "https://news.example.ai"
    assert planner_link("google.co.in") == "https://google.co.in"
    assert planner_link("  youtube.com ") == "https://youtube.com"


def test_the_client_gets_the_https_line_for_a_planner_bare_domain(monkeypatch):
    from test_background_recovery import planner
    from test_server import ack as server_ack, client as server_client, send as server_send, until as server_until

    seen = []
    planner(monkeypatch, [['open "youtube.com"', 'done "opened"']], seen)

    async def run():
        async with server_client("background", platform="macos") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            await server_send(ws, "input.text.append", text="open youtube.com and play the first video")
            sent = (await server_until(ws, "computer.commands"))["cmds"][0]
            assert sent["line"] == 'open "https://youtube.com"'
            await server_ack(ws, sent)
            last = (await server_until(ws, "computer.commands"))["cmds"][0]
            assert last["line"] == 'done "opened"'
            await server_ack(ws, last)
            await server_until(ws, "task.updated", state="done")

    asyncio.run(run())
