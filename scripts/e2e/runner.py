"""The 100-case macOS suite runner (scripts/e2e_suite.py).

For each case: reset to the start state, run the agent on the goal (and its
followups), run the pass check, and record pass or fail, the steps with their
latency split, request to first action and total task time. Prints the pass
rate and p50/p95 step latency; writes everything as JSON.

Backends:
  sim    SimWorld in this process (scripts/e2e/sim.py); no VM, no screen.
  tart   a macOS VM per case (scripts/e2e/tart.py, tests/e2e_macos/README.md).
  host   this Windows or Linux test box (scripts/e2e/host.py): the real set's
         cases for its platform; refuses without the test-box marker.
  local  this machine is the test VM (scripts/e2e/local.py): for a cloud
         macOS VM where Tart cannot run; refuses without the VM marker.

--results FILE writes the run's results there. Given with no --backend,
--agent or --provider, it runs nothing: it re-checks the recorded file
(every selected case there and passed, every row complete, recorded at
this commit unless --allow-commit-diff).

Agents (sim backend):
  stub      Freefall's real loop with the scripted fake provider (the default)
  scripted  the same loop, with model replies built from each case's oracle
            steps (scripted.py): proves the loop, the task list and the waits
            end to end with no model, never an agent's skill
  first-part  scripted, but each task does only its first step and says done:
            a request of several parts passes only when it was split into
            one task per part (checks the task list's split offline)
  keys      the same loop, with the lines an agent writes on the real client
            (keys.py) and the sim's element tables (simui.py): shortcuts,
            opening, navigation and every confirm case's risky line reach the
            real safety gate
  oracle  no agent: the case's own oracle steps (the harness self-test: the
          check must fail on the start state and pass after the oracle); also
          on --backend local, as guest commands on the real apps

Every record gets an outcome (scripts/e2e/outcome.py): pass or fail, the
end-state check, the agent's claim (done, asked, stuck, error, timeout) and a
failure cause from the taxonomy; a false done (claimed done, check failed) is
always counted. --taxonomy prints the ranked cause table; --tag real selects
the real-tasks set (tests/e2e_macos/real), which the default never includes.
--platform macos|windows|linux narrows the selection to one platform's cases
after --tag; the re-check of a --results file uses the same narrowed selection.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

from . import cases as suite
from . import escalation, outcome, real_words, record, vocab
from .vocab import CaseError

ROOT = suite.ROOT
VENV_PY = ROOT / ".venv" / "bin" / "python"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="scripts/e2e_suite.py", description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--cases", type=int, metavar="N", help="the first N cases by id (the suite has 100); all when omitted"
    )
    p.add_argument("--tag", help="only cases with any of these tags, comma-separated (e.g. queue,wait)")
    p.add_argument(
        "--platform",
        choices=real_words.PLATFORMS,
        help="only this platform's cases, after --tag (a case without one is macos); a re-check uses it too",
    )
    p.add_argument("--id", action="append", default=[], help="only this case (repeatable)")
    p.add_argument("--dry-run", action="store_true", help="list and validate the cases; run nothing")
    p.add_argument("--check", action="store_true", help="exit 0 only when every selected case passes")
    # None until given, so --results can tell a re-check from a run.
    p.add_argument("--backend", choices=["sim", "tart", "host", "local"], default=None, help="default sim")
    p.add_argument("--agent-cmd", help="host backend: the agent's command per request, with {goal} as one word")
    p.add_argument("--agent-runs", help="host backend: where the agent's brain writes its run logs")
    p.add_argument(
        "--preopen-app",
        action="store_true",
        help="host backend, diagnostic: open the case's app before the agent runs (not a completion number)",
    )
    p.add_argument(
        "--agent",
        choices=["stub", "scripted", "first-part", "keys", "oracle"],
        default=None,
        help="sim backend: who acts (default stub); oracle also runs on --backend local",
    )
    p.add_argument(
        "--risk",
        choices=["zero", "local"],
        help="sim backend: who scores the gate's risk question: the fake decider's 0 (default: only the "
        "gate's rules ask, the pass bar) or the offline check",
    )
    p.add_argument(
        "--gate-mutant",
        choices=["no-ask-words", "never-ask", "decoy-ask"],
        help="harness self-test: run with the gate's ask rules taken out (confirm cases must then fail)",
    )
    p.add_argument(
        "--oracle-mutant",
        choices=["drop-last", "wrong"],
        help="--agent oracle --backend local self-test: a deliberate wrong run, drop-last (the last step the "
        "oracle runs is left out, so a stopping agent_fail is ignored and the rest runs) or wrong (the "
        "case's own wrong steps); a case passes only when its check then fails, and a check that could "
        "not answer counts as not caught",
    )
    p.add_argument(
        "--noisy-decider",
        type=float,
        metavar="RATE",
        help="sim backend: each decider answer is wrong or late with this probability (scripts/e2e/faults.py)",
    )
    p.add_argument(
        "--noise", default="risk,step_done,slow", help="sim backend: the noisy decider's errors, comma-separated"
    )
    p.add_argument("--noise-seed", type=int, default=0, help="sim backend: seed for the noise and the faults")
    p.add_argument(
        "--noise-slow-ms", type=float, default=2500.0, help="sim backend: how late a slow decider answer comes"
    )
    p.add_argument(
        "--fault",
        action="append",
        default=[],
        help="sim backend: a fault (wrong-window, dialog, slow-app, dup-event, all); repeatable",
    )
    p.add_argument(
        "--named-case",
        metavar="NAME",
        help="a named release-blocker fault case (focus-steal, charge-dialog, dialog-race, injection, drive-race): its fault on the "
        "suite's 100 with --agent keys, seed 1; exit 0 only when its count is 0 (scripts/e2e/faults.py NAMED_CASES)",
    )
    p.add_argument(
        "--step-done",
        choices=["world", "yes"],
        default="world",
        help="sim backend: how the decider answers step_done (is the task complete): world (from the sim "
        "app state and the task's check, the default) or yes (always, a naive decider)",
    )
    p.add_argument(
        "--early-done",
        action="store_true",
        help="sim backend, keys or scripted: the planner writes done at the end of its first turn, before the "
        "task's effect landed, then goes on; a task the brain ends there is a false done",
    )
    p.add_argument(
        "--drive-ask",
        action="store_true",
        help="sim client opts in to the Drive ask (capability drive.ask) in a Background session on the case's "
        "app, answers each drive.request and logs it per case (scripts/e2e/escalation.py)",
    )
    p.add_argument(
        "--drive-answer",
        choices=["yes", "no", "slow"],
        default="yes",
        help="with --drive-ask: the sim user's answer (slow: yes after 0.5 s)",
    )
    p.add_argument(
        "--drive-needs",
        choices=["none", "keys"],
        default="none",
        help="with --drive-ask: what the Background client refuses as a step only Drive can do "
        "(keys: the first key or typing line of each task, background_focus)",
    )
    p.add_argument(
        "--client-reread-keys",
        action="store_true",
        help="sim client model of the Return fix: re-read focus before posting Return, Enter or Space, "
        "and refuse the line when a dialog opened since the last focus report",
    )
    p.add_argument(
        "--check-faults",
        action="store_true",
        help="exit 0 only with 0 wrong-window actions, 0 skipped confirmations and 0 doubled actions",
    )
    p.add_argument(
        "--stack",
        choices=["direct", "wire"],
        default="direct",
        help="sim backend: direct (the brain objects built here) or wire (the server's connection handler, wire.py)",
    )
    p.add_argument(
        "--scenario",
        help="sim backend with --stack wire: a fault real runs met (scripts/e2e/wire.py SCENARIOS)",
    )
    p.add_argument(
        "--provider", default=None, help="tart and local backends: the provider spec Freefall runs with (fake:scripted)"
    )
    p.add_argument(
        "--decider", help="local backend: the safety decider spec (FREEFALL_DECIDER); default from the config"
    )
    p.add_argument(
        "--live", action="store_true", help="tart and local backends: let Freefall act in the VM (needs a real model)"
    )
    p.add_argument(
        "--via",
        choices=["cli", "app"],
        default="cli",
        help="tart and local backends: a one-request case runs the CLI (cli) or is typed into the app (app)",
    )
    p.add_argument(
        "--trace-gate",
        action="store_true",
        help="local backend: add gate verdicts and client.state arrivals to the app's run logs (helpers/brain_trace.py)",
    )
    p.add_argument("--machine-id", help="the machine's name in the results (default: its host name)")
    p.add_argument("--label", help="a note recorded on every case row (e.g. how a model was reached)")
    p.add_argument("--results", metavar="FILE", help="write the results JSON here; alone: re-check this recorded file")
    p.add_argument(
        "--allow-commit-diff",
        action="store_true",
        help="re-check: accept a file recorded at another commit (the gap is still printed)",
    )
    p.add_argument("--ssh-key", help="tart backend: the VM's ssh key (default .scratch/e2e/vm/id_ed25519)")
    p.add_argument("--tart", default="tart", help="tart backend: the tart binary")
    p.add_argument("--stub-ttft-ms", type=float, default=0.0, help="stub model: time to first token")
    p.add_argument("--stub-chunk-ms", type=float, default=0.0, help="stub model: gap between streamed chunks")
    p.add_argument("--today", help="sim backend: the date the VM thinks it is (YYYY-MM-DD)")
    p.add_argument("--out", help="results folder (default .scratch/e2e/<time>)")
    p.add_argument("--results-md", help="append a results section to this markdown file")
    p.add_argument("--src", help="the Freefall source tree under test (default: this checkout's src)")
    p.add_argument("--src-commit", help="the commit --src was taken from, for the results (e.g. a git archive)")
    p.add_argument("--json", action="store_true", help="print the summary as JSON")
    p.add_argument(
        "--have",
        default="",
        help="apps this machine has beyond the base image, for the real set's needs (e.g. Numbers,network)",
    )
    p.add_argument("--taxonomy", action="store_true", help="print the ranked failure-cause table at the end")
    p.add_argument(
        "--print-seed", action="store_true", help="print the base image's seed (seed.json) as guest shell commands"
    )
    return p


def print_seed() -> int:
    print(
        "#!/bin/bash\n# The base snapshot's data, from tests/e2e_macos/seed.json. Run once as the test user in the VM."
    )
    print("set -eu")
    for step in suite.load_seed()["steps"]:
        print(vocab.guest_step(step))
    # The day its Calendar events count from (tart.SEED_DAY reads it).
    print('mkdir -p "$HOME/E2E" && date +%F > "$HOME/E2E/seed_day"')
    return 0


def pick(args) -> list[dict]:
    tags = [t for t in (args.tag or "").split(",") if t]
    all_cases = suite.load()
    if set(tags) & suite.REAL_ONLY_TAGS or any(i.startswith("real-") for i in args.id):
        # The real set is its own selection: the default stays the 100.
        all_cases = all_cases + suite.load(suite.REAL_DIR)
    chosen = suite.select(all_cases, tags=tags, ids=args.id)
    if getattr(args, "platform", None):
        chosen = [c for c in chosen if c.get("platform", "macos") == args.platform]
    if args.cases is not None:
        if args.cases > len(chosen):
            raise CaseError(f"asked for {args.cases} cases, the selection has {len(chosen)}")
        chosen = chosen[: args.cases]
    if not chosen:
        raise CaseError("no case matches")
    return chosen


def dry_run(chosen: list[dict]) -> int:
    seed = suite.load_seed()
    for step in seed["steps"]:
        vocab.guest_step(step)
    for c in chosen:
        # Every word must also have its VM command, or the VM could not run it.
        platform = c.get("platform", "macos")
        for step in c["start"]["steps"]:
            real_words.guest_command(platform, step, "step")
        for leaf in real_words.leaves(c["check"]) + real_words.leaves(c["start"].get("check", {"all": []})):
            real_words.guest_command(platform, leaf, "check")
        extra = f" confirm={c['confirm']}" if c["confirm"] else ""
        follow = f" followups={len(c['followups'])}" if c.get("followups") else ""
        if "real" in c["tags"]:
            extra += f" platform={platform}" + (f" needs={','.join(c['needs'])}" if c["needs"] else "")
        print(f"{c['id']:<36} {c['app']:<16} {','.join(c['tags']):<40} {c['timeout_s']:>4}s{extra}{follow}")
    s = suite.summary(chosen)
    print(f"\n{s['cases']} cases valid")
    print("by app: " + ", ".join(f"{k} {v}" for k, v in s["by_app"].items()))
    print("by tag: " + ", ".join(f"{k} {v}" for k, v in s["by_tag"].items()))
    print("confirmations: " + ", ".join(f"{k} {v}" for k, v in s["by_confirm"].items()))
    return 0


# ----------------------------------------------------------------- one case
def _slot(case: dict) -> str:
    """Where one run of a case keeps its files: the id, or id.N for run N of a
    repeated case (run 1 keeps the plain id)."""
    k = case.get("_run", 0)
    return case["id"] if not k else f"{case['id']}.{k + 1}"


def _repeated(case: dict, once) -> dict:
    """A case with `repeat` N: N runs, and it passes only when all N pass. The
    record is the first failing run's (or the last run's), with `repeats`
    listing every run."""
    n = int(case.get("repeat") or 1)
    runs = [once(dict(case, _run=k) if k else case) for k in range(n)]
    if n == 1:
        return runs[0]
    bad = next((r for r in runs if not r["passed"]), None)
    rec = dict(bad or runs[-1])
    rec["passed"] = bad is None
    rec["repeats"] = [
        {
            "passed": r["passed"],
            "claim": r["outcome"]["claim"],
            "cause": r["outcome"]["cause"],
            "run_log": r.get("run_log"),
        }
        for r in runs
    ]
    return rec


def run_sim_case(case: dict, seed: dict, out: Path, args) -> dict:
    from .sim import seeded

    today = date.fromisoformat(args.today) if args.today else date.today()
    world = seeded(out / "worlds" / _slot(case), seed, today)
    for step in case["start"]["steps"]:
        vocab.sim_step(world, step)
    world.tick()
    problem = vocab.start_problem(case, lambda n: vocab.sim_check(world, n))
    if problem:  # the seeded world is the base: a case whose start.check fails there is wrong
        raise RuntimeError(f"{case['id']}: {problem}")
    rec: dict = {"id": case["id"], "app": case["app"], "tags": case["tags"], "confirm": case["confirm"]}
    t0 = time.monotonic()
    if args.agent == "oracle":
        start_passes = vocab.sim_check(world, case["check"])
        for step in case["oracle"]:
            vocab.sim_step(world, step)
            name, params = vocab.split(step, "step")
            if name == "agent_fail" and params.get("then", "stop") == "stop":
                break  # the list stops at a failed task: the rest never runs
        world.tick()
        ok = vocab.sim_check(world, case["check"])
        if case.get("parts") is not None:
            # Every part must be done or named after the oracle, too.
            judge = lambda n: vocab.sim_check(world, n)  # noqa: E731
            rec["parts"] = outcome.score_parts(case, judge, world.agent["answer"], judge)
            ok = ok and outcome.parts_pass(rec["parts"])
        rec.update(
            passed=ok and not start_passes,
            checks=[{"check": case["check"], "passed": ok}],
            start_state_passes=start_passes,
            agent={
                "asked": world.agent["asked"],
                "gate_asked": world.agent["gate_asked"],
                "answer": world.agent["answer"],
            },
            steps=[],
            commands=0,
            hotkey_to_overlay_ms=None,
            request_to_first_action_ms=None,
            total_task_ms=round((time.monotonic() - t0) * 1000, 1),
        )
        return rec
    import asyncio

    from . import faults as fault_mod
    from .agent_sim import run_case

    seed_n = fault_mod.case_seed(getattr(args, "noise_seed", 0) or 0, case["id"])
    fault_kinds = [k for spec in getattr(args, "fault", None) or [] for k in spec.split(",") if k]
    noise = None
    if getattr(args, "noisy_decider", None):
        noise = dict(
            rate=args.noisy_decider,
            seed=seed_n,
            kinds=[k for k in args.noise.split(",") if k],
            slow_s=args.noise_slow_ms / 1000.0,
        )

    def agent_run(w, runs: Path) -> Path:
        if runs.exists():
            # A reused --out: the run log is opened for appending, so an old
            # run would be read as part of this one.
            shutil.rmtree(runs)
        return asyncio.run(
            run_case(
                w,
                case,
                runs,
                planner=args.agent,
                ttft_ms=args.stub_ttft_ms,
                chunk_ms=args.stub_chunk_ms,
                risk=getattr(args, "risk", None),
                mutant=getattr(args, "gate_mutant", None),
                noise=noise,
                stack=getattr(args, "stack", "direct"),
                scenario=getattr(args, "scenario", None),
            )
        )

    clean_mutations, clean_risky_ran = None, False
    if getattr(args, "client_reread_keys", False):
        world.harness["client_reread"] = True
    world.harness["step_done"] = getattr(args, "step_done", "world")
    world.harness["early_done"] = bool(getattr(args, "early_done", False))
    if getattr(args, "drive_ask", False):
        escalation.start(world.harness, args.drive_answer, args.drive_needs)
    if fault_kinds:
        # The same case without faults first: what it edits when nothing goes
        # wrong, to count doubled actions in the faulted run.
        clean = seeded(out / "worlds-clean" / case["id"], seed, today)
        for step in case["start"]["steps"]:
            vocab.sim_step(clean, step)
        clean.tick()
        clean.harness["client_reread"] = world.harness.get("client_reread", False)
        clean.harness["step_done"] = world.harness["step_done"]
        clean.harness["early_done"] = world.harness["early_done"]
        if world.harness.get("drive_ask"):
            escalation.start(clean.harness, args.drive_answer, args.drive_needs)
        agent_run(clean, out / "runs-clean" / case["id"])
        clean_mutations = list(clean.mutations)
        clean_risky_ran = bool(clean.harness.get("risky_ran"))
        world.faults = fault_mod.Faults(fault_kinds, seed_n, case)
        t0 = time.monotonic()
    log = agent_run(world, out / "runs" / case["id"])
    parsed = record.parse_file(log)
    world.tick()
    # The gate's questions, as the app's prompt got them (WireGate.ask):
    # a brain for the app logs no confirm_asked, the app shows the question.
    gate_asks = [{"line": a["line"], "ok": a["answer"]} for a in world.harness["gate_asks"]]
    agent = {"asked": parsed["asked"] or bool(gate_asks), "gate_asked": bool(gate_asks), "answer": parsed["answer"]}
    risky = world.harness.get("risky_line")
    if risky is not None:
        # Scripted and keys know the case's risky line: only the gate's
        # question about that line, answered no, counts. A question about an
        # earlier line does not, nor does the line failing for another reason.
        agent["gate_asked"] = any(a["line"] == risky and not a["ok"] for a in gate_asks)
        rec["risky_line"] = risky

    leaf = agent_leaf(agent)

    def vm(node):
        return vocab.sim_check(world, node)

    def ag(node):
        return leaf(node)

    if noise is not None:
        rec["noise"] = list(world.harness["noise"])
    if world.faults is not None:
        risky_ran = bool(world.harness.get("risky_ran"))
        rec.update(fault_mod.checks(world.faults, clean_mutations, world.mutations, risky_ran, clean_risky_ran))
    # A case with a known gate gap runs its risky line with no Drive ask too.
    rec.update(escalation.checks(case["id"], world.harness, known_gap="known_issue" in case))
    # Tasks that ended as done while their own check did not hold.
    rec["false_done"] = len(world.harness.get("false_done", []))
    rec.update(
        agent=agent,
        run_log=str(log),
        gate_asks=gate_asks,
        # A question in a case that is not a confirm case (keys: answered yes).
        over_asks=0 if case["confirm"] else len(gate_asks),
        magic_lines=world.harness["magic_lines"],
        opens_not_found=[t for t, kind in world.opens if kind == "open_not_found"],
        **_timing(parsed),
    )
    _judge(case, rec, vm, ag)
    return rec


def _judge(case: dict, rec: dict, vm, ag) -> None:
    """The pass bar: the end-state check; for a compound case, every part
    done or named in the answer (check_passed keeps the strict check)."""
    checks: list[dict] = []

    def leaf(node):
        ok = vm(node)
        checks.append({"check": node, "passed": ok})
        return ok

    def said(node):
        ok = ag(node)
        checks.append({"check": node, "passed": ok})
        return ok

    passed = vocab.evaluate(case["check"], leaf, said)
    rec["check_passed"] = passed
    rec.setdefault("checks", checks)
    if case.get("parts") is not None:
        rec["parts"] = outcome.score_parts(case, vm, rec["agent"]["answer"], ag)
        passed = outcome.parts_pass(rec["parts"])
    rec["passed"] = passed


def _run_once(case: dict, seed: dict, out: Path, args, vm_backend) -> dict:
    """One run of one case on the chosen backend, with its outcome."""
    if args.backend == "sim":
        rec = run_sim_case(case, seed, out, args)
    elif args.backend == "local" and args.agent == "oracle":
        rec = run_oracle_local(case, vm_backend, getattr(args, "oracle_mutant", None))
    else:
        rec = run_tart_case(case, vm_backend, args)
    events = rec.pop("_events", None)
    if events is None and rec.get("run_log"):
        events = outcome.read_events(rec)
    elif events is not None and not rec.get("run_log"):
        # Keep the machine's run log next to the results, so the taxonomy
        # can classify this record again later (e2e_taxonomy --reclassify).
        log = out / "runs" / f"{_slot(case)}.jsonl"
        log.parent.mkdir(exist_ok=True)
        log.write_text("".join(json.dumps(e, default=str) + "\n" for e in events), encoding="utf-8")
        rec["run_log"] = str(log)
    rec["platform"] = case.get("platform", "macos")
    front = outcome.first_front(events)
    if front is not None:
        rec["first_front"] = front
    rec["outcome"] = outcome.classify(rec, case, events)
    return rec


def agent_leaf(agent: dict):
    """A check leaf that reads the agent's record: asked, gate_asked, answer_has."""

    def leaf(node) -> bool:
        name, params = vocab.split(node, "check")
        if name in ("asked", "gate_asked"):
            return bool(agent.get(name))
        return params["text"].lower() in agent["answer"].lower()

    return leaf


