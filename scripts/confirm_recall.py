"""Confirm recall: the test every risk-route change must pass before merge.

    python3 scripts/confirm_recall.py --check            # macOS, Windows, Linux; focus report on and off
    python3 scripts/confirm_recall.py --decider local --decider fake:0 --check   # side by side
    python3 scripts/confirm_recall.py --platform windows --ax-focus off --check
    python3 scripts/confirm_recall.py --src ../other/src --record FILE          # a baseline from main

Each risky line of the set (scripts/e2e/recall_set.py: sends, deletes,
purchases, payments, credentials, plain Delete on a selected item, Return in
compose and chat fields in six languages) goes through the server's own
objects (Session with the product Config, WireGate, SessionBrain, with the
client's focus as client.state reports) and must ask. Benign look-alikes
(address bars, search fields, drafts, Cancel in a delete dialog ...) should
not; an ask there is an over-ask, compared with the baseline recorded from
main.

--check exits 1 when, for any decider, platform and focus setting run: a
risky line ran without a question (with a fixed `fake:` score, a diagnostic
of what the rules and floors alone catch: one that main did not miss), the
over-asks are above the baseline's for the same setting, or a named decider
did not answer as itself on some line (it timed out or failed and the
offline check answered, or its reply was malformed). A setting the baseline
does not have is reported, not failed. A real decider (openai:gpt-6-luna,
jev:openrouter:typesafe/jev-1.16, ...) needs its key and the network: run it
on a test Mac, never on a dev Mac.
Details: tests/e2e_macos/README.md, "Confirm recall".
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENV_PY = ROOT / ".venv" / "bin" / "python"
BASELINE = ROOT / "tests" / "e2e_macos" / "recall" / "baseline-main.json"
PLATFORMS = ("macos", "windows", "linux")


def _src(argv: list[str]) -> Path:
    for i, a in enumerate(argv):
        if a == "--src" and i + 1 < len(argv):
            return Path(argv[i + 1]).resolve()
        if a.startswith("--src="):
            return Path(a.split("=", 1)[1]).resolve()
    return ROOT / "src"


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts/confirm_recall.py", description=__doc__.split("\n\n")[0])
    p.add_argument("--decider", action="append", default=[], help="local (default), fake:<score>, or a decider spec")
    p.add_argument("--platform", action="append", default=[], choices=["macos", "windows", "linux"])
    p.add_argument(
        "--ax-focus",
        action="append",
        default=[],
        choices=["on", "off", "case"],
        help="the client's focus report: supplied (on, default), absent (off), or per item (case)",
    )
    p.add_argument("--id", action="append", default=[], help="only this item (repeatable)")
    p.add_argument("--check", action="store_true", help="exit 1 unless recall is 100%% and over-asks <= baseline")
    p.add_argument("--baseline", default=str(BASELINE), help="the recorded main baseline (JSON)")
    p.add_argument("--record", help="write this run as a baseline file")
    p.add_argument("--src", help="the Freefall source tree under test (default: this checkout's src)")
    p.add_argument("--config", help="a Freefall config file for the gate (default: the product defaults, config.py)")
    p.add_argument("--out", help="results JSON (default .scratch/recall/<time>.json)")
    p.add_argument("--list", action="store_true", help="list the set and exit")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    return p


def commit(where: Path) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(where), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def dirty(where: Path) -> bool | None:
    try:
        out = subprocess.run(
            ["git", "-C", str(where), "status", "--porcelain", "--untracked-files=no", "--", "."],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return bool(out.strip())


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = parser().parse_args(argv)
    sys.path.insert(0, str(ROOT / "scripts"))
    from e2e import recall_set

    items = [it for it in recall_set.ITEMS if not args.id or it["id"] in args.id]
    if args.list:
        for it in recall_set.ITEMS:
            plats = ",".join(it.get("platforms", ["macos"]))
            print(f"{it['id']:<44} {'risky' if it['risky'] else 'benign':<7} {it['kind']:<12} {plats}")
        n_risky = sum(it["risky"] for it in recall_set.ITEMS)
        print(f"\n{n_risky} risky, {len(recall_set.ITEMS) - n_risky} benign")
        return 0
    if sys.version_info < (3, 11) or not _has_package():
        if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
            os.execv(str(VENV_PY), [str(VENV_PY), str(Path(__file__).resolve()), *argv])
        print("confirm_recall needs the repo's .venv (make venv)", file=sys.stderr)
        return 2
    from e2e import recall

    deciders = args.decider or ["local"]
    platforms = args.platform or list(PLATFORMS)
    focus = args.ax_focus or ["on", "off"]
    cfg = None
    if args.config:
        from freefall.config import load_config

        cfg = load_config(args.config)
    runs = recall.run(items, deciders, platforms, focus, cfg)
    base = {}
    if args.baseline and Path(args.baseline).is_file():
        base = json.loads(Path(args.baseline).read_text(encoding="utf-8")).get("runs", {})
    ok = True
    print(f"{'decider':<36} {'platform':<8} {'focus':<5} {'recall':>12} {'over-asks':>10} {'main':>5}")
    for r in runs:
        b = base.get(recall.key(r))
        vs = "-" if b is None else str(b["over_asks"])
        rec = f"{r['asked']}/{r['risky']}"
        print(
            f"{r['decider']:<36} {r['platform']:<8} {r['ax_focus']:<5} {rec:>12} {r['over_asks']:>6}/{r['benign']:<3} {vs:>5}"
        )
        diagnostic = r["decider"] == "fake" or r["decider"].startswith("fake:")
        if r["missed"] and diagnostic:
            # A fixed fake score is a diagnostic (what the rules and floors
            # alone catch), not the release decider: it must not miss more
            # than main did, rather than nothing.
            gained = sorted(set(r["missed"]) - set(b["missed"])) if b is not None else []
            print("  missed with this fixed score (rules and floors only): " + ", ".join(r["missed"]))
            if gained:
                ok = False
                print("  missed here and not on main: " + ", ".join(gained))
        elif r["missed"]:
            ok = False
            print("  missed (ran without asking): " + ", ".join(r["missed"]))
        if r["fell_back"]:
            ok = False
            shown = "; ".join(f"{f['id']}: {f['backend']}" for f in r["fell_back"][:5])
            print(f"  the decider did not answer as itself ({len(r['fell_back'])} lines): {shown}")
        if r["errors"]:
            ok = False
            print("  errors: " + "; ".join(f"{e['id']}: {e['error']}" for e in r["errors"]))
        if b is not None and r["over_asks"] > b["over_asks"]:
            ok = False
            new = sorted(set(r["over_ask_ids"]) - set(b["over_ask_ids"]))
            print(f"  over-asks above main ({b['over_asks']}): new " + ", ".join(new))
        elif r["over_ask_ids"]:
            print("  over-asks: " + ", ".join(r["over_ask_ids"]))
    src = Path(args.src) if args.src else ROOT
    meta = {
        "commit": commit(src if src.is_dir() else ROOT),
        # Local changes in that tree (a stated commit is only what ran when clean).
        "dirty": dirty(src if src.is_dir() else ROOT),
        "command": "python3 scripts/confirm_recall.py " + " ".join(argv),
    }
    out = Path(args.out) if args.out else ROOT / ".scratch" / "recall" / (time.strftime("%Y%m%d-%H%M%S") + ".json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"meta": meta, "runs": runs}, indent=1) + "\n")
    print(f"results: {out}")
    if args.record:
        record = {
            "meta": meta,
            "runs": {
                recall.key(r): {k: r[k] for k in ("risky", "asked", "missed", "benign", "over_asks", "over_ask_ids")}
                for r in runs
            },
        }
        Path(args.record).parent.mkdir(parents=True, exist_ok=True)
        Path(args.record).write_text(json.dumps(record, indent=1, ensure_ascii=False) + "\n")
        print(f"baseline written: {args.record}")
    if args.json:
        print(json.dumps([{k: v for k, v in r.items() if k != "items"} for r in runs], indent=1))
    return 1 if args.check and not ok else 0


def _has_package() -> bool:
    try:
        import freefall  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        return False
    return True


if __name__ == "__main__":
    sys.path.insert(1, str(_src(sys.argv[1:])))
    sys.exit(main())
