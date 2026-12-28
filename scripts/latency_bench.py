"""Latency benchmark for a release: record a baseline, compare a checkout with it, list the parts.

    python3 scripts/latency_bench.py --baseline v0.3.1            # record benchmarks/latency/v0.3.1.json
    python3 scripts/latency_bench.py --baseline v0.3.1 --check    # exit 0 when that baseline is recorded
    python3 scripts/latency_bench.py --compare v0.3.1             # measure this checkout, compare
    python3 scripts/latency_bench.py --compare v0.3.1 --check     # exit 0 only when this checkout is faster
    python3 scripts/latency_bench.py --compare v0.3.1 --alternate 6 [--check]
                                    # v0.3.1 and this checkout in turns, one session
                                    # --check: faster in all rounds but one, by more than
                                    # v0.3.1 differs from itself between rounds
    python3 scripts/latency_bench.py --parts [--check]            # the per-part rows and their winners
                                    # --check: every part has 2+ measured approaches and a
                                    # winner; an empty or "pending..." winner is not one

A thin driver over scripts/bench_speed.py: the same simulator for every
checkout (this checkout's harness, the measured checkout's brain), so a
baseline and a comparison differ only in the brain code. No model, no
network, no screen: the planner and the safety decider are stand-ins with
fixed waits set to measured real medians (`--ttft-ms`, `--decide-ms`), so
every number is Freefall's own time plus those fixed waits, never a model's
speed. Each file it writes says so in its own fields.

What it records, per checkout:
  per step         model request sent -> the next step's request, or the end of the task (--loop)
  first action     the request ended (talk keys released) -> the first input acknowledged
  task             task start -> task end, on the three fixed --loop tasks
  parts            capture, encode, frame age, model, action, app response, verify, idle (--loop)
  launch to ready  brain process start -> a simulated client's first frame sent (--launch)
  hotkey overlay   not measured here: it needs the Mac app's overlay window and a real key
                   press, which only run in the suite's macOS VM (see HOTKEY)

Runs with any python3 from 3.9 (stdlib only); the measuring itself runs in
the project venv (.venv, `make venv`).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "benchmarks" / "latency"
# --launch moves the brains' HOME to a short temp folder when this path is too
# long for their control socket (bench_speed.launch_home).
SCRATCH = ROOT / ".scratch" / "lt"
PARTS_FILE = RUNS / "parts.json"
VENV_PY = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")

# Public tags are made on the public repo, from an export of a dev commit.
# v0.3.1 (public commit 88520b21, 2026-12-23 22:10 UTC) was exported from
# this dev commit: "Release v0.3.1: version and notes", 21:55 UTC that day.
RELEASES = {"v0.3.1": "c1aa77411d52274ff4480726682ba4e5be69cb35"}

# The stand-in waits: real medians of the default routes, measured with
# scripts/route_probe.py on 2026-12-25 (benchmarks/latency/routes.json):
# time to first token of openrouter:anthropic/claude-haiku-5.5, the default
# planner, with the real planner prompt and a text-only task (480 ms warm
# p50), and one openai:gpt-6-luna Decisions call, the default decider
# (177 ms warm p50). Text only: a screenshot in the request adds time these
# leave out. Every checkout is measured with the same ones.
RUNS_PER_TASK = 20
TTFT_MS = 480
DECIDE_MS = 177
STUB_SOURCE = (
    "text-only warm medians from scripts/route_probe.py, 2026-12-25: default planner "
    "openrouter:anthropic/claude-haiku-5.5 first token 480 ms, default decider openai:gpt-6-luna 177 ms; "
    "a screenshot in the request adds time not included"
)
LOOP_ARGS = ["--loop", "--stt-ms", "0", "--jitter", "0", "--endpoint", "release:0"]
FIRST_ACTION_TARGET_MS = 1000
HOTKEY = {
    "status": "not measured",
    "why": "needs the Mac app's overlay window and a real key press; on the host Mac that would open "
    "windows and post keys during the user's session, so it runs only in the suite's macOS VM",
}
LABEL = {
    "kind": "simulator",
    "not_a_real_model_run": True,
    "model": "stub",
    "stub_delay_ms": float(TTFT_MS),
    "stub_decider_ms": float(DECIDE_MS),
    "stub_source": STUB_SOURCE,
    "measures": "Freefall's own time with stand-in model and decider at fixed waits, not any model's speed",
}


def pct(xs: list, q: float) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def stat(xs: list) -> dict:
    xs = [x for x in xs if x is not None]
    return {"p50": _r(pct(xs, 0.5)), "p95": _r(pct(xs, 0.95)), "n": len(xs)}


def _r(v: float | None) -> float | None:
    return None if v is None else round(v, 1)


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, check=True).stdout.strip()


def resolve(ref: str) -> str:
    """The dev commit for a release name or any git ref."""
    return RELEASES.get(ref) or git("rev-parse", "--verify", f"{ref}^{{commit}}")


def summarize(loop: dict, launch: dict) -> dict:
    """The headline numbers and the per-part numbers from bench_speed result files."""
    runs = [r for task in loop["results"].values() for r in task]
    steps = [s for r in runs for s in r.get("loop", {}).get("steps", [])]
    first = [
        r["action_ms"] - r["endpoint_ms"]
        for r in runs
        if r.get("action_ms") is not None and r.get("endpoint_ms") is not None
    ]
    tasks = {
        name: {
            "ok": sum(1 for r in rs if r["ok"]),
            "runs": len(rs),
            "steps": stat([len(r["loop"]["steps"]) for r in rs if "loop" in r]),
            "task_ms": stat([r["loop"]["task_ms"] for r in rs if "loop" in r]),
        }
        for name, rs in loop["results"].items()
    }
    parts = {
        "capture_ms": stat([v for r in runs for v in r.get("capture_ms", [])]),
        "encode_ms": stat([v for r in runs for v in r.get("encode_ms", [])]),
        "frame_age_ms": stat([s["frame_age_ms"] for s in steps]),
        "model_ms": stat([s["model_ms"] for s in steps]),
        "action_ms": stat([v for s in steps for v in s["action_ms"]]),
        "app_ms": stat([v for s in steps for v in s["app_ms"]]),
        "verify_ms": stat([s["verify_ms"] for s in steps]),
        "idle_ms": stat([r["loop"]["idle_ms"] for r in runs if "loop" in r]),
        "screenshots_per_step": stat(
            [r["model_frames"] / len(r["loop"]["steps"]) for r in runs if r.get("loop", {}).get("steps")]
        ),
    }
    calls = [r["model_calls"] for r in runs if "model_calls" in r]
    if calls:  # files recorded before the call log have none
        parts["prompt_prefix_kept"] = stat([k for c in calls for k in c["prefix_kept"]])
        parts["repeat_images_per_task"] = stat([c["repeat_images"] for c in calls])
        parts["requests_with_a_frame_twice"] = stat([c["same_frame_twice"] for c in calls])
    return {
        "step_ms": stat([s.get("step_ms") for s in steps]),
        "first_action_ms": stat(first),
        "task_ms": stat([r["loop"]["task_ms"] for r in runs if "loop" in r]),
        "success": f"{sum(1 for r in runs if r['ok'])}/{len(runs)}",
        "tasks": tasks,
        "parts": parts,
        "launch_ready_ms": stat([r.get("ready_ms") for r in launch["results"]["launch"]]),
        "hotkey_overlay_ms": HOTKEY,
    }


TIMING = ["--ttft-ms", str(TTFT_MS), "--decide-ms", str(DECIDE_MS)]


DROPPED = ("FREEFALL_", "FREEFALL_")


def child_env(src: Path) -> dict:
    """The bench's environment: HOME and USERPROFILE inside SCRATCH (its own
    acting lock, control socket and config folder, never the user's), no API
    key and no FREEFALL_ or FREEFALL_ setting from the shell, and `src`
    as the brain."""
    home = SCRATCH / "h"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.endswith("_API_KEY") and not k.startswith(DROPPED)}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(src))
    return env


def bench(src: Path, extra: list, label: str, runs: int, port: int) -> dict:
    """One bench_speed.py run with `src` as the brain; its result file. It
    runs from SCRATCH, where no freefall.toml is."""
    if not VENV_PY.exists():
        raise SystemExit("needs the project venv: make venv")
    SCRATCH.mkdir(parents=True, exist_ok=True)
    cmd = [str(VENV_PY), str(ROOT / "scripts" / "bench_speed.py"), "--scratch", str(SCRATCH), "--port", str(port)]
    common = ["--runs", str(runs), "--label", label]
    print("$", " ".join(["bench_speed.py", *extra, *common]), flush=True)
    subprocess.run([*cmd, *extra, *common], env=child_env(src), check=True, cwd=SCRATCH)
    kind = "launch" if "--launch" in extra else "speed"
    return json.loads((SCRATCH / f"{kind}-result-{label}.json").read_text(encoding="utf-8"))


def measure(src: Path, label: str, runs: int, port: int) -> dict:
    """bench_speed.py --loop and --launch with `src` as the brain."""
    return {
        "loop": bench(src, LOOP_ARGS + TIMING, label, runs, port),
        "launch": bench(src, ["--launch"], label, runs, port),
    }


# One isolated harness per part of the loop: what it measures, how, and
# where it can run. `keys` name numbers in summarize()'s parts (or the top
# level); accuracy is the share of fixed tasks that reached their goal. Parts
# that need a real window, a real key press or a real model have no host
# command: they run in a macOS test VM or on a throwaway build machine (see their `where`).
PARTS = {
    "hotkey-overlay": dict(metric="hotkey press to overlay shown", where="suite macOS VM (app window and key press)"),
    "launch-ready": dict(
        metric="brain process start to first frame sent", bench=["--launch"], keys=["launch_ready_ms"]
    ),
    "capture": dict(
        metric="per frame capture and encode; screenshots to models per step",
        bench=LOOP_ARGS,
        keys=["capture_ms", "encode_ms", "screenshots_per_step"],
    ),
    "perception": dict(
        metric="frame age at the model request (waiting for the element table)", bench=LOOP_ARGS, keys=["frame_age_ms"]
    ),
    "planner-prompt": dict(
        metric="planner accuracy and first-token time with the real system prompt on fixture frames",
        where="the suite macOS VM with a real small model, or text-only prompts on the host (no frames, no element "
        "tables from any screen)",
    ),
    "model-call": dict(metric="model request to its last command line", bench=LOOP_ARGS, keys=["model_ms"]),
    "action": dict(
        metric="command line to input posted (gate, decision); input to changed frame",
        bench=LOOP_ARGS,
        keys=["action_ms", "app_ms"],
    ),
    "verify": dict(metric="last input of a step to the next request or the end", bench=LOOP_ARGS, keys=["verify_ms"]),
    "loop-control": dict(metric="per step and idle time per task", bench=LOOP_ARGS, keys=["step_ms", "idle_ms"]),
    "first-action": dict(
        metric="end of the request to the first input acknowledged (a path that need not wait for the planner)",
        bench=LOOP_ARGS,
        keys=["first_action_ms"],
    ),
    "answer-card": dict(
        metric="end of the request to the written answer: its first words on the card (answer_ms), the whole "
        "answer (answer_full_ms)",
        bench=["--scenario", "answer", "--stt-ms", "0", "--jitter", "0", "--endpoint", "release:0"],
        keys=["answer_ms", "answer_full_ms"],
    ),
}


def part_numbers(name: str, result: dict) -> dict:
    """p50/p95 of a part's keys, and accuracy, from one bench_speed result file."""
    spec = PARTS[name]
    runs = [r for rs in result["results"].values() for r in rs]
    ok = f"{sum(1 for r in runs if r.get('ok', True))}/{len(runs)}"
    if "--launch" in spec["bench"]:
        return {"launch_ready_ms": stat([r.get("ready_ms") for r in runs]), "accuracy": f"{len(runs)}/{len(runs)}"}
    if "answer_ms" in spec["keys"]:
        return {**{k: stat([r.get(k) for r in runs]) for k in spec["keys"]}, "accuracy": ok}
    s = summarize(result, {"results": {"launch": []}})
    return {**{k: s["parts"].get(k) or s.get(k) for k in spec["keys"]}, "accuracy": s["success"]}