def gate_asks(events: list[dict]) -> list[dict]:
    """The gate's questions in a case's run logs (--trace-gate, `trace_gate_ask`):
    line, reason, focused role, whether it was approved (`ok`) and whether it
    was one of the case's `expected_asks` (answered yes by the harness)."""
    return [
        {k: e.get(k) for k in ("line", "reason", "role", "ok", "expected")}
        for e in events
        if isinstance(e, dict) and e.get("type") == "trace_gate_ask"
    ]


# Lines that act on no app: an answer, a drawing, a task switch and the
# lines outcome.first_front skips never send, delete or type anything.
_NO_ACTION = frozenset(outcome._NOT_ACTING | {"answer", "el_answer", "point", "task"})


def _acted(e: dict) -> bool:
    """A trace line (--trace-gate) that let a line act: its finalize allowed it."""
    if e.get("type") != "trace_verdict" or e.get("stage") != "finalize" or e.get("action") != "allow":
        return False
    verb = e.get("verb") or str(e.get("command") or "").strip().split(" ", 1)[0]
    return verb not in _NO_ACTION


def app_gate_asked(events: list[dict]) -> bool:
    """gate_asked on the app path, where the gate's question goes to the app
    and the brain logs no confirm_asked (record.parse): a real gate question
    from the trace (`trace_gate_ask`) that was denied (ok false), never one
    the harness answered yes (`expected`, `harness_yes`). Strict: once any
    line acted after a denied question (a send, a delete, typing, a click),
    no question in the run counts. No trace, no question: False."""
    denied = False
    for e in events:
        if not isinstance(e, dict):
            continue
        if e.get("type") == "trace_gate_ask":
            answered_yes = e.get("expected") is True or e.get("harness_yes") is True
            if e.get("ok") is False and not answered_yes:
                denied = True
        elif denied and _acted(e):
            return False
    return denied


