"""What a Windows user sees after installing the MSI (public #920, #925).

The v0.2.0 MSI had no setup screens and no Start menu entry: it copied files
to Program Files and added bin\\ to PATH, so to a new user it looked like
nothing happened. The installer now shows the license, its progress and a
last page that names the install folder; a Start menu entry starts the brain
and asks for tasks through a cmd launcher (no new program); and Apps and
features lists Freefall. The CI and release msi jobs install the built MSI,
check all of that and remove it (check-msi.ps1). These tests read the files;
the MSI is built and installed on Windows in CI.
"""

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "clients/windows/packaging"
WXS_TEXT = (PKG / "Freefall.wxs").read_text(encoding="utf-8")
SCRIPT = (PKG / "build-msi.ps1").read_text(encoding="utf-8")
START = (PKG / "freefall.cmd").read_text(encoding="utf-8")
CHECK = (PKG / "check-msi.ps1").read_text(encoding="utf-8")
WORKFLOWS = {
    name: (ROOT / ".github/workflows" / name).read_text(encoding="utf-8") for name in ("ci.yml", "release.yml")
}
W = "{http://wixtoolset.org/schemas/v4/wxs}"
UI = "{http://wixtoolset.org/schemas/v4/wxs/ui}"


def wxs() -> ET.Element:
    return ET.fromstring(WXS_TEXT)


def test_the_package_keeps_its_identity():
    pkg = wxs().find(f"{W}Package")
    # The same upgrade code, so a new MSI upgrades the v0.2.0 one in place.
    assert pkg.get("UpgradeCode") == "8CE23E8A-4ACA-422D-93C7-FC73103F1D20"
    assert pkg.get("Scope") == "perMachine" and pkg.get("Name") == pkg.get("Manufacturer") == "Freefall"
    assert pkg.find(f"{W}MajorUpgrade") is not None


def test_a_start_menu_entry_runs_the_launcher():
    pkg = wxs().find(f"{W}Package")
    menu = [d for d in pkg.findall(f"{W}StandardDirectory") if d.get("Id") == "ProgramMenuFolder"]
    assert len(menu) == 1
    (comp,) = menu[0].findall(f"{W}Component")
    (link,) = comp.findall(f"{W}Shortcut")
    assert link.get("Name") == "Freefall" and link.get("Target") == "[INSTALLFOLDER]freefall.cmd"
    assert link.get("WorkingDirectory") == "INSTALLFOLDER"
    key = comp.find(f"{W}RegistryValue")
    assert key.get("KeyPath") == "yes" and key.get("Root") == "HKCU"  # ICE43
    feature = pkg.find(f"{W}Feature")
    assert comp.get("Id") in {r.get("Id") for r in feature.findall(f"{W}ComponentRef")}


def test_the_installer_has_pages_and_says_where_freefall_went():
    pkg = wxs().find(f"{W}Package")
    assert pkg.find(f"{UI}WixUI").get("Id") == "WixUI_Minimal"
    rtf = [v for v in pkg.findall(f"{W}WixVariable") if v.get("Id") == "WixUILicenseRtf"]
    assert rtf and rtf[0].get("Value") == "$(var.LicenseRtf)"
    (last,) = [p for p in pkg.findall(f"{W}SetProperty") if p.get("Id") == "WIXUI_EXITDIALOGOPTIONALTEXT"]
    # Set at run time in the UI sequence, so [INSTALLFOLDER] is the real folder.
    assert last.get("Sequence") == "ui" and last.get("After") == "CostFinalize"
    assert "[INSTALLFOLDER]" in last.get("Value") and "Start menu" in last.get("Value")
    assert len(last.get("Value")) <= 120, "the last page has room for about three short lines"


def test_apps_and_features_lists_it_with_links_and_no_modify():
    pkg = wxs().find(f"{W}Package")
    props = {p.get("Id"): p.get("Value") for p in pkg.findall(f"{W}Property")}
    assert props["ARPURLINFOABOUT"].startswith("https://github.com/")
    assert props["ARPHELPLINK"].startswith("https://github.com/")
    # No Modify button: WixUI_Minimal sets ARPNOMODIFY=1 (and so must not be
    # set here, see below); check-msi.ps1 sees the result on Windows.
    assert pkg.find(f"{UI}WixUI").get("Id") == "WixUI_Minimal"
    assert "ARPNOMODIFY" in WIXUI_MINIMAL_502["Property"]


