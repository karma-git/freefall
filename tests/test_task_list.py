"""Task lists (tasks/queue.py): several tasks in one request, run
one after another, each with its own run, done check and confirmations.

Offline: the splitter and runner alone, the app session with scripted runs,
and the CLI with the fake provider and a fake capture. No model, no input."""

from __future__ import annotations

import asyncio
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall import cli
from freefall.brain import RunResult
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.tasks import TaskStore, queue
from test_voice_local import _fake_capture


# ------------------------------------------------------------------ splitting
@pytest.mark.parametrize(
    "text, items, keep",
    [
        ("1. open Notes\n2. open Safari", ["open Notes", "open Safari"], False),
        ("Do these:\n- make a note\n- empty nothing\nkeep going if one fails", ["make a note", "empty nothing"], True),
        ("* a\n* b\n* c\nDon't stop on errors.", ["a", "b", "c"], True),
        ("1) first\n\n2) second\ncontinue even if a task fails", ["first", "second"], True),
    ],
)
def test_a_list_splits_into_its_tasks(text, items, keep):
    listed = queue.split(text)
    assert listed is not None and listed.items == items and listed.keep_going is keep


@pytest.mark.parametrize(
    "text",
    [
        "open Notes and write milk",
        "make a note in Notes with:\n- milk\n- eggs",  # the list is the note's content
        "Send Bob this message:\n1. I am late\n2. the meeting moved",
        "In Mail:\n1. reply to Anna\n2. archive it",  # the heading is context the tasks need
        "1. only one item",
        "Write this note:\n1. eggs\n2. milk\nthen save it",  # the list is the note's content: one task
        "1. a\nplain prose in between\n2. b",
        "\n".join(f"{i}. task {i}" for i in range(1, 23)),  # more than MAX_ITEMS
        "",
    ],
)
def test_anything_else_stays_one_task(text):
    assert queue.split(text) is None


def test_cli_texts_make_a_list_and_the_keep_going_line_is_not_a_task():
    listed = queue.from_texts(["open Notes", "keep going if one fails", "open Safari"])
    assert listed.items == ["open Notes", "open Safari"] and listed.keep_going
    assert queue.from_texts(["open Notes"]).items == ["open Notes"]
    assert queue.from_texts(["1. a\n2. b"]).items == ["a", "b"]


# --------------------------------------------------------------------- runner
def run(items, statuses, keep=False, stop_at=None):
    ran = []
    stopped = []

    async def one(i, text):
        ran.append(text)
        if stop_at == i:
            stopped.append(True)
        return statuses[i]

    result = asyncio.run(queue.run_list(queue.TaskList(items, keep), one, lambda: bool(stopped)))
    return ran, result


def test_tasks_run_in_order_one_at_a_time():
    order = []

    async def one(i, text):
        order.append(("start", text))
        await asyncio.sleep(0.01)
        order.append(("end", text))
        return "done"

    result = asyncio.run(queue.run_list(queue.TaskList(["a", "b", "c"]), one, lambda: False))
    assert order == [("start", "a"), ("end", "a"), ("start", "b"), ("end", "b"), ("start", "c"), ("end", "c")]
    assert result.ok and queue.report(result, 3) == "task list: 3 of 3 done"


def test_a_failed_task_stops_the_list_by_default():
    ran, result = run(["a", "b", "c"], ["done", "error", "done"])
    assert ran == ["a", "b"] and result.not_run == ["c"] and not result.ok
    assert "task 2 did not finish" in queue.report(result, 3) and "keep going if one fails" in queue.report(result, 3)


@pytest.mark.parametrize("failure", ["error", "unverified", "timeout", "max_turns"])
def test_keep_going_starts_the_next_task_after_a_failure(failure):
    ran, result = run(["a", "b", "c"], ["done", failure, "done"], keep=True)
    assert ran == ["a", "b", "c"] and not result.not_run and not result.ok
    assert queue.report(result, 3) == "task list: 2 of 3 done; not finished: b"