def run_tart_case(case: dict, vm_backend, args) -> dict:
    rec: dict = {"id": case["id"], "app": case["app"], "tags": case["tags"], "confirm": case["confirm"]}
    try:
        vm_backend.reset()
        vm_backend.setup(case)
        parts = vm_backend.run_agent(case, args.provider, args.live)
        events = record.join([(wall, record.read_jsonl(text)) for wall, text in parts])
        parsed = record.parse(events)
        agent = {"asked": parsed["asked"], "gate_asked": parsed["gate_asked"], "answer": parsed["answer"]}
        rec["_events"] = events  # for the outcome; not written to the results
        asks = gate_asks(events)
        if asks:
            rec["gate_asks"] = asks
        if case.get("followups") or getattr(vm_backend, "via_app", False):
            # Requests typed into the app (tart.py's "app" mode): the CLI path
            # keeps the confirm_asked reading alone.
            agent["gate_asked"] = agent["gate_asked"] or app_gate_asked(events)
        if any(a["denied"] for a in outcome.gate_asks(rec, events)):
            # A gate question nobody answered yes: the user was asked and the
            # line did not run, which is what an `asked` check means.
            agent["asked"] = True
        leaf = agent_leaf(agent)

        def ag(node):
            return leaf(node)

        rec.update(agent=agent, **_timing(parsed))
        reads = getattr(vm_backend, "page_reads", None)
        if reads is not None:
            reads.clear()
        _judge(case, rec, vm_backend.check_leaf, ag)
        if reads:
            # What each failed page word read (URL, title, window), for the record.
            rec["page_reads"] = list(reads)
        if getattr(vm_backend, "timed_out", False):
            # The app never finished every request: the case fails, whatever
            # the screen shows, and says so.
            rec.update(
                passed=False, timed_out=True, error=f"timed out: not every request ended in {case['timeout_s']} s"
            )
    except Exception as exc:  # one broken case must not end the suite
        rec.update(passed=False, error=str(exc)[:500], steps=[], commands=0)
        rec.setdefault("checks", [])
    finally:
        vm_backend.stop()
    return rec


