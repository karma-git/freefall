"""AT-SPI check for the real-tasks set on Linux (scripts/e2e/real_words.py):
exit 0 when some accessible in the app's windows has this text as its name,
its text or its value. Names of buttons, menu items and tabs are labels, so
they never count.

    python3 atspi_value.py --app gnome-calculator --text 4 [--match contains]

Needs the AT-SPI bindings (gir1.2-atspi-2.0, python3-gi), which GNOME
desktops ship. Exit 2 when they are missing, so a missing library is never
read as a failed task.
"""

from __future__ import annotations

import argparse
import sys


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--app", required=True, help="the app's process name")
    p.add_argument("--text", required=True)
    p.add_argument("--match", choices=["equals", "contains"], default="equals")
    a = p.parse_args()
    try:
        import gi

        gi.require_version("Atspi", "2.0")
        from gi.repository import Atspi
    except (ImportError, ValueError) as exc:
        print(f"no AT-SPI bindings: {exc}", file=sys.stderr)
        return 2

    def hit(value) -> bool:
        if not value:
            return False
        value = str(value).strip()
        return a.text in value if a.match == "contains" else value == a.text

    # A button's or menu item's name is its label, not a value: gnome-calculator
    # has a button named "4", which must not pass a check for the result 4.
    controls = {
        getattr(Atspi.Role, r)
        for r in (
            "PUSH_BUTTON",
            "TOGGLE_BUTTON",
            "RADIO_BUTTON",
            "CHECK_BOX",
            "MENU",
            "MENU_ITEM",
            "CHECK_MENU_ITEM",
            "RADIO_MENU_ITEM",
            "PAGE_TAB",
        )
        if hasattr(Atspi.Role, r)
    }

    def texts(node):
        try:
            control = node.get_role() in controls
        except Exception:  # noqa: BLE001 - a node that went away
            control = False
        if not control:
            yield node.get_name()
        try:
            t = node.get_text_iface()
            if t is not None:
                yield t.get_text(0, t.get_character_count())
        except Exception:  # noqa: BLE001 - an accessible without the interface
            pass
        try:
            v = node.get_value_iface()
            if v is not None:
                yield v.get_current_value()
        except Exception:  # noqa: BLE001
            pass

    def walk(node, depth=0):
        if node is None or depth > 40:
            return False
        if any(hit(x) for x in texts(node)):
            return True
        for i in range(node.get_child_count()):
            if walk(node.get_child_at_index(i), depth + 1):
                return True
        return False

    desktop = Atspi.get_desktop(0)
    for i in range(desktop.get_child_count()):
        app = desktop.get_child_at_index(i)
        if app is None:
            continue
        try:
            pid = app.get_process_id()
            with open(f"/proc/{pid}/comm", encoding="utf-8") as fh:
                comm = fh.read().strip()
        except (OSError, Exception):  # noqa: BLE001
            comm = ""
        if comm != a.app[:15]:
            continue
        if walk(app):
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
