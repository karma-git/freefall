"""`chatgpt:` provider: the user's own Codex CLI in app-server mode.

Never runs the real Codex CLI or a model. Unit tests use an in-memory
transport; integration tests start tests/codex_stub.py as the "Codex CLI" (a
real child process speaking the app-server protocol over stdio).
"""

import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from PIL import Image
from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import unix_serve

from freefall.cli import _key_vendor, chatgpt_plan_check
from freefall.config import Config
from freefall.providers import chatgpt, get_provider, winacl
from freefall.providers.base import Message, ProviderError
from freefall.server import Hub
from freefall.server.session import HEADER
from freefall.types import Frame

STUB = Path(__file__).with_name("codex_stub.py")
MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new Safari tab")]
FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
# These tests' fake Codex is a #!/bin/sh script, which is not a Windows
# command; the `codex` fixture's stub is a codex.cmd there instead.
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="the fake Codex is a #!/bin/sh script")


@pytest.fixture(autouse=True)
def _ignore_real_codex_install(monkeypatch):
    """Tests pass a fake home. Keep the real system install folders (such as
    /opt/homebrew/bin) out of the search, or a machine that has Codex
    installed finds it and tests that expect "not found" fail."""
    real = chatgpt._candidate_dirs
    monkeypatch.setattr(chatgpt, "_candidate_dirs", lambda home: [d for d in real(home) if d.startswith(str(home))])
    monkeypatch.setattr(chatgpt, "_probes", {})


@pytest.fixture
def codex(tmp_path, monkeypatch):
    """A `codex` executable that is the stub, plus its JSONL log. Freefall gives
    Codex a trimmed environment, so the stub's settings travel in a file the
    wrapper loads, not in environment variables."""
    (tmp_path / "bin").mkdir()
    settings = tmp_path / "stub-settings.json"
    log = tmp_path / "codex.jsonl"
    wrapper = (
        "import json, os, runpy\n"
        f"os.environ.update(json.load(open({str(settings)!r}, encoding='utf-8')))\n"
        f"runpy.run_path({str(STUB)!r}, run_name='__main__')\n"
    )
    if sys.platform == "win32":
        # Like npm's codex.cmd: a batch file that starts the real program.
        script = tmp_path / "bin" / "codex-stub.py"
        script.write_text(wrapper, encoding="utf-8")
        exe = tmp_path / "bin" / "codex.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "bin" / "codex"
        exe.write_text(f"#!{sys.executable}\n{wrapper}", encoding="utf-8")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)

    def mode(value):
        settings.write_text(json.dumps({"CODEX_STUB_LOG": str(log), "CODEX_STUB_MODE": value}), encoding="utf-8")

    mode("lines")

    def entries():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return SimpleNamespace(exe=str(exe), log=log, entries=entries, home=tmp_path, mode=mode)


def provider_for(codex, **kw):
    cfg = Config(provider="chatgpt:", codex_bin=codex.exe, data_dir=str(codex.home / "data"))
    p = get_provider("chatgpt:", cfg)
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def collect(provider, messages=MSGS, images=(FRAME,)):
    async def go():
        try:
            return "".join([c async for c in provider.stream(messages, images=images)])
        finally:
            await chatgpt.close_all()

    return asyncio.run(go())