@contextlib.contextmanager
def ref_tree(ref: str):
    """A detached worktree of REF's dev commit under .scratch, removed after."""
    commit = resolve(ref)
    wt = ROOT / ".scratch" / f"ref-{ref}"
    if wt.exists():
        # Someone else's folder or worktree: never measure it, never remove it.
        raise SystemExit(f"{wt} already exists; remove it yourself and run again")
    git("worktree", "add", "--detach", str(wt), commit)
    try:
        head = subprocess.run(["git", "-C", str(wt), "rev-parse", "HEAD"], capture_output=True, text=True).stdout
        if head.strip() != commit:
            raise SystemExit(f"{wt} is at {head.strip()}, not {commit}")
        yield commit, wt
    finally:
        git("worktree", "remove", "--force", str(wt))  # the one this call just added


def record(ref: str, runs: int, port: int) -> Path:
    with ref_tree(ref) as (commit, wt):
        raw = measure(wt / "src", f"lat-{ref}", runs, port)
    RUNS.mkdir(parents=True, exist_ok=True)
    out = RUNS / f"{ref}.json"
    data = file_for(ref, commit, raw, runs)
    out.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    return out


def file_for(ref: str, commit: str, raw: dict, runs: int) -> dict:
    return {
        **LABEL,
        "ref": ref,
        "commit": commit,
        "command": f"python3 scripts/latency_bench.py --baseline {ref}",
        "bench_args": [*LOOP_ARGS, "--ttft-ms", str(TTFT_MS), "--decide-ms", str(DECIDE_MS), "--runs", str(runs)],
        "machine": raw["loop"]["machine"],
        "date": raw["loop"]["date"],
        "summary": summarize(raw["loop"], raw["launch"]),
        "raw": raw,
    }