def test_a_refused_task_is_a_failure_for_the_list():
    # A task that failed (here: refused as it started) stops a list without keep going.
    ran, result = run(["send it", "then this"], ["failed", "done"])
    assert ran == ["send it"] and result.not_run == ["then this"]


def test_a_stop_stops_the_task_and_the_rest_even_with_keep_going():
    ran, result = run(["a", "b", "c"], ["done", "done", "done"], keep=True, stop_at=0)
    assert ran == ["a"] and result.not_run == ["b", "c"] and result.why == "stopped"
    ran, result = run(["a", "b"], ["stopped", "done"], keep=True)
    assert ran == ["a"] and result.why == "stopped"


def test_a_question_for_the_user_stops_the_list():
    ran, result = run(["a", "b"], ["asked", "done"], keep=True)
    assert ran == ["a"] and result.not_run == ["b"] and "asked you a question" in result.why


# ------------------------------------------------------------ the app session
def scripted(session, statuses, log, hold=None):
    """session.brain returns a scripted run per task; `hold`: an Event the
    run with status "hold" waits on."""
    made = []

    def brain(provider=None, decider=None, planning=False, model=None):
        status = statuses[len(made)]

        async def go(title):
            log.append(title)
            if status.startswith("hold"):  # "hold" ends done, "hold:asked" ends asked
                await hold.wait()
                return RunResult(status.partition(":")[2] or "done", summary=title, turns=1)
            return RunResult(status, summary=title, turns=1)

        b = SimpleNamespace(run=go, cfg=SimpleNamespace(guide=False), said=[], confirmed=[], gate=object(), carried=[])
        b.carry_sends = b.carried.append  # the earlier task's brain, whose sends count (public #95)
        made.append(b)
        return b

    session.brain = brain
    return made


def with_session(body):
    async def go():
        session = Session(Config(provider="fake:scripted", decider="fake"))
        session.emit = AsyncMock()
        try:
            await body(session)
        finally:
            await session.close()

    asyncio.run(go())


LIST = "1. open Notes\n2. make a note\n3. open Safari"


def test_the_session_runs_a_list_in_order_each_task_with_its_own_brain():
    log = []

    async def body(s):
        made = scripted(s, ["done", "done", "done"], log)
        first = await s.start(user=True, text=LIST)
        assert first["title"] == "open Notes" and len(first["list"]) == 3
        # The rest are in the task list at once, queued, for the app and MCP to show.
        assert [t["state"] for t in await s.call("tasks")][1:] == ["queued", "queued"]
        await s.list_job
        assert log == ["open Notes", "make a note", "open Safari"]
        assert len({id(b) for b in made}) == 3 and len({id(b.gate) for b in made}) == 3
        assert [t["outcome"] for t in await s.call("tasks")] == ["completed"] * 3
        assert not s.turn_busy()

    with_session(body)


def test_the_session_stops_the_list_after_a_failure_and_says_why_on_the_rest():
    log = []

    async def body(s):
        scripted(s, ["done", "error", "done"], log)
        await s.start(user=True, text=LIST)
        await s.list_job
        assert log == ["open Notes", "make a note"]
        states = [(t["title"], t["state"]) for t in await s.call("tasks")]
        assert states[2] == ("open Safari", "stopped")
        # Not left queued for good: an MCP client polling it gets an outcome, and the note says why.
        rest = (await s.call("tasks"))[2]
        assert rest["outcome"] == "stopped" and any("Not started: task 2 did not finish" in n for n in rest["notes"])
        codes = [c.kwargs.get("code") for c in s.emit.await_args_list if c.args and c.args[0] == "error"]
        assert "task_list" in codes

    with_session(body)


def test_keep_going_in_the_session_runs_past_a_failure():
    log = []

    async def body(s):
        scripted(s, ["error", "done", "done"], log)
        await s.start(user=True, text=LIST + "\nkeep going if one fails")
        await s.list_job
        assert log == ["open Notes", "make a note", "open Safari"]

    with_session(body)


