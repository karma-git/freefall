"""Owner-only checks that read the same on POSIX (mode bits) and Windows (ACLs).

On Windows "owner-only" means nobody but the user, SYSTEM and Administrators
has any right (freefall.private_dir)."""

import sys
from pathlib import Path

WINDOWS = sys.platform == "win32"

# Extra Windows ACL entries for each way a folder can be open to others.
WINDOWS_OPEN = {
    "read": "(A;OICI;FR;;;BU)",  # Users can list and read
    "write": "(A;OICI;0x1301bf;;;BU)",  # Users can modify (the usual "Modify" right)
    "everyone": "(A;OICI;FA;;;WD)",  # Everyone has full control
    "add_file": "(A;OICI;0x2;;;AU)",  # Authenticated Users can only add files
}


def owner_only(path: Path, mode: int) -> bool:
    """POSIX: `path` has exactly `mode`. Windows: only trusted accounts have rights."""
    if not WINDOWS:
        return path.stat().st_mode & 0o777 == mode
    from freefall.private_dir import _current_user_sid, _read_security, access_by_others

    return access_by_others(*_read_security(path), _current_user_sid()) == "none"


def open_up(path: Path, how: str) -> None:
    """Windows only: give `path` a DACL that is private plus WINDOWS_OPEN[how],
    passed on to everything created inside."""
    from freefall.private_dir import _private_sddl, _set_dacl

    _set_dacl(path, _private_sddl() + WINDOWS_OPEN[how])


def security(path: Path):
    """What a refusal must leave untouched: the mode bits, or the owner and DACL."""
    if not WINDOWS:
        return path.stat().st_mode & 0o777
    from freefall.private_dir import _read_security

    return _read_security(path)