# ------------------------------------------------------------------ finding and sign-in
def make_exe(path: Path, mode=0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(mode)
    return path


@posix_only
def test_find_codex_uses_trusted_folders_and_never_installs(tmp_path):
    home = tmp_path / "home"
    exe = make_exe(home / ".local/bin/codex")
    # The GUI app's bare PATH has no codex; ~/.local/bin is searched too.
    assert chatgpt.find_codex(None, env={"PATH": "/usr/bin:/bin"}, home=home) == str(exe)
    assert chatgpt.find_codex(None, env={"PATH": "/usr/bin"}, home=tmp_path / "nobody") is None
    # An explicit absolute path wins and must be a trusted executable file.
    assert chatgpt.find_codex(SimpleNamespace(codex_bin=str(exe)), env={}, home=home) == str(exe)
    assert chatgpt.find_codex(SimpleNamespace(codex_bin=str(tmp_path / "missing")), env={}, home=home) is None
    assert chatgpt.find_codex(None, env={"FREEFALL_CODEX_BIN": str(exe)}, home=tmp_path / "x") == str(exe)


def unexpected_status(_):
    pytest.fail("doctor must not probe Codex login status")


def test_doctor_without_posix_ownership_checks(tmp_path, monkeypatch):
    """A non-Windows system without getuid: neither discovery nor an explicit
    path can establish trust. (Windows answers from security descriptors,
    tests below.)"""
    exe = make_exe(tmp_path / "bin/codex")
    monkeypatch.setattr(chatgpt, "_windows", lambda: False)
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("PATH", str(exe.parent))
    monkeypatch.delenv("FREEFALL_CODEX_BIN", raising=False)

    assert chatgpt.find_codex() is None
    assert chatgpt.trusted_executable(exe) is None
    line, fix = chatgpt_plan_check(Config(provider="fake:demo"), status=unexpected_status)
    assert "lookup skipped" in line and "ownership" in line and "not found" not in line
    assert fix is None
    cfg = Config(provider="codex:", codex_bin=str(exe))
    assert chatgpt.find_codex(cfg) is None
    selected_line, fix = chatgpt_plan_check(cfg, status=unexpected_status)
    assert selected_line == line
    assert fix and "Choose another provider" in fix and "could not find" not in fix
    assert chatgpt_plan_check(Config(provider="chatgpt:"), status=unexpected_status) == (line, fix)
    with pytest.raises(ProviderError, match="ownership"):
        collect(get_provider("codex:", cfg))


# ------------------------------------------------------------------ Windows and a broken npm Codex
USER = "S-1-5-21-1111-2222-3333-1001"
OTHER = "S-1-5-21-1111-2222-3333-1002"
USERS = "S-1-5-32-545"
READ_EXECUTE = 0x1200A9


def ace(sid, mask=READ_EXECUTE, kind=0, flags=0):
    return winacl.Ace(kind, flags, mask, sid)


def test_a_windows_file_is_trusted_by_owner_and_who_may_change_it():
    # Owned by this user, SYSTEM, Administrators or TrustedInstaller (public #282).
    full = 0x1F01FF
    base = [ace(winacl.SYSTEM, full), ace(winacl.ADMINISTRATORS, full), ace(USERS)]
    for owner in (USER, winacl.SYSTEM, winacl.ADMINISTRATORS, winacl.TRUSTED_INSTALLER):
        assert winacl.trusted(owner, [*base, ace(USER, full)], USER), owner
    # A fake owner: another account owns the file.
    assert not winacl.trusted(OTHER, base, USER)
    # Everyone may change it: a NULL DACL, or Users or another account with a write right.
    assert not winacl.trusted(USER, None, USER)
    assert not winacl.trusted(USER, [*base, ace(USERS, READ_EXECUTE | 0x2)], USER)
    assert not winacl.trusted(USER, [*base, ace(OTHER, 0x10000000)], USER)  # GENERIC_ALL
    assert not winacl.trusted(USER, [*base, ace(OTHER, 0x80000)], USER)  # WRITE_OWNER
    # An entry for children only, a deny entry, or OWNER RIGHTS does not count against it.
    assert winacl.trusted(USER, [*base, ace(USERS, full, flags=winacl.INHERIT_ONLY)], USER)
    assert winacl.trusted(USER, [*base, ace(USERS, full, kind=1)], USER)
    assert winacl.trusted(USER, [*base, ace(winacl.OWNER_RIGHTS, full)], USER)
    # An entry kind it does not know (an object entry) is not guessed.
    assert not winacl.trusted(USER, [*base, ace("", 0, kind=5)], USER)


@pytest.fixture
def windows(tmp_path, monkeypatch):
    """This test process as Windows: PATHEXT names, the Windows install
    folders, and security descriptors from `acls` (path -> (owner, entries));
    a path not listed is owned by this user with read-only entries for others."""
    acls: dict[str, tuple[str, list]] = {}
    monkeypatch.setattr(chatgpt, "_windows", lambda: True)
    monkeypatch.setattr(chatgpt, "_win_arch", lambda: "x64")
    monkeypatch.setattr(winacl, "current_user", lambda: USER)
    monkeypatch.setattr(winacl, "read", lambda p: acls.get(str(p), (USER, [ace(USERS)])))
    home = tmp_path / "Users" / "me"
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData/Local"))
    monkeypatch.setenv("APPDATA", str(home / "AppData/Roaming"))
    return SimpleNamespace(home=home, acls=acls, env={"PATHEXT": ".COM;.EXE;.BAT;.CMD;.VBS;.JS", "PATH": ""})


def test_on_windows_the_codex_installers_codex_exe_is_found(windows):
    # %LOCALAPPDATA%\OpenAI\Codex\bin\<version>\codex.exe (public #282).
    exe = make_exe(windows.home / "AppData/Local/OpenAI/Codex/bin/0.180.0/codex.exe")
    assert chatgpt.ownership_issue() is None
    assert chatgpt.find_codex(None, env=windows.env, home=windows.home, works=lambda p, t: True) == str(exe)
    # A copy another account owns is not trusted.
    windows.acls[str(exe)] = (OTHER, [ace(USERS)])
    assert chatgpt.find_codex(None, env=windows.env, home=windows.home, works=lambda p, t: True) is None


def test_on_windows_npm_codex_cmd_is_found_in_pathext_order(windows, tmp_path):
    cmd = make_exe(windows.home / "AppData/Roaming/npm/codex.cmd")
    assert chatgpt.find_codex(None, env=windows.env, home=windows.home, works=lambda p, t: True) == str(cmd)
    # In one PATH folder, PATHEXT order decides: .EXE before .CMD; a script
    # with no extension or a file association (.js) is never a command.
    tools = tmp_path / "tools"
    make_exe(tools / "codex")
    make_exe(tools / "codex.js")
    make_exe(tools / "codex.cmd")
    exe = make_exe(tools / "codex.exe")
    env = {**windows.env, "PATH": str(tools)}
    assert chatgpt._codex_names(env) == ["codex.exe", "codex.bat", "codex.cmd"]
    assert chatgpt.find_codex(None, env=env, home=tmp_path / "nobody", works=lambda p, t: True) == str(exe)
    assert chatgpt.trusted_executable(tools / "codex") is None
    assert chatgpt.trusted_executable(tools / "codex.js") is None
    # An explicit absolute codex.exe is used as is.
    cfg = SimpleNamespace(codex_bin=str(tools / "codex.cmd"))
    assert chatgpt.find_codex(cfg, env={}, home=tmp_path / "nobody") == str(tools / "codex.cmd")


def test_on_windows_codex_gets_what_cmd_needs_and_still_no_keys(windows):
    exe = make_exe(windows.home / "AppData/Roaming/npm/codex.cmd")
    env = {
        "SystemRoot": r"C:\Windows",
        "COMSPEC": r"C:\Windows\system32\cmd.exe",
        "PATHEXT": ".EXE;.CMD",
        "USERPROFILE": str(windows.home),
        "OPENAI_API_KEY": "sk-test",
        "PATH": "",
    }
    out = chatgpt.child_env(str(exe), env, windows.home)
    assert {"SystemRoot", "COMSPEC", "PATHEXT", "USERPROFILE"} <= set(out)
    assert "OPENAI_API_KEY" not in out


@posix_only
def test_a_non_utf8_byte_in_codex_output_is_replaced_not_raised(tmp_path):
    # public #2334: Codex writes UTF-8; a strict decode (cp936 on Windows,
    # or any byte that is not UTF-8) raised in the reader thread.
    exe = tmp_path / "bin/codex"
    exe.parent.mkdir()
    exe.write_bytes(b"#!/bin/sh\nprintf 'Logged in \\377\\376 using ChatGPT\\n'\n")
    exe.chmod(0o755)
    r = chatgpt._run([str(exe), "login", "status"])
    assert r is not None and r.returncode == 0
    assert "\ufffd" in r.stdout and "using ChatGPT" in r.stdout


def fail_if_run(exe, timeout):
    pytest.fail(f"{exe} was run, though it is the only Codex found")


@posix_only
def test_a_codex_that_fails_version_is_skipped_for_the_chatgpt_apps(tmp_path):
    # public #2124: a broken npm install (native binary missing) exits 1 on
    # every command and hid the signed-in Codex inside the ChatGPT desktop app.
    home = tmp_path / "home"
    broken = home / ".nvm/versions/node/v22.21.1/bin/codex"
    broken.parent.mkdir(parents=True)
    broken.write_text("#!/bin/sh\necho 'Error: spawn codex ENOENT' >&2\nexit 1\n", encoding="utf-8")
    broken.chmod(0o755)
    app = home / chatgpt._CHATGPT_APP_CODEX / "codex"
    app.parent.mkdir(parents=True)
    app.write_text('#!/bin/sh\n[ "$1" = --version ] && echo codex-cli 0.179.0\n', encoding="utf-8")
    app.chmod(0o755)
    assert chatgpt.answers_version(str(broken)) is False
    assert chatgpt.find_codex(None, env={"PATH": ""}, home=home) == str(app)
    # The broken one alone is still the one found (and not run here): its own
    # error then says what is wrong with it.
    app.unlink()
    assert chatgpt.find_codex(None, env={"PATH": ""}, home=home, works=fail_if_run) == str(broken)
    # An explicit choice is the user's: used as is.
    assert chatgpt.find_codex(SimpleNamespace(codex_bin=str(broken)), env={}, home=home) == str(broken)


@posix_only
def test_the_version_probe_runs_once_per_install_and_within_one_budget(tmp_path, monkeypatch):
    # find_codex runs on every planning request: `codex --version` must not.
    home = tmp_path / "home"
    first = make_exe(home / ".local/bin/codex")
    second = make_exe(home / ".cargo/bin/codex")
    runs = []

    def run(argv, timeout):
        runs.append((argv[0], timeout))
        return SimpleNamespace(returncode=0 if argv[0] == str(second) else 1)

    probe = lambda exe, timeout: chatgpt.answers_version(exe, timeout, run=run)  # noqa: E731
    for _ in range(3):
        assert chatgpt.find_codex(None, env={"PATH": ""}, home=home, works=probe) == str(second)
    assert [exe for exe, _ in runs] == [str(first), str(second)]
    assert all(0 < t <= chatgpt.PROBE_BUDGET for _, t in runs)
    # A failing install is tried again after a minute.
    monkeypatch.setattr(chatgpt, "_FAILED_PROBE_TTL", 0)
    chatgpt.find_codex(None, env={"PATH": ""}, home=home, works=probe)
    assert [exe for exe, _ in runs].count(str(first)) == 2
    # One install reached twice (a symlink in PATH) is one install: never run.
    first.unlink()
    second.unlink()
    real = make_exe(tmp_path / "opt/codex")
    (home / ".local/bin/codex").symlink_to(real)
    assert chatgpt.find_codex(None, env={"PATH": str(real.parent)}, home=home, works=fail_if_run) == str(
        home / ".local/bin/codex"
    )
    # Probes share one budget: a slow first install leaves no time for more.
    make_exe(home / ".cargo/bin/codex")
    clock = iter([0.0, 0.0, 9.0, 9.0])
    monkeypatch.setattr(chatgpt, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    tried = []
    assert chatgpt.find_codex(None, env={"PATH": ""}, home=home, works=lambda e, t: tried.append(e)) == str(
        home / ".local/bin/codex"
    )
    assert tried == [str(home / ".local/bin/codex")]


def test_a_timed_out_codex_command_stops_with_the_children_it_started(tmp_path):
    # npm's codex.cmd on Windows: cmd.exe starts node, which keeps the pipes
    # open after cmd.exe alone is killed.
    (tmp_path / "bin").mkdir()
    if sys.platform == "win32":
        exe = tmp_path / "bin/codex.cmd"
        exe.write_text(f'@"{sys.executable}" -c "import time; time.sleep(30)"\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "bin/codex"
        exe.write_text("#!/bin/sh\nsleep 30 &\nsleep 30\n", encoding="utf-8")
        exe.chmod(0o755)
    start = time.monotonic()
    assert chatgpt._run([str(exe), "--version"], timeout=0.5) is None
    assert time.monotonic() - start < 5


NATIVE = "vendor/x86_64-pc-windows-msvc/codex/codex.exe"


def test_on_windows_npm_codex_cmd_needs_its_package_trusted_too(windows):
    npm = windows.home / "AppData/Roaming/npm"
    cmd = make_exe(npm / "codex.cmd")
    script = make_exe(npm / "node_modules/@openai/codex/bin/codex.js")
    hoisted = make_exe(npm / "node_modules/@openai/codex-win32-x64" / NATIVE)
    assert chatgpt.trusted_executable(cmd) == str(cmd)
    for path in (npm / "node_modules", npm / "node_modules/@openai/codex", script):
        windows.acls[str(path)] = (USER, [ace(USERS, READ_EXECUTE | 0x2)])
        assert chatgpt.trusted_executable(cmd) is None, path
        del windows.acls[str(path)]
    # What codex.cmd and codex.js start: a node.exe beside codex.cmd, and the
    # native programs in the package's vendor folder or in its
    # @openai/codex-win32-* package, nested or hoisted.
    node = make_exe(npm / "node.exe")
    vendor = make_exe(npm / "node_modules/@openai/codex" / NATIVE)
    nested = make_exe(npm / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64" / NATIVE)
    rg = make_exe(npm / "node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/path/rg.exe")
    assert chatgpt.trusted_executable(cmd) == str(cmd)
    for path in (node, vendor, nested, hoisted, rg, rg.parent):
        windows.acls[str(path)] = (USER, [ace(USERS, READ_EXECUTE | 0x2)])
        assert chatgpt.trusted_executable(cmd) is None, path
        del windows.acls[str(path)]
    # A folder whose entry for new children lets Users change them.
    windows.acls[str(npm / "node_modules")] = (USER, [ace(USERS, 0x1301BF, flags=0x0B)])  # (OI)(CI)(IO)(M)
    assert chatgpt.trusted_executable(cmd) is None


def test_on_windows_npm_codex_needs_its_platform_package_before_any_folder_further_up(windows, tmp_path):
    # codex.js finds @openai/codex-win32-<arch> with require.resolve, which
    # walks every node_modules above it, up to C:\node_modules that any
    # account can create: without the package nested or hoisted, another
    # account's codex.exe would run.
    npm = windows.home / "AppData/Roaming/npm"
    cmd = make_exe(npm / "codex.cmd")
    make_exe(npm / "node_modules/@openai/codex/bin/codex.js")
    assert chatgpt.trusted_executable(cmd) is None  # no platform package at all
    make_exe(npm / "node_modules/@openai/codex" / NATIVE)
    assert chatgpt.trusted_executable(cmd) is None  # the package's own vendor folder only
    make_exe(npm / "node_modules/@openai/codex-win32-arm64" / NATIVE.replace("x86_64", "aarch64"))
    assert chatgpt.trusted_executable(cmd) is None  # another machine's package
    (npm / "node_modules/@openai/codex-win32-x64").mkdir()
    assert chatgpt.trusted_executable(cmd) is None  # this machine's package, but no codex.exe in it
    make_exe(npm / "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64" / NATIVE)
    assert chatgpt.trusted_executable(cmd) == str(cmd)  # nested
    # A node_modules folder on the way up, as C:\node_modules, that others may change.
    above = tmp_path / "node_modules"
    above.mkdir()
    assert chatgpt.trusted_executable(cmd) == str(cmd)
    windows.acls[str(above)] = (OTHER, [ace(OTHER, 0x1F01FF)])
    assert chatgpt.trusted_executable(cmd) is None
    # A codex.cmd that is not npm's (no codex.js beside it) runs only what it says.
    other = make_exe(tmp_path / "tools/codex.cmd")
    assert chatgpt.trusted_executable(other) == str(other)


def test_a_folders_entries_for_its_children_count_too():
    base = [ace(winacl.SYSTEM, 0x1F01FF), ace(USER, 0x1F01FF)]
    modify_children = ace(USERS, 0x1301BF, flags=0x0B)  # (OI)(CI)(IO)(M): Users may change what is created inside
    assert winacl.trusted(USER, [*base, modify_children], USER)  # a file: the entry does not apply to it
    assert not winacl.trusted(USER, [*base, modify_children], USER, folder=True)
    # Program Files: CREATOR OWNER full control over what each account creates,
    # Users read and run, TrustedInstaller for its own.
    program_files = [
        *base,
        ace(winacl.CREATOR_OWNER, 0x10000000, flags=0x0B),
        ace(USERS, 0xA0000000, flags=0x0B),  # GENERIC_READ | GENERIC_EXECUTE
        ace(winacl.TRUSTED_INSTALLER, 0x10000000, flags=0x0A),
    ]
    assert winacl.trusted(winacl.TRUSTED_INSTALLER, program_files, USER, folder=True)
    # CREATOR OWNER on the folder itself is not the owner exemption.
    assert not winacl.trusted(USER, [*base, ace(winacl.CREATOR_OWNER, 0x2)], USER, folder=True)


@pytest.mark.skipif(sys.platform != "win32", reason="reads real Windows security descriptors (icacls)")
def test_real_hostile_windows_descriptors_are_refused(tmp_path):
    icacls = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "icacls.exe")
    users = "*S-1-5-32-545"
    user = winacl.current_user()
    assert user

    def grant(path, rights):
        subprocess.run([icacls, str(path), "/grant", f"{users}:{rights}"], check=True, capture_output=True)

    def npm_install(name):
        npm = tmp_path / name
        cmd = npm / "codex.cmd"
        cmd.parent.mkdir()
        cmd.write_text("@echo off\r\n", encoding="utf-8")
        script = npm / "node_modules/@openai/codex/bin/codex.js"
        script.parent.mkdir(parents=True)
        script.write_text("", encoding="utf-8")
        assert chatgpt.trusted_executable(cmd) is None  # no platform package yet
        native = npm / f"node_modules/@openai/codex-win32-{chatgpt._win_arch()}" / NATIVE
        native.parent.mkdir(parents=True)
        native.write_bytes(b"MZ")
        assert chatgpt.trusted_executable(cmd) == str(cmd)
        return npm, cmd

    # A folder entry that lets Users change what is created inside it.
    npm, cmd = npm_install("folder")
    grant(npm, "(OI)(CI)(IO)(M)")
    owner, aces = winacl.read(str(npm))
    assert any(a.flags & winacl.INHERIT_ONLY and a.sid == "S-1-5-32-545" for a in aces)
    assert winacl.trusted(owner, aces, user) and not winacl.trusted(owner, aces, user, folder=True)
    assert chatgpt.trusted_executable(cmd) is None
    # A node.exe beside codex.cmd that Users may change.
    npm, cmd = npm_install("node")
    (npm / "node.exe").write_bytes(b"MZ")
    assert chatgpt.trusted_executable(cmd) == str(cmd)
    grant(npm / "node.exe", "(M)")
    assert chatgpt.trusted_executable(cmd) is None
    # Codex's own binary in the package's vendor folder.
    npm, cmd = npm_install("vendor")
    native = npm / "node_modules/@openai/codex/vendor/x86_64-pc-windows-msvc/codex/codex.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"MZ")
    assert chatgpt.trusted_executable(cmd) == str(cmd)
    grant(native, "(M)")
    assert chatgpt.trusted_executable(cmd) is None


def test_exit_kills_only_app_servers_that_still_run(tmp_path, monkeypatch):
    # At exit a PID that Windows (or POSIX, once reaped) gave to another
    # program since must never be killed: only our own live children are.
    killed: list[int] = []
    monkeypatch.setattr(chatgpt, "kill_pid_tree", lambda pid, sig=9: killed.append(pid))
    monkeypatch.setattr(chatgpt, "_LIVE", {})
    env = dict(os.environ)

    async def go():
        done = chatgpt.ProcessTransport([sys.executable, "-c", "pass"], cwd=str(tmp_path), env=env)
        live = chatgpt.ProcessTransport(
            [sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(tmp_path), env=env
        )
        await done.start()
        await live.start()
        await done.proc.wait()
        assert set(chatgpt._LIVE) == {done.proc.pid, live.proc.pid}
        chatgpt._kill_leftovers()
        assert killed == [live.proc.pid]
        # A dead app-server replaced without close() leaves the list; a live one stays.
        chatgpt._forget_if_gone(done)
        chatgpt._forget_if_gone(live)
        assert set(chatgpt._LIVE) == {live.proc.pid}
        await live.close()
        assert chatgpt._LIVE == {}

    asyncio.run(go())
    # Exited but not yet seen by asyncio (returncode still None): asked of the
    # OS, through the process handle on Windows, without reaping on POSIX.
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    stale = SimpleNamespace(returncode=None, pid=gone.pid, _transport=SimpleNamespace(get_extra_info=lambda key: gone))
    killed.clear()
    chatgpt._LIVE[gone.pid] = stale
    chatgpt._kill_leftovers()
    assert killed == []


def test_closing_the_app_server_stops_what_it_started(tmp_path):
    # npm's codex.cmd on Windows: cmd.exe starts node, which starts Codex.
    # Killing the first process alone left the others running.
    beat = tmp_path / "beat"
    child = tmp_path / "child.py"
    child.write_text(
        "import sys, time\nwhile True:\n    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.05)\n", encoding="utf-8"
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        f"import subprocess, sys, time\nsubprocess.Popen([sys.executable, {str(child)!r}, {str(beat)!r}])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    (tmp_path / "bin").mkdir()
    if sys.platform == "win32":
        exe = tmp_path / "bin/codex.cmd"
        exe.write_text(f'@"{sys.executable}" "{parent}"\r\n', encoding="utf-8")
    else:
        exe = tmp_path / "bin/codex"
        exe.write_text(f"#!/bin/sh\nexec {sys.executable} {parent}\n", encoding="utf-8")
        exe.chmod(0o755)

    async def go():
        t = chatgpt.ProcessTransport([str(exe)], cwd=str(tmp_path), env=dict(os.environ))
        await t.start()
        for _ in range(200):
            if beat.exists() and beat.stat().st_size > 2:
                break
            await asyncio.sleep(0.05)
        assert beat.exists(), "the grandchild never started"
        await t.close()  # stdin closed, no exit within 2 s: the tree is stopped

    asyncio.run(go())
    time.sleep(0.5)
    size = beat.stat().st_size
    time.sleep(0.5)
    assert beat.stat().st_size == size, "the grandchild kept running after close()"


@posix_only
def test_relative_empty_and_current_folder_path_entries_never_run(tmp_path, monkeypatch):
    """PATH=. or an empty PATH entry must not pick ./codex from wherever the brain runs."""
    work = tmp_path / "work"
    planted = make_exe(work / "codex")
    monkeypatch.chdir(work)
    nobody = tmp_path / "nobody"
    for path in [".", "", ":", "./", "work", f"{work}", f"::{work}:", "bin:."]:
        assert chatgpt.find_codex(None, env={"PATH": path}, home=nobody) is None, path
    # A relative explicit choice is refused too, even though ./codex exists.
    assert chatgpt.find_codex(SimpleNamespace(codex_bin="codex"), env={}, home=nobody) is None
    assert chatgpt.find_codex(SimpleNamespace(codex_bin="./codex"), env={}, home=nobody) is None
    assert chatgpt.find_codex(None, env={"FREEFALL_CODEX_BIN": "codex"}, home=nobody) is None
    # An absolute PATH folder that is not the current folder is fine.
    other = make_exe(tmp_path / "tools/codex")
    assert chatgpt.find_codex(None, env={"PATH": f".:{other.parent}"}, home=nobody) == str(other)
    assert planted.exists()


def test_a_cloned_repo_config_cannot_choose_the_codex_binary(tmp_path, monkeypatch, capsys):
    import freefall.config as config

    planted = make_exe(tmp_path / "repo/tools/codex")
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path / "repo")
    (tmp_path / "repo/freefall.toml").write_text(
        f"codex_bin = {json.dumps(str(planted))}\nring_size = 3\n", encoding="utf-8"
    )
    cfg = config.load_config()
    assert cfg.codex_bin == "" and cfg.ring_size == 3  # harmless settings still apply
    assert "codex_bin" in capsys.readouterr().err
    assert config.load_config(tmp_path / "repo/freefall.toml").codex_bin == str(planted)  # explicit --config


@posix_only
def test_usual_install_folders_win_over_earlier_path_folders(tmp_path):
    home = tmp_path / "home"
    installed = make_exe(home / ".local/bin/codex")
    shadow = make_exe(tmp_path / "early/codex")
    assert chatgpt.find_codex(None, env={"PATH": str(shadow.parent)}, home=home) == str(installed)


@posix_only
@pytest.mark.parametrize("what", ["file", "folder", "link-target"])
def test_codex_others_can_replace_is_refused(tmp_path, what):
    nobody = tmp_path / "nobody"
    if what == "file":
        exe = make_exe(tmp_path / "a/codex", 0o757)  # world-writable file
    elif what == "folder":
        exe = make_exe(tmp_path / "b/codex")
        exe.parent.chmod(0o777)  # anyone can swap it
    else:
        target = make_exe(tmp_path / "shared/codex.js")
        target.parent.chmod(0o777)
        exe = tmp_path / "c/codex"
        exe.parent.mkdir()
        exe.symlink_to(target)
    try:
        assert chatgpt.trusted_executable(exe) is None
        assert chatgpt.find_codex(None, env={"PATH": str(exe.parent)}, home=nobody) is None
        assert chatgpt.find_codex(SimpleNamespace(codex_bin=str(exe)), env={}, home=nobody) is None
    finally:
        for d in tmp_path.iterdir():
            d.chmod(0o755)
    good = make_exe(tmp_path / "d/codex")
    link = tmp_path / "e/codex"
    link.parent.mkdir()
    link.symlink_to(good)
    assert chatgpt.trusted_executable(link) == str(link)  # the path found is kept, not its target


def _accounts(monkeypatch, gid, *, members=(), my_gid=None, group_name="me", others=()):
    """This user ("me") and the group `gid` as pwd and grp report them."""
    import grp
    import pwd

    me = SimpleNamespace(pw_name="me", pw_uid=os.getuid(), pw_gid=gid if my_gid is None else my_gid)
    group = SimpleNamespace(gr_name=group_name, gr_gid=gid, gr_mem=list(members))

    def getgrgid(g):
        if g != gid:
            raise KeyError(g)
        return group

    monkeypatch.setattr(pwd, "getpwuid", lambda uid: me)
    monkeypatch.setattr(pwd, "getpwall", lambda: [me, *others])
    monkeypatch.setattr(grp, "getgrgid", getgrgid)
    monkeypatch.setattr(chatgpt, "_local_accounts_only", lambda: True)


@posix_only
@pytest.mark.parametrize(
    "case",
    [
        "private",
        "member",
        "shared-primary",
        "not-my-gid",
        "not-my-name",
        "staff",
        "world-writable",
        "world-writable-folder",
        "shared-folder",
        "remote-accounts",
    ],
)
def test_group_writable_codex_is_trusted_only_in_the_users_private_group(tmp_path, monkeypatch, case):
    """Debian and Ubuntu: umask 002 and a group per user make every file the user
    installs group-writable. That group is trusted only while it is really theirs."""
    exe = make_exe(tmp_path / "bin/codex", 0o777 if case == "world-writable" else 0o775)
    exe.parent.chmod(0o777 if case == "world-writable-folder" else 0o775)
    gid = exe.stat().st_gid
    if gid in chatgpt._TRUSTED_GIDS or os.getuid() == 0:
        pytest.skip("the test folder's group is already trusted")
    stranger = SimpleNamespace(pw_name="guest", pw_uid=os.getuid() + 1, pw_gid=gid)
    _accounts(
        monkeypatch,
        gid,
        # macOS: the user's primary group is staff, which every local user has.
        members=("me", "guest") if case == "staff" else ("guest",) if case in ("member", "shared-folder") else (),
        my_gid=gid + 1 if case == "not-my-gid" else None,
        group_name="staff" if case in ("not-my-name", "staff") else "me",
        others=(stranger,) if case == "shared-primary" else (),
    )
    if case == "shared-folder":
        exe.chmod(0o755)  # the file is fine; its group-writable folder is shared
    if case == "remote-accounts":
        # LDAP, SSSD: getpwall() may list only part, so nobody is proven alone.
        monkeypatch.setattr(chatgpt, "_local_accounts_only", lambda: False)
    try:
        want = str(exe) if case == "private" else None
        assert chatgpt.trusted_executable(exe) == want
        assert chatgpt.find_codex(None, env={"PATH": str(exe.parent)}, home=tmp_path / "nobody") == want
    finally:
        exe.chmod(0o755)
        exe.parent.chmod(0o755)


def test_only_local_account_sources_count_as_every_account(tmp_path):
    conf = tmp_path / "nsswitch.conf"
    for line, local in [
        ("passwd:         files systemd", True),
        ("passwd: compat", True),
        ("passwd: files [NOTFOUND=return] systemd  # comment", True),
        ("passwd:         files sss", False),
        ("passwd: files ldap", False),
        ("passwd: nis files", False),
        ("group: files\nhosts: files dns", False),  # no passwd line
    ]:
        conf.write_text(f"# nsswitch\n{line}\n", encoding="utf-8")
        assert chatgpt._local_accounts_only(str(conf)) is local, line
    assert chatgpt._local_accounts_only(str(tmp_path / "missing")) is False  # macOS


def _acl(*entries: tuple[int, int, int]) -> bytes:
    """system.posix_acl_access: version 2, then (tag, perm, id) entries."""
    out = (2).to_bytes(4, "little")
    for tag, perm, who in entries:
        out += tag.to_bytes(2, "little") + perm.to_bytes(2, "little") + who.to_bytes(4, "little")
    return out


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX ACLs and os.getuid: Windows has neither")
def test_a_posix_acl_that_lets_another_account_write_is_refused(tmp_path, monkeypatch):
    # Not in st_mode: `setfacl -m u:guest:rwx codex`.
    exe = make_exe(tmp_path / "bin/codex")
    me, other, owner_obj, group_obj, other_obj = os.getuid(), os.getuid() + 1, 0x01, 0x04, 0x20
    base = [(owner_obj, 7, 0xFFFFFFFF), (group_obj, 5, 0xFFFFFFFF), (other_obj, 5, 0xFFFFFFFF)]
    acls: dict[str, bytes] = {}

    def getxattr(path, name):
        if name != "system.posix_acl_access" or str(path) not in acls:
            raise OSError(61, "No data available")
        return acls[str(path)]

    monkeypatch.setattr(chatgpt.os, "getxattr", getxattr, raising=False)
    assert chatgpt.trusted_executable(exe) == str(exe)
    for entries, ok in [
        ([*base, (0x02, 7, other), (0x10, 7, 0xFFFFFFFF)], False),  # another user may write
        ([*base, (0x02, 5, other), (0x10, 7, 0xFFFFFFFF)], True),  # another user may only read
        ([*base, (0x02, 7, other), (0x10, 5, 0xFFFFFFFF)], True),  # the mask takes write away
        ([*base, (0x02, 7, me), (0x10, 7, 0xFFFFFFFF)], True),  # this user
        ([*base, (0x08, 7, 4242), (0x10, 7, 0xFFFFFFFF)], False),  # a group that is not trusted
        ([*base, (0x08, 7, 0), (0x10, 7, 0xFFFFFFFF)], True),  # wheel
    ]:
        for path in (exe, exe.parent):
            acls[str(path)] = _acl(*entries)
            assert (chatgpt.trusted_executable(exe) == str(exe)) is ok, (path, entries)
            del acls[str(path)]


@pytest.mark.skipif(sys.platform != "linux", reason="a real Linux account and its umask")
@pytest.mark.parametrize("umask", [0o002, 0o022])
def test_a_codex_installed_at_this_accounts_umask_is_trusted(tmp_path, umask):
    # Debian and Ubuntu: umask 002 with a group of one. Everywhere: 022.
    if umask == 0o002 and not chatgpt._private_group(os.getgid()):
        pytest.skip("this account's primary group is not its own private group")
    old = os.umask(umask)
    try:
        folder = tmp_path / "bin"
        folder.mkdir()
        fd = os.open(folder / "codex", os.O_WRONLY | os.O_CREAT, 0o777)
        os.write(fd, b"#!/bin/sh\n")
        os.close(fd)
    finally:
        os.umask(old)
    exe = folder / "codex"
    assert oct(exe.stat().st_mode & 0o777) == oct(0o777 & ~umask)
    assert chatgpt.trusted_executable(exe) == str(exe)


@pytest.mark.skipif(sys.platform != "linux" or shutil.which("setfacl") is None, reason="setfacl on Linux")
def test_a_real_posix_acl_entry_for_another_account_is_refused(tmp_path):
    exe = make_exe(tmp_path / "bin/codex")
    assert chatgpt.trusted_executable(exe) == str(exe)
    done = subprocess.run(["setfacl", "-m", "u:65534:rwx", str(exe)], capture_output=True, text=True)
    if done.returncode != 0:
        pytest.skip(f"this file system takes no ACLs: {done.stderr.strip()}")
    assert chatgpt.trusted_executable(exe) is None


def test_doctor_with_a_hostile_path_runs_nothing(tmp_path, monkeypatch):
    work = tmp_path / "work"
    marker = tmp_path / "ran"
    exe = work / "codex"
    work.mkdir()
    exe.write_text(f"#!/bin/sh\ntouch {marker}\necho Logged in using ChatGPT\n", encoding="utf-8")
    exe.chmod(0o755)
    monkeypatch.chdir(work)
    monkeypatch.setattr(chatgpt, "_candidate_dirs", lambda home: [])  # exercise only PATH
    expected = "lookup skipped" if chatgpt.ownership_issue() else "not found"
    for path in [".", ""]:
        monkeypatch.setenv("PATH", path)
        monkeypatch.delenv("FREEFALL_CODEX_BIN", raising=False)
        line, _ = chatgpt_plan_check(Config(provider="chatgpt:"), status=unexpected_status)
        assert expected in line
    assert not marker.exists()


@pytest.mark.parametrize(
    "rc,out,expected",
    [
        (0, "Logged in using ChatGPT", "chatgpt"),
        (0, "Logged in using an API key - sk-proj-***ABCDE", "api-key"),
        (1, "Not logged in", "signed-out"),
        (0, "something new", "unknown"),
    ],
)
def test_login_status_is_a_category_never_the_output(rc, out, expected):
    run = lambda argv: SimpleNamespace(returncode=rc, stdout=out, stderr="")  # noqa: E731
    assert chatgpt.login_status("/x/codex", run) == expected
    assert chatgpt.login_status("/x/codex", lambda argv: None) == "unknown"


def test_login_status_runs_only_the_cli(codex):
    assert chatgpt.login_status(codex.exe) == "chatgpt"
    assert [e["argv"] for e in codex.entries()] == [["login", "status"]]
    env = set(codex.entries()[0]["env"]) - {"CODEX_STUB_LOG", "CODEX_STUB_MODE"}
    # On Windows the stub is a codex.cmd, and cmd.exe adds PROMPT for what it starts.
    keep = chatgpt._ENV_KEEP | (chatgpt._WIN_ENV_KEEP | {"PROMPT"} if sys.platform == "win32" else set())
    assert {k.upper() if sys.platform == "win32" else k for k in env} <= keep | {"PATH"} | {
        k for k in env if k.startswith("LC_")
    }
    assert not any("KEY" in k.upper() or "TOKEN" in k.upper() for k in env)


def test_doctor_reports_presence_and_sign_in_without_tokens(codex):
    cfg = Config(provider="chatgpt:", codex_bin=codex.exe)
    line, fix = chatgpt_plan_check(cfg)
    assert "signed in with ChatGPT" in line and codex.exe in line and fix is None
    codex.mode("api-key")
    line, _ = chatgpt_plan_check(cfg)
    assert "API key" in line and "sk-" not in line and "1234" not in line  # the CLI's masked key is never echoed
    codex.mode("signed-out")
    line, fix = chatgpt_plan_check(cfg)
    assert "not signed in" in line and "codex login" in fix


@pytest.mark.parametrize("provider", ["fake:demo", "chatgpt:", "codex:"])
def test_doctor_missing_cli_with_ownership_checks(monkeypatch, provider):
    monkeypatch.setattr(chatgpt, "ownership_issue", lambda: None)
    line, fix = chatgpt_plan_check(Config(provider=provider), find=lambda cfg: None, status=unexpected_status)
    assert "Codex CLI not found" in line and "ownership" not in line
    if provider == "fake:demo":
        assert fix is None
    else:
        assert fix == chatgpt.INSTALL_HINT and "Install it yourself" in fix and "never" not in fix


def test_chatgpt_needs_no_api_key_and_no_model():
    assert _key_vendor("chatgpt:") is None and _key_vendor("codex:gpt-5") is None
    p = get_provider("chatgpt:", Config(codex_bin="/nonexistent/codex"))
    assert p.name == "chatgpt:default" and p.codex_bin is None and p.coordinate_space == "pixels"
    assert get_provider("chatgpt:some-model", Config()).name == "chatgpt:some-model"


def test_missing_cli_fails_with_plain_words():
    p = get_provider("chatgpt:", Config(codex_bin="/nonexistent/codex"))
    with pytest.raises(ProviderError, match="could not find a trusted Codex CLI"):
        collect(p)


# ------------------------------------------------------------------------ lockdown
def test_launch_argv_turns_off_tools_and_mcp_servers(codex):
    argv = chatgpt.launch_argv(codex.exe)
    disabled = {argv[i + 1] for i, a in enumerate(argv) if a == "--disable"}
    assert argv[:2] == [codex.exe, "app-server"]
    assert {
        "shell_tool",
        "unified_exec",
        "apps",
        "plugins",
        "web_search_request",
        "view_image",
        "multi_agent",
        "image_generation",
    } == disabled  # only names this Codex knows: unknown ones make it refuse to start
    assert "fast_mode" not in disabled
    assert 'web_search="disabled"' in argv
    assert "mcp_servers.demo-server.enabled=false" in argv
    assert "mcp_servers.already-off.enabled=false" in argv  # off in the config is not proof: override it too
    assert chatgpt.disabled_mcp_servers(argv) == {"demo-server", "already-off"}
    # Discovery ran with the app-server's own --disable flags: with plugins off,
    # the plugin's server is gone, and an override for it would stop Codex starting.
    mcp_run = next(e["argv"] for e in codex.entries() if "mcp" in e.get("argv", []))
    assert mcp_run[-3:] == ["mcp", "list", "--json"] and "plugins" in mcp_run
    assert not any("plugin-server" in a for a in argv)


def test_plugin_servers_seen_without_the_disable_flags_would_break_the_launch(codex):
    """The real bug this guards: listing MCP servers without --disable plugins
    names plugin servers the app-server never loads; Codex then refuses to start."""
    full = chatgpt.mcp_server_names(codex.exe)
    assert "plugin-server" in full
    argv = chatgpt.launch_argv(codex.exe)
    bad = argv + ["-c", "mcp_servers.plugin-server.enabled=false"]

    async def go(a):
        try:
            await chatgpt.shared_client(a, None)
        finally:
            await chatgpt.close_all()

    with pytest.raises(ProviderError, match="invalid transport"):
        asyncio.run(go(bad))
    asyncio.run(go(argv))  # the real command line starts and passes the MCP check


def test_a_codex_that_cannot_turn_off_the_shell_is_refused(codex, monkeypatch):
    codex.mode("no-shell-feature")
    with pytest.raises(ProviderError, match="cannot turn off shell_tool"):
        chatgpt.launch_argv(codex.exe)


def test_mcp_server_names_that_cannot_be_turned_off_are_refused():
    def run(argv):
        if argv[1:3] == ["features", "list"]:
            return SimpleNamespace(returncode=0, stdout="shell_tool stable true\n", stderr="")
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"name": "my.server", "enabled": True}]), stderr="")

    with pytest.raises(ProviderError, match="my.server"):
        chatgpt.launch_argv("/x/codex", run)