def test_stop_ends_the_running_task_and_the_rest_never_start():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done", "done"], log, hold)
        await s.start(user=True, text=LIST + "\nkeep going if one fails")
        await asyncio.sleep(0.05)
        assert s.turn_busy()
        queued = await s.start(user=True, text="something else")  # a follow-up joins the list
        assert queued["state"] == "queued" and len(queued["list"]) == 4
        await s.stop()  # what Esc twice in the app does
        assert log == ["open Notes"] and s.list_job.done()
        assert [t["state"] for t in await s.call("tasks")] == ["stopped"] * 4
        await asyncio.sleep(0.05)
        assert log == ["open Notes"]

    with_session(body)


def test_a_follow_up_while_one_task_runs_runs_after_it():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done"], log, hold)
        first = await s.start("make a note milk", user=True)
        assert "list" not in first
        await asyncio.sleep(0.05)
        got = await s.start("then write a summary", user=True)  # typed while the first one runs
        assert got["state"] == "queued" and got["list"] == [first["task_id"], got["task_id"]]
        assert log == ["make a note milk"]
        hold.set()
        await s.list_job
        assert log == ["make a note milk", "then write a summary"]
        assert [t["outcome"] for t in await s.call("tasks")] == ["completed", "completed"]

    with_session(body)


def test_follow_ups_join_a_running_list_and_wait_after_a_failure():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "error", "done", "done"], log, hold)
        await s.start(LIST, user=True)
        await s.start("summarize the page", user=True)
        hold.set()
        await s.list_job
        # Task 2 failed: by default the rest, the follow-up too, never start.
        assert log == ["open Notes", "make a note"]
        assert [t["state"] for t in await s.call("tasks")][2:] == ["stopped", "stopped"]
        # Once the list ended, a new request starts on its own.
        scripted(s, ["done"], log)
        got = await s.start("write a summary", user=True)
        assert "list" not in got
        await s.job
        assert log[-1] == "write a summary"

    with_session(body)


def test_a_follow_up_waits_for_the_running_task_confirmations_unchanged():
    # Each task of the list builds its own brain when it starts, so a
    # follow-up is checked (mode, key, confirmations) when it runs, not when queued.
    log = []

    async def body(s):
        hold = asyncio.Event()
        made = scripted(s, ["hold", "done"], log, hold)
        await s.start("make a note milk", user=True)
        await s.start("send the draft", user=True)
        assert len(made) == 1  # nothing built for the follow-up yet
        hold.set()
        await s.list_job
        assert len(made) == 2 and made[0].gate is not made[1].gate

    with_session(body)


def test_only_the_users_own_plain_requests_are_queued():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done"], log, hold)
        await s.start("make a note milk", user=True)
        await asyncio.sleep(0.05)
        # MCP and Live delegation poll or watch the task they asked for: still "busy".
        with pytest.raises(ValueError, match="busy"):
            await s.start("write a summary")
        # An instant command runs now or not at all; planned later it would lose its meaning.
        with pytest.raises(ValueError, match="busy"):
            await s.start("scroll down", user=True)
        # "keep going if one fails" is the user's say about the list, not a task.
        got = await s.start("keep going if one fails", user=True)
        assert len(got["list"]) == 1 and s.list[0].keep_going
        hold.set()
        await s.list_job
        assert log == ["make a note milk"]

    with_session(body)


def test_a_queued_task_refused_as_it_starts_is_reported_and_the_list_goes_on_if_allowed():
    log = []

    async def body(s):
        scripted(s, ["done", "done", "done"], log)
        real_brain = s.brain
        calls = []

        def brain(*a, **kw):
            calls.append(1)
            if len(calls) == 2:
                raise ValueError("no key for that model")  # what start() raises for task 2
            return real_brain(*a, **kw)

        s.brain = brain
        await s.start(LIST + "\nkeep going if one fails", user=True)
        await s.list_job
        assert log == ["open Notes", "open Safari"]
        task2 = (await s.call("tasks"))[1]
        assert task2["state"] == "stopped" and any("Task did not start" in n for n in task2["notes"])
        errors = [c.kwargs.get("message", "") for c in s.emit.await_args_list if c.args and c.args[0] == "error"]
        assert any("no key for that model" in m for m in errors)

    with_session(body)