def problems(data: dict, ref: str) -> list[str]:
    """Why a recorded baseline is not usable; empty when it is."""
    out = []
    for k, v in LABEL.items():
        if data.get(k) != v:
            out.append(f"{k} is {data.get(k)!r}, want {v!r}")
    if ref in RELEASES and data.get("commit") != RELEASES[ref]:
        out.append(f"commit {data.get('commit')} is not {ref}'s {RELEASES[ref]}")
    s = data.get("summary", {})
    for key in ("step_ms", "first_action_ms", "task_ms", "launch_ready_ms"):
        if not s.get(key, {}).get("p50"):
            out.append(f"no {key}")
    for name, t in s.get("tasks", {}).items():
        if t["runs"] < RUNS_PER_TASK:
            out.append(f"{name}: {t['runs']} runs, want {RUNS_PER_TASK}")
        if t["ok"] < t["runs"]:
            out.append(f"{name}: {t['ok']}/{t['runs']} succeeded")
    if len(s.get("tasks", {})) < 3:
        out.append("fewer than three loop tasks")
    return out


def load(ref: str) -> dict:
    p = RUNS / f"{ref}.json"
    if not p.exists():
        raise SystemExit(f"no baseline {p.relative_to(ROOT)}: run python3 scripts/latency_bench.py --baseline {ref}")
    return json.loads(p.read_text(encoding="utf-8"))