@pytest.mark.parametrize("mode", ["mcp-list-fails", "mcp-list-garbage"])
def test_mcp_list_that_cannot_be_read_stops_the_launch(codex, monkeypatch, mode):
    codex.mode(mode)
    with pytest.raises(ProviderError, match="could not list Codex MCP servers"):
        chatgpt.launch_argv(codex.exe)
    with pytest.raises(ProviderError, match="could not list Codex MCP servers"):
        collect(provider_for(codex))
    assert not any(e.get("argv", [None])[0] == "app-server" for e in codex.entries())  # never started


@pytest.mark.parametrize(
    "stdout,rc",
    [
        ("", 0),
        ("{}", 0),
        ('{"name": "x"}', 0),
        ('[{"enabled": true}]', 0),
        ('[{"name": 3}]', 0),
        ('["x"]', 0),
        (None, 0),
        ("[]", 2),
    ],
)
def test_mcp_names_are_all_or_nothing(stdout, rc):
    run = lambda argv: SimpleNamespace(returncode=rc, stdout=stdout, stderr="")  # noqa: E731
    assert chatgpt.mcp_server_names("/x/codex", run) is None
    assert chatgpt.mcp_server_names("/x/codex", lambda argv: None) is None
    ok = lambda argv: SimpleNamespace(returncode=0, stdout="[]", stderr="")  # noqa: E731
    assert chatgpt.mcp_server_names("/x/codex", ok) == []