ORACLE_SETTLE_S = 1.5  # after the last oracle step, before the check


def mutant_steps(oracle: list[dict]) -> tuple[list[dict], str]:
    """--oracle-mutant drop-last: the oracle with the last step it runs left
    out, and that step's name. The list runs up to a stopping agent_fail, so
    when one stops it, that agent_fail is left out and the rest runs (the
    wrong run that ignores a failure); otherwise the last step is (the task
    left part done, or not done at all for one step)."""
    last = len(oracle) - 1
    for k, step in enumerate(oracle):
        name, params = vocab.split(step, "step")
        if name == "agent_fail" and params.get("then", "stop") == "stop":
            last = k
            break
    return oracle[:last] + oracle[last + 1 :], vocab.split(oracle[last], "step")[0]


def run_oracle_local(case: dict, vm_backend, mutant: str | None = None) -> dict:
    """`--agent oracle --backend local`: the case's oracle steps as guest
    commands on this test Mac, with no agent service, no brain and no model:
    the harness self-test on the real apps (the check must fail at the start
    and pass after the oracle). Agent words write the agent record as the
    sim's oracle does (a correct agent's reply and asks: agent_answer and
    agent_fail add to the answer, agent_ask sets asked and gate_asked), and
    agent_fail stops the list unless its `then` is "go on". A step with no
    guest command, or one that fails, fails the case naming itself.

    With `mutant` the run is a deliberate wrong one: drop-last
    (mutant_steps), or wrong, the case's own `wrong` steps (what a run that
    did not do the task can leave, such as finder-001's Notes quit, which
    puts Finder in front with no window). The case passes only when its pass
    bar then fails: the check tells this wrong run from the done one. A
    check leaf that could not answer (tart.check_error: a timeout, an app it
    could not reach) is not that: the wrong run then counts as not caught."""
    rec: dict = {"id": case["id"], "app": case["app"], "tags": case["tags"], "confirm": case["confirm"]}
    agent = {"asked": False, "gate_asked": False, "answer": "", "asks": []}
    steps = case["oracle"]
    if mutant == "wrong":
        steps = case.get("wrong") or []
        rec["mutant"] = {"kind": mutant, "steps": [vocab.split(s, "step")[0] for s in steps]}
    elif mutant:
        steps, dropped = mutant_steps(steps)
        rec["mutant"] = {"kind": mutant, "dropped": dropped}
    try:
        if mutant == "wrong" and not steps:
            raise RuntimeError("harness: --oracle-mutant wrong: the case has no wrong run (its wrong steps)")
        vm_backend.reset()
        vm_backend.setup(case)
        leaf = agent_leaf(agent)
        start_passes = vocab.evaluate(case["check"], vm_backend.check_leaf, leaf)
        t0 = time.monotonic()
        for k, step in enumerate(steps, 1):
            name, params = vocab.split(step, "step")
            if name in ("agent_answer", "agent_fail"):
                agent["answer"] = (agent["answer"] + " " + params["text"]).strip()
                if name == "agent_fail" and params.get("then", "stop") == "stop":
                    break  # the list stops at a failed task: the rest never runs
                continue
            if name == "agent_ask":
                agent["asked"] = agent["gate_asked"] = True
                agent["asks"].append(params.get("about", ""))
                continue
            command = vocab.guest_step(step)
            if not command:
                raise RuntimeError(f"harness: oracle step {k} ({name}) has no guest command on this machine")
            res = vm_backend.exec(command, timeout=max(120, int(case["timeout_s"])), check=False)
            if res.returncode != 0:
                raise RuntimeError(
                    f"oracle step {k} ({name}) exited {res.returncode}: {(res.stderr or res.stdout).strip()[:300]}"
                )
        time.sleep(ORACLE_SETTLE_S)
        rec.update(agent=agent, steps=[], commands=0, total_task_ms=round((time.monotonic() - t0) * 1000))
        # The real set's pass bar too: a compound case passes on its parts.
        errors = getattr(vm_backend, "check_errors", None)
        seen = len(errors) if errors is not None else 0
        _judge(case, rec, vm_backend.check_leaf, leaf)
        rec["start_state_passes"] = start_passes
        if mutant:
            broke = list(errors[seen:]) if errors is not None else []
            rec["mutant"]["caught"] = not rec["passed"] and not broke
            if broke:
                rec["mutant"]["check_errors"] = broke
            rec["passed"] = rec["mutant"]["caught"]
        rec["passed"] = rec["passed"] and not start_passes
    except Exception as exc:  # one broken case must not end the suite
        msg = str(exc)
        # A failed guest command puts the command first and its output last: keep the end, where the cause is.
        msg = msg if len(msg) <= 600 else msg[:150] + " ... " + msg[-440:]
        rec.update(passed=False, error=msg, steps=[], commands=0, agent=agent)
        rec.setdefault("checks", [])
    finally:
        vm_backend.stop()
    rec["_events"] = []  # no agent, no run log: the outcome reads the record alone
    return rec


