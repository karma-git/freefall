"""Windows file trust for the ChatGPT plan's Codex CLI (providers/chatgpt.py).

The POSIX rule there is "owned by root or this user, writable by nobody
else". On Windows the same question is answered from the file's security
descriptor (public #282): the owner must be this user, SYSTEM,
Administrators or TrustedInstaller, and no access-control entry may let
anyone else change, replace or take over the file. `trusted` is that rule,
pure so it is tested on any OS; `read` and `current_user` call advapi32
through ctypes (no new dependency) and exist on Windows only.

Fails closed: no descriptor, a NULL DACL (everyone has full control), or an
entry type it does not know makes the file untrusted.
"""

from __future__ import annotations

import functools
import sys
from dataclasses import dataclass

SYSTEM = "S-1-5-18"
ADMINISTRATORS = "S-1-5-32-544"
TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
# "OWNER RIGHTS": rights for whoever owns the file, already checked above.
OWNER_RIGHTS = "S-1-3-4"
# "CREATOR OWNER": on a folder's entries for its children, stands for whoever
# creates each child (Program Files gives it full control); never another account.
CREATOR_OWNER = "S-1-3-0"
TRUSTED_OWNERS = frozenset({SYSTEM, ADMINISTRATORS, TRUSTED_INSTALLER})

# Rights that let a holder change or replace the file, or its permissions:
# write data, append, write extended attributes, delete a child, write
# attributes, delete, write the DACL, take ownership, generic all and write.
WRITE_RIGHTS = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
ALLOW_TYPES = (0, 9)  # ACCESS_ALLOWED_ACE, ACCESS_ALLOWED_CALLBACK_ACE
DENY_TYPES = (1, 10)  # ACCESS_DENIED_ACE, ACCESS_DENIED_CALLBACK_ACE
INHERIT_ONLY = 0x08  # applies to children only, not to this object


@dataclass(frozen=True)
class Ace:
    type: int
    flags: int
    mask: int
    sid: str


def trusted(owner: str, aces: list[Ace] | None, user: str, folder: bool = False) -> bool:
    """Owned by `user`, SYSTEM, Administrators or TrustedInstaller, and no
    entry gives anyone else a right to change it. `aces` None is a NULL DACL.

    On a `folder`, entries for its children only (inherit-only) count too:
    one that lets another account change what is created inside means a
    program placed there later (npm's node.exe, Codex's own binary) is
    theirs to replace."""
    allowed = TRUSTED_OWNERS | {user}
    if owner not in allowed or aces is None:
        return False
    for ace in aces:
        inherit_only = bool(ace.flags & INHERIT_ONLY)
        if inherit_only and not folder:
            continue
        if ace.type in DENY_TYPES:
            continue  # a deny entry never grants anything
        if ace.type not in ALLOW_TYPES:
            return False  # object or unknown entries: not guessed
        ok = allowed | {OWNER_RIGHTS, CREATOR_OWNER} if inherit_only else allowed | {OWNER_RIGHTS}
        if ace.mask & WRITE_RIGHTS and ace.sid not in ok:
            return False
    return True


def _api():
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD] + [
        ctypes.POINTER(ctypes.c_void_p)
    ] * 5
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
    advapi.GetAce.restype = wintypes.BOOL
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return ctypes, wintypes, advapi, kernel


def _sid_string(api, psid) -> str | None:
    ctypes, _, advapi, kernel = api
    out = ctypes.c_void_p()
    if not psid or not advapi.ConvertSidToStringSidW(psid, ctypes.byref(out)):
        return None
    try:
        return ctypes.wstring_at(out.value)
    finally:
        kernel.LocalFree(out)


@functools.lru_cache(maxsize=1)
def current_user() -> str | None:
    """This process's user SID ("S-1-5-21-..."), or None (not Windows, or unreadable)."""
    if sys.platform != "win32":
        return None
    try:
        api = _api()
    except (OSError, AttributeError):
        return None
    ctypes, wintypes, advapi, kernel = api
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
        return None
    try:
        size = wintypes.DWORD(0)
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))  # TokenUser
        if not size.value:
            return None
        buf = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            return None
        # TOKEN_USER starts with the user's PSID.
        return _sid_string(api, ctypes.c_void_p.from_buffer(buf).value)
    finally:
        kernel.CloseHandle(token)


def read(path: str) -> tuple[str, list[Ace] | None] | None:
    """(owner SID, DACL entries or None for a NULL DACL) of a file or folder,
    or None when it cannot be read (then it is not trusted)."""
    if sys.platform != "win32":
        return None
    try:
        api = _api()
    except (OSError, AttributeError):
        return None
    ctypes, _, advapi, kernel = api
    owner, group, dacl, sacl, sd = (ctypes.c_void_p() for _ in range(5))
    # SE_FILE_OBJECT, OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    err = advapi.GetNamedSecurityInfoW(
        str(path),
        1,
        0x1 | 0x4,
        ctypes.byref(owner),
        ctypes.byref(group),
        ctypes.byref(dacl),
        ctypes.byref(sacl),
        ctypes.byref(sd),
    )
    if err != 0:
        return None
    try:
        owner_sid = _sid_string(api, owner.value)
        if owner_sid is None:
            return None
        if not dacl.value:
            return owner_sid, None
        # ACL header: revision, padding, size (WORD), entry count (WORD).
        count = ctypes.c_uint16.from_address(dacl.value + 4).value
        aces = []
        for i in range(count):
            ace = ctypes.c_void_p()
            if not advapi.GetAce(dacl.value, i, ctypes.byref(ace)):
                return None
            kind = ctypes.c_uint8.from_address(ace.value).value
            flags = ctypes.c_uint8.from_address(ace.value + 1).value
            if kind in ALLOW_TYPES + DENY_TYPES:
                # Header (4 bytes), access mask (4 bytes), then the SID.
                mask = ctypes.c_uint32.from_address(ace.value + 4).value
                sid = _sid_string(api, ace.value + 8)
                if sid is None:
                    return None
                aces.append(Ace(kind, flags, mask, sid))
            else:
                aces.append(Ace(kind, flags, 0, ""))
        return owner_sid, aces
    finally:
        kernel.LocalFree(sd)