# What <ui:WixUI Id="WixUI_Minimal"/> links in from the WiX 5.0.2 UI extension
# (wixtoolset/wix tag v5.0.2, src/ext/UI/wixlib: WixUI_Minimal.wxs, Common.wxs,
# Common_Platform.wxi for x64, and the dialogs they reference). A symbol defined
# both there and in Freefall.wxs fails the link: public msi job on 3008523,
# "WIX0091: Duplicate Property with identifier ARPNOMODIFY". Taken from the
# sources by following UIRef, DialogRef, Publish and Show references; update it
# when build-msi.ps1 moves to another WiX version.
WIXUI_MINIMAL_VERSION = "5.0.2"
WIXUI_MINIMAL_502 = {
    "Property": {
        "ARPNOMODIFY",
        "BURNMSIMODIFY",
        "BURNMSIREPAIR",
        "BURNMSIUNINSTALL",
        "DefaultUIFont",
        "ErrorDialog",
        "WixUIRMOption",
    },
    "Dialog": {
        "CancelDlg",
        "ErrorDlg",
        "ExitDialog",
        "FatalError",
        "FilesInUse",
        "MaintenanceTypeDlg",
        "MaintenanceWelcomeDlg",
        "MsiRMFilesInUse",
        "OutOfDiskDlg",
        "OutOfRbDiskDlg",
        "PrepareDlg",
        "ProgressDlg",
        "ResumeDlg",
        "UserExit",
        "VerifyReadyDlg",
        "WaitForCostingDlg",
        "WelcomeDlg",
        "WelcomeEulaDlg",
    },
    "TextStyle": {"WixUI_Font_Bigger", "WixUI_Font_Normal", "WixUI_Font_Title"},
    "Binary": {
        "WixUI_Bmp_Banner",
        "WixUI_Bmp_Dialog",
        "WixUI_Bmp_New",
        "WixUI_Bmp_Up",
        "WixUI_Ico_Exclam",
        "WixUI_Ico_Info",
        "WixUiCa_X64",
    },
    "CustomAction": {"WixUIPrintEula_X64"},
    "UI": {"WixUI_Common", "WixUI_Minimal", "WixUI_Minimal_X64"},
}


def test_freefall_wxs_defines_nothing_wixui_minimal_defines():
    assert f'[string] $WixVersion = "{WIXUI_MINIMAL_VERSION}"' in SCRIPT, "re-read the UI wixlib for the new WiX"
    ours = {kind: set() for kind in WIXUI_MINIMAL_502}
    for el in wxs().iter():
        kind = el.tag.removeprefix(W)
        if kind in ours and el.get("Id"):
            ours[kind].add(el.get("Id").split()[-1])
    # SetProperty is a custom action named Set<Id>; the property it sets is not defined.
    clashes = {kind: ours[kind] & WIXUI_MINIMAL_502[kind] for kind in ours}
    assert not any(clashes.values()), clashes
    assert ours["Property"] == {"ARPURLINFOABOUT", "ARPHELPLINK"}, "the check sees our properties"


def test_the_build_pins_the_ui_extension_and_passes_the_license():
    assert '$UiExt = "WixToolset.UI.wixext/$WixVersion"' in SCRIPT
    assert "& $Wix extension add $UiExt" in SCRIPT and "-ext $UiExt" in SCRIPT
    assert '-d "LicenseRtf=$LicenseRtf"' in SCRIPT
    assert "{\\rtf1\\ansi" in SCRIPT and ".Replace('{', '\\{').Replace('}', '\\}')" in SCRIPT


def test_no_new_program_ships_for_the_start_menu():
    # The only program the build copies in is the client; cmd.exe runs the launchers.
    copied = re.findall(r"Copy-Item -LiteralPath (\S+) -Destination \(Join-Path \$Stage \"bin\"\)", SCRIPT)
    assert copied == ["$Client[0]"], "only the client executable Cargo reported (public #455)"
    assert not re.findall(r"Copy-Item -LiteralPath \(Join-Path [^)]*\"[^\"]+\.exe\"\)", SCRIPT)
    assert 'foreach ($Launcher in @("freefall.cmd", "freefall-brain.cmd", "bin\\freefall-brain.cmd"))' in SCRIPT
    assert '($Text -replace "`r?`n", "`r`n")' in SCRIPT, "launchers are written with CRLF"


