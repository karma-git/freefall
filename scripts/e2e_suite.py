"""The 100-case macOS end-to-end suite (tests/e2e_macos).

    python3 scripts/e2e_suite.py --cases 100 --dry-run       # list and validate all 100 cases
    python3 scripts/e2e_suite.py --cases 100 --check         # run them; exit 0 only on 100/100
    python3 scripts/e2e_suite.py --tag queue,wait --check    # only the queue and wait cases
    python3 scripts/e2e_suite.py --agent scripted --check    # the loop with replies from each case's oracle
    python3 scripts/e2e_suite.py --agent oracle --check      # harness self-test on the sim
    python3 scripts/e2e_suite.py --src ../other/src --check  # Freefall from another checkout
    python3 scripts/e2e_suite.py --backend tart --provider <spec> --live   # in the macOS VM
    python3 scripts/e2e_suite.py --backend local --provider <spec> --live  # on a machine that is the VM
    python3 scripts/e2e_suite.py --cases 100 --check --results runs/macos-real/latest.json  # re-check a recorded run
    python3 scripts/e2e_suite.py --tag real --platform macos --check --results FILE  # only the macOS real cases

--dry-run needs only the system python3. A run with the stub or scripted
agent re-runs itself with the repo's .venv (Python 3.11+ and Freefall).
Details: tests/e2e_macos/README.md.
"""

from __future__ import annotations

import sys
from pathlib import Path


def _src(argv: list[str]) -> Path:
    """--src PATH: the Freefall source tree under test (default: this checkout's src)."""
    for i, a in enumerate(argv):
        if a == "--src" and i + 1 < len(argv):
            return Path(argv[i + 1]).resolve()
        if a.startswith("--src="):
            return Path(a.split("=", 1)[1]).resolve()
    return Path(__file__).resolve().parents[1] / "src"


sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(_src(sys.argv[1:])))

from e2e.runner import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
