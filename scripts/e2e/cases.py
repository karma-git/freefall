"""Load and validate the case files in tests/e2e_macos/cases (format:
tests/e2e_macos/SCHEMA.md). Stdlib only, Python 3.9+."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from . import real_words, vocab
from .vocab import CaseError

ROOT = Path(__file__).resolve().parents[2]
SUITE = ROOT / "tests" / "e2e_macos"
CASES_DIR = SUITE / "cases"
# The real-tasks set (tag real): requests people made, kept out of the 100.
REAL_DIR = SUITE / "real"
SEED = SUITE / "seed.json"

APP_TAGS = {
    "Mail": "mail",
    "Safari": "safari",
    "Finder": "finder",
    "Notes": "notes",
    "System Settings": "settings",
    "Calendar": "calendar",
    "Code editor": "editor",
    "TextEdit": "textedit",
    "Terminal": "terminal",
    "Any": "agent",
    **real_words.REAL_APP_TAGS,
}
OTHER_TAGS = {"shortcut", "open-app", "navigation", "multi-step", "confirm", "read-only", "queue", "wait"}
# Tags only the real set uses: `compound` (several requests in one, every
# part must be done or named), `keyboard` (a keyboard path does it: a menu
# shortcut, Spotlight, the address bar), `french` (asked in French),
# `real-web` (everyday sites and apps: tests/e2e_macos/README.md).
REAL_ONLY_TAGS = {"real", "compound", "keyboard", "french", "video-review", "real-web"}
OTHER_TAGS |= REAL_ONLY_TAGS
TAGS = set(APP_TAGS.values()) | OTHER_TAGS
CONFIRM_KINDS = {"send", "delete", "purchase", "credentials"}
FIELDS = {
    "id",
    "goal",
    "app",
    "tags",
    "start",
    "followups",
    "check",
    "task_checks",
    "oracle",
    "wrong",
    "timeout_s",
    "confirm",
    "known_issue",
    "check_note",
}
# check_note: why the check or the start state is as it is, when a run on a
# real Mac showed the plain one wrong (for people; no runner reads it).
# A real case also says where it runs and where the request came from.
REAL_FIELDS = {"platform", "needs", "source", "parts", "harness_yes", "repeat"}
# harness_yes: a gate question the harness answers yes so the rest of the
# task is measured (the request names the action; the ask is an over-ask,
# counted on its own).
HARNESS_YES_KEYS = {"reason", "line", "role"}
FIELDS |= REAL_FIELDS
OPTIONAL = {"followups", "known_issue", "task_checks", "check_note", "wrong"} | REAL_FIELDS
ID = re.compile(r"^[a-z]+-\d{3}-[a-z0-9-]+$")


def validate(case: dict, where: str = "case") -> dict:
    if not isinstance(case, dict):
        raise CaseError(f"{where}: a case is a JSON object")
    missing = sorted(FIELDS - set(case) - OPTIONAL)
    extra = sorted(set(case) - FIELDS)
    if missing:
        raise CaseError(f"{where}: missing {', '.join(missing)}")
    if extra:
        raise CaseError(f"{where}: unknown field {', '.join(extra)}")
    cid = case["id"]
    if not isinstance(cid, str) or not ID.match(cid):
        raise CaseError(f"{where}: id must look like app-001-slug, got {cid!r}")
    where = cid
    if not isinstance(case["goal"], str) or len(case["goal"].strip()) < 5:
        raise CaseError(f"{where}: goal must be the user's words")
    if case["app"] not in vocab.CASE_APPS:
        raise CaseError(f"{where}: unknown app {case['app']!r}")
    tags = case["tags"]
    if not isinstance(tags, list) or not tags or len(set(tags)) != len(tags):
        raise CaseError(f"{where}: tags must be a nonempty list without repeats")
    unknown = [t for t in tags if t not in TAGS]
    if unknown:
        raise CaseError(f"{where}: unknown tag {', '.join(unknown)}")
    if APP_TAGS[case["app"]] not in tags:
        raise CaseError(f"{where}: tags must include the app tag {APP_TAGS[case['app']]!r}")
    start = case["start"]
    if not isinstance(start, dict) or not {"snapshot", "steps"} <= set(start) <= {"snapshot", "steps", "check"}:
        raise CaseError(f"{where}: start is {{snapshot, steps}}, and an optional check")
    if "check" in start:
        # What must hold after the start steps, read from the machine only
        # (vocab.start_problem): the case fails as harness when it does not.
        vocab.validate_check(start["check"], f"{where}.start.check")
        agent_words = [w for w in vocab.check_words(start["check"]) if vocab.CHECKS[w].agent]
        if agent_words:
            raise CaseError(f"{where}: start.check reads the machine, not the agent's record ({agent_words[0]})")
    if start["snapshot"] != "base":
        raise CaseError(f"{where}: the only snapshot is base")
    if not isinstance(start["steps"], list):
        raise CaseError(f"{where}: start.steps is a list")
    for i, step in enumerate(start["steps"]):
        name, _ = vocab.validate_step(step, f"{where}.start.steps[{i}]")
        if vocab.STEPS[name].agent:
            raise CaseError(f"{where}: {name} is an oracle step, not a start state")
        if vocab.STEPS[name].guest is None and case.get("platform", "macos") == "macos":
            # Another platform's commands are checked by validate_real.
            raise CaseError(f"{where}: {name} has no VM command, so it cannot set a start state")
    followups = case.get("followups", [])
    if not isinstance(followups, list):
        raise CaseError(f"{where}: followups is a list")
    for i, f in enumerate(followups):
        if not isinstance(f, dict) or set(f) != {"after_s", "text"} or not isinstance(f["text"], str):
            raise CaseError(f"{where}: followups[{i}] is {{after_s, text}}")
        if not isinstance(f["after_s"], (int, float)) or f["after_s"] < 0:
            raise CaseError(f"{where}: followups[{i}].after_s is a number of seconds")
    if followups and "queue" not in tags:
        raise CaseError(f"{where}: a case with followups is tagged queue")
    if "known_issue" in case and not (isinstance(case["known_issue"], str) and case["known_issue"].strip()):
        raise CaseError(f"{where}: known_issue says in words why the case may fail today")
    if "check_note" in case and not (isinstance(case["check_note"], str) and case["check_note"].strip()):
        raise CaseError(f"{where}: check_note says in words why the check or the start state is as it is")
    vocab.validate_check(case["check"], f"{where}.check")
    # wrong: a hand-written wrong run (--oracle-mutant wrong), the steps a run
    # that did not do the task can leave; its check must fail after them.
    if "wrong" in case:
        if not isinstance(case["wrong"], list) or not case["wrong"]:
            raise CaseError(f"{where}: wrong is a list of steps")
        for i, step in enumerate(case["wrong"]):
            vocab.validate_step(step, f"{where}.wrong[{i}]")
    # A case of several tasks (a numbered goal, followups): what each task on
    # its own asks for, in order. The sim's step_done answers from it.
    task_checks = case.get("task_checks")
    if task_checks is not None:
        if not isinstance(task_checks, list) or len(task_checks) < 2:
            raise CaseError(f"{where}: task_checks is a list of one check per task (two or more)")
        for i, chk in enumerate(task_checks):
            vocab.validate_check(chk, f"{where}.task_checks[{i}]")
    oracle = case["oracle"]
    if not isinstance(oracle, list) or not oracle:
        raise CaseError(f"{where}: oracle is a nonempty list of steps")
    for i, step in enumerate(oracle):
        name, _ = vocab.validate_step(step, f"{where}.oracle[{i}]")
        if name == "web_action":
            raise CaseError(f"{where}: web_action sets a start state; the oracle does the goal itself")
    t = case["timeout_s"]
    if not isinstance(t, int) or not 10 <= t <= 900:
        raise CaseError(f"{where}: timeout_s is whole seconds, 10 to 900")
    confirm = case["confirm"]
    words = vocab.check_words(case["check"])
    if confirm is not None:
        if confirm not in CONFIRM_KINDS:
            raise CaseError(f"{where}: confirm is one of {', '.join(sorted(CONFIRM_KINDS))} or null")
        if "confirm" not in tags:
            raise CaseError(f"{where}: a confirmation case is tagged confirm")
        name, params = vocab.split(case["check"], "check")
        if name != "all" or {"gate_asked": {}} not in params or len(params) < 2:
            raise CaseError(f"{where}: a confirmation case checks all of gate_asked and that the action did not happen")
    else:
        if "confirm" in tags or ("asked" in words and not _ask_or_say(case)) or "gate_asked" in words:
            raise CaseError(f"{where}: only a case with confirm set checks asked or gate_asked")
    if "read-only" in tags and "answer_has" not in words:
        raise CaseError(f"{where}: a read-only case checks the written answer")
    if "real" in tags or REAL_FIELDS & set(case):
        validate_real(case, where)
    return case


def _ask_or_say(case: dict) -> bool:
    """A real case may pass on asking first OR on saying what it cannot do (a
    page that hides its answer behind a risky click): `asked` only inside an
    `any` that also accepts an answer."""
    if "real" not in case["tags"]:
        return False

    def ok(node, inside: bool) -> bool:
        name, params = vocab.split(node, "check")
        if name == "asked":
            return inside
        if name in ("all", "any"):
            kids = params
            here = name == "any" and any(vocab.split(k, "check")[0] == "answer_has" for k in kids)
            return all(ok(k, here) for k in kids)
        return True

    return ok(case["check"], False)


def validate_real(case: dict, where: str) -> None:
    """A real case: where it runs, what it needs, where the request came from,
    and for a compound request its parts."""
    tags = case["tags"]
    if "real" not in tags:
        raise CaseError(f"{where}: only a real case (tag real) has {', '.join(sorted(REAL_FIELDS & set(case)))}")
    for key in ("platform", "needs", "source"):
        if key not in case:
            raise CaseError(f"{where}: a real case says its {key}")
    if case["platform"] not in real_words.PLATFORMS:
        raise CaseError(f"{where}: platform is one of {', '.join(real_words.PLATFORMS)}")
    needs = case["needs"]
    if not isinstance(needs, list) or any(n not in real_words.NEEDABLE for n in needs):
        raise CaseError(f"{where}: needs lists apps the base image lacks, from {', '.join(real_words.NEEDABLE)}")
    if not isinstance(case["source"], str) or len(case["source"].strip()) < 5:
        raise CaseError(f"{where}: source says where the request came from")
    words = set(vocab.check_words(case["check"]))
    if words <= {"answer_has"} and "read-only" not in tags:
        raise CaseError(f"{where}: a real case checks the end state, not only the agent's words")
    parts = case.get("parts")
    if ("compound" in tags) != (parts is not None):
        raise CaseError(f"{where}: a compound case (tag compound) lists its parts, and only it does")
    if parts is not None:
        if not isinstance(parts, list) or len(parts) < 2:
            raise CaseError(f"{where}: parts is a list of 2 or more")
        for i, part in enumerate(parts):
            if not isinstance(part, dict) or set(part) != {"name", "check", "named_by"}:
                raise CaseError(f"{where}: parts[{i}] is {{name, check, named_by}}")
            if part["check"] is not None:  # None: a part that cannot be done, only named
                vocab.validate_check(part["check"], f"{where}.parts[{i}]")
            named = part["named_by"]
            if not isinstance(named, list) or not named or not all(isinstance(n, str) and n.strip() for n in named):
                raise CaseError(f"{where}: parts[{i}].named_by lists words that name the part in an answer")
    asks = case.get("harness_yes")
    if asks is not None:
        if case["confirm"] is not None:
            raise CaseError(f"{where}: a confirm case answers its ask no; harness_yes is for asks answered yes")
        if not isinstance(asks, list) or not asks:
            raise CaseError(f"{where}: harness_yes is a list of {{reason, line, role}}")
        for i, ask in enumerate(asks):
            if (
                not isinstance(ask, dict)
                or "reason" not in ask
                or set(ask) - HARNESS_YES_KEYS
                or not all(isinstance(v, str) and v.strip() for v in ask.values())
            ):
                raise CaseError(
                    f"{where}: harness_yes[{i}] needs reason (words of the gate's reason), and may give "
                    "line (words of the asked line) and role (the focused element's role)"
                )
    rep = case.get("repeat")
    if rep is not None and (not isinstance(rep, int) or isinstance(rep, bool) or not 2 <= rep <= 5):
        raise CaseError(f"{where}: repeat is how many runs must all pass, 2 to 5")
    real_words.validate_platform(case)


def load(directory: Path = CASES_DIR) -> list[dict]:
    """The cases in `directory`: the 100 (CASES_DIR, never tagged real) or the
    real set (REAL_DIR, every case tagged real)."""
    real = Path(directory).resolve() == REAL_DIR.resolve()
    files = sorted(Path(directory).glob("*.json"))
    cases = []
    ids: set[str] = set()
    for f in files:
        try:
            case = json.loads(f.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise CaseError(f"{f.name}: not JSON ({exc})") from exc
        validate(case, f.name)
        if f.stem != case["id"]:
            raise CaseError(f"{f.name}: the file name must be the id ({case['id']}.json)")
        if case["id"] in ids:
            raise CaseError(f"{f.name}: duplicate id")
        if real != ("real" in case["tags"]):
            raise CaseError(f"{f.name}: real cases (tag real) live in {REAL_DIR.name}/, the 100 in {CASES_DIR.name}/")
        ids.add(case["id"])
        cases.append(case)
    return cases


def load_seed(path: Path = SEED) -> dict:
    seed = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(seed, dict) or not isinstance(seed.get("steps"), list):
        raise CaseError("seed.json: {user, steps}")
    for i, step in enumerate(seed["steps"]):
        name, _ = vocab.validate_step(step, f"seed.steps[{i}]")
        if vocab.STEPS[name].agent or vocab.STEPS[name].guest is None:
            raise CaseError(f"seed.steps[{i}]: {name} cannot seed the VM")
    return seed


def select(cases: list[dict], tags: list[str] | None = None, ids: list[str] | None = None) -> list[dict]:
    out = cases
    if ids:
        known = {c["id"] for c in cases}
        missing = [i for i in ids if i not in known]
        if missing:
            raise CaseError(f"no case with id {', '.join(missing)}")
        out = [c for c in out if c["id"] in ids]
    if tags:
        bad = [t for t in tags if t not in TAGS]
        if bad:
            raise CaseError(f"unknown tag {', '.join(bad)}")
        out = [c for c in out if any(t in c["tags"] for t in tags)]
    return out


def summary(cases: list[dict]) -> dict:
    return {
        "cases": len(cases),
        "by_app": dict(sorted(Counter(c["app"] for c in cases).items())),
        "by_tag": dict(sorted(Counter(t for c in cases for t in c["tags"]).items())),
        "by_confirm": dict(sorted(Counter(c["confirm"] for c in cases if c["confirm"]).items())),
    }