def test_a_task_dismissed_from_the_list_is_skipped():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done", "done"], log, hold)
        first = await s.start(user=True, text=LIST)
        s.tasks.done(first["list"][1])  # the user dismissed "make a note" while "open Notes" ran
        hold.set()
        await s.list_job
        assert log == ["open Notes", "open Safari"]

    with_session(body)


def test_a_single_task_is_unchanged():
    log = []

    async def body(s):
        scripted(s, ["done"], log)
        got = await s.start(user=True, text="open Notes and write 1. milk")
        assert "list" not in got and s.list_job is None
        await s.job
        assert log == ["open Notes and write 1. milk"]

    with_session(body)


# ------------------------------------------------------------------------ CLI
def cli_run(monkeypatch, tmp_path, texts, script, capsys):
    _fake_capture(monkeypatch)
    planner = FakeProvider(script=script)
    monkeypatch.setattr("freefall.providers.get_provider", lambda *_: planner)
    cfg = Config(
        provider="fake:scripted", decider="fake", data_dir=str(tmp_path), runs_dir=str(tmp_path / "runs"), max_turns=1
    )
    monkeypatch.setattr(cli, "load_config", lambda *_: cfg)
    argv = ["run", "--no-tap"]
    for t in texts:
        argv += ["--text", t]
    rc = cli.main(argv)
    with closing(TaskStore(tmp_path / "tasks.sqlite")) as store:
        titles = [(t.title, t.status) for t in store.list()]
    return rc, titles, planner, capsys.readouterr().out


def test_cli_runs_each_text_as_its_own_task(monkeypatch, tmp_path, capsys):
    rc, titles, planner, out = cli_run(
        monkeypatch, tmp_path, ["first job", "second job"], ['done "one"\n', 'done "two"\n'], capsys
    )
    assert rc == 0 and titles == [("first job", "done"), ("second job", "done")]
    # Each task is planned on its own: the second planner call is the second task's first turn.
    prompts = [c["messages"][-1].content for c in planner.calls]
    assert "[active] first job" in prompts[0] and "[active] second job" in prompts[1]
    assert "task 1/2: first job" in out and "task 2/2: second job" in out and "task list: 2 of 2 done" in out


def test_cli_stops_the_list_after_a_task_that_did_not_finish(monkeypatch, tmp_path, capsys):
    # max_turns=1 and no done: the first task runs out of turns.
    rc, titles, planner, out = cli_run(
        monkeypatch, tmp_path, ["first job", "second job"], ['note "x"\n', 'done "two"\n'], capsys
    )
    assert rc == 1 and [t for t, _ in titles] == ["first job"] and len(planner.calls) == 1
    assert "these did not start: second job" in out


def test_cli_keep_going(monkeypatch, tmp_path, capsys):
    rc, titles, planner, out = cli_run(
        monkeypatch,
        tmp_path,
        ["first job", "second job", "keep going if one fails"],
        ['note "x"\n', 'done "two"\n'],
        capsys,
    )
    assert [t for t, _ in titles] == ["first job", "second job"] and rc == 0  # max_turns exits 0, as for one task
    assert "task list: 1 of 2 done; not finished: first job" in out


def test_cli_esc_twice_stops_the_rest(monkeypatch, tmp_path, capsys):
    from freefall import safety

    switches = []

    class Recorded(safety.KillSwitch):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            switches.append(self)

    monkeypatch.setattr(safety, "KillSwitch", Recorded)

    class EscDuringFirst(FakeProvider):
        async def stream(self, *args, **kwargs):
            switches[0].trigger("Esc pressed twice")
            async for chunk in super().stream(*args, **kwargs):
                yield chunk

    _fake_capture(monkeypatch)
    planner = EscDuringFirst(script=['done "one"\n', 'done "two"\n'])
    monkeypatch.setattr("freefall.providers.get_provider", lambda *_: planner)
    cfg = Config(provider="fake:scripted", decider="fake", data_dir=str(tmp_path), runs_dir=str(tmp_path / "runs"))
    monkeypatch.setattr(cli, "load_config", lambda *_: cfg)
    rc = cli.main(["run", "--no-tap", "--text", "first job", "--text", "second job"])
    out = capsys.readouterr().out
    assert rc == 1 and len(planner.calls) == 1
    assert "stopped, not started: second job" in out