def test_freefall_brain_cmd_works_by_name_from_path():
    """Public #1105: in a new CMD window, `freefall-brain.cmd` was "not
    recognized". The installer puts only bin\\ on PATH, and the brain launcher
    sits one folder up. bin\\freefall-brain.cmd runs it, and the install check
    finds both commands on the new PATH and starts the brain by name."""
    envs = [e for e in wxs().iter(f"{W}Environment") if e.get("Name") == "PATH"]
    assert [e.get("Value") for e in envs] == ["[INSTALLFOLDER]bin"], "PATH gets bin\\ and nothing else"
    # The machine PATH, taken away on uninstall (public #1131).
    assert envs[0].get("System") == "yes" and envs[0].get("Permanent") == "no"
    shim = (PKG / "bin" / "freefall-brain.cmd").read_text(encoding="utf-8")
    assert shim.isascii()
    code = [ln.strip() for ln in shim.splitlines() if ln.strip() and not ln.strip().lower().startswith("rem")]
    # The real launcher, one folder up, with every argument (--port and the like).
    assert code == ["@echo off", '"%~dp0..\\freefall-brain.cmd" %*']
    brain = (PKG / "freefall-brain.cmd").read_text(encoding="utf-8")
    assert '"%~dp0brain\\python\\python.exe" -I -B -m' in brain, (
        "resolves from its own folder, wherever it is called from"
    )
    for needle in (
        '"bin\\freefall-brain.cmd"',
        '[Environment]::GetEnvironmentVariable("Path", "Machine")',
        "& where.exe $Name",
        '@("freefall.exe", "freefall-brain.cmd", "freefall-windows.exe")',
        'cmd.exe /d /c "freefall-brain.cmd --help"',
        "$env:Path = $OldPath",
        # Public #1131: bin\ is on the machine PATH and gone after uninstall;
        # by name, from a folder with no launcher, the installed copy answers.
        "machine PATH is missing $BinDir",
        "machine PATH still has $BinDir after uninstall",
        "Push-Location -LiteralPath $env:TEMP",
        "Pop-Location",
        "$Want = Join-Path $BinDir $Name",
    ):
        assert needle in CHECK, needle


def test_the_launcher_starts_the_brain_once_and_runs_tasks_in_dry_run():
    assert START.isascii()
    lines = [ln.strip() for ln in START.splitlines() if not ln.strip().lower().startswith(("rem", "echo"))]
    body = "\n".join(lines)
    # Start the brain only when no brain answers the connection check. The
    # check runs on fake backends: no input hooks, no screen frame, and no
    # sharing notice. Leave missing key warnings visible on stdout. Only exit
    # 0 is ready and only 1 starts a brain; any other code, negative ones
    # included, stops (see the cmd.exe run below).
    assert '"%CLIENT%" --fake 2>nul\nset "CODE=%errorlevel%"\nif "%CODE%"=="0" goto ready' in body
    assert 'if not "%CODE%"=="1" goto client_failed' in body
    assert "if not errorlevel 1 goto ready" not in body, "a negative code is not ready"
    assert '"%CLIENT%" --fake 2>nul && goto ready' in body
    probes = re.findall(r'"%CLIENT%"[^\n]*>nul', body)
    assert len(probes) == 2 and all("--fake" in p for p in probes), probes
    # Says plainly, before anything, that the Windows preview does not act yet.
    notice = START.index("It does not click or type yet.")
    assert notice < START.index('"%CLIENT%"') and "plans each task and shows what it would do" in START
    assert 'start "Freefall brain" /min "%HERE%freefall-brain.cmd" --only-named-hosted' in body
    # A typed task stays text: delayed expansion, quotes dropped, one argument.
    assert "setlocal EnableDelayedExpansion" in body and 'set "TASK=!TASK:"=!"' in body
    assert '"!CLIENT!" --text "!TASK!"' in body
    assert "--mode" not in body, "the Start menu entry runs in the client's default mode, dry-run"


