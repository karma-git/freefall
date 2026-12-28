"""~/.freefall holds the brain's control endpoint, so it must stay private:
0700 on POSIX, and on Windows an ACL that only the user, SYSTEM and
Administrators appear in (freefall.private_dir)."""

import ntpath
import sys

import pytest
from owner_only import WINDOWS, open_up, owner_only, security

from freefall import private_dir
from freefall.private_dir import (
    ACCESS_ALLOWED,
    ACCESS_DENIED,
    ADMINISTRATORS,
    SYSTEM,
    access_by_others,
    make_private_dir,
)
from freefall.server import socket_path
from freefall.tasks import TaskStore


@pytest.fixture
def home(tmp_path, monkeypatch):
    # A home with spaces in its path, as a Windows user folder named "Jane Doe" has.
    home = tmp_path / "Jane Doe" / "My Home"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    if WINDOWS:
        # A home that hands write access to Users, so a folder made inside is
        # only private when Freefall makes it so, not by inheritance.
        open_up(home, "write")
    return home


def test_task_store_creates_a_private_data_dir(home):
    TaskStore(home / ".freefall" / "tasks.sqlite").close()
    assert owner_only(home / ".freefall", 0o700)


def test_cli_then_brain_works_on_a_fresh_home(home):
    # Check Windows home resolution even on POSIX runners.
    assert ntpath.expanduser("~") == str(home)
    TaskStore(home / ".freefall" / "tasks.sqlite").close()
    endpoint = "control-8765.json" if sys.platform == "win32" else "control-8765.sock"
    assert socket_path(8765) == home / ".freefall" / endpoint


def test_brain_makes_a_new_data_dir_private(home):
    socket_path(8765)
    assert owner_only(home / ".freefall", 0o700)


def test_brain_tightens_a_dir_others_could_only_read(home):
    (home / ".freefall").mkdir(mode=0o755)
    if WINDOWS:
        open_up(home / ".freefall", "read")
    else:
        (home / ".freefall").chmod(0o755)
    assert not owner_only(home / ".freefall", 0o700)
    socket_path(8765)
    assert owner_only(home / ".freefall", 0o700)


@pytest.mark.parametrize(("unsafe", "how"), [(0o775, "write"), (0o777, "everyone"), (0o757, "add_file")])
def test_brain_still_refuses_a_dir_others_could_write(home, unsafe, how):
    (home / ".freefall").mkdir()
    if WINDOWS:
        open_up(home / ".freefall", how)
    else:
        (home / ".freefall").chmod(unsafe)
    before = security(home / ".freefall")
    with pytest.raises(PermissionError):
        socket_path(8765)
    assert security(home / ".freefall") == before


# What others can do, from the owner and DACL alone (runs on every OS).
ME = "S-1-5-21-1-2-3-1001"
OTHER = "S-1-5-21-1-2-3-1002"
USERS = "S-1-5-32-545"
FULL = 0x1F01FF
READ = 0x1200A9
TRUSTED = [(ACCESS_ALLOWED, 3, FULL, SYSTEM), (ACCESS_ALLOWED, 3, FULL, ADMINISTRATORS), (ACCESS_ALLOWED, 3, FULL, ME)]


@pytest.mark.parametrize(
    ("owner", "aces", "expected"),
    [
        (ME, TRUSTED, "none"),
        (ADMINISTRATORS, TRUSTED, "none"),
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 3, FULL, "S-1-3-4")], "none"),  # OWNER RIGHTS
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 0x0B, FULL, "S-1-3-0")], "none"),  # CREATOR OWNER, inherit-only
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 0, 0x00100000, USERS)], "none"),  # SYNCHRONIZE alone
        (ME, [*TRUSTED, (ACCESS_DENIED, 0, FULL, USERS)], "none"),
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 3, READ, USERS)], "read"),
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 3, 0x2, USERS)], "write"),  # add a file
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 3, 0x00040000, OTHER)], "write"),  # change the DACL
        (ME, [*TRUSTED, (ACCESS_ALLOWED, 0x0B, FULL, USERS)], "write"),  # inherit-only still reaches files inside
        (ME, [*TRUSTED, (5, 0, READ, "")], "write"),  # an entry type it does not know
        (ME, None, "write"),  # null DACL: everyone, everything
        (OTHER, TRUSTED, "write"),  # an owner can always rewrite the DACL
    ],
)
def test_access_by_others(owner, aces, expected):
    assert access_by_others(owner, aces, ME) == expected


def test_home_with_spaces_gets_a_private_data_dir(home):
    assert " " in str(home)
    path = socket_path(8765)
    assert " " in str(path) and path.parent == home / ".freefall"
    TaskStore(home / ".freefall" / "tasks.sqlite").close()
    assert owner_only(home / ".freefall", 0o700)