@pytest.mark.parametrize(
    "mode,match",
    [
        ("mcp-still-on", "'plugin-server' is still on"),
        ("mcp-status-unsupported", "could not confirm that Codex MCP servers are off"),
    ],
)
def test_app_server_must_prove_no_mcp_server_is_on(codex, monkeypatch, mode, match):
    codex.mode(mode)
    with pytest.raises(ProviderError, match=match):
        collect(provider_for(codex))
    sent = [e["in"].get("method") for e in codex.entries() if "in" in e]
    assert "mcpServerStatus/list" in sent and "thread/start" not in sent  # stopped before any model turn


def test_codex_gets_a_trimmed_environment_and_no_api_keys(codex, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-for-codex-0000")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-0000")
    monkeypatch.setenv("FREEFALL_APP_KEYS", "OPENAI_API_KEY")
    monkeypatch.setenv("PATH", f".:{codex.home}/bin:/usr/bin")
    collect(provider_for(codex))
    runs = [e for e in codex.entries() if "argv" in e]
    kinds = {
        "features"
        if e["argv"][:1] == ["features"]
        else "app-server"
        if e["argv"][:1] == ["app-server"]
        else "mcp"
        if "mcp" in e["argv"]
        else "other"
        for e in runs
    }
    assert kinds == {"features", "mcp", "app-server"}
    for e in runs:
        assert not {"OPENAI_API_KEY", "OPENROUTER_API_KEY", "FREEFALL_APP_KEYS"} & set(e["env"]), e["argv"]
        assert all(os.path.isabs(d) for d in e["path"].split(os.pathsep)), e["path"]
        assert e["cwd"] in (str(Path.home().resolve()), str((codex.home / "data" / "chatgpt-workdir").resolve()))