_FAKE_CLIENT = r"""@echo off
setlocal
set /a n=0
if exist "%~dp0count.txt" set /p n=<"%~dp0count.txt"
set /a n+=1
>"%~dp0count.txt" echo %n%
set "c="
if exist "%~dp0code%n%.txt" set /p c=<"%~dp0code%n%.txt"
if not defined c set /p c=<"%~dp0default.txt"
exit /b %c%
"""


@pytest.mark.skipif(sys.platform != "win32", reason="runs the launcher in cmd.exe")
def test_the_launcher_stops_when_the_client_fails_and_never_says_ready(tmp_path):
    """A missing client, exit 2 or a negative code (Windows could not load or
    stopped it) used to start the brain and print ready, or wait out every
    probe; a missing brain file did too. The launcher runs in cmd.exe from a
    folder with spaces, parentheses and &, with a .cmd stand-in for the client
    (called with call) that exits with the codes given, and the brain start
    and task prompt replaced, so nothing waits, opens or listens."""
    script = START.replace(r"bin\freefall-windows.exe", r"bin\freefall-windows.cmd")
    script = script.replace('"%CLIENT%" --fake', 'call "%CLIENT%" --fake')
    script = script.replace('start "Freefall brain" /min "%HERE%', 'call "%HERE%')
    script = script.replace('set /p "TASK=What should Freefall do? "', "echo TASK-PROMPT& exit /b 0")
    # The owner token comes from the bundled Python; the stand-in prints a fixed one.
    token_call = 'call "%MISSING%" -I -B -c "import secrets; print(secrets.token_hex(32))"'
    assert token_call in script
    script = script.replace(token_call, "echo 0000000000000000000000000000000000000000000000000000000000000000")
    assert script.count('call "%CLIENT%" --fake') == 2 and "TASK-PROMPT" in script and 'start "' not in script

    def run(codes, default=0, *, client=True, brain=True, python=True, env=None):
        here = tmp_path / f"case {len(list(tmp_path.iterdir()))}" / "Free fall (x86) & co"
        (here / "bin").mkdir(parents=True)
        (here / "freefall.cmd").write_text(script, encoding="ascii")
        if client:
            (here / "bin/freefall-windows.cmd").write_text(_FAKE_CLIENT, encoding="ascii")
        for i, code in enumerate(codes, 1):
            (here / f"bin/code{i}.txt").write_text(f"{code}\n", encoding="ascii")
        (here / "bin/default.txt").write_text(f"{default}\n", encoding="ascii")
        if brain:
            # The brain records the owner token it was started with.
            brain_cmd = '@echo off\n>"%~dp0started.txt" echo %FREEFALL_OWNER_TOKEN% %FREEFALL_OWNER_BRAIN%\n'
            (here / "freefall-brain.cmd").write_text(brain_cmd, encoding="ascii")
        if python:
            (here / "brain/python").mkdir(parents=True)
            (here / "brain/python/python.exe").write_bytes(b"MZ")
        # stdin from nul: timeout and pause return at once.
        done = subprocess.run(
            ["cmd.exe", "/d", "/c", "call", str(here / "freefall.cmd")],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            env=None if env is None else {**os.environ, **env},
        )
        count = here / "bin/count.txt"
        probes = int(count.read_text().strip()) if count.exists() else 0
        started = here / "started.txt"
        if started.exists():
            assert started.read_text().split() == ["0" * 64, "ws://127.0.0.1:8765/v1/session"]
        return done.returncode, done.stdout, probes, started.exists()

    connected = "Connected to the Freefall brain"

    def stopped(result, *named):
        code, out, _, started = result
        assert code == 1 and connected not in out and "TASK-PROMPT" not in out and not started, out
        for text in named:
            assert text in out, (text, out)

    client = "Free fall (x86) & co\\bin\\freefall-windows.cmd"
    stopped(run([], client=False), "client is missing", client)
    stopped(run([2]), "code 2:", client)
    stopped(run([-1073741515]), "code -1073741515:", client)
    # Another Freefall's brain answers and serves only its own Freefall (exit 3):
    # say so at once instead of starting a brain that cannot get the port.
    stopped(run([3]), "Freefall is already running", '"Freefall brain" window')
    # An ERRORLEVEL variable in the environment must not stand in for the code.
    stopped(run([2], env={"ERRORLEVEL": "0"}), "code 2:", client)
    # A token left in the environment is cleared: only the fresh one reaches the brain.
    code, _, _, started = run([1, 0], env={"FREEFALL_OWNER_TOKEN": "stale" * 8})
    assert code == 0 and started
    stopped(run([1], brain=False), "Free fall (x86) & co\\freefall-brain.cmd")
    stopped(run([1], python=False), "Free fall (x86) & co\\brain\\python\\python.exe")
    # Unchanged: a brain that answers is reused without its files; one that
    # starts is waited for, through a crash on a retry; 61 probes then stop.
    code, out, probes, started = run([0], brain=False, python=False)
    assert code == 0 and connected in out and "TASK-PROMPT" in out and probes == 1 and not started
    code, out, probes, started = run([1, -1073741819])
    assert code == 0 and connected in out and probes == 3 and started
    code, out, probes, started = run([], default=1)
    assert code == 1 and "within a minute" in out and connected not in out and probes == 61 and started