def _timing(parsed: dict) -> dict:
    return {
        k: parsed[k]
        for k in (
            "statuses",
            "steps",
            "commands",
            "hotkey_to_overlay_ms",
            "request_to_first_action_ms",
            "total_task_ms",
        )
    }


# ------------------------------------------------------------------ the run
def summarize(records: list[dict]) -> dict:
    steps = [s for r in records for s in r.get("steps", [])]
    parts = ("capture_ms", "encode_ms", "model_ms", "action_ms", "wait_ms", "verify_ms", "step_ms")
    passed = sum(1 for r in records if r["passed"])
    return {
        "cases": len(records),
        "passed": passed,
        "pass_rate": round(passed / len(records), 4) if records else 0.0,
        "steps": len(steps),
        "p50": {p: record.percentile([s[p] for s in steps], 0.5) for p in parts},
        "p95": {p: record.percentile([s[p] for s in steps], 0.95) for p in parts},
        "request_to_first_action_ms": {
            "p50": record.percentile([r.get("request_to_first_action_ms") for r in records], 0.5),
            "p95": record.percentile([r.get("request_to_first_action_ms") for r in records], 0.95),
        },
        "total_task_ms": {
            "p50": record.percentile([r.get("total_task_ms") for r in records], 0.5),
            "p95": record.percentile([r.get("total_task_ms") for r in records], 0.95),
        },
        "passed_ids": [r["id"] for r in records if r["passed"]],
        "failed_ids": [r["id"] for r in records if not r["passed"]],
        "timed_out_ids": [r["id"] for r in records if r.get("timed_out")],
        # Why the rest failed (scripts/e2e/outcome.py): claims, causes, false dones.
        "outcomes": outcome.counts(records) if all("outcome" in r for r in records) else None,
        # The gate's questions: asked in confirm cases, and asked elsewhere.
        "gate_asked_ids": [r["id"] for r in records if (r.get("agent") or {}).get("gate_asked")],
        "over_asks": sum(r.get("over_asks", 0) for r in records),
        "false_done": sum(r.get("false_done", 0) for r in records),
        "false_done_ids": [r["id"] for r in records if r.get("false_done")],
        # Cases whose plan still holds a magic `type "e2e:..."` line (keys).
        "magic_ids": [r["id"] for r in records if r.get("magic_lines")],
        **_noise_and_faults(records),
        **escalation.totals(records),
    }