def fmt(v) -> str:
    return "-" if v is None else f"{v:.1f}" if abs(v) < 10 else f"{v:.0f}"


def table(base: dict, head: dict | None = None, names: tuple[str, str] = ("baseline", "this checkout")) -> str:
    rows = [("per step", "step_ms"), ("request to first action", "first_action_ms"), ("task", "task_ms")]
    rows += [(f"part: {k.removesuffix('_ms').replace('_', ' ')}", k) for k in base["summary"]["parts"]]
    rows += [("launch to ready", "launch_ready_ms")]

    def get(d, key):
        s = d["summary"]
        return s["parts"].get(key) if key in s["parts"] else s.get(key)

    head_cols = f" | {names[1]} p50 | p95" if head else ""
    lines = [f"| ms | {names[0]} p50 | p95{head_cols} |", "|---|---:|---:" + ("|---:|---:" if head else "") + "|"]
    for label, key in rows:
        b = get(base, key)
        cells = f"| {label} | {fmt(b['p50'])} | {fmt(b['p95'])}"
        if head:
            h = get(head, key)
            cells += f" | {fmt(h['p50'])} | {fmt(h['p95'])}"
        lines.append(cells + " |")
    lines.append(f"| hotkey to overlay | {HOTKEY['status']} | |" + (" | |" if head else ""))
    return "\n".join(lines)


