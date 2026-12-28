"""Write bin\\freefall.exe for the MSI: pip's own console-script launcher.

build-msi.ps1 runs this with the build venv's Python (the one that installs
the brain), so the launcher is the one pip writes for every console script:
distlib's t64.exe with a small zip holding `from freefall.cli import main`.
No program of our own ships.

The shebang names the bundled Python relative to the launcher
(`<launcher_dir>\\..\\brain\\python\\python.exe`), so it works wherever the MSI
installs, and holds no build-machine path. The launcher hands its own command
line on to that Python as it was typed: cmd.exe does not parse it a second
time, so `freefall run "a&calc"` passes `a&calc` as one argument and runs
nothing else (public #2555; a freefall.cmd with %* ran the tail).

  python -I make_launcher.py <bin dir> [--python REL] [--entry "name = module:function"]
"""

from __future__ import annotations

import argparse
import os
import sys

DEFAULT_PYTHON = "..\\brain\\python\\python.exe"
DEFAULT_ENTRY = "freefall = freefall.cli:main"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="write pip's console-script launcher for the freefall command")
    p.add_argument("bin_dir", help="folder to write the launcher into")
    p.add_argument("--python", default=DEFAULT_PYTHON, help="python.exe relative to the launcher's folder")
    p.add_argument("--entry", default=DEFAULT_ENTRY, help="console-script spec: name = module:function")
    args = p.parse_args(argv)
    if os.name != "nt":
        print("make_launcher: Windows only (pip writes .exe launchers on Windows)", file=sys.stderr)
        return 2
    if os.path.isabs(args.python) or '"' in args.python:
        print("make_launcher: --python must be a plain path relative to the launcher", file=sys.stderr)
        return 2
    from pip._vendor.distlib.scripts import ScriptMaker

    maker = ScriptMaker(None, args.bin_dir, add_launchers=True)
    maker.executable = '"<launcher_dir>\\' + args.python + '" -I -B'
    maker.variants = {""}
    made = maker.make(args.entry)
    name = args.entry.split("=", 1)[0].strip()
    want = os.path.join(args.bin_dir, name + ".exe")
    if [os.path.normcase(m) for m in made] != [os.path.normcase(want)]:
        print(f"make_launcher: expected {want}, pip wrote {made}", file=sys.stderr)
        return 1
    print(f"launcher: {want}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