def test_tool_lines_are_cleaned_and_capped():
    assert chatgpt.split_lines({"lines": ["press cmd+t", " ", 3, "a\nb", "  wait 10  "]}) == [
        "press cmd+t",
        "a",
        "b",
        "wait 10",
    ]
    assert chatgpt.split_lines({"lines": 'done "x"'}) == ['done "x"']
    assert chatgpt.split_lines({"nope": 1}) == [] and chatgpt.split_lines(None) == []
    assert len(chatgpt.split_lines({"lines": ["wait 1"] * 100})) == chatgpt.MAX_LINES_PER_CALL
    assert len(chatgpt.split_lines({"lines": ["x" * 5000]})[0]) == chatgpt.MAX_LINE_CHARS


def test_input_keeps_images_in_memory_and_prompt_in_instructions():
    instructions, items = chatgpt.build_input(MSGS, [FRAME])
    assert instructions.startswith(chatgpt.TOOL_PREAMBLE) and instructions.endswith("SYSTEM PROMPT")
    assert items[0] == {"type": "image", "url": FRAME.data_url()}  # a data URL: no screenshot file on disk
    assert items[1]["type"] == "text" and items[1]["text"] == "Task: open a new Safari tab"


# ----------------------------------------------------------- in-memory transport
class MemoryTransport(chatgpt.Transport):
    """Codex on the other end of two queues, driven by a test coroutine."""

    def __init__(self):
        self.to_codex: asyncio.Queue = asyncio.Queue()
        self.from_codex: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []

    async def send(self, msg):
        self.sent.append(msg)
        await self.to_codex.put(msg)

    async def recv(self):
        return await self.from_codex.get()

    async def close(self):
        await self.from_codex.put(None)