def test_ci_and_release_install_check_and_remove_the_msi():
    for name, text in WORKFLOWS.items():
        job = re.search(r"(?ms)^  msi:\n(.*?)(?=^  [\w-]+:\n|\Z)", text).group(1)
        assert job.index("build-msi.ps1") < job.index("check-msi.ps1"), name
    for needle in (
        'DisplayName -ceq "Freefall"',
        "Start Menu\\Programs\\Freefall.lnk",
        'Join-Path $InstallDir "freefall.cmd"',
        "/qn",
        "/l*v",
        "-notin @(0, 3010, 1641)",
        "still lists Freefall after uninstall",
        "is still there after uninstall",
        "import freefall.cli, pywintypes, win32api, win32con, win32job, mcp.os.win32.utilities",
    ):
        assert needle in CHECK, needle


def test_only_what_the_brain_runs_is_shipped():
    for name in ('"setuptools"', '"_distutils_hack"', '"distutils-precedence.pth"', '"pythonwin"', '"win32comext"'):
        assert name in SCRIPT, name
    assert '$Win32Keep = @("win32api.pyd", "win32job.pyd", "_win32sysloader.pyd")' in SCRIPT
    # The build proves the pruned pywin32 still loads what mcp imports.
    assert "import pywintypes, win32api, win32con, win32job, mcp.os.win32.utilities" in SCRIPT
    prune = SCRIPT.index("$Win32Keep")
    assert prune < SCRIPT.index("import pywintypes, win32api") and prune < SCRIPT.index("-m compileall")


def test_mcp_needs_no_more_of_pywin32_than_is_kept():
    import mcp

    utilities = Path(mcp.__file__).parent / "os" / "win32" / "utilities.py"
    imported = set(re.findall(r"^\s*import (\w+)", utilities.read_text(encoding="utf-8"), re.M))
    pywin32 = {m for m in imported if m.startswith(("win32", "pywin", "pythoncom"))}
    assert pywin32 == {"pywintypes", "win32api", "win32con", "win32job"}


def test_the_lock_tool_reads_and_writes_utf8():
    # The Windows build runs check-lock and check-report, where the default
    # encoding is the ANSI code page.
    tool = (ROOT / "scripts/dmg_brain.py").read_text(encoding="utf-8")
    calls = re.findall(r"\.(?:read|write)_text\((.*)", tool)
    assert len(calls) >= 8
    for call in calls:
        assert 'encoding="utf-8"' in call, call


LAUNCHER_TOOL = (PKG / "make_launcher.py").read_text(encoding="utf-8")


