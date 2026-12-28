"""Type TEXT into the focused field as Unicode key events (e2e test VM only).

    python type_text.py TEXT

System Events `keystroke` types only what the current keyboard layout has
keys for: on a US layout "Réglages" arrives as "Raglages". This posts each
character as a key down and up whose Unicode string is that character, so
accented and other non-ASCII text arrives as written. agent_service.sh uses
it only for text with a non-ASCII character; ASCII keeps `keystroke`.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

MARKER = Path("/etc/freefall-e2e-vm")


def main(argv: list[str]) -> int:
    if not (MARKER.is_file() and MARKER.read_text().strip() == "freefall-e2e-vm"):
        print("type_text.py: not the e2e VM: nothing typed", file=sys.stderr)
        return 3
    if len(argv) != 1:
        print("usage: type_text.py TEXT", file=sys.stderr)
        return 2
    import Quartz

    src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
    for ch in argv[0]:
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(src, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(ev, len(ch.encode("utf-16-le")) // 2, ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.012)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
