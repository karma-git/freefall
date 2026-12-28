"""Task lists: several tasks in one request, run one after another.

The user writes a numbered or bulleted list, in the app's input, over MCP
(`freefall_run_task`) or with `--text` once per task on the CLI:

    1. open Notes and make a note "milk"
    2. open Safari at example.com
    keep going if one fails

Freefall runs the tasks in order, one at a time. Each one is a task of its
own: its own planner run, its own done check, and every confirmation rule
exactly as for a single task (a fresh brain per task, so nothing one task
was allowed counts for the next). What an earlier task sent does count: a
later send asks first, as a second send in one task does (public #95). A
stop (Esc twice), or a task stopped because the user declined a
confirmation, stops the task running and every task after it, even with
keep going. A task that fails or is refused as it starts is reported, and
the next one starts only when the list says so ("keep going if one fails");
otherwise the list stops there and the rest wait for the user. A task that
ends on a question for the user also stops the list, unless the user typed
a request while the list ran: that request is the answer, and runs next.

Splitting is deliberately strict: two or more list lines, and nothing else
but the keep-going line and an optional heading that only says it is a list
of separate tasks ("Do these:", "Tasks:", "To-dos:"). Any other heading
("Steps:", "In order:", "Make a note with:", "In Mail:") means the list is
the steps, the content or the context of one task, so the text is one task,
planned whole, as before. The keep-going line is a whole line that says only
that ("keep going if one fails"), never a request that mentions errors.

A pasted Markdown checklist is a list too (public #3324): "- [ ] read
new" is the task "read new", and an item already checked ("- [x] ...") is
done, so it is not run again. It still counts as a list line, so a
checklist with one open item runs that item alone, and one with every item
checked runs nothing (the caller says so).
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

MAX_ITEMS = 20
ITEM = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•])\s+(?P<text>\S.*?)\s*$")
# A Markdown task-list box at the start of an item: "[ ]" open, "[x]" done.
BOX = re.compile(r"^\[(?P<mark>[ xX])\]\s+(?P<text>\S.*)$")
# Said when every item of a checklist is already checked (public #3324).
ALL_CHECKED = "nothing to do: every task in the list is already checked off"
# A heading that only says "here are separate tasks": nothing in it a task
# would need. "Steps:" or "In order:" introduce one procedure: not a list.
HEADING = re.compile(
    r"^\s*(?:please[,\s]+)?(?:(?:do|run)\s+(?:these|the following)(?:\s+(?:tasks|things))?"
    r"|(?:my\s+)?(?:tasks|to-?dos|todo list|to do list))"
    r"(?:\s+(?:in order|one (?:after|by) (?:another|one)|for me))?\s*:\s*$",
    re.I,
)
# The whole line is the switch, and only the switch: "keep going if one
# fails", "continue even if a task fails", "don't stop on errors". A request
# such as "continue fixing the errors" is a task.
KEEP_GOING = re.compile(
    r"^\s*(?:please[,\s]+)?(?:keep going|continue|carry on|go on|(?:do not|don'?t|never) stop)"
    r"(?:\s+even)?\s+(?:if|when|on|after)"
    r"(?:\s+(?:one|a task|any task|one of them|any of them|a step|any|anything|something|it))?"
    r"\s+(?:fails?|failed|errors?|failures?|goes wrong|is refused|gets refused|refusals?)[\s.!]*$",
    re.I,
)

# How a task of a list ended, from its run's status.
OK = "done"
SKIPPED = "skipped"  # the user dismissed or finished it from the list before it started
ASKED = "asked"
STOPPED = "stopped"
FAILED = "failed"


@dataclass
class TaskList:
    items: list[str]
    keep_going: bool = False  # the list itself says to go on after a failed or refused task
    checked: list[str] = field(default_factory=list)  # checklist items already done: not run


def split(text: str) -> TaskList | None:
    """The tasks of a list request, or None when `text` is one task. Its
    `items` can be empty: a checklist with every item checked."""
    items: list[str] = []
    checked: list[str] = []
    keep_going = False
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    for i, line in enumerate(lines):
        if m := ITEM.match(line):
            if box := BOX.match(m["text"]):
                (items if box["mark"] == " " else checked).append(box["text"])
            else:
                items.append(m["text"])
        elif KEEP_GOING.match(line):
            keep_going = True
        elif i == 0 and HEADING.match(line):
            continue
        else:
            return None
    if len(items) + len(checked) < 2 or len(items) > MAX_ITEMS:
        return None
    return TaskList(items, keep_going, checked)


def from_texts(texts: list[str]) -> TaskList:
    """The CLI's `--text`, once per task. One text may itself be a list
    (split above); a `--text "keep going if one fails"` is the list's own
    say, not a task. At least one item when any text is given, unless that
    one text is a checklist with every item checked."""
    texts = [t for t in texts if t and t.strip()]
    if len(texts) == 1:
        return split(texts[0]) or TaskList([texts[0].strip()])
    keep = any(KEEP_GOING.match(t) for t in texts)
    items = [t.strip() for t in texts if not KEEP_GOING.match(t)]
    return TaskList(items, keep_going=keep and len(items) > 1)


def outcome(status: str) -> str:
    """OK, SKIPPED, ASKED, STOPPED or FAILED for a run status (brain RunResult.status)."""
    if status == "done":
        return OK
    if status == "skipped":
        return SKIPPED
    if status == "asked":
        return ASKED
    if status == "stopped":
        return STOPPED
    return FAILED  # error, unverified, timeout, max_turns, refused ...


@dataclass
class ListResult:
    ran: list[tuple[str, str]] = field(default_factory=list)  # (task, outcome) in order
    not_run: list[str] = field(default_factory=list)  # tasks that never started
    why: str = ""  # why the list ended early ("" = every task ran)

    @property
    def ok(self) -> bool:
        return not self.not_run and all(o in (OK, SKIPPED) for _, o in self.ran)


async def run_list(
    tasks: TaskList,
    run_one: Callable[[int, str], Awaitable[str]],
    stopped: Callable[[], bool],
    answers: Callable[[int], bool] = lambda i: False,
) -> ListResult:
    """Run each task with `run_one(index, text)` (it returns the run status),
    in order. Ends early on a stop, a question for the user (unless
    `answers(i)`: task i is a request the user typed while the list ran, so
    it is the answer), or a failure the list does not allow past."""
    out = ListResult()
    for i, text in enumerate(tasks.items):
        if stopped():
            out.not_run = tasks.items[i:]
            out.why = "stopped"
            break
        result = outcome(await run_one(i, text))
        out.ran.append((text, result))
        rest = tasks.items[i + 1 :]
        if not rest:
            break
        if result == STOPPED or stopped():
            out.not_run, out.why = rest, "stopped"
            break
        if result == ASKED and not answers(i + 1):
            out.not_run, out.why = rest, f"task {i + 1} asked you a question"
            break
        if result == FAILED and not tasks.keep_going:
            out.not_run, out.why = rest, f"task {i + 1} did not finish"
            break
    return out


def report(result: ListResult, total: int) -> str:
    """One plain line for the end of a list."""
    done = sum(o == OK for _, o in result.ran)
    head = f"task list: {done} of {total} done"
    if dismissed := [t for t, o in result.ran if o == SKIPPED]:
        head += f"; dismissed: {'; '.join(dismissed)}"
    if not result.not_run:
        failed = [t for t, o in result.ran if o not in (OK, SKIPPED)]
        return head + (f"; not finished: {'; '.join(failed)}" if failed else "")
    rest = "; ".join(result.not_run)
    if result.why == "stopped":
        return f"{head}; stopped, not started: {rest}"
    hint = "" if result.why.endswith("question") else ' (add "keep going if one fails" to the list to go on)'
    return f"{head}; {result.why}, so these did not start: {rest}. Run them again when ready{hint}"