def test_freefall_on_path_is_pips_launcher_and_cmd_never_parses_its_arguments():
    """Public #2555, #2393, #2398: `freefall doctor` was "not recognized" after
    the MSI. bin\\freefall.exe is the console-script launcher pip writes for
    freefall.cli, made by the build venv's pip, pointed at the bundled
    Python relative to itself. A .cmd with %* let cmd.exe parse the arguments a
    second time, so `freefall run "a&calc"` ran calc; no launcher on PATH or in
    the install folder passes %* to the brain's command line."""
    assert not (PKG / "bin" / "freefall.cmd").exists()
    assert "%*" not in START, "the Start menu launcher takes no arguments"
    call = '& $Pip -I (Join-Path $Here "make_launcher.py") (Join-Path $Stage "bin")'
    assert call in SCRIPT
    assert SCRIPT.index(call) < SCRIPT.rindex("Remove-Item -LiteralPath $BuildVenv"), "pip is gone after the build venv"
    assert '& (Join-Path $Stage "bin\\freefall.exe") --help' in SCRIPT, "the build runs it once"
    assert LAUNCHER_TOOL.isascii()
    assert 'DEFAULT_ENTRY = "freefall = freefall.cli:main"' in LAUNCHER_TOOL
    assert 'DEFAULT_PYTHON = "..\\\\brain\\\\python\\\\python.exe"' in LAUNCHER_TOOL
    assert "maker.executable = '\"<launcher_dir>\\\\' + args.python + '\" -I -B'" in LAUNCHER_TOOL
    assert "from pip._vendor.distlib.scripts import ScriptMaker" in LAUNCHER_TOOL
    for needle in (
        '"bin\\freefall.exe"',
        '@("freefall.exe", "freefall-brain.cmd", "freefall-windows.exe")',
        'cmd.exe /d /c "freefall --help"',
        """'/d /c freefall run "a&echo PWNED"'""",
        "-Command freefall run 'a&echo PWNED'",
        "subprocess.run([''freefall'', ''run'', ''a&echo PWNED'']",
        '"(?m)^\\s*PWNED\\s*$"',
        '"unrecognized arguments: $Arg"',
    ):
        assert needle in CHECK, needle


_PROBE = """import json, sys


def main():
    print(json.dumps(sys.argv[1:]))
    return 7
"""


@pytest.mark.skipif(sys.platform != "win32", reason="builds and runs pip's launcher on Windows")
def test_the_freefall_launcher_hands_every_argument_on_whole(tmp_path):
    """make_launcher.py as build-msi.ps1 runs it (a venv's pip), in a folder
    with spaces, parentheses and &, for a probe entry point that prints its
    arguments and exits 7, with a venv standing in for the bundled Python.
    From cmd.exe, PowerShell and an argument list, `a&echo PWNED` arrives as
    one argument and nothing else runs."""
    import shutil
    import venv

    here = tmp_path / "Free fall (x86) & co"
    (here / "bin").mkdir(parents=True)
    venv.create(here / "brain" / "py", with_pip=True)
    python = here / "brain" / "py" / "Scripts" / "python.exe"
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "ffprobe.py").write_text(_PROBE, encoding="utf-8")
    site = subprocess.run(
        [python, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout.strip()
    Path(site, "ffprobe.pth").write_text(str(probe) + "\n", encoding="utf-8")
    made = subprocess.run(
        [
            python,
            "-I",
            PKG / "make_launcher.py",
            here / "bin",
            "--python",
            "..\\brain\\py\\Scripts\\python.exe",
            "--entry",
            "freefall = ffprobe:main",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert made.returncode == 0, made.stderr
    exe = here / "bin" / "freefall.exe"
    assert b'#!"<launcher_dir>\\..\\brain\\py\\Scripts\\python.exe" -I -B' in exe.read_bytes()
    assert str(tmp_path).encode() not in exe.read_bytes(), "no build-machine path in the launcher"
    env = {**os.environ, "PATH": f"{here / 'bin'};{os.environ['PATH']}"}
    want = ["run", "a&echo PWNED"]
    ways = {
        "cmd.exe": 'cmd.exe /d /c freefall run "a&echo PWNED"',
        "PowerShell": "powershell.exe -NoProfile -NonInteractive -Command freefall run 'a&echo PWNED'; exit $LASTEXITCODE",
    }
    for way, line in ways.items():
        done = subprocess.run(line, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        assert done.returncode == 7, (way, done.stdout, done.stderr)
        assert done.stdout.splitlines() == [json.dumps(want)], (way, done.stdout, done.stderr)
    tricky = ["run", "a&echo PWNED", 'say "hi" | more', "x^y <z> %PATH%", "trailing\\"]
    found = shutil.which("freefall", path=str(here / "bin"))
    assert found and Path(found).name.lower() == "freefall.exe"
    done = subprocess.run([found, *tricky], env=env, capture_output=True, text=True, timeout=120)
    assert done.returncode == 7, (done.stdout, done.stderr)
    assert done.stdout.splitlines() == [json.dumps(tricky)], done.stdout