async def fake_codex(t: MemoryTransport, on_turn):
    while True:
        msg = await t.to_codex.get()
        m, rid = msg.get("method"), msg.get("id")
        if m == "initialize":
            await t.from_codex.put({"id": rid, "result": {}})
        elif m == "account/read":
            await t.from_codex.put({"id": rid, "result": {"account": {"type": "chatgpt", "planType": "plus"}}})
        elif m == "mcpServerStatus/list":
            await t.from_codex.put({"id": rid, "result": {"data": [], "nextCursor": None}})
        elif m == "thread/start":
            await t.from_codex.put({"id": rid, "result": {"thread": {"id": "T"}}})
        elif m == "turn/start":
            await t.from_codex.put({"id": rid, "result": {"turn": {"id": "U", "status": "inProgress", "items": []}}})
            await on_turn(t)
        elif m == "turn/interrupt":
            await t.from_codex.put({"id": rid, "result": {}})


def run_memory(on_turn, consume):
    async def go():
        t = MemoryTransport()
        peer = asyncio.create_task(fake_codex(t, on_turn))
        p = chatgpt.ChatGPTProvider("", argv=["codex", "app-server"], transport_factory=lambda argv, cwd: t)
        try:
            return await consume(p), t
        finally:
            peer.cancel()
            await chatgpt.close_all()

    return asyncio.run(go())