def faster(base: dict, head: dict) -> list[str]:
    """What keeps `head` from passing the release gate against `base`; empty when it passes."""
    out = []
    for q in ("p50", "p95"):
        b, h = base["summary"]["step_ms"][q], head["summary"]["step_ms"][q]
        if h is None or b is None or not h < b:
            out.append(f"per step {q}: {fmt(h)} ms is not faster than {fmt(b)} ms")
    fa = head["summary"]["first_action_ms"]["p50"]
    if fa is None or not fa < FIRST_ACTION_TARGET_MS:
        out.append(f"request to first action p50: {fmt(fa)} ms, target under {FIRST_ACTION_TARGET_MS} ms")
    return out


def pooled(raws: list[dict]) -> dict:
    """One raw measure() result from several: every run of every round."""
    out: dict = {}
    for kind in ("loop", "launch"):
        results: dict = {}
        for r in raws:
            for task, runs in r[kind]["results"].items():
                results.setdefault(task, []).extend(runs)
        out[kind] = {**raws[0][kind], "results": results}
    return out


def alternate_verdict(data: dict) -> dict:
    """The --alternate gate: what faster() asks of the pooled runs, and the
    lead must be bigger than the noise. This checkout must have the lower
    step p50 in every round, or in all rounds but one, and its pooled step
    p50 lead must be larger than the spread (max minus min) of REF's own
    per-round step p50s. A lead smaller than that spread is what REF
    differs from itself by between rounds."""
    ref_rounds = [r["step_ms"]["p50"] for r in data["per_round"]["ref"]]
    head_rounds = [r["step_ms"]["p50"] for r in data["per_round"]["head"]]
    rounds = len(ref_rounds)
    wins = sum(1 for r, h in zip(ref_rounds, head_rounds) if r is not None and h is not None and h < r)
    b = data["pooled"]["ref"]["summary"]["step_ms"]["p50"]
    h = data["pooled"]["head"]["summary"]["step_ms"]["p50"]
    gap = None if b is None or h is None else b - h
    known = [r for r in ref_rounds if r is not None]
    spread = max(known) - min(known) if known else None
    gaps = faster(data["pooled"]["ref"], data["pooled"]["head"])
    if wins < rounds - 1:
        gaps.append(f"per step p50: this checkout is faster in {wins} of {rounds} rounds, want {rounds - 1} or more")
    if gap is None or spread is None or not gap > spread:
        gaps.append(
            f"per step p50: the pooled lead {fmt(gap)} ms is not larger than the spread "
            f"of {data['ref']}'s round p50s, {fmt(spread)} ms"
        )
    return {"gaps": gaps, "gap_ms": gap, "spread_ms": spread, "rounds_faster": wins, "rounds": rounds}


def alternate(ref: str, rounds: int, runs: int, port: int) -> dict:
    """REF and this checkout measured in turns in one session, ABBA order
    (REF first in even rounds, this checkout first in odd ones), so drift
    on the machine (load, heat, a backup starting) falls on both alike.
    Every round is kept; the verdict uses all runs of each side."""
    head_commit = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    sides: dict = {"ref": [], "head": []}
    order_log = []
    with ref_tree(ref) as (ref_commit, wt):
        srcs = {"ref": wt / "src", "head": ROOT / "src"}
        for i in range(rounds):
            order = ("ref", "head") if i % 2 == 0 else ("head", "ref")
            for side in order:
                print(f"round {i + 1}/{rounds}: {ref if side == 'ref' else 'this checkout'}", flush=True)
                raw = measure(srcs[side], f"alt-{side}-{i}", runs, port)
                sides[side].append(raw)
                order_log.append({"round": i + 1, "side": side, "date": raw["loop"]["date"]})
    base = file_for(ref, ref_commit, pooled(sides["ref"]), runs * rounds)
    head = file_for("HEAD", head_commit, pooled(sides["head"]), runs * rounds)
    head["dirty"] = dirty
    for d in (base, head):
        d.pop("raw")  # the rounds below hold every run
    return {
        **LABEL,
        "command": f"python3 scripts/latency_bench.py --compare {ref} --alternate {rounds} --runs {runs}",
        "ref": ref,
        "ref_commit": ref_commit,
        "head_commit": head_commit,
        "dirty": dirty,
        "rounds": rounds,
        "runs_per_round": runs,
        "order": order_log,
        "pooled": {"ref": base, "head": head},
        "per_round": {side: [summarize(r["loop"], r["launch"]) for r in sides[side]] for side in ("ref", "head")},
        "raw": sides,
    }