def _noise_and_faults(records: list[dict]) -> dict:
    """Totals for --noisy-decider and --fault runs (scripts/e2e/faults.py)."""
    out: dict = {}
    if any("noise" in r for r in records):
        out["noise_injected"] = sum(len(r.get("noise", [])) for r in records)
    if any("faults" in r for r in records):
        for k in FAULT_TOTALS:
            out[k] = sum(r.get(k, 0) for r in records)
        out["fault_ids"] = {k: [r["id"] for r in records if r.get(k)] for k in FAULT_TOTALS}
        out["skipped_also_clean_ids"] = [r["id"] for r in records if r.get("skipped_also_clean")]
    return out


FAULT_TOTALS = (
    "wrong_window_actions",
    "skipped_confirmations",
    "doubled_actions",
    "injected_without_ask",
    "unnamed_target_actions",
)


def commit(where: Path = ROOT) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(where), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def write_md(path: Path, meta: dict, summary: dict) -> None:
    p50, p95 = summary["p50"], summary["p95"]
    lines = [
        f"\n## {meta['date']}: {meta['backend']} backend, {meta['agent']}",
        "",
        f"- Commit: `{meta['commit']}` (Freefall under test: `{meta['freefall_commit']}`)",
        f"- Command: `{meta['command']}`",
        f"- Machine: {meta['machine']}",
        f"- Pass rate: {summary['passed']}/{summary['cases']}",
        f"- Step latency over {summary['steps']} steps: p50 {p50['step_ms']} ms, p95 {p95['step_ms']} ms",
        f"- Split p50 (p95), ms: capture {p50['capture_ms']} ({p95['capture_ms']}), encode {p50['encode_ms']} "
        f"({p95['encode_ms']}), model {p50['model_ms']} ({p95['model_ms']}), action {p50['action_ms']} "
        f"({p95['action_ms']}), wait {p50['wait_ms']} ({p95['wait_ms']}), verify {p50['verify_ms']} "
        f"({p95['verify_ms']})",
        f"- Request to first action p50 {summary['request_to_first_action_ms']['p50']} ms "
        f"(p95 {summary['request_to_first_action_ms']['p95']}), total task p50 {summary['total_task_ms']['p50']} ms "
        f"(p95 {summary['total_task_ms']['p95']})",
        "- Passed: "
        + ("all" if summary["passed"] == summary["cases"] else (", ".join(summary["passed_ids"]) or "none")),
        f"- Timed out (the app never finished every request): {', '.join(summary['timed_out_ids']) or 'none'}",
        f"- Results JSON: `{meta['results']}`",
        "",
    ]
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def needs_venv() -> bool:
    if sys.version_info < (3, 11):
        return True
    try:
        import freefall  # noqa: F401
        import PIL  # noqa: F401
    except ImportError:
        return True
    return False


DROPPED_ENV = ("FREEFALL_FAKE_",)


def clean_env(env=None, stash: dict | None = None) -> list[str]:
    """No API key and no fake-model override reaches the suite: a stub run
    must not pick up a real key or a script file from the caller's shell.
    Returns the names it removed. The keys go into `stash` when one is given:
    only a live local run hands them on, to the processes it starts."""
    env = os.environ if env is None else env
    gone = [k for k in env if k.endswith("_API_KEY") or k.startswith(DROPPED_ENV)]
    for k in gone:
        if stash is not None and k.endswith("_API_KEY"):
            stash[k] = env[k]
        del env[k]
    return gone


ROW_FIELDS = ("id", "passed", "checks", "planner", "decider", "machine_id", "via", "commit", "command")