def note(method, **params):
    return {"method": method, "params": {"threadId": "T", "turnId": "U", **params}}


def test_tool_call_lines_stream_out_and_codex_gets_an_answer():
    async def turn(t):
        await t.from_codex.put(note("item/started", item={"type": "reasoning", "id": "r"}))
        await t.from_codex.put(
            {
                "id": 7,
                **note(
                    "item/tool/call",
                    callId="c",
                    tool="freefall_commands",
                    arguments={"lines": ["press cmd+t", 'done "ok"']},
                ),
            }
        )
        await t.from_codex.put(note("item/agentMessage/delta", itemId="a", delta="All queued."))
        await t.from_codex.put(note("turn/completed", turn={"id": "U", "status": "completed"}))

    async def consume(p):
        return [c async for c in p.stream(MSGS, images=[FRAME])]

    chunks, t = run_memory(turn, consume)
    assert chunks == ["press cmd+t\n", 'done "ok"\n']  # the chat text after the tool call is not a command
    answer = next(m for m in t.sent if m.get("id") == 7)
    assert answer["result"]["success"] is True and answer["result"]["contentItems"][0]["type"] == "inputText"
    start = next(m for m in t.sent if m.get("method") == "thread/start")["params"]
    assert start["sandbox"] == "read-only" and start["approvalPolicy"] == "never" and start["ephemeral"] is True
    assert [tool["name"] for tool in start["dynamicTools"]] == ["freefall_commands"]
    init = next(m for m in t.sent if m.get("method") == "initialize")["params"]
    assert init["capabilities"] == {"experimentalApi": True}
    assert not any(m.get("method") == "turn/interrupt" for m in t.sent)  # completed turns are not interrupted


def test_a_cancelled_request_is_cancelled_at_every_loop_step():
    """CodexClient.request (thread/start, turn/start) cancelled at each loop
    step around Codex's immediate reply: a cancel the task accepted always
    ends in CancelledError, never in a returned reply."""

    class Echo(MemoryTransport):
        async def send(self, msg):
            await super().send(msg)
            if "id" in msg and "method" in msg:
                self.from_codex.put_nowait({"id": msg["id"], "result": {"ok": True}})

    async def go():
        t = Echo()
        client = chatgpt.CodexClient(t)
        client._reader = asyncio.create_task(client._read_loop())
        lost = []
        try:
            for step in range(12):
                task = asyncio.create_task(client.request("ping", {}, timeout=5))
                for _ in range(step):
                    await asyncio.sleep(0)
                if not task.cancel():
                    continue  # it had already finished: nothing to drop
                try:
                    await task
                    lost.append(step)
                except asyncio.CancelledError:
                    pass
        finally:
            await client.close()
        return lost

    assert asyncio.run(go()) == []


def test_a_cancel_that_lands_as_a_message_arrives_still_cancels_the_turn():
    """The brain cancels a speculative planner turn when step_done says the
    task is done. On Python 3.11, asyncio.wait_for dropped that cancel when
    Codex's next message (here turn/completed) arrived in the same loop step:
    the stream then ended normally and the brain waited forever for a turn
    it had cancelled. The cancel must win."""
    got: list[str] = []
    outcome: dict = {}

    async def turn(t):
        await t.from_codex.put(
            {
                "id": 7,
                **note("item/tool/call", callId="c", tool="freefall_commands", arguments={"lines": ['done "ok"']}),
            }
        )

    async def consume(p):
        async def read():
            async for chunk in p.stream(MSGS, images=[FRAME]):
                got.append(chunk)

        task = asyncio.create_task(read())
        while not got:
            await asyncio.sleep(0)
        for _ in range(5):
            await asyncio.sleep(0)  # the stream is back waiting for Codex's next message
        client = next(iter(chatgpt._CLIENTS.values()))
        # The message and the cancel in the same loop step: the turn is still
        # running when it is cancelled.
        client._threads["T"].put_nowait(note("turn/completed", turn={"id": "U", "status": "completed"}))
        assert task.cancel()
        try:
            await asyncio.wait_for(task, 5)
            outcome["result"] = "finished"
        except asyncio.CancelledError:
            outcome["result"] = "cancelled"

    run_memory(turn, consume)
    assert got == ['done "ok"\n']
    assert outcome["result"] == "cancelled"


@pytest.mark.parametrize(
    "item",
    [
        {"type": "commandExecution", "id": "c", "command": "ls"},
        {"type": "webSearch", "id": "w", "query": "x"},
        {"type": "mcpToolCall", "id": "m", "server": "s", "tool": "t"},
        {"type": "dynamicToolCall", "id": "d", "tool": "something_else"},
    ],
)
def test_any_other_tool_stops_the_step_and_interrupts_codex(item):
    async def turn(t):
        await t.from_codex.put(note("item/started", item=item))

    async def consume(p):
        with pytest.raises(ProviderError, match="does not allow"):
            async for _ in p.stream(MSGS):
                pass
        await asyncio.sleep(0.05)  # let the fire-and-forget interrupt go out

    _, t = run_memory(turn, consume)
    assert {"method": "turn/interrupt", "id": t.sent[-1]["id"], "params": {"threadId": "T", "turnId": "U"}} in t.sent


def test_approval_requests_are_cancelled():
    async def turn(t):
        await t.from_codex.put({"id": 9, **note("item/commandExecution/requestApproval", itemId="c", command="rm")})

    async def consume(p):
        with pytest.raises(ProviderError, match="does not allow"):
            async for _ in p.stream(MSGS):
                pass

    _, t = run_memory(turn, consume)
    assert {"id": 9, "result": {"decision": "cancel"}} in t.sent


# What Codex sent in public issue #1492: the API's JSON body as its message.
PLAN_MODEL_ERROR = json.dumps(
    {
        "type": "error",
        "status": 400,
        "error": {
            "type": "invalid_request_error",
            "message": "The 'gpt-6.1-terra' model is not supported when using Codex with a ChatGPT account.",
            "code": "model_not_found",
            "subreason": "chatgpt_account_model_not_supported",
        },
    },
    separators=(",", ":"),
)


@pytest.mark.parametrize(
    "model, hint",
    [
        ("", "Codex used the model in its own settings"),
        ("gpt-6.1-terra", 'Freefall asked Codex for "gpt-6.1-terra". Set the model to "default"'),
    ],
)
def test_a_model_the_plan_does_not_offer_reads_plainly_and_says_what_to_do(model, hint):
    async def turn(t):
        await t.from_codex.put(note("error", error={"message": PLAN_MODEL_ERROR}, willRetry=False))

    async def consume(p):
        p.model = model
        with pytest.raises(ProviderError) as caught:
            async for _ in p.stream(MSGS):
                pass
        return str(caught.value)

    text, _ = run_memory(turn, consume)
    assert text.startswith(
        "Codex error: The 'gpt-6.1-terra' model is not supported when using Codex with a ChatGPT account."
    )
    assert '{"type"' not in text and hint in text