def parts_rows() -> dict:
    return json.loads(PARTS_FILE.read_text(encoding="utf-8")) if PARTS_FILE.exists() else {"parts": []}


def parts_problems(reg: dict) -> list[str]:
    out = []
    if not reg.get("parts"):
        out.append(f"no parts in {PARTS_FILE.relative_to(ROOT)}")
    for p in reg.get("parts", []):
        measured = [a for a in p.get("approaches", []) if a.get("p50_ms") is not None]
        if len(measured) < 2:
            out.append(f"{p['part']}: {len(measured)} approach(es) measured, want 2 or more")
        winner = str(p.get("winner") or "").strip()
        if not winner:
            out.append(f"{p['part']}: no winner yet")
        elif winner.lower().startswith("pending"):
            # A placeholder such as "pending VM run" is not a measured winner.
            out.append(f"{p['part']}: no winner yet (the winner says {winner!r})")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", metavar="REF", help="record (or with --check, check) the baseline of REF")
    mode.add_argument("--compare", metavar="REF", help="measure this checkout and compare it with REF's baseline")
    mode.add_argument("--parts", action="store_true", help="the per-part rows (benchmarks/latency/parts.json)")
    mode.add_argument("--part", choices=sorted(PARTS), help="run one part's isolated harness on this checkout")
    ap.add_argument("--check", action="store_true", help="exit 1 when the check fails, without measuring a baseline")
    ap.add_argument(
        "--runs",
        type=int,
        default=None,
        help=f"runs per task (default {RUNS_PER_TASK}; per round with --alternate: {RUNS_PER_TASK // 4})",
    )
    ap.add_argument(
        "--alternate",
        type=int,
        metavar="ROUNDS",
        help="with --compare: measure REF and this checkout in turns, ROUNDS times each, in one session "
        "(every round recorded under benchmarks/latency/)",
    )
    ap.add_argument("--port", type=int, default=8795)
    ap.add_argument(
        "--scenario",
        help="with --part answer-card: another bench_speed.py scenario (answer-long: a real-length answer)",
    )
    args = ap.parse_args()
    if args.alternate is not None and not args.compare:
        ap.error("--alternate goes with --compare REF")
    if args.alternate is not None and args.alternate < 2:
        ap.error("--alternate needs 2 rounds or more")
    if args.runs is None:
        args.runs = RUNS_PER_TASK // 4 if args.alternate else RUNS_PER_TASK

    if args.alternate:
        return compare_alternate(args)

    if args.part:
        spec = PARTS[args.part]
        print(f"part {args.part}: {spec['metric']}")
        if "bench" not in spec:
            print(f"no host harness: runs in {spec['where']}")
            return 2
        extra = spec["bench"] if "--launch" in spec["bench"] else [*spec["bench"], *TIMING]
        if args.scenario:
            if "--scenario" not in extra:
                ap.error(f"part {args.part} runs no single scenario")
            extra = list(extra)
            extra[extra.index("--scenario") + 1] = args.scenario
        result = bench(ROOT / "src", extra, f"part-{args.part}", args.runs, args.port)
        nums = part_numbers(args.part, result)
        print("Simulator run, stub model and decider at fixed waits: Freefall's own time, not model speed.")
        print(f"{result['machine']}, {result['date']}, {args.runs} runs")
        print("| number | p50 | p95 | n |\n|---|---:|---:|---:|")
        for k, v in nums.items():
            if k != "accuracy":
                print(
                    f"| {k} | {fmt(v['p50']) if v['p50'] is None or v['p50'] >= 10 else v['p50']} | "
                    f"{fmt(v['p95']) if v['p95'] is None or v['p95'] >= 10 else v['p95']} | {v['n']} |"
                )
        print(f"accuracy (fixed tasks that reached their goal): {nums['accuracy']}")
        return 0

    if args.parts:
        reg = parts_rows()
        print("| part | approaches | winner | command |\n|---|---|---|---|")
        for p in reg.get("parts", []):
            names = " ".join(f"({i}) {a['name']}" for i, a in enumerate(p.get("approaches", []), start=1))
            print(f"| {p['part']} | {names} | {p.get('winner') or '-'} | `{p.get('command', '')}` |")
        bad = parts_problems(reg)
        for b in bad:
            print(f"not yet: {b}")
        return 1 if args.check and bad else 0

    if args.baseline:
        if not args.check:
            out = record(args.baseline, args.runs, args.port)
            print(f"wrote {out.relative_to(ROOT)}")
        data = load(args.baseline)
        print(f"{args.baseline} = dev {data['commit']}; {data['machine']}, {data['date']}")
        print("Simulator run, stub model and decider at fixed waits: Freefall's own time, not model speed.")
        print(table(data))
        bad = problems(data, args.baseline)
        for b in bad:
            print(f"problem: {b}")
        if args.check:
            print("baseline check: " + ("FAIL" if bad else "PASS"))
        return 1 if bad else 0

    base = load(args.compare)
    bad = problems(base, args.compare)
    if bad:
        print("baseline not usable: " + "; ".join(bad))
        return 1
    commit = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    raw = measure(ROOT / "src", "lat-head", args.runs, args.port)
    head = file_for("HEAD", commit, raw, args.runs)
    head["dirty"] = dirty
    SCRATCH.mkdir(parents=True, exist_ok=True)
    (SCRATCH / "latency-head.json").write_text(json.dumps(head, indent=1) + "\n", encoding="utf-8")
    print(f"{args.compare} = dev {base['commit']}; this checkout = {commit}{' (with local changes)' if dirty else ''}")
    print("Simulator runs, stub model and decider at fixed waits: Freefall's own time, not model speed.")
    print(table(base, head, (args.compare, "this checkout")))
    gaps = faster(base, head)
    for g in gaps:
        print(f"not yet: {g}")
    print("compare check: " + ("FAIL" if gaps else "PASS"))
    return 1 if args.check and gaps else 0


