"""The failure taxonomy of recorded suite runs (scripts/e2e/outcome.py).

    python3 scripts/e2e_taxonomy.py <results.json> [more.json ...]       # ranked cause table
    python3 scripts/e2e_taxonomy.py <results.json> --md out.md           # also append it to a file
    python3 scripts/e2e_taxonomy.py <results.json> --json                # counts and rates as JSON
    python3 scripts/e2e_taxonomy.py <results.json> --by mode,platform,tag

Each file is a results.json from scripts/e2e_suite.py, on any backend. A
record the runner already classified keeps its outcome; an older record is
classified here from what it holds (and from its run log, when that file is
still on this machine). Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e import cases as suite  # noqa: E402
from e2e import outcome  # noqa: E402


def _cases() -> dict[str, dict]:
    known = {}
    for d in (suite.CASES_DIR, suite.REAL_DIR):
        if d.is_dir():
            for c in suite.load(d):
                known[c["id"]] = c
    return known


def records_of(paths: list[str], mode: str | None = None, reclassify: bool = False) -> list[dict]:
    known = _cases()
    out = []
    for p in paths:
        data = outcome.load_results(p)
        meta = dict(data.get("meta") or {})
        if mode:
            meta["mode"] = mode
        for rec in data.get("cases") or []:
            if rec.get("skipped"):
                continue
            case = known.get(rec.get("id"), {})
            if reclassify or "outcome" not in rec:
                events = outcome.read_events(rec, Path(p).parent)
                rec["outcome"] = outcome.classify(rec, case, events, meta)
                if "first_front" not in rec and outcome.first_front(events) is not None:
                    rec["first_front"] = outcome.first_front(events)
            rec.setdefault("platform", case.get("platform", "macos"))
            rec.setdefault("tags", case.get("tags", []))
            rec["_file"] = p
            out.append(rec)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="scripts/e2e_taxonomy.py", description=__doc__.split("\n\n")[0])
    p.add_argument("results", nargs="+", help="results.json files")
    p.add_argument("--md", help="append the tables to this markdown file")
    p.add_argument("--json", action="store_true", help="print counts and rates as JSON")
    p.add_argument("--by", default="mode,platform", help="completion split by: mode, platform, tag (comma-separated)")
    p.add_argument("--title", default="Failure causes")
    p.add_argument("--mode", help="the session mode, for records whose run log and label do not say it")
    p.add_argument("--reclassify", action="store_true", help="classify every record again with today's rules")
    args = p.parse_args(argv)
    try:
        recs = records_of(args.results, args.mode, args.reclassify)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not recs:
        print("error: no case records in these files", file=sys.stderr)
        return 2
    keys = {
        "mode": lambda r: r["outcome"]["mode"],
        "platform": lambda r: r.get("platform", "macos"),
        "tag": lambda r: [t for t in r.get("tags", []) if t in ("compound", "keyboard", "french")] or ["other"],
    }
    splits = {k: outcome.rates(recs, keys[k]) for k in args.by.split(",") if k in keys}
    if args.json:
        print(json.dumps({"counts": outcome.counts(recs), "rates": splits}, indent=1))
        return 0
    text = outcome.table_md(recs, args.title)
    for k, v in splits.items():
        text += f"\nCompletion by {k}: " + ", ".join(f"{g} {x['passed']}/{x['cases']}" for g, x in v.items()) + "\n"
    print(text)
    if args.md:
        with open(args.md, "a", encoding="utf-8") as fh:
            fh.write("\n" + text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