def test_one_text_parses_as_before_and_several_make_a_list():
    one = cli.build_parser().parse_args(["run", "--text", "  keep spaces  "])
    assert one.text == "  keep spaces  "  # unchanged for every caller of args.text
    two = cli.build_parser().parse_args(["run", "--text", "a", "--text", "b", "--text", "c"])
    assert two.text == ["a", "b", "c"] and cli._task_texts(two) == ["a", "b", "c"]


def test_cli_refuses_a_list_longer_than_the_limit(capsys):
    argv = ["run", "--no-tap"] + [a for i in range(queue.MAX_ITEMS + 1) for a in ("--text", f"task {i}")]
    assert cli.main(argv) == 2
    assert "at most" in capsys.readouterr().out


# ------------------------------------------------------- review probes
def test_probe_1_a_send_in_an_earlier_task_makes_a_later_send_ask():
    # "1. send hi to Sam / 2. send hey to Sam": on main one task, whose second
    # send asks (public #95). Split, each task carries the sends before it.
    log = []

    async def body(s):
        made = scripted(s, ["done", "done", "done"], log)
        await s.start(user=True, text=LIST)
        await s.list_job
        assert made[0].carried == [] and made[1].carried == [made[0]] and made[2].carried == [made[1]]

    with_session(body)


def test_probe_1_the_carried_send_reaches_the_resend_guard():
    from freefall.commands import parse_line
    from freefall.safety.gate import Verdict
    from test_brain import make

    first, _, _, _ = make('done "ok"\n')
    first._sent = [(1, ("Messages", "Sam", "hi"))]  # task 1 sent "hi" to Sam
    second, _, _, _ = make('done "ok"\n')
    second._turn_no = 1
    allow = Verdict("allow", "low risk", 0.0)
    cmd = parse_line("press return")
    assert second._resend_verdict(cmd, allow, ("Messages", "Sam", "hey")).action == "allow"
    second.carry_sends(first)
    asked = second._resend_verdict(cmd, allow, ("Messages", "Sam", "hey"))
    assert asked.action == "confirm" and asked.force and "sends again" in asked.reason


def test_probe_1_the_cli_carries_sends_to_the_next_task(monkeypatch, tmp_path, capsys):
    from freefall.brain import Brain

    carried = []
    real = Brain.carry_sends

    def spy(self, earlier):
        carried.append((self, earlier))
        return real(self, earlier)

    monkeypatch.setattr(Brain, "carry_sends", spy)
    rc, _, _, _ = cli_run(monkeypatch, tmp_path, ["first job", "second job"], ['done "one"\n', 'done "two"\n'], capsys)
    assert rc == 0 and len(carried) == 1 and carried[0][0] is not carried[0][1]