def test_a_folder_the_user_picked_keeps_its_permissions_and_files(tmp_path):
    """data_dir and runs_dir can name a folder that already holds other
    files: Freefall adds its own files there and never re-permissions it."""
    from freefall.app_notes import AppNotes
    from freefall.clock import SessionClock
    from freefall.telemetry import Telemetry

    picked = tmp_path / "Shared Folder"
    picked.mkdir()
    other = picked / "someone else's notes.txt"
    other.write_text("keep me")
    if WINDOWS:
        open_up(picked, "read")
    else:
        picked.chmod(0o755)
        other.chmod(0o644)
    before, before_other = security(picked), security(other)

    make_private_dir(picked)
    TaskStore(picked / "tasks.sqlite").close()
    Telemetry(picked, SessionClock()).close()
    AppNotes.in_data_dir(picked).add("Notes", "a note")

    assert security(picked) == before
    assert security(other) == before_other
    assert other.read_text() == "keep me"


ME_SID = "S-1-5-21-1-2-3-1001"


def test_private_acl_keeps_system_and_administrators(monkeypatch):
    """Backups and upgrades run as SYSTEM or an administrator: the ACL of a new
    private folder grants both full control, passed on to what is inside."""
    monkeypatch.setattr(private_dir, "_current_user_sid", lambda: ME_SID)
    sddl = private_dir._private_sddl()
    assert sddl.startswith("D:P")
    assert "(A;OICI;FA;;;SY)" in sddl  # SYSTEM
    assert "(A;OICI;FA;;;BA)" in sddl  # Administrators
    assert f"(A;OICI;FA;;;{ME_SID})" in sddl
    assert sddl.count("(") == 3, "nobody else"
    full = [(ACCESS_ALLOWED, 3, 0x1F01FF, sid) for sid in (SYSTEM, ADMINISTRATORS, ME_SID)]
    assert access_by_others(ME_SID, full, ME_SID) == "none"


@pytest.mark.skipif(not WINDOWS, reason="reads a real Windows ACL")
def test_a_new_private_folder_grants_system_and_administrators_full_control(home):
    make_private_dir(home / "new")
    _owner, aces = private_dir._read_security(home / "new")
    granted = {sid: mask for kind, _flags, mask, sid in aces if kind == ACCESS_ALLOWED}
    assert granted[SYSTEM] & 0x1F01FF == 0x1F01FF
    assert granted[ADMINISTRATORS] & 0x1F01FF == 0x1F01FF


@pytest.fixture
def windows_calls_fail(monkeypatch):
    """Run the Windows branch on any OS, with every security call failing."""

    def denied(*_args):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(private_dir, "_current_user_sid", lambda: ME_SID)
    monkeypatch.setattr(private_dir, "_set_dacl", denied)
    monkeypatch.setattr(private_dir, "_read_security", denied)


def test_a_failed_acl_call_warns_and_freefall_still_starts(home, windows_calls_fail, capsys):
    TaskStore(home / ".freefall" / "tasks.sqlite").close()
    assert (home / ".freefall" / "tasks.sqlite").exists()
    assert socket_path(8765) == home / ".freefall" / "control-8765.json"
    err = capsys.readouterr().err
    assert "warning: could not make" in err
    assert "warning: could not check that ~/.freefall is private" in err


def test_a_failed_tightening_warns_and_freefall_still_starts(home, monkeypatch, capsys):
    """Others can only read the folder and the call that would shut them out
    fails: a warning, not a refusal."""

    def denied(*_args):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(private_dir, "_current_user_sid", lambda: ME_SID)
    monkeypatch.setattr(private_dir, "_set_dacl", denied)
    readable = [(ACCESS_ALLOWED, 3, 0x1F01FF, ME_SID), (ACCESS_ALLOWED, 3, 0x1200A9, "S-1-5-32-545")]
    monkeypatch.setattr(private_dir, "_read_security", lambda _path: (ME_SID, readable))
    (home / ".freefall").mkdir()
    assert socket_path(8765) == home / ".freefall" / "control-8765.json"
    assert "warning: could not check that ~/.freefall is private" in capsys.readouterr().err


def test_others_who_can_write_are_still_refused_on_windows(home, monkeypatch):
    """Only a failed call warns: a folder others can write to is still refused."""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(private_dir, "_current_user_sid", lambda: ME_SID)
    writable = [(ACCESS_ALLOWED, 3, 0x1F01FF, ME_SID), (ACCESS_ALLOWED, 3, 0x1301BF, "S-1-5-32-545")]
    monkeypatch.setattr(private_dir, "_read_security", lambda _path: (ME_SID, writable))
    (home / ".freefall").mkdir()
    with pytest.raises(PermissionError, match="must be private.*can write to it: rename it and start Freefall again"):
        socket_path(8765)