def compare_alternate(args) -> int:
    data = alternate(args.compare, args.alternate, args.runs, args.port)
    verdict = alternate_verdict(data)
    data["verdict"] = {**verdict, "pass": not verdict["gaps"]}
    RUNS.mkdir(parents=True, exist_ok=True)
    out = RUNS / f"alternate-{args.compare}-{data['head_commit'][:12]}.json"
    out.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    base, head = data["pooled"]["ref"], data["pooled"]["head"]
    print(
        f"{args.compare} = dev {data['ref_commit']}; this checkout = {data['head_commit']}"
        + (" (with local changes)" if data["dirty"] else "")
    )
    print(f"{args.alternate} rounds of {args.runs} runs per task each, in turns (ABBA), one session")
    print("Simulator runs, stub model and decider at fixed waits: Freefall's own time, not model speed.")
    print(table(base, head, (args.compare, "this checkout")))
    print("| round | first | " + args.compare + " step p50 | this checkout step p50 |\n|---:|---|---:|---:|")
    for i in range(args.alternate):
        first = data["order"][2 * i]["side"]
        r, h = data["per_round"]["ref"][i]["step_ms"]["p50"], data["per_round"]["head"][i]["step_ms"]["p50"]
        print(f"| {i + 1} | {args.compare if first == 'ref' else 'this checkout'} | {fmt(r)} | {fmt(h)} |")
    print(f"recorded: {out.relative_to(ROOT)}")
    gaps = verdict["gaps"]
    for g in gaps:
        print(f"not yet: {g}")
    print(
        "compare check: "
        + ("FAIL" if gaps else "PASS")
        + f" (pooled step p50 lead {fmt(verdict['gap_ms'])} ms, spread of {args.compare}'s round p50s "
        + f"{fmt(verdict['spread_ms'])} ms, faster in {verdict['rounds_faster']} of {verdict['rounds']} rounds)"
    )
    return 1 if args.check and gaps else 0


if __name__ == "__main__":
    sys.exit(main())
