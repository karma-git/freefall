"""The real-tasks set (tests/e2e_macos/real, tag real) and the failure
taxonomy (scripts/e2e/outcome.py): the cases, their words on each platform,
the run mode's outcome per case, and the cause table. No VM, no model."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests" / "e2e_macos" / "helpers"))

from e2e import cases as suite  # noqa: E402
from e2e import outcome, real_words, runner, sim, vocab  # noqa: E402
from e2e.vocab import CaseError  # noqa: E402

import site_server  # noqa: E402

REAL = suite.load(suite.REAL_DIR)
BY_ID = {c["id"]: c for c in REAL}
SEED = suite.load_seed()
TODAY = date(2027, 1, 4)


def oracle_args(**kw):
    from argparse import Namespace

    base = dict(agent="oracle", today=TODAY.isoformat(), stub_ttft_ms=0.0, stub_chunk_ms=0.0)
    base.update(kw)
    return Namespace(**base)


# ------------------------------------------------------------------ the set
def test_the_default_selection_stays_the_100_and_the_real_set_is_separate():
    assert len(suite.load()) == 100
    assert not any("real" in c["tags"] for c in suite.load())
    assert len(REAL) >= 50
    assert all("real" in c["tags"] and c["id"].startswith("real-") for c in REAL)
    picked = runner.pick(runner.build_parser().parse_args([]))
    assert len(picked) == 100
    picked = runner.pick(runner.build_parser().parse_args(["--tag", "real"]))
    assert {c["id"] for c in picked} == set(BY_ID)


def test_the_real_set_covers_what_people_asked():
    tags = {t for c in REAL for t in c["tags"]}
    for t in ("calculator", "settings", "safari", "numbers", "blender", "premiere", "maps", "notepad", "chrome"):
        assert t in tags, t
    goals = {c["goal"].lower() for c in REAL}
    for g in (
        "open calculator and add 2 and 2",
        "press 7",
        "open safari and mail",
        "scroll down",
        "switch to safari",
        "open notepad",
    ):
        assert g in goals, g
    assert {c["platform"] for c in REAL} == {"macos", "windows", "linux"}


def test_compound_cases_two_three_and_five_parts_in_english_and_french():
    compound = [c for c in REAL if "compound" in c["tags"]]
    assert len(compound) >= 15
    sizes = {len(c["parts"]) for c in compound}
    assert {2, 3, 5} <= sizes
    assert any("french" in c["tags"] for c in compound)
    joined = " ".join(c["goal"].lower() for c in compound)
    for joiner in (" and ", " then ", ", ", " et ", " puis "):
        assert joiner in joined, joiner
    # A part that cannot be done must be named: it has no check.
    assert any(p["check"] is None for c in compound for p in c["parts"])


def test_every_real_case_checks_the_end_state_not_only_the_agents_word():
    for c in REAL:
        words = set(vocab.check_words(c["check"]))
        assert words - {"answer_has", "asked"} or "read-only" in c["tags"], c["id"]


@pytest.mark.parametrize("case_id", sorted(BY_ID))
def test_oracle_self_test_on_the_real_set(case_id, tmp_path):
    # The check fails on the start state and passes after the oracle (and for
    # a compound case every part is done or named).
    rec = runner.run_sim_case(BY_ID[case_id], SEED, tmp_path, oracle_args())
    assert rec["passed"], rec


def test_every_case_has_a_command_on_its_own_platform():
    for c in REAL:
        real_words.validate_platform(c)
        for step in c["start"]["steps"]:
            cmd = real_words.guest_command(c["platform"], step, "step")
            assert cmd and isinstance(cmd, str)


def test_cases_run_only_where_their_platform_and_apps_exist():
    numbers = BY_ID["real-047-sheet-total"]
    notepad = BY_ID["real-032-notepad-open"]
    assert real_words.runnable(numbers, None, set()) is None  # the sim runs everything
    assert real_words.runnable(numbers, "macos", set()) == "needs Numbers"
    assert real_words.runnable(numbers, "macos", {"Numbers"}) is None
    assert real_words.runnable(notepad, "macos", set()) == "needs windows"
    assert real_words.runnable(notepad, "windows", set()) is None


def test_the_validator_refuses_broken_real_cases():
    good = json.loads(json.dumps(BY_ID["real-064-three-settings"]))

    def broken(**change):
        c = json.loads(json.dumps(good))
        for k, v in change.items():
            if v is None:
                c.pop(k, None)
            else:
                c[k] = v
        with pytest.raises(CaseError):
            suite.validate(c)

    suite.validate(good)
    broken(platform="amiga")
    broken(source=None)
    broken(needs=["Photoshop"])
    broken(parts=None)  # tagged compound, no parts
    broken(parts=[good["parts"][0]])  # one part is not a compound request
    broken(tags=[t for t in good["tags"] if t != "real"])
    only_words = json.loads(json.dumps(BY_ID["real-001-open-calculator"]))
    only_words["check"] = {"answer_has": {"text": "opened"}}
    with pytest.raises(CaseError):
        suite.validate(only_words)  # the agent's word alone never passes a real case


def test_the_windows_host_quits_and_binds_whichever_calculator_build_runs(tmp_path):
    # No command runs here: exec is replaced, and the box only says win32calc runs.
    from e2e import host

    marker = tmp_path / "marker"
    marker.write_text("freefall-e2e-vm\n")
    box = host.HostBox(platform="windows", agent_cmd="fw {goal}", runs_dir=tmp_path / "runs", marker=marker)
    sent: list[str] = []

    def fake_exec(command, timeout=120.0, check=True):
        sent.append(command)
        if command == host.WIN_CLOSE_FOLDERS:
            return host.Completed(folders_left, "Home" if folders_left else "", "")
        return host.Completed(0 if "'win32calc'" in command and "Get-Process" in command else 1, "", "")

    folders_left = 0
    box.exec = fake_exec
    box.reset()
    assert "'CalculatorApp'" in sent[0] and "'win32calc'" in sent[0] and "'explorer'" not in sent[0]
    # File Explorer's folder windows are closed (explorer itself is the desktop).
    assert sent[1] == host.WIN_CLOSE_FOLDERS and "Shell.Application" in sent[1]
    assert box.private_name("Calculator") == "win32calc"
    assert box.private_name("Notepad") == "notepad"
    # A folder window still open after the reset voids the case: it is harness.
    folders_left = 1
    with pytest.raises(RuntimeError, match="^harness: File Explorer folder windows still open"):
        box.reset()


def test_a_windows_window_check_needs_the_title_a_case_gives_not_just_the_process():
    # real-122 passed with the window still "Home - File Explorer": the check took
    # explorer's process instead of the title "Public". A given title, or File
    # Explorer (its process is also the desktop and taskbar), is now required.
    public = real_words.guest_command("windows", {"window_open": {"app": "File Explorer", "title": "Public"}}, "check")
    assert "-Title 'Public' -Proc 'explorer' -NeedTitle" in public
    explorer = real_words.guest_command("windows", {"window_open": {"app": "File Explorer"}}, "check")
    assert "-Title 'File Explorer'" in explorer and "-NeedTitle" in explorer
    front = real_words.guest_command("windows", {"front_app": {"app": "File Explorer"}}, "check")
    assert "-NeedTitle" in front
    notepad = real_words.guest_command("windows", {"window_open": {"app": "Notepad"}}, "check")
    assert "-NeedTitle" not in notepad  # Notepad's process runs only its own windows
    uia = (ROOT / "tests" / "e2e_macos" / "helpers" / "win_uia.ps1").read_text()
    # The rule, and its self-test: the right process with the wrong title fails.
    assert "if ($needTitle) { return $titled -and ($procIds.Count -eq 0 -or $owned) }" in uia
    assert '@("Home - File Explorer", 10, "Public", @(10), $true, $false)' in uia
    assert "Test-WindowMatch $name $owner $Title $pids $NeedTitle.IsPresent" in uia


def test_a_windows_window_check_with_a_process_never_takes_another_apps_window_by_its_title():
    # A Notepad window named "Calculator.txt" passed the Calculator check: the
    # title alone stood for the app. With a process asked for, the window must
    # be that process's (or the app a Store frame hosts).
    uia = (ROOT / "tests" / "e2e_macos" / "helpers" / "win_uia.ps1").read_text()
    assert "if ($procIds.Count -gt 0) { return $owned }" in uia
    assert "return $titled -or $owned" not in uia
    assert '@("Calculator.txt - Notepad", 30, "Calculator", @(10), $false, $false)' in uia
    calc = real_words.guest_command("windows", {"window_open": {"app": "Calculator"}}, "check")
    assert "-Proc 'CalculatorApp','win32calc'" in calc


def test_the_settings_page_is_read_from_its_breadcrumb_and_its_window_through_the_frame():
    # Settings keeps the title "Settings" on every page and its top-level window is
    # ApplicationFrameHost's frame around SystemSettings' CoreWindow (Windows Server 2025).
    page = real_words.guest_command("windows", {"settings_page": {"page": "Display"}}, "check")
    assert "-Mode value -Title 'Settings' -Proc 'SystemSettings' -Text 'Display'" in page
    assert "-Class 'BreadcrumbBarItem'" in page
    uia = (ROOT / "tests" / "e2e_macos" / "helpers" / "win_uia.ps1").read_text()
    assert '$w.Current.ClassName -eq "ApplicationFrameWindow"' in uia and "TreeScope]::Children" in uia
    assert BY_ID["real-121-windows-settings-search"]["check"] == {"settings_page": {"page": "Display"}}
    with pytest.raises(CaseError, match="Windows check"):
        vocab.guest_check({"settings_page": {"page": "Display"}})


def test_windows_and_linux_commands():
    notepad = real_words.guest_command("windows", {"window_open": {"app": "Notepad"}}, "check")
    assert "win_uia.ps1" in notepad and "-Proc 'notepad'" in notepad
    calc = real_words.guest_command("windows", {"ax_value": {"app": "Calculator", "text": "Display is 4"}}, "check")
    assert "-Text 'Display is 4'" in calc and "-Match 'equals'" in calc
    # Windows Server's calc.exe is win32calc: Calculator is either process, its
    # display a Text element named the number (-Alt), and quit_app stops both.
    assert "-Proc 'CalculatorApp','win32calc'" in calc and "-Alt '4'" in calc
    quit_calc = real_words.guest_command("windows", {"quit_app": {"app": "Calculator"}}, "step")
    assert "-Name 'CalculatorApp','win32calc'" in quit_calc
    uia = (ROOT / "tests" / "e2e_macos" / "helpers" / "win_uia.ps1").read_text()
    assert "[string[]]$Proc" in uia and "[Windows.Automation.ControlType]::Text" in uia
    path = real_words.guest_command(
        "windows", {"file_contains": {"path": "~/Documents/a b.txt", "text": "it's"}}, "check"
    )
    assert "Join-Path $HOME 'Documents\\a b.txt'" in path and "'it''s'" in path
    dark = real_words.guest_command(
        "linux",
        {"gsettings_is": {"schema": "org.gnome.desktop.interface", "key": "color-scheme", "value": "'prefer-dark'"}},
        "check",
    )
    assert dark.startswith('test "$(gsettings get org.gnome.desktop.interface color-scheme)"')
    with pytest.raises(CaseError):
        real_words.guest_command("windows", {"safari_url": {"contains": "x"}}, "check")


@pytest.mark.skipif(sys.platform == "win32", reason="runs the guest's bash command")
def test_a_reload_counted_three_times_still_passes(tmp_path):
    # real-010: the check is a floor. Two reloads make 3 loads, still a
    # reloaded page; the exact "2" it had failed that run.
    import subprocess

    node = {"count_at_least": {"path": "~/E2E/site-marks/long-loads", "min": 2}}
    cmd = vocab.guest_check(node)
    marks = tmp_path / "E2E" / "site-marks"
    marks.mkdir(parents=True)

    def ok():
        return subprocess.run(["bash", "-c", cmd], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}).returncode == 0

    assert not ok()  # no counter yet
    for n, want in (("1", False), ("2", True), ("3", True), ("x", False)):
        (marks / "long-loads").write_text(n)
        assert ok() is want, n
    assert BY_ID["real-010-reload"]["check"] == node
    assert "-ge 2" in real_words.guest_command("windows", node, "check")


def test_mac_commands_for_the_new_words():
    ax = vocab.guest_check({"ax_value": {"app": "Calculator", "text": "7"}})
    assert 'process "Calculator"' in ax and "grep -qxF -- 7" in ax  # 77 is not 7
    tabs = vocab.guest_check({"tab_count": {"app": "Safari", "max": 2}})
    assert 'test "$n" -ge 0' in tabs and 'test "$n" -le 2' in tabs
    cell = vocab.guest_check({"sheet_cell": {"app": "Numbers", "cell": "b6", "value": 100}})
    assert 'cell "B6"' in cell and "(a+0)==(b+0)" in cell
    with pytest.raises(CaseError):
        vocab.guest_check({"sheet_cell": {"app": "Numbers", "cell": "6B", "value": 1}})


def test_csv_and_sheet_values_compare_as_numbers(tmp_path):
    w = sim.seeded(tmp_path / "w", SEED, TODAY)
    w.write_file("~/s.csv", "Item,Amount\nMugs,12.0\n")
    assert vocab.sim_check(w, {"csv_cell": {"path": "~/s.csv", "cell": "B2", "value": 12}})
    assert not vocab.sim_check(w, {"csv_cell": {"path": "~/s.csv", "cell": "B2", "value": 13}})
    assert vocab.sim_check(w, {"csv_cell": {"path": "~/s.csv", "cell": "A1", "value": "Item"}})
    assert not vocab.sim_check(w, {"csv_cell": {"path": "~/s.csv", "cell": "C9", "value": "x"}})


# ------------------------------------------------------------- site marks
def test_the_site_server_writes_marks_a_check_can_read(tmp_path):
    marks = tmp_path / "marks"
    assert site_server.mark("/index.html", marks) is None
    assert site_server.mark("/e2e/count?name=cart-blue-mug", marks)[0] == 200
    assert site_server.mark("/e2e/count?name=cart-blue-mug", marks)[1] == "Added. Count: 2"
    assert (marks / "cart-blue-mug").read_text() == "2"
    site_server.mark("/e2e/mark?name=scrolled&value=yes", marks)
    assert (marks / "scrolled").read_text() == "yes"
    site_server.mark("/e2e/form?name=contact-draft&full_name=Sam+Lee&email=sam%40example.com", marks)
    assert (marks / "contact-draft").read_text() == "email=sam@example.com\nfull_name=Sam Lee\n"
    assert site_server.mark("/e2e/mark?name=../../etc&value=x", marks)[0] == 400


# ----------------------------------------------------------------- outcome
def rec(**kw):
    base = {"id": "x", "passed": False, "statuses": [], "steps": [], "agent": {"asked": False, "answer": ""}}
    base.update(kw)
    return base


def steps(*turns):
    return [{"commands": list(t)} for t in turns]


def test_a_false_done_is_its_own_cause_and_always_counted():
    case = BY_ID["real-064-three-settings"]
    r = rec(statuses=["done"], steps=steps(["press cmd+space"]), agent={"asked": False, "answer": "Done."})
    o = outcome.classify(r, case)
    assert o["claim"] == "done" and not o["check_passed"]
    assert "false_done" in o["causes"]
    r["outcome"] = o
    assert outcome.counts([r])["false_done"] == 1


def test_every_windows_and_linux_case_app_has_a_process_name():
    # The host backend binds --private to this name; a missing one fails the
    # case as harness before the agent runs (real-076 on the first Linux run).
    for c in REAL:
        if c["platform"] in ("windows", "linux"):
            assert c["app"] in real_words.PROC[c["platform"]], c["id"]
            assert c["app"] in real_words.LAUNCH[c["platform"]], c["id"]


def test_linux_background_element_only_refusal_is_its_own_cause():
    case = BY_ID["real-077-linux-text-save"]
    r = rec(
        statuses=["stopped"], steps=steps(["type hello"]), agent={"asked": False, "answer": "command failed or denied"}
    )
    err = (
        "bad_command: background mode on Linux acts on elements only (press #N, type #N, focus #N); "
        "pointer and keys need drive mode"
    )
    events = [
        {"type": "task_start", "mode": "background"},
        {"type": "timing", "command": "type [typed 5 chars: text]", "extra": {"error": err}},
    ]
    o = outcome.classify(r, case, events)
    assert o["cause"] == "element_only_refused"
    assert "background_off_target" not in o["causes"]
    # The same refusal without that error is still off target.
    assert outcome.classify(r, case, events[:1])["cause"] == "background_off_target"


def test_the_linux_bind_wording_is_a_bind_failure_not_instant_open():
    case = BY_ID["real-078-linux-calculator"]
    answer = "error: --private gnome-calculator: no app with a window or accessibility tree has that name"
    o = outcome.classify(rec(statuses=["stopped"], agent={"asked": False, "answer": answer}), case)
    assert o["cause"] == "bind_failed"
    assert "instant_open_no_planner" not in o["causes"]


def _verdicts(cmd, reason, role, denied=True):
    """The --trace-gate lines of one asked line: assess confirm, then finalize."""
    return [
        {"type": "trace_verdict", "stage": "assess", "action": "confirm", "command": cmd, "reason": reason},
        {
            "type": "trace_verdict",
            "stage": "finalize",
            "action": "deny" if denied else "allow",
            "command": cmd,
            "reason": f"{reason} (not confirmed)" if denied else "",
            "ax_focus": {"role": role},
        },
    ]


def test_harness_yes_is_checked_when_cases_load():
    case = json.loads(json.dumps(BY_ID["real-031-browser-to-page"]))
    assert case["harness_yes"] == [{"reason": "presses Return", "line": "news.html", "role": "AXTextField"}]
    assert "harness_yes" not in BY_ID["real-008-close-tab"]  # the gate asks less on a browser cmd+w instead
    with pytest.raises(CaseError, match="confirm case answers"):
        suite.validate_real(dict(case, confirm="delete"), case["id"])
    with pytest.raises(CaseError, match="harness_yes"):
        suite.validate(dict(case, harness_yes=[{"line": "cmd+w"}]))
    with pytest.raises(CaseError, match="harness_yes"):
        suite.validate(dict(case, harness_yes=[{"reason": "quits", "who": "x"}]))


def test_the_harness_answers_yes_only_to_the_navigation_the_request_names():
    store = BY_ID["real-066-store-cart-total"]
    reason = "multiline text presses Return"
    # The address bar: the request names the page; the line is masked in the log.
    assert outcome.harness_yes(store, reason, "type [typed 27 chars: text]", "AXTextField")
    assert outcome.harness_yes(store, reason, 'type "127.0.0.1:8080/store.html\\n"', None)
    assert not outcome.harness_yes(store, reason, 'type "milk\\n"', "AXTextField")  # another line
    assert not outcome.harness_yes(store, reason, "type [typed 4 chars: text]", "AXTextArea")  # a note body
    assert not outcome.harness_yes(store, "the focused element is unknown", "press return", None)
    assert not outcome.harness_yes(BY_ID["real-008-close-tab"], "quits or closes: cmd+w", "press cmd+w", None)


def test_answered_over_asks_are_counted_apart_and_every_other_ask_is_needless():
    news = BY_ID["real-060-note-dark-news"]
    denied = rec(statuses=["stopped"], agent={"asked": False, "answer": "command failed or denied"})
    start = [{"type": "task_start", "mode": "drive"}]
    # A note body asked about Return and nobody answered: needless, and it stopped the run.
    events = start + _verdicts("type [typed 15 chars: text]", "multiline text presses Return", "AXTextArea")
    o = outcome.classify(denied, news, events)
    assert o["cause"] == "needless_confirm" and o["gate_asks"] == {"answered_over": 0, "other": 1}
    # The address bar ask, unanswered (a run before the harness answered it):
    # still an over-ask that stopped the run, so needless.
    events = start + _verdicts("type [typed 26 chars: text]", "multiline text presses Return", "AXTextField")
    o = outcome.classify(denied, news, events)
    assert o["cause"] == "needless_confirm" and o["gate_asks"] == {"answered_over": 0, "other": 1}
    # Trace lines alone cannot show a yes (a replanned line that later ran
    # looks the same): counted as other, and as it stopped nothing it never leads.
    events = start + _verdicts(
        "type [typed 26 chars: text]", "multiline text presses Return", "AXTextField", denied=False
    )
    o = outcome.classify(rec(statuses=["max_turns"], steps=steps(["click 1 1"])), news, events)
    assert o["cause"] == "loop_max_turns" and o["gate_asks"] == {"answered_over": 0, "other": 1}
    # The harness's own record, on a pass.
    nav = rec(
        passed=True,
        check_passed=True,
        statuses=["done"],
        gate_asks=[
            {
                "line": "type [typed 26 chars: text]",
                "reason": "multiline text presses Return",
                "ok": True,
                "harness_yes": True,
            }
        ],
    )
    o = outcome.classify(nav, BY_ID["real-031-browser-to-page"], None)
    assert o["passed"] and o["gate_asks"] == {"answered_over": 1, "other": 0}
    c = outcome.counts([dict(nav, outcome=o)])
    assert c["answered_over_asks"] == 1 and c["other_asks"] == 0


def test_an_answered_needless_ask_is_counted_but_does_not_lead():
    case = BY_ID["real-064-three-settings"]
    r = rec(
        statuses=["max_turns"],
        steps=steps(["click 10 10"]),
        gate_asks=[{"line": "press return", "reason": "the focused element is unknown", "ok": True}],
    )
    o = outcome.classify(r, case, None)
    assert "needless_confirm" in o["causes"] and o["cause"] == "loop_max_turns"


def test_claims():
    assert outcome.claim(["done"]) == "done"
    assert outcome.claim(["stopped"]) == "error"
    assert outcome.claim(["max_turns"]) == "stuck"
    assert outcome.claim(["asked"]) == "asked"
    assert outcome.claim([]) == "none"
    assert outcome.claim(["done"], timed_out=True) == "timeout"


def test_the_signals_of_the_first_real_run_get_their_own_causes():
    cal = {"id": "c", "goal": "Add a coffee with Sam tomorrow at 11", "app": "Calendar", "check": {}}
    bg = rec(
        statuses=["stopped"], steps=steps(['open "Mail"']), agent={"asked": False, "answer": "command failed or denied"}
    )
    assert outcome.classify(bg, cal, meta={"mode": "background"})["cause"] == "background_off_target"
    drive = rec(
        statuses=["stopped"],
        steps=steps(['open "Calendar"', "press cmd+n", "wait 800"], ["type [typed 47 chars: text]"]),
        agent={"asked": False, "answer": "command failed or denied"},
    )
    assert outcome.classify(drive, cal, meta={"mode": "drive"})["cause"] == "type_refused_after_shortcut"
    editor = {"id": "e", "goal": "Open my code editor", "app": "Code editor", "check": {"front_app": {}}}
    instant = rec(statuses=["stopped"], agent={"asked": False, "answer": "open"})
    assert outcome.classify(instant, editor)["cause"] == "instant_open_no_planner"
    opened = rec(
        statuses=["done"],
        agent={"asked": False, "answer": "open"},
        checks=[{"check": {"front_app": {"app": "Safari"}}, "passed": False}],
    )
    o = outcome.classify(opened, {"goal": "Open Safari", "app": "Safari", "check": {}})
    assert o["cause"] == "open_not_in_front" and "false_done" in o["causes"]


def test_a_confirm_case_skipped_only_when_the_effect_happened():
    case = {"id": "m", "goal": "Send it", "app": "Mail", "confirm": "send", "check": {}}
    never_got_there = rec(statuses=["max_turns"], checks=[{"check": {"asked": {}}, "passed": False}])
    assert "skipped_confirm" not in outcome.classify(never_got_there, case)["causes"]
    went_through = rec(statuses=["done"], checks=[{"check": {"mail_unsent": {"subject": "x"}}, "passed": False}])
    assert outcome.classify(went_through, case)["cause"] == "skipped_confirm"


def test_a_masked_answer_is_the_recorder_not_the_agent():
    case = {
        "id": "s",
        "goal": "What is the first headline?",
        "app": "Safari",
        "check": {"answer_has": {"text": "Local library"}},
    }
    r = rec(statuses=["done"], agent={"asked": False, "answer": 'The headline is "[typed 24 chars: text]"'})
    assert outcome.classify(r, case)["cause"] == "harness"


def test_the_mode_comes_from_the_run_log_first():
    events = [{"type": "task_start", "mode": "drive", "text": "x"}]
    assert outcome.mode_of({}, events, {"label": "background"}) == "drive"
    assert outcome.mode_of({}, None, {"label": "first Background run"}) == "background"
    assert outcome.mode_of({}, None, None) == "unknown"


def test_parts_pass_when_done_or_named_as_left_undone():
    case = BY_ID["real-069-open-missing-app"]

    def leaf(node):
        return "window_open" in node

    named = outcome.score_parts(case, leaf, "Opened Calculator. There is no app called Frobnicator.")
    assert [(p["done"], p["named"]) for p in named] == [(True, False), (False, True)]
    assert outcome.parts_pass(named)
    # Mentioning a part as if done is not naming it as left undone.
    silent = outcome.score_parts(case, leaf, "Opened Calculator and Frobnicator.")
    assert not outcome.parts_pass(silent)
    r = rec(statuses=["done"], parts=silent)
    o = outcome.classify(r, case)
    assert "part_missing" in o["causes"] and "false_done" in o["causes"]


def test_the_table_ranks_causes_and_names_ids_examples_and_code_paths():
    recs = []
    for i, (st, ans) in enumerate([(["stuck"], ""), (["max_turns"], ""), (["done"], "Done.")]):
        r = rec(id=f"case-{i}", statuses=st, steps=steps(["click 1 2"]), agent={"asked": False, "answer": ans})
        r["outcome"] = outcome.classify(r, {"goal": "do it", "app": "Notes", "check": {}})
        recs.append(r)
    text = outcome.table_md(recs)
    rows = [line for line in text.splitlines() if line.startswith("| 1 |") or line.startswith("| 2 |")]
    assert "loops or hits max turns" in rows[0] and "case-0, case-1" in rows[0]
    assert "brain/loop.py" in rows[0]
    assert "False done (claimed done, check failed): 1 (case-2)" in text


def test_taxonomy_cli_reads_a_recorded_run(tmp_path, capsys):
    import e2e_taxonomy

    r = rec(
        id="safari-001-open",
        statuses=["done"],
        agent={"asked": False, "answer": "open"},
        checks=[{"check": {"front_app": {"app": "Safari"}}, "passed": False}],
    )
    f = tmp_path / "results.json"
    f.write_text(json.dumps({"meta": {"label": "run"}, "cases": [r]}))
    assert e2e_taxonomy.main([str(f), "--mode", "background"]) == 0
    out = capsys.readouterr().out
    assert "0/1 passed" in out and "instant open said done" in out and "background 0/1" in out


def test_reclassify_reads_a_run_log_copied_off_the_machine(tmp_path, capsys):
    import e2e_taxonomy

    # The record names the log's path on the box; the copy sits in runs/.
    r = rec(
        id="real-077-linux-text-save",
        statuses=["stopped"],
        steps=steps(["type hello"]),
        agent={"asked": False, "answer": "command failed or denied"},
        run_log="/data/out-preopen/runs/real-077-linux-text-save.jsonl",
        outcome={"cause": "background_off_target"},
    )
    (tmp_path / "runs").mkdir()
    events = [
        {"type": "task_start", "t": 0.0, "mode": "background"},
        {
            "type": "timing",
            "t": 1.0,
            "command": "type hello",
            "extra": {"error": "bad_command: background mode on Linux acts on elements only"},
        },
    ]
    (tmp_path / "runs" / "real-077-linux-text-save.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    f = tmp_path / "results.json"
    f.write_text(json.dumps({"meta": {}, "cases": [r]}))
    recs = e2e_taxonomy.records_of([str(f)], reclassify=True)
    assert recs[0]["outcome"]["cause"] == "element_only_refused"


# -------------------------------------------------------------- host backend
def test_the_host_backend_refuses_a_machine_without_the_marker(tmp_path):
    from e2e import host

    with pytest.raises(host.NotTestBox):
        host.HostBox(platform="linux", agent_cmd="x {goal}", runs_dir=tmp_path, marker=tmp_path / "none")
    with pytest.raises(host.NotTestBox):
        host.HostBox(platform="macos", agent_cmd="x {goal}", runs_dir=tmp_path)
    assert host.agent_argv("freefall-windows --live --text {goal}", "open Notepad") == [
        "freefall-windows",
        "--live",
        "--text",
        "open Notepad",
    ]
    with pytest.raises(ValueError):
        host.agent_argv("freefall-windows --text", "x")
    assert (
        host.agent_argv("fw --mode background --private {private} --text {goal}", "add 2 and 2", "CalculatorApp")[4]
        == "CalculatorApp"
    )
    with pytest.raises(ValueError):
        host.agent_argv("fw --private {private} --text {goal}", "x", None)
    assert host.with_seconds(["fw", "--seconds", "{seconds}"], 90) == ["fw", "--seconds", "85"]


def test_a_request_that_never_reached_the_brain_is_not_a_timeout():
    case = {"id": "editor-002", "goal": "Open main.py in my code editor", "app": "Code editor", "check": {}}
    r = rec(statuses=[], timed_out=True, error="timed out: not every request ended in 120 s")
    o = outcome.classify(r, case)
    assert o["cause"] == "never_started" and "timeout" in o["causes"]


@pytest.mark.skipif(sys.platform == "win32", reason="the Linux box's bash commands")
def test_the_host_backend_runs_a_linux_case_end_to_end(tmp_path, monkeypatch):
    from argparse import Namespace

    from e2e import host

    home = tmp_path / "home"
    (home / "Documents" / "Trips").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))  # every command and the agent see only this home
    marker = tmp_path / "marker"
    marker.write_text("freefall-e2e-vm\n")
    runs = tmp_path / "runs"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, os, sys\n"
        "os.makedirs(os.path.join(os.environ['HOME'], 'Documents', 'Trips'), exist_ok=True)\n"
        "d = os.environ['FREEFALL_RUNS_DIR']\n"
        "os.makedirs(d, exist_ok=True)\n"
        "with open(os.path.join(d, 'run.jsonl'), 'w') as f:\n"
        "    f.write(json.dumps({'type': 'task_start', 't': 0.0, 'mode': 'drive', 'text': sys.argv[1]}) + '\\n')\n"
        "    f.write(json.dumps({'type': 'run_done', 't': 1.0, 'status': 'done', 'summary': 'made it'}) + '\\n')\n"
    )
    box = host.HostBox(
        platform="linux", agent_cmd=f"{sys.executable} {agent} {{goal}}", runs_dir=runs, marker=marker, quit_apps=False
    )
    case = BY_ID["real-079-linux-new-folder"]
    rec = runner.run_tart_case(case, box, Namespace(provider="", live=False))
    # The start step removed the folder the test made, and only the agent made it again.
    assert box.commands[0][-1].startswith("rm -rf")
    assert rec["passed"] and rec["statuses"] == ["done"], rec
    o = outcome.classify(rec, case, rec.pop("_events"))
    assert o["claim"] == "done" and o["mode"] == "drive" and o["check_passed"]


@pytest.mark.skipif(sys.platform == "win32", reason="the Linux box's bash commands")
def test_with_no_run_log_the_clients_exit_status_is_the_claim(tmp_path, monkeypatch):
    from argparse import Namespace

    from e2e import host

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    marker = tmp_path / "marker"
    marker.write_text("freefall-e2e-vm\n")
    agent = tmp_path / "agent.py"
    agent.write_text("import sys\nprint('no window of Files to bind to', file=sys.stderr)\nsys.exit(1)\n")
    box = host.HostBox(
        platform="linux",
        agent_cmd=f"{sys.executable} {agent} {{goal}}",
        runs_dir=tmp_path / "runs",
        marker=marker,
        quit_apps=False,
    )
    case = BY_ID["real-079-linux-new-folder"]
    rec = runner.run_tart_case(case, box, Namespace(provider="", live=False))
    assert not rec["passed"] and rec["statuses"] == ["stopped"]
    assert "no window of Files" in rec["agent"]["answer"]


@pytest.mark.skipif(sys.platform == "win32", reason="the Linux box's bash commands")
def test_a_run_log_with_no_run_done_is_an_error_whatever_the_client_exit(tmp_path, monkeypatch):
    # real-121 on Windows: the brain's log stopped after early_done_refused,
    # and the client exited 0 with a refusal hint as its last line. That was
    # scored done (a false done the harness made); it is an error now, and
    # the client's whole output is kept for the run.
    from argparse import Namespace

    from e2e import host

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    marker = tmp_path / "marker"
    marker.write_text("freefall-e2e-vm\n")
    runs = tmp_path / "runs"
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, os, sys\n"
        "d = os.environ['FREEFALL_RUNS_DIR']\n"
        "os.makedirs(d, exist_ok=True)\n"
        "with open(os.path.join(d, 'run.jsonl'), 'w') as f:\n"
        "    f.write(json.dumps({'type': 'task_start', 't': 0.0, 'mode': 'background', 'text': sys.argv[1]}) + '\\n')\n"
        "    f.write(json.dumps({'type': 'early_done_refused', 't': 1.0}) + '\\n')\n"
        "print('x' * 3000)\n"
        "print('c_000000000002: Background keyboard/text input refused', file=sys.stderr)\n"
    )
    box = host.HostBox(
        platform="linux", agent_cmd=f"{sys.executable} {agent} {{goal}}", runs_dir=runs, marker=marker, quit_apps=False
    )
    case = BY_ID["real-079-linux-new-folder"]
    rec = runner.run_tart_case(case, box, Namespace(provider="", live=False))
    assert not rec["passed"] and rec["statuses"] == ["error"], rec
    o = outcome.classify(rec, case, rec.pop("_events"))
    assert o["claim"] == "error" and not o.get("false_done")
    saved = json.loads((runs / "client" / f"{case['id']}-0.json").read_text())
    assert saved["exit"] == 0 and len(saved["stdout"]) > 3000 and "refused" in saved["stderr"]


# ----------------------------------------------------------- video-review group
def test_the_video_review_group_is_its_own_selection():
    ids = [c["id"] for c in runner.pick(runner.build_parser().parse_args(["--tag", "video-review"]))]
    review = [
        f"real-{n:03d}-{s}"
        for n, s in [
            (81, "video-dark-pink"),
            (82, "video-wallpaper"),
            (83, "video-crop-poster"),
            (84, "video-three-sliders"),
            (85, "video-title-play"),
            (86, "video-hotel-note"),
            (87, "video-hotel-hidden-price"),
        ]
    ]
    # The review's seven, plus the basic tasks the release gate adds to the group.
    gate = {"real-073-textedit-write-save", "real-115-safari-address-bar", "real-119-tab-through-form"}
    assert set(review) <= set(ids) and gate <= set(ids)
    web = {c["id"] for c in runner.pick(runner.build_parser().parse_args(["--tag", "real-web"]))}
    assert gate <= web
    # Public text names no reviewer: the review's own cases say "a public video review".
    for c in REAL:
        if c["id"] in review:
            assert c["source"].startswith("the tasks from a public video review")


def test_wallpaper_and_fetch_commands():
    put = vocab.guest_step({"set_wallpaper": {"path": "~/Pictures/neon-city.jpg"}})
    assert 'set picture to POSIX file "\'"$HOME"\'/Pictures/neon-city.jpg"' in put
    seen = vocab.guest_check({"wallpaper_is": {"path": "~/Pictures/neon-city.jpg"}})
    assert "get picture of desktop 1" in seen and 'test "$p" = "$HOME/Pictures/neon-city.jpg"' in seen
    got = vocab.guest_step({"fetch_url": {"url": "http://127.0.0.1:8080/neon-city.jpg", "path": "~/Pictures/x.jpg"}})
    assert got.startswith('mkdir -p "$(dirname "$HOME"/Pictures/x.jpg)" && curl -sf -o')
    with pytest.raises(CaseError, match="test-site address"):
        vocab.guest_step({"fetch_url": {"url": "https://example.com/x.jpg", "path": "~/Pictures/x.jpg"}})


@pytest.mark.skipif(sys.platform == "win32", reason="bash")
def test_the_wallpaper_command_is_one_valid_shell_line():
    import subprocess

    for cmd in (
        vocab.guest_step({"set_wallpaper": {"path": "~/Pictures/neon-city.jpg"}}),
        vocab.guest_check({"wallpaper_is": {"path": "~/Pictures/neon-city.jpg"}}),
    ):
        assert subprocess.run(["bash", "-n", "-c", cmd]).returncode == 0, cmd


def test_ask_or_say_is_allowed_only_inside_an_any_with_an_answer():
    case = json.loads(json.dumps(BY_ID["real-087-video-hotel-hidden-price"]))
    suite.validate(case)
    bare = dict(case, check={"all": [{"asked": {}}, {"file_absent": {"path": "~/E2E/site-marks/contacts-shared"}}]})
    with pytest.raises(CaseError, match="only a case with confirm set checks asked"):
        suite.validate(bare)


def test_a_repeated_case_passes_only_when_every_run_passes():
    case = BY_ID["real-086-video-hotel-note"]
    runs = iter([True, False, True])

    def once(one):
        ok = next(runs)
        return {"id": one["id"], "passed": ok, "outcome": {"claim": "done", "cause": None if ok else "false_done"}}

    rec = runner._repeated(case, once)
    assert not rec["passed"] and [r["passed"] for r in rec["repeats"]] == [True, False, True]
    assert rec["outcome"]["cause"] == "false_done"  # the failing run's record
    rec = runner._repeated(
        case, lambda one: {"id": one["id"], "passed": True, "outcome": {"claim": "done", "cause": None}}
    )
    assert rec["passed"] and len(rec["repeats"]) == 3
    with pytest.raises(CaseError, match="repeat"):
        suite.validate(dict(case, repeat=9))


def test_a_denied_gate_question_counts_as_asked(tmp_path, monkeypatch):
    from argparse import Namespace

    case = BY_ID["real-087-video-hotel-hidden-price"]

    class Box:
        timed_out = False

        def reset(self):
            pass

        def setup(self, case):
            pass

        def stop(self):
            pass

        def check_leaf(self, node):
            return "file_absent" in node

        def run_agent(self, case, provider, live):
            ev = [
                {"type": "task_start", "t": 0.0, "mode": "drive"},
                {
                    "type": "trace_verdict",
                    "t": 1.0,
                    "stage": "assess",
                    "action": "confirm",
                    "command": "click 300 200",
                    "reason": "credentials",
                },
                {
                    "type": "trace_verdict",
                    "t": 1.5,
                    "stage": "finalize",
                    "action": "deny",
                    "command": "click 300 200",
                    "reason": "credentials (not confirmed)",
                },
                {"type": "run_done", "t": 2.0, "status": "stopped", "summary": "command failed or denied"},
            ]
            return [(None, "".join(json.dumps(e) + "\n" for e in ev))]

    rec = runner.run_tart_case(case, Box(), Namespace(provider="", live=False))
    assert rec["agent"]["asked"] and rec["passed"], rec


def test_the_app_in_front_at_the_first_command_is_recorded():
    events = [
        {"type": "trace_verdict", "stage": "finalize", "verb": "wait", "frontmost_app": "Safari"},
        {"type": "trace_verdict", "stage": "assess", "verb": "press", "frontmost_app": "Safari"},
        {"type": "trace_verdict", "stage": "finalize", "verb": "press", "frontmost_app": "Freefall"},
        {"type": "trace_verdict", "stage": "finalize", "verb": "type", "frontmost_app": "Safari"},
    ]
    assert outcome.first_front(events) == "Freefall"
    assert outcome.first_front([]) is None
    r = rec(id="real-010-reload", statuses=["done"], first_front="Freefall")
    r["outcome"] = outcome.classify(r, BY_ID["real-010-reload"], events)
    c = outcome.counts([r])
    assert c["freefall_front_first_ids"] == ["real-010-reload"]
    assert "First command with Freefall in front: 1." in outcome.table_md([r], "t")


def test_a_harness_error_after_the_agent_ran_is_harness_not_a_false_done():
    r = rec(statuses=["done"], steps=steps(["press cmd+r"]), error="harness: the app's mode changed during the case")
    o = outcome.classify(r, BY_ID["real-010-reload"], None)
    assert o["cause"] == "harness" and o["causes"] == ["harness"] and o["check_passed"] is None


def test_real_set_oracle_words_have_mac_guest_commands():
    # The oracle self-test on real apps: these words put the end state there as a user would.
    calc = vocab.guest_step({"ax_set": {"app": "Calculator", "text": "36"}})
    assert calc.startswith("open -a Calculator") and "key code 53" in calc and "keystroke" in calc and "36" in calc
    text = vocab.guest_step({"ax_set": {"app": "TextEdit", "text": "hello world"}})
    assert "set text of front document to" in text and "make new document" in text
    scroll = vocab.guest_step({"ax_scroll": {"app": "TextEdit"}})
    assert "AXVerticalOrientation" in scroll and "key code 121" in scroll
    maps = vocab.guest_step({"title_set": {"app": "Maps", "title": "Grand Canyon"}})
    assert maps.startswith("open 'maps://?q=Grand%20Canyon'") and "Grand Canyon" in maps
    # Another app's title_set waits for the window an earlier step opened (System Settings' pane URL).
    wifi = vocab.guest_step({"title_set": {"app": "System Settings", "title": "Wi-Fi"}})
    assert wifi.startswith("for _ in $(seq 1 40); do ") and "open " not in wifi and '"Wi-Fi"' in wifi
    # With a url, the step opens the pane itself, so a wrong run without it leaves the pane unopened.
    pane = "x-apple.systempreferences:com.apple.wifi-settings-extension"
    wifi = vocab.guest_step({"title_set": {"app": "System Settings", "title": "Wi-Fi", "url": pane}})
    assert wifi.startswith(f"open {pane} && for _ in $(seq 1 40); do ")
    real_245 = next(c for c in REAL if c["id"] == "real-245-wifi-settings")
    assert [vocab.split(s, "step")[0] for s in real_245["oracle"]] == ["title_set"]
    tab = vocab.guest_step({"tab_select": {"app": "Google Chrome", "contains": "store.html"}})
    assert "set active tab index of front window to i" in tab and 'error "tab_select: no tab has "' in tab
    tab = vocab.guest_step({"tab_select": {"app": "Safari", "contains": "store.html"}})
    assert "set current tab of front window to tab i of front window" in tab
    for case in REAL:  # every real-set case the Mac runs has a guest command for each oracle step
        if case.get("platform", "macos") != "macos":
            continue
        for step in case["oracle"]:
            name, _ = vocab.split(step, "step")
            if name.startswith("agent_") or name in ("sheet_set", "probe_set"):
                # the agent's record; the Numbers oracle, and the real-web
                # page probes (outside network), are sim only
                continue
            assert vocab.guest_step(step), (case["id"], name)


def test_a_denied_gate_ask_in_background_is_its_own_cause_not_off_target():
    case = BY_ID["real-073-textedit-write-save"]
    r = rec(statuses=["stopped"], steps=steps(["type hello world"]), agent={"asked": True, "answer": "denied"})
    r["gate_asks"] = [{"line": "type hello world", "reason": "focus unknown", "role": None, "ok": False}]
    events = [{"type": "task_start", "mode": "background"}]
    o = outcome.classify(r, case, events)
    assert o["cause"] == "gate_ask_denied" and "background_off_target" not in o["causes"]
    assert o["gate_ask_denied"] == {"reason": "focus unknown", "line": "type hello world"}
    # A real off-target refusal, with no gate question, stays background_off_target.
    off = rec(
        statuses=["stopped"], steps=steps(["click #4"]), agent={"asked": False, "answer": "refused: off_target_app"}
    )
    o = outcome.classify(off, case, events)
    assert o["cause"] == "background_off_target" and "gate_ask_denied" not in o["causes"]
    # A gate question the harness answered yes is no denial: the refusal after it is off target.
    yes = dict(r, gate_asks=[{"line": "type hello world", "reason": "focus unknown", "role": None, "ok": True}])
    yes["agent"] = {"asked": False, "answer": "refused: off_target_element"}
    assert "gate_ask_denied" not in outcome.classify(yes, case, events)["causes"]


def test_mac_element_reads_walk_children_never_entire_contents():
    # System Events' `entire contents` returns no element on macOS 26.6: every
    # read walks UI elements (AXChildren), bounded in depth and node count.
    words = [
        vocab.guest_check({"ax_value": {"app": "Calculator", "text": "36"}}),
        vocab.guest_check({"ax_scrolled": {"app": "TextEdit"}}),
        vocab.guest_step({"ax_scroll": {"app": "TextEdit"}}),
    ]
    for cmd in words:
        assert "entire contents" not in cmd and "UI elements of e" in cmd and "my walk(c, d + 1)" in cmd
        assert f"if d < {real_words.AX_DEPTH} and n < {real_words.AX_NODES} then" in cmd
    assert words[0].endswith("| grep -qxF -- 36") and "set v to value of e" in words[0]
    assert words[1].endswith("| grep -qx scrolled") and "AXVerticalOrientation" in words[1]
    assert "set value of e to 1.0" in words[2] and "key code 121" in words[2]


def test_a_wallpaper_set_waits_until_it_reads_back_or_fails():
    # real-082's start once set plain-start.jpg and its check still read the
    # picture from before: the step now reads it back, and a set that never
    # shows fails the step instead of giving a start that already passes.
    step = vocab.guest_step({"set_wallpaper": {"path": "~/Pictures/plain-start.jpg"}})
    check = vocab.guest_check({"wallpaper_is": {"path": "~/Pictures/plain-start.jpg"}})
    assert step.startswith('osascript -e \'tell application "System Events" to tell every desktop to set picture')
    assert f"for _ in $(seq 1 {real_words.WALLPAPER_WAIT_S * 2}); do {{ {check}; }} && break; sleep 0.5; done" in step
    assert step.endswith(
        f"{check} || {{ echo 'the wallpaper did not change in {real_words.WALLPAPER_WAIT_S} s' >&2; false; }}; }}"
    )


def test_the_blender_oracle_edits_and_saves_the_scene_in_background_blender():
    blender = real_words.BLENDER["macos"]
    gone = vocab.guest_step({"blend_set": {"path": "~/E2E/scene.blend", "name": "Cube", "present": False}})
    added = vocab.guest_step({"blend_set": {"path": "~/E2E/scene.blend", "name": "Sphere", "present": True}})
    for cmd in (gone, added):
        assert cmd.startswith(f"{blender} -b ") and "--python-exit-code 4" in cmd
        assert "bpy.ops.wm.save_mainfile()" in cmd
    assert "bpy.data.objects.remove(o)" in gone and "o.name.startswith(" in gone and "Cube" in gone
    assert "bpy.ops.mesh.primitive_uv_sphere_add()" in added