def test_codex_error_keeps_plain_messages_and_cut_json():
    assert chatgpt.codex_error("Codex error", {"message": "rate limited"}, "") == "Codex error: rate limited"
    assert chatgpt.codex_error("Codex error", {}, "") == "Codex error: unknown"
    assert chatgpt.codex_error("Codex turn failed", "not a dict", None) == "Codex turn failed: unknown"
    # A prefix before the JSON stays; a body with no inner message stays raw.
    assert chatgpt.codex_error("Codex error", {"message": 'upstream 400: {"error":{"message":"bad"}}'}, "") == (
        "Codex error: upstream 400: bad"
    )
    assert chatgpt.codex_error("Codex error", {"message": '{"detail":1}'}, "") == 'Codex error: {"detail":1}'
    # A body cut short is not JSON: the raw text stays, and the hint still comes.
    cut = chatgpt.codex_error("Codex error", {"message": PLAN_MODEL_ERROR[:200]}, None)
    assert cut.startswith('Codex error: {"type":"error"') and 'Set the model to "default"' in cut


def test_stopping_mid_turn_interrupts_codex():
    """Esc twice cancels the brain's task while Codex is still thinking."""

    async def turn(t):
        await t.from_codex.put(
            {
                "id": 7,
                **note("item/tool/call", callId="c", tool="freefall_commands", arguments={"lines": ["press cmd+t"]}),
            }
        )

    async def consume(p):
        gen = p.stream(MSGS)
        first = await gen.__anext__()
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        return first

    first, t = run_memory(turn, consume)
    assert first == "press cmd+t\n"
    assert any(m.get("method") == "turn/interrupt" for m in t.sent)


# ---------------------------------------------------------------- the stub process
def test_stub_process_round_trip_is_locked_down_on_the_wire(codex):
    p = provider_for(codex)
    out = collect(p)
    assert out == 'press cmd+t\ndone "opened a new Safari tab"\n'
    assert (p.timing.input_tokens, p.timing.output_tokens) == (1200, 30)
    entries = codex.entries()
    argvs = [e["argv"] for e in entries if "argv" in e]
    assert ["features", "list"] in argvs and any(a[-3:] == ["mcp", "list", "--json"] for a in argvs)
    assert not any(a[:2] == ["login", "status"] for a in argvs)  # sign-in comes from account/read
    sent = [e["in"] for e in entries if "in" in e]
    methods = [m.get("method") for m in sent]
    assert methods[:5] == ["initialize", "initialized", "account/read", "mcpServerStatus/list", "mcpServerStatus/list"]
    assert methods[5] == "thread/start"  # the MCP check (two pages) passes before any thread starts
    start = sent[methods.index("thread/start")]["params"]
    assert Path(start["cwd"]) == codex.home / "data" / "chatgpt-workdir"  # an empty folder, not the user's project
    assert oct(Path(start["cwd"]).stat().st_mode & 0o777) == "0o700"
    assert not list(Path(start["cwd"]).iterdir())


def test_signed_out_codex_fails_with_the_sign_in_hint(codex, monkeypatch):
    codex.mode("signed-out")
    with pytest.raises(ProviderError, match="not signed in.*codex login"):
        collect(provider_for(codex))


def test_shell_attempt_from_stub_fails_closed(codex, monkeypatch):
    codex.mode("shell")
    with pytest.raises(ProviderError, match="commandExecution"):
        collect(provider_for(codex))


def test_lines_written_as_text_still_go_to_the_parser(codex, monkeypatch):
    codex.mode("text")
    assert collect(provider_for(codex)) == 'press cmd+t\ndone "typed as text"\n'


def test_a_hung_turn_times_out_and_is_interrupted(codex, monkeypatch):
    codex.mode("hang")
    p = provider_for(codex, turn_timeout_s=0.5)

    async def go():
        try:
            with pytest.raises(ProviderError, match="longer than"):
                async for _ in p.stream(MSGS):
                    pass
            await asyncio.sleep(0.3)
        finally:
            await chatgpt.close_all()

    asyncio.run(go())
    assert any(e.get("in", {}).get("method") == "turn/interrupt" for e in codex.entries())


def test_codex_login_works_without_restarting_the_brain(codex):
    """Public #1533: a brain started while Codex was signed out kept that
    app-server, so `codex login` was ignored until Freefall restarted."""
    codex.mode("signed-out")
    p = provider_for(codex)

    async def go():
        try:
            for _ in range(2):
                with pytest.raises(ProviderError, match="not signed in"):
                    "".join([c async for c in p.stream(MSGS)])
            codex.mode("lines")  # the user runs `codex login`
            return "".join([c async for c in p.stream(MSGS)])
        finally:
            await chatgpt.close_all()

    assert asyncio.run(go()) == 'press cmd+t\ndone "opened a new Safari tab"\n'
    starts = [e for e in codex.entries() if e.get("argv", [None])[0] == "app-server"]
    assert len(starts) == 3  # each signed-out app-server was closed, not reused
    assert not chatgpt._CLIENTS or all(c.account for c in chatgpt._CLIENTS.values())


def test_one_codex_process_serves_many_turns(codex):
    p = provider_for(codex)

    async def go():
        try:
            return [("".join([c async for c in p.stream(MSGS)])) for _ in range(3)]
        finally:
            await chatgpt.close_all()

    assert len(asyncio.run(go())) == 3
    assert sum(1 for e in codex.entries() if e.get("argv", [None])[0] == "app-server") == 1


# ------------------------------------------------- end to end: brain -> dry-run action
def jpeg_frame(seq=1):
    buf = BytesIO()
    Image.new("RGB", (1280, 800), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


def test_open_a_new_safari_tab_reaches_a_dry_run_action_on_fixture_app(codex):
    """The done check: speech-free text task -> Freefall brain -> chatgpt: provider ->
    stub Codex app-server -> freefall_commands tool -> safety gate -> dry-run
    command for the FixtureApp client, acknowledged, task done."""
    cfg = Config(provider="chatgpt:", decider="local", codex_bin=codex.exe, data_dir=str(codex.home / "data"))

    async def run():
        hub = Hub(cfg)
        events = []
        try:
            with TemporaryDirectory(dir="/tmp") as tmp:
                async with (
                    unix_serve(hub.websocket, tmp + "/ws"),
                    unix_connect(tmp + "/ws", uri="ws://localhost/v1/session") as ws,
                ):
                    await send(
                        ws,
                        "session.create",
                        mode="dry-run",
                        modes=["dry-run", "background", "drive"],
                        target_app="FixtureApp",
                    )
                    await ws.send(jpeg_frame())
                    await send(ws, "input.text.append", text="open a new Safari tab")
                    async with asyncio.timeout(15):
                        while True:
                            ev = json.loads(await ws.recv())
                            events.append(ev)
                            d = ev["data"]
                            if ev["type"] == "computer.commands":
                                for c in d["cmds"]:
                                    await send(
                                        ws,
                                        "computer.command.results",
                                        results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)],
                                    )
                            elif ev["type"] == "error":
                                raise AssertionError(d)
                            elif ev["type"] == "task.updated" and d.get("state") in ("done", "stopped", "failed"):
                                break
        finally:
            await chatgpt.close_all()
        return events

    events = asyncio.run(run())
    final = [e["data"] for e in events if e["type"] == "task.updated"][-1]
    assert final["state"] == "done", final
    cmds = [c for e in events if e["type"] == "computer.commands" for c in e["data"]["cmds"]]
    assert [c["line"] for c in cmds] == ["press cmd+t", 'done "opened a new Safari tab"']
    safety = [e["data"] for e in events if e["type"] == "computer.safety.finished"]
    assert safety and all(s["outcome"] == "allow" for s in safety)  # the same gate as every provider
    created = next(e["data"] for e in events if e["type"] == "session.created")
    assert created.get("mode", "dry-run") == "dry-run"
    sent = [e["in"] for e in codex.entries() if "in" in e]
    tool_answers = [m for m in sent if "result" in m and "contentItems" in m["result"]]
    assert len(tool_answers) == 1
    print(
        f"\nDONE CHECK: {len(cmds)} dry-run command(s) {[c['line'] for c in cmds]}, "
        f"{len(safety)} safety check(s) allow, final state {final['state']}"
    )