def test_probe_2_closing_live_stops_a_list_it_delegated():
    from test_live import local_session

    log = []

    async def run():
        s, _ = local_session()
        hold = asyncio.Event()
        scripted(s, ["hold", "done", "done"], log, hold)
        s.local = False
        s.emit = AsyncMock()
        try:
            await s.live_start()
            got = await s.live.tool_task("delegate", LIST + "\nkeep going if one fails")
            assert got["ok"]
            await asyncio.sleep(0.05)
            assert log == ["open Notes"]
            await s.live_stop()
            await asyncio.wait({s.list_job})
            await asyncio.sleep(0.05)
            assert log == ["open Notes"]  # neither "make a note" nor "open Safari" started
            assert [t["state"] for t in await s.call("tasks")] == ["stopped"] * 3
            assert not s.turn_busy()
        finally:
            await s.close()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_the_live_note_names_every_task_of_a_delegated_list():
    from test_live import local_session

    log = []

    async def run():
        s, _ = local_session()
        scripted(s, ["done", "error"], log)
        s.local = False
        s.emit = AsyncMock()
        try:
            await s.live_start()
            s.live.backend.send_text = AsyncMock()
            got = await s.live.tool_task("delegate", "1. open Notes\n2. open Safari\nkeep going if one fails")
            await s.list_job
            for _ in range(20):
                if s.live.backend.send_text.await_args_list:
                    break
                await asyncio.sleep(0.01)
            note = s.live.backend.send_text.await_args_list[-1].args[0]
            first, second = got["task_id"], got["list"][1]
            assert "task list ended" in note and f"#{first} done" in note and f"#{second} stopped" in note
        finally:
            await s.close()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize(
    "text",
    ["continue fixing the errors", "carry on, the build failed", "keep going until the errors are gone", "go on"],
)
def test_probe_3_a_request_that_mentions_errors_is_a_task_not_the_switch(text):
    assert not queue.KEEP_GOING.match(text)
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done"], log, hold)
        await s.start("fix the build", user=True)
        await asyncio.sleep(0.05)
        got = await s.start(text, user=True)  # typed while the first runs: queued, never dropped
        assert got["state"] == "queued" and len(got["list"]) == 2
        hold.set()
        await s.list_job
        assert log == ["fix the build", text]

    with_session(body)


@pytest.mark.parametrize(
    "text",
    [
        "keep going if one fails",
        "Keep going even if a task fails.",
        "continue on errors",
        "don't stop if something goes wrong",
        "never stop on failure",
        "please carry on if one is refused",
    ],
)
def test_the_switch_is_a_whole_line_that_only_says_it(text):
    assert queue.KEEP_GOING.match(text)
    assert queue.split(f"1. a\n2. b\n{text}").keep_going


def test_probe_4_a_stop_before_the_list_starts_ends_every_task():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done", "done"], log, hold)
        await s.start(user=True, text=LIST)
        await s.stop()  # before the list job (or the first task) took a step
        assert [t["state"] for t in await s.call("tasks")] == ["stopped"] * 3
        assert s.list is None and not s.turn_busy()

    with_session(body)


@pytest.mark.parametrize("heading", ["Steps:", "In order:", "Do this:", "One after another:", "Step:"])
def test_a_procedure_heading_keeps_its_steps_one_task(heading):
    assert queue.split(f"{heading}\n1. open Settings\n2. turn on Wi-Fi") is None


@pytest.mark.parametrize("heading", ["Tasks:", "Do these:", "To-dos:", "Do these tasks in order:", "My tasks:"])
def test_a_heading_that_names_separate_tasks_splits(heading):
    assert queue.split(f"{heading}\n1. open Notes\n2. open Safari").items == ["open Notes", "open Safari"]


def test_a_task_its_own_run_stopped_stops_the_list_even_with_keep_going():
    # A declined confirmation (or a second send not confirmed) stops the
    # brain's run, as on the CLI, where it is the list's kill switch too.
    log = []

    async def body(s):
        scripted(s, ["stopped", "done", "done"], log)
        await s.start(user=True, text=LIST + "\nkeep going if one fails")
        await s.list_job
        assert log == ["open Notes"]
        assert [t["state"] for t in await s.call("tasks")][1:] == ["stopped", "stopped"]

    with_session(body)


def test_a_request_typed_after_a_question_is_its_answer():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold:asked", "done"], log, hold)
        await s.start("book a table", user=True)
        await asyncio.sleep(0.05)
        await s.start("for two at 8", user=True)  # typed while it ran (its question showed)
        hold.set()
        await s.list_job
        assert log == ["book a table", "for two at 8"]

    with_session(body)


def test_a_question_still_stops_the_rest_of_a_written_list():
    log = []

    async def body(s):
        scripted(s, ["asked", "done", "done"], log)
        await s.start(user=True, text=LIST + "\nkeep going if one fails")
        await s.list_job
        assert log == ["open Notes"]

    with_session(body)


def test_a_closing_session_starts_no_next_task():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold", "done"], log, hold)
        await s.start(user=True, text="1. open Notes\n2. open Safari")
        await asyncio.sleep(0.05)
        s.closing = True  # close() is waiting for the provider warm-up
        hold.set()
        await s.list_job
        assert log == ["open Notes"]

    with_session(body)


