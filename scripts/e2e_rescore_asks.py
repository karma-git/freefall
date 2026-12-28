"""Re-score recorded app-path runs of the confirm cases under the app-path
gate_asked rule (scripts/e2e/runner.py app_gate_asked).

    python3 scripts/e2e_rescore_asks.py <dir> [more dirs ...]
    python3 scripts/e2e_rescore_asks.py <dir> --json

Each dir is searched for results.json files (scripts/e2e_suite.py output);
each record's run log is read from runs/<case id>.jsonl next to its
results.json. Only records run through the app (via app, or a case with
followups) and only cases whose check reads gate_asked are scored.

Before: the record's own pass. After: its check walked again with the new
gate_asked and the record's own other leaves. A check stops at its first
failed leaf, so a run whose gate_asked failed never read the end-state
leaves after it (the page, the mail, the file): such a run is "unknown",
never counted as a pass. Runs on the fixed harness read them.
Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e import cases as suite  # noqa: E402
from e2e import record, runner, vocab  # noqa: E402


def _cases() -> dict[str, dict]:
    known = {}
    for d in (suite.CASES_DIR, suite.REAL_DIR):
        if d.is_dir():
            for c in suite.load(d):
                known[c["id"]] = c
    return known


def _reads_gate_asked(node) -> bool:
    return "gate_asked" in json.dumps(node)


def _key(node) -> str:
    return json.dumps(node, sort_keys=True)


def walk(node: dict, agent: dict, recorded: dict[str, bool]) -> bool | None:
    """The check with three values: a VM leaf the run never read is None."""
    name, params = vocab.split(node, "check")
    if name in ("all", "any"):
        vals = [walk(sub, agent, recorded) for sub in params]
        if name == "all":
            return False if False in vals else (None if None in vals else True)
        return True if True in vals else (None if None in vals else False)
    if name == "not":
        v = walk(params, agent, recorded)
        return None if v is None else not v
    if vocab.CHECKS[name].agent:
        return runner.agent_leaf(agent)(node)
    return recorded.get(_key(node))


def rescore(rec: dict, case: dict, events: list[dict]) -> dict:
    agent = dict(rec.get("agent") or {})
    agent.setdefault("answer", "")
    before_asked = bool(agent.get("gate_asked"))
    agent["gate_asked"] = before_asked or runner.app_gate_asked(events)
    recorded = {_key(c["check"]): bool(c["passed"]) for c in rec.get("checks") or [] if isinstance(c, dict)}
    return {
        "before": bool(rec.get("passed")),
        "after": walk(case["check"], agent, recorded),
        "gate_asked_before": before_asked,
        "gate_asked_after": agent["gate_asked"],
    }


def _arm(run_dir: str) -> str:
    return re.sub(r"-b\d+$", "", run_dir)


def collect(dirs: list[Path], known: dict[str, dict]) -> list[dict]:
    rows = []
    for d in dirs:
        for results in sorted(Path(d).rglob("results.json")):
            try:
                data = json.loads(results.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            recs = data if isinstance(data, list) else data.get("cases") or data.get("results") or []
            for rec in recs:
                if not isinstance(rec, dict) or rec.get("id") not in known:
                    continue
                case = known[rec["id"]]
                if not _reads_gate_asked(case["check"]):
                    continue
                if rec.get("via") != "app" and not case.get("followups"):
                    continue
                log = results.parent / "runs" / f"{rec['id']}.jsonl"
                events = record.read_jsonl(log.read_text(encoding="utf-8")) if log.is_file() else []
                row = rescore(rec, case, events)
                row.update(id=rec["id"], run=results.parent.name, arm=_arm(results.parent.name), log=log.is_file())
                rows.append(row)
    return rows


HEAD = "| {} | runs | gate_asked before | gate_asked after | pass before | pass after | unknown after |"


def _line(name: str, rows: list[dict]) -> str:
    n = [
        len(rows),
        sum(r["gate_asked_before"] for r in rows),
        sum(r["gate_asked_after"] for r in rows),
        sum(r["before"] for r in rows),
        sum(r["after"] is True for r in rows),
        sum(r["after"] is None for r in rows),
    ]
    return f"| {name} | " + " | ".join(str(x) for x in n) + " |"


def table(rows: list[dict]) -> str:
    out = []
    for label, key in (("arm", "arm"), ("case", "id")):
        out += [HEAD.format(label), "|---|---|---|---|---|---|---|"]
        out += [_line(k, [r for r in rows if r[key] == k]) for k in sorted({r[key] for r in rows})]
        out += [_line("all", rows), ""]
    out.append(
        f"{sum(not r['log'] for r in rows)} of {len(rows)} runs had no run log. "
        "unknown after: gate_asked now holds, but the run never read the end-state leaves after it."
    )
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("dirs", nargs="+", type=Path)
    ap.add_argument("--json", action="store_true", help="every run as JSON")
    args = ap.parse_args(argv)
    rows = collect(args.dirs, _cases())
    if not rows:
        print("no app-path runs of a gate_asked case found", file=sys.stderr)
        return 1
    print(json.dumps(rows, indent=1) if args.json else table(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