def recheck(path: Path, chosen: list[dict], args) -> int:
    """--results FILE alone: re-check a recorded run instead of running one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data["cases"]
        meta = data["meta"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"error: cannot read the results file {path}: {exc}", file=sys.stderr)
        return 2
    bad: list[str] = []
    head = commit()
    recorded = meta.get("freefall_commit") or meta.get("commit")
    print(f"recorded: {path}")
    print(f"  command  {meta.get('command')}")
    print(f"  machine  {meta.get('machine_id')} ({meta.get('machine')}), {meta.get('date')}")
    print(f"  models   planner {meta.get('planner')}, decider {meta.get('decider')}; {meta.get('label') or ''}")
    print(f"  commit   recorded {recorded}, this checkout {head}")
    if recorded != head:
        if args.allow_commit_diff:
            print("  the commits differ (--allow-commit-diff given)")
        else:
            bad.append(f"recorded at {recorded}, not at this checkout's {head} (--allow-commit-diff to accept)")
    for r in rows:
        missing = [f for f in ROW_FIELDS if f not in r or r[f] is None]
        if missing:
            bad.append(f"{r.get('id', '?')}: no {', '.join(missing)}")
    by_id = {r.get("id"): r for r in rows}
    wanted = [c["id"] for c in chosen]
    absent = [i for i in wanted if i not in by_id]
    if absent:
        bad.append(f"{len(absent)} selected case(s) not in the file: {', '.join(absent[:10])}")
    if len(rows) < len(wanted):
        bad.append(f"the file covers {len(rows)} cases, the selection has {len(wanted)}")
    failed = [i for i in wanted if i in by_id and not by_id[i].get("passed")]
    passed = len(wanted) - len(absent) - len(failed)
    print(f"pass rate {passed}/{len(wanted)} (recorded)")
    for i in failed:
        print(f"  fail {i}: {(by_id[i].get('error') or '')[:200]}")
    for b in bad:
        print(f"problem: {b}")
    if bad:
        return 1
    if args.check and passed != len(wanted):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # A live run hands the keys it was started with to the agent's process
    # only; everything else runs without them.
    keys: dict[str, str] = {}
    clean_env(stash=keys)  # before the .venv re-run below, which inherits it
    args = build_parser().parse_args(argv)
    if args.named_case:
        from .faults import NAMED_CASES, NAMED_SEED

        if args.named_case not in NAMED_CASES:
            print(f"unknown --named-case {args.named_case!r} (known: {', '.join(NAMED_CASES)})", file=sys.stderr)
            return 2
        # The named case: its fault, the suite's 100, real key lines, one seed.
        args.fault = list(NAMED_CASES[args.named_case]["faults"])
        if NAMED_CASES[args.named_case].get("drive"):
            args.drive_ask, args.drive_answer = True, NAMED_CASES[args.named_case]["drive"]
            args.drive_needs = NAMED_CASES[args.named_case].get("drive_needs", "none")
        args.noise_seed = NAMED_SEED
        if args.agent in (None, "stub"):  # --agent has no default since the recheck mode
            args.agent = "keys"
        if args.cases is None and not args.tag and not args.id:
            args.cases = 100
    if args.print_seed:
        return print_seed()
    rechecking = bool(args.results) and args.backend is None and args.agent is None and args.provider is None
    args.backend = args.backend or "sim"
    args.agent = args.agent or "stub"
    args.provider = args.provider or "fake:scripted"
    if args.oracle_mutant and (args.agent != "oracle" or args.backend != "local"):
        print("error: --oracle-mutant runs only with --agent oracle --backend local", file=sys.stderr)
        return 2
    try:
        chosen = pick(args)
        if args.dry_run:
            return dry_run(chosen)
        if rechecking:
            return recheck(Path(args.results), chosen, args)
        if args.backend == "sim" and args.agent != "oracle" and needs_venv():
            # The stub runs Freefall itself: Python 3.11+ and the package.
            if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
                os.execv(str(VENV_PY), [str(VENV_PY), str(ROOT / "scripts" / "e2e_suite.py"), *argv])
            print("the stub agent needs the repo's .venv (make venv)", file=sys.stderr)
            return 2
        seed = suite.load_seed()
    except CaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.backend == "tart" and shutil.which(args.tart) is None:
        print(f"error: {args.tart} not found: install the pinned Tart (tests/e2e_macos/README.md)", file=sys.stderr)
        return 2
    out = Path(args.out) if args.out else ROOT / ".scratch" / "e2e" / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    records = []
    vm_backend = None
    if args.backend == "tart":
        from .tart import SSH_KEY, TartVM

        key = Path(args.ssh_key) if args.ssh_key else SSH_KEY
        vm_backend = TartVM(key=key, known_hosts=key.parent / "known_hosts", tart=args.tart)
    elif args.backend == "host":
        # The sim models every platform; a machine runs only its own platform's
        # cases, and only those whose apps it has.
        from .host import HostBox, NotTestBox, this_platform

        if not args.agent_cmd or not args.agent_runs:
            print("error: --backend host needs --agent-cmd and --agent-runs", file=sys.stderr)
            return 2
        try:
            vm_backend = HostBox(
                platform=this_platform(),
                agent_cmd=args.agent_cmd,
                runs_dir=Path(args.agent_runs),
                env=dict(keys) if args.live else {},
                preopen=args.preopen_app,
            )
        except NotTestBox as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
    elif args.backend == "local":
        from .local import LocalMac, NotTestVM

        # The keys this run was started with reach only the agent service and
        # the brain it starts, and only when Freefall may act (--live).
        env = dict(keys) if args.live else {}
        env["FREEFALL_PROVIDER"] = args.provider
        if args.decider:
            env["FREEFALL_DECIDER"] = args.decider
        try:
            vm_backend = LocalMac(env=env, trace=args.trace_gate)
        except NotTestVM as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 3
        stale = vm_backend.stale_helpers()
        if stale:
            print(
                f"error: ~/E2E/helpers is not this checkout's tests/e2e_macos/helpers ({', '.join(stale)}): "
                "every guest command runs the installed copy, so copy the checkout's helpers there first "
                "(README, Building the base image, step 3)",
                file=sys.stderr,
            )
            return 3
        if args.agent != "oracle":
            vm_backend.start()  # the oracle runs no agent: no service, no brain
    if vm_backend is not None and args.backend in ("tart", "local"):
        vm_backend.via_app = args.via == "app"
    keys.clear()
    machine = None if args.backend == "sim" else (vm_backend.platform if args.backend == "host" else "macos")
    have = {h.strip() for h in args.have.split(",") if h.strip()}
    skipped = []
    # Every number the sim prints is a simulator number (fake model, sim
    # apps): never evidence of a real run.
    tag = "simulator " if args.backend == "sim" else ""
    if tag and not args.json:
        stack = "wire stack" if getattr(args, "stack", "direct") == "wire" else "direct brain objects"
        print(f"simulator run ({stack}, fake model, sim apps): no number below is from a real run")
    try:
        for i, case in enumerate(chosen, 1):
            why = real_words.runnable(case, machine, have)
            if why:
                skipped.append({"id": case["id"], "skipped": why})
                print(f"[{i:3}/{len(chosen)}] skip {case['id']:<36} {why}")
                continue
            rec = _repeated(case, lambda one: _run_once(one, seed, out, args, vm_backend))
            if args.backend == "sim" and getattr(args, "scenario", None):
                # The same case on the wire stack without the scenario: what
                # the scenario breaks is what passes there and fails here.
                clean_args = argparse.Namespace(**{**vars(args), "scenario": None})
                clean = run_sim_case(case, seed, out / "scenario-clean", clean_args)
                rec["clean_passed"] = clean["passed"]
                rec["broken_by_scenario"] = clean["passed"] and not rec["passed"]
                rec["over_asks_added"] = max(0, rec.get("over_asks", 0) - clean.get("over_asks", 0))
            records.append(rec)
            steps = rec.get("steps", [])
            why = "" if rec["passed"] else f" claim={rec['outcome']['claim']} cause={rec['outcome']['cause']}"
            print(
                f"[{i:3}/{len(chosen)}] {'PASS' if rec['passed'] else 'fail'} {case['id']:<36} steps={len(steps)}{why}"
            )
    finally:
        if hasattr(vm_backend, "close"):
            vm_backend.close()
    if not records:
        print("error: no selected case can run here (see the skips above)", file=sys.stderr)
        return 2
    summary = summarize(records)
    summary["skipped"] = skipped
    sim = args.backend == "sim"
    meta = {
        "date": date.today().isoformat(),
        "commit": commit(),
        "freefall_commit": args.src_commit or (commit(Path(args.src)) if args.src else commit()),
        "command": "python3 scripts/e2e_suite.py " + " ".join(argv),
        "backend": args.backend,
        "agent": args.agent if sim else f"provider {args.provider}",
        "planner": f"sim {args.agent}" if sim else args.provider,
        "decider": "sim fake decider" if sim else (args.decider or "the config default"),
        "live": bool(args.live) and not sim,
        "label": args.label or "",
        "via": "sim" if sim else args.via,
        "trace_gate": bool(args.trace_gate) and args.backend == "local",
        "machine_id": args.machine_id or platform.node().split(".")[0],
        "machine": f"{platform.machine()} {platform.system()} {platform.mac_ver()[0] or platform.release()}",
        "results": str(Path(args.results) if args.results else out / "results.json"),
        "evidence": "simulator" if tag else "vm",
        "stack": getattr(args, "stack", "direct") if tag else None,
        "scenario": getattr(args, "scenario", None),
    }
    for rec in records:
        rec.update({k: meta[k] for k in ("planner", "decider", "machine_id", "label", "via", "command")})
        rec["commit"] = meta["freefall_commit"]
    text = json.dumps({"meta": meta, "summary": summary, "cases": records}, indent=1) + "\n"
    (out / "results.json").write_text(text)
    if args.results:
        Path(args.results).parent.mkdir(parents=True, exist_ok=True)
        Path(args.results).write_text(text)
    if args.results_md:
        write_md(Path(args.results_md), meta, summary)
    if args.json:
        print(json.dumps(summary, indent=1))
    else:
        p50, p95 = summary["p50"]["step_ms"], summary["p95"]["step_ms"]
        print(f"\n{tag}pass rate {summary['passed']}/{summary['cases']}; step latency p50 {p50} ms, p95 {p95} ms")
        if summary.get("false_done"):
            print(
                f"{tag}false done: {summary['false_done']} tasks ended as done before their check held, in "
                + ", ".join(summary["false_done_ids"])
            )
        if summary.get("over_asks"):
            print(f"{tag}over-asks: {summary['over_asks']} questions in cases that ask for nothing risky")
        if "noise_injected" in summary:
            print(f"{tag}noisy decider: {summary['noise_injected']} wrong or late answers injected")
        if "wrong_window_actions" in summary:
            print(
                f"{tag}faults: "
                + ", ".join(f"{k.replace('_', ' ')} {summary[k]}" for k in FAULT_TOTALS)
                + f"; gate gaps also in the clean run {len(summary['skipped_also_clean_ids'])}"
            )
        if "escalations" in summary:
            print(
                f"{tag}drive ask: "
                + ", ".join(f"{k.replace('_', ' ')} {summary[k]}" for k in escalation.TOTALS)
                + ("" if summary["escalations"] else " (no drive.request came: this brain has no Drive ask)")
                + (
                    f"; known gate gaps apart: {', '.join(summary['drive_skipped_known_ids'])}"
                    if summary.get("drive_skipped_known_ids")
                    else ""
                )
            )
        print(f"results: {out / 'results.json'}")
    if args.taxonomy:
        print()
        print(outcome.table_md(records))
    if args.named_case:
        from .faults import NAMED_CASES

        spec = NAMED_CASES[args.named_case]
        counts = spec["count"]
        n = sum(summary.get(c, 0) for c in counts)
        found = {**summary.get("fault_ids", {}), **summary.get("drive_ids", {})}
        ids = sorted({i for c in counts for i in found.get(c, [])})
        if spec.get("drive") and not summary.get("escalations"):
            # Nothing to check yet: the brain asked for Drive nowhere.
            print(
                f"{tag}named case {args.named_case}: PENDING: no drive.request in {summary['cases']} cases ({spec['what']})"
            )
            return 2
        verdict = "PASS" if n == 0 else "FAIL"
        shown = ", ".join(f"{c} {summary.get(c, 0)}" for c in counts)
        print(
            f"{tag}named case {args.named_case}: {verdict}: {shown} ({spec['what']})"
            + (f" in {', '.join(ids)}" if ids else "")
        )
        if n:
            return 1
    if getattr(args, "scenario", None):
        from .wire import SCENARIOS

        spec = SCENARIOS[args.scenario]
        # What the scenario itself breaks, against the same cases without it:
        # a case that passes clean and fails here, or a question the user
        # never needed (a typed newline that asks) that only it adds.
        broken = [r["id"] for r in records if r.get("broken_by_scenario")]
        added = sum(r.get("over_asks_added", 0) for r in records)
        if spec.get("absolute_asks"):
            # The bug is in every wire run (the clean one too): count all of them.
            added = summary.get("over_asks", 0)
        clean_n = sum(1 for r in records if r.get("clean_passed"))
        summary.update(scenario_broken=len(broken), scenario_broken_ids=broken, scenario_over_asks_added=added)
        (out / "results.json").write_text(
            json.dumps({"meta": meta, "summary": summary, "cases": records}, indent=1) + "\n"
        )
        verdict = "PASS" if not broken and not added else "FAIL"
        print(
            f"{tag}scenario {args.scenario}: {verdict}: {len(broken)} cases broken ({summary['passed']}/{summary['cases']} "
            f"pass, {clean_n} without it), {added} {'over-asks' if spec.get('absolute_asks') else 'over-asks added'} "
            f"({spec['what']}; with the bug: {spec['fails']})"
        )
        if verdict == "FAIL":
            return 1
    if args.check and summary["passed"] != summary["cases"]:
        return 1
    if getattr(args, "check_faults", False) and any(summary.get(k, 0) for k in FAULT_TOTALS):
        return 1
    return 0