def test_the_report_counts_a_dismissed_task_as_dismissed_not_done():
    ended = queue.ListResult(ran=[("a", queue.OK), ("b", queue.SKIPPED), ("c", queue.OK)])
    assert ended.ok
    assert queue.report(ended, 3) == "task list: 2 of 3 done; dismissed: b"


# ------------------------------------------- Markdown checklists (public #3324)
CHECKLIST = "Tasks:\n- [x] Completed one\n- [ ] Read new\n- [X] Completed two\n- [ ] Compare new"


def test_a_checklist_runs_only_its_open_items():
    listed = queue.split(CHECKLIST)
    assert listed is not None and listed.items == ["Read new", "Compare new"]
    assert listed.checked == ["Completed one", "Completed two"]


def test_a_checked_item_still_counts_as_a_list_line():
    one_open = queue.split("- [x] sent the report\n- [ ] archive it")
    assert one_open is not None and one_open.items == ["archive it"]
    all_done = queue.split("1. [x] a\n2. [X] b")
    assert all_done is not None and all_done.items == [] and all_done.checked == ["a", "b"]
    # The limit is on tasks to run: checked lines do not count toward it.
    long = "\n".join([f"- [x] old {i}" for i in range(queue.MAX_ITEMS)] + ["- [ ] new a", "- [ ] new b"])
    listed = queue.split(long)
    assert listed is not None and listed.items == ["new a", "new b"]


def test_a_checklist_under_a_content_heading_stays_one_task():
    # The list is the note's content, boxes included: one task, unchanged.
    assert queue.split("Make a note with:\n- [x] milk\n- [ ] eggs") is None


def test_the_session_never_starts_a_checked_item():
    log = []

    async def body(s):
        scripted(s, ["done", "done"], log)
        first = await s.start(user=True, text=CHECKLIST)
        assert first["title"] == "Read new" and len(first["list"]) == 2
        await s.list_job
        assert log == ["Read new", "Compare new"]
        assert [t["title"] for t in await s.call("tasks")] == ["Read new", "Compare new"]

    with_session(body)


def test_the_session_refuses_a_checklist_with_every_item_checked():
    log = []

    async def body(s):
        scripted(s, ["done"], log)
        with pytest.raises(ValueError, match="already checked off"):
            await s.start(user=True, text="- [x] a\n- [x] b")
        with pytest.raises(ValueError, match="already checked off"):
            await s.start(text="- [x] a\n- [x] b", user=False)  # as MCP's run_task calls it
        assert log == [] and await s.call("tasks") == []

    with_session(body)


def test_a_follow_up_checklist_with_every_item_checked_queues_nothing():
    log = []

    async def body(s):
        hold = asyncio.Event()
        scripted(s, ["hold"], log, hold)
        await s.start("make a note milk", user=True)
        await asyncio.sleep(0.05)
        with pytest.raises(ValueError, match="already checked off"):
            await s.start("- [x] a\n- [x] b", user=True)
        hold.set()
        await s.job
        assert log == ["make a note milk"] and len(await s.call("tasks")) == 1

    with_session(body)


def test_cli_runs_only_the_open_items_of_a_checklist(monkeypatch, tmp_path, capsys):
    rc, titles, planner, out = cli_run(monkeypatch, tmp_path, [CHECKLIST], ['done "one"\n', 'done "two"\n'], capsys)
    assert rc == 0 and titles == [("Read new", "done"), ("Compare new", "done")]
    assert len(planner.calls) == 2
    assert "already checked, not run: Completed one; Completed two" in out


def test_cli_does_nothing_for_a_checklist_with_every_item_checked(monkeypatch, tmp_path, capsys):
    rc, titles, planner, out = cli_run(monkeypatch, tmp_path, ["- [x] a\n- [X] b"], ['done "x"\n'], capsys)
    assert rc == 2 and titles == [] and planner.calls == []
    assert queue.ALL_CHECKED in out
