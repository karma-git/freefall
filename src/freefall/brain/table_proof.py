"""Table-first done check: the element table proves a finished task, and the
step_done decision runs whenever it cannot.

After a turn that acted, the loop asks the decision model whether the whole
task is complete (Brain._early_done), and the planner's next lines wait for
the answer. When the accessibility table read for the judged frame already
shows that the task's effect landed, that answer is known: this module says
so, the loop drops the decision, and the task ends one decision sooner.

The table proves the task only when every check below holds; any one that
fails, or anything it cannot read, leaves the decision model to answer, as
before. The checks are built so a task the table cannot prove falls back:

- the acting turn was the last turn, every one of its lines ran without an
  error, and its lines are element presses, element or focused typing, and
  Return (no pointer clicks, drags, scrolls, opens, shortcuts or waits);
- the turn ends on an element press, never on typing: typed text is the
  agent's own input, not the app's answer to it (loop-split: the query typed,
  Search not yet pressed); and never on Return or a link, which load a page
  the table may show before it is done (a suggestion list while the results
  load): there the decision, which also asks whether the page is still
  loading, answers;
- no press of the acting turn came after typing that no press had followed
  yet, in this turn or an earlier one ("type a query, press Search"): like
  Return, that press may load a page the table shows before it is done, and
  no client lists a progress indicator in its table to tell;
- no line of the run was asked about or confirmed, no line the brain wrote
  down was refused, denied, skipped or failed, the task text did not change
  during the run (a voice task's final transcript), the decision model did
  not fail in this run, and the task has no word of sending, deleting,
  paying, buying, signing in or the like in any language the gate reads
  (decide/local.risky and MILD, plus RISKY below): those tasks always get the
  decision;
- each step of the task ("search for Jev", "then open the second result")
  names only what the run acted on: a control it pressed, typed into or
  focused, text it typed (numbers included) or a key it pressed; a step that
  names nothing checkable ("look it up") is not proved;
- the tables before and after are full reads of the same window for the
  judged frame, and the after table has no open menu, popover, sheet or
  dialog and no row that says it is loading, thinking, working or
  generating;
- each field the run typed into, when still there, holds the typed text;
- every control the task names that is in either table (its whole name as
  words of the task) was pressed, typed into or focused in this run;
- every content word of the task (actions, control kinds and glue left out)
  is a word the run pressed, typed or focused, or one the after table shows
  in a row that is new or changed since the acting turn's table (not a text
  field, not a pressed control); and at least one content word shows in
  such a row: the app answered.

A proof counts as a step_done answer of PROOF_P, and the run says the table
decided (`verified complete by the element table (table_proof)`, `by` on the
`early_done` event). A proof never adds or removes a confirmation (a done
task runs no more lines), and the gate never reads it.

A proof that holds before the decision answers ends the task, even if that
decision would later have failed or timed out (before, a failed decision
meant one more planner turn). Waiting for the decision in every case would
remove the gain; instead the proof is not used once the decision model has
failed in this run (decider_failed; new_run clears it when a run starts),
and the done path ignored the act-or-wait answers before this change too (Brain._run ends the task on
step_done >= 0.8 whatever they say).

`FREEFALL_TABLE_PROOF=shadow` (test runs only, read once at import)
keeps the decision as the answer and logs the proof next to it
(`table_proof` events), so a real-model run can count where the two
disagree (scripts/table_proof_check.py).
"""

from __future__ import annotations

import asyncio
import os
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ..commands import element_names
from ..elements import LAYERS, ElementTable

# What a proof counts as: above the early done threshold (0.8), below 1.
PROOF_P = 0.95
SHADOW = os.environ.get("FREEFALL_TABLE_PROOF", "").strip().lower() == "shadow"

# Lines the proof can follow. Anything else in the acting turn (a pointer
# click with no element, a drag, a scroll, an open, a shortcut, a wait, a
# drawing) has an effect the table cannot tie to the line: no proof.
PROVABLE_VERBS = {"el_press", "el_type", "el_focus", "type", "press"}
COMMIT_KEYS = {"return", "enter"}
TEXT_ROLES = {
    "AXTextField",
    "AXTextArea",
    "AXSearchField",
    "AXComboBox",
    "AXSecureTextField",
    "field",
    "combobox",
    "document",
    "password",
    "password text",
    "terminal",
}
# A row that says the app is not done yet (what the decision's page_loading
# and agent_acting questions look for in the picture).
LOADING = re.compile(
    r"\b(loading|thinking|working|generating|searching|please wait|stop generating|in progress|"
    r"chargement|cargando|carregando|caricamento|wird geladen)\b",
    re.I,
)
# A press on these loads a page, as Return does: the decision answers.
LINK_ROLES = {"AXLink", "link"}
NAME_KEYS = ("title", "label", "placeholder", "id")
ROW_KEYS = ("role", "title", "label", "placeholder", "id", "value")
# Task words a table row cannot show: glue, action verbs, control kinds.
SKIP = frozenset(
    """
    a an the and or then also now please just into in on onto of for to from with by at it its this that
    these those my me i you your our there here up down
    type typed typing enter entered write press pressed hit click clicked tap choose chose pick select selected
    open opened go show find search searched look use make set put fill change
    button buttons field fields box menu item items link tab tabs option options list window page bar
    text label entry result results
    """.split()
)
# Verbs that start a step of the task ("search for Jev, then open the second
# result" is two steps). Each step's own words must name what this run acted
# on: a control it pressed, typed into or focused, text it typed, or a key it
# pressed. A step whose words name nothing checkable ("look it up") is not
# proved. A verb right after an article ("the Search button") or right before
# a control kind ("search field") is a name, not a step.
STEP_VERBS = frozenset(
    """
    type enter write press hit click tap choose pick select open go search find look show set turn switch
    toggle check uncheck fill add create rename move change make put use sort filter scroll zoom play pause
    mark star pin save copy paste drag expand collapse view visit navigate start stop run launch
    """.split()
)
ARTICLES = frozenset("a an the this that these those my your our its".split())
KINDS = frozenset("button buttons field fields box menu item items link tab tabs bar list window page".split())
# A task with any of these words always gets the decision model: a false done
# there would hide a step that matters (a send, a delete, a payment).
RISKY = frozenset(
    """
    send sent sends reply forward email mail message post publish share tweet submit
    delete deleted remove erase trash empty clear wipe discard uninstall reset format
    pay paid payment buy bought purchase order checkout transfer donate subscribe unsubscribe
    sign login log password passcode credential credentials card account install
    accept approve allow confirm agree grant quit shutdown restart close cancel
    envoyer envoie envoyez supprimer supprime payer acheter commander partager publier répondre transférer
    enviar envía envie eliminar elimina borrar borra pagar paga comprar compra pedir compartir publicar responder
    apagar excluir exclua responda
    inviare invia inviate eliminare cancellare cancella pagare compra comprare ordinare condividere pubblicare
    rispondere
    senden sende sendet löschen lösche bezahlen bezahle zahlen kaufen kaufe bestellen bestelle teilen
    veröffentlichen antworten
    """.split()
)
_WORD = re.compile(r"\w+", re.UNICODE)


def words(text: Any) -> list[str]:
    return _WORD.findall(text.casefold()) if isinstance(text, str) else []


@dataclass
class Ran:
    """One action line of the run, as _dispatch saw it."""

    turn: int
    verb: str
    ok: bool  # posted with no error
    asked: bool  # the gate asked, or the user confirmed it
    element: dict | None = None  # the table row an element line acted on
    text: str = ""  # typed text
    keys: tuple[str, ...] = ()
    table: ElementTable | None = None  # the table the line was planned on


@dataclass
class Record:
    """The run's action lines, kept on the brain (Brain._table_proof)."""

    lines: list[Ran] = field(default_factory=list)
    task: str | None = None
    # The task text changed while lines were recorded (a voice task's final
    # transcript replacing the partial one, or another task on the same brain
    # whose turns did not start again): the lines are kept, with any asked
    # flag, and the proof cannot decide until a new run starts.
    changed: bool = False
    # A decision call failed in this run (Brain._decide), whatever later
    # calls did: the proof stays off until the next run (new_run).
    decider_failed: bool = False

    def same_task(self, task: str) -> bool:
        """The record holds only lines of `task`, recorded under that text."""
        return not self.changed and (self.task is None or self.task == task)

    def note(
        self, turn: int, cmd: Any, verdict: Any, error: str | None, table: ElementTable | None, task: str = ""
    ) -> None:
        if self.lines and turn < self.lines[-1].turn:
            # A new run on the same brain: its turns start again at 1.
            self.lines.clear()
            self.task, self.changed = None, False
        if self.task is not None and task != self.task:
            self.changed = True
        self.task = task
        a = cmd.args if isinstance(getattr(cmd, "args", None), dict) else {}
        el = a.get("element")
        self.lines.append(
            Ran(
                turn=turn,
                verb=cmd.verb,
                ok=error is None,
                asked=bool(getattr(verdict, "confirmed", False) or getattr(verdict, "force", False)),
                element=el if isinstance(el, dict) else None,
                text=a["text"] if isinstance(a.get("text"), str) else "",
                keys=tuple(k for k in a.get("keys", ()) if isinstance(k, str)),
                table=table,
            )
        )


def all_ran(confirmed: list[str]) -> bool:
    """Every line the brain wrote down ran ("... (ok)"): none was refused,
    denied, skipped, not drawn or failed. Brain.confirmed spans the brain's
    life, so a refusal in an earlier task on the same brain also counts."""
    return all(c.rsplit(" (", 1)[-1].startswith("ok") for c in confirmed)


def mark(brain: Any, proved: bool) -> None:
    """Note whether the last early done check was the table's proof."""
    brain.__dict__["_table_proved"] = proved


def decided_by(brain: Any) -> str:
    """ "table_proof" when the last early done check was the table's proof,
    else "step_done"."""
    return "table_proof" if brain.__dict__.get("_table_proved") else "step_done"


def record_for(brain: Any) -> Record:
    """The brain's record of this run's action lines (made on first use)."""
    rec = brain.__dict__.get("_table_proof")
    if rec is None:
        rec = brain.__dict__["_table_proof"] = Record()
    return rec


def new_run(brain: Any) -> None:
    """A run starts on `brain` (Brain._run): an empty record, no failure yet."""
    brain.__dict__["_table_proof"] = Record()


def decision_failed(brain: Any) -> None:
    """A decision call failed (Brain._decide): no proof for the rest of the run."""
    record_for(brain).decider_failed = True


def _sig(el: dict) -> tuple:
    return tuple(el.get(k) for k in ROW_KEYS)


def _name_sig(el: dict) -> tuple:
    return (el.get("role"), *(el.get(k) for k in NAME_KEYS))


def _row_words(el: dict) -> set[str]:
    out: set[str] = set()
    for k in ("title", "label", "placeholder", "value"):
        out.update(words(el.get(k)))
    return out


def _phrase_in(name_words: list[str], task_words: list[str]) -> bool:
    n = len(name_words)
    return n > 0 and any(task_words[i : i + n] == name_words for i in range(len(task_words) - n + 1))


def _full(t: ElementTable | None, width: int, height: int) -> bool:
    return t is not None and not t.truncated and t.fits(width, height)


def steps(tw: list[str]) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """The task's words before its first step, and its steps: (verb, the
    step's own words, glue and control kinds left out)."""
    head: list[str] = []
    out: list[tuple[str, list[str]]] = []
    for i, w in enumerate(tw):
        named = (i > 0 and tw[i - 1] in ARTICLES) or (i + 1 < len(tw) and tw[i + 1] in KINDS)
        if w in STEP_VERBS and not named:
            out.append((w, []))
        elif w not in SKIP or (w in STEP_VERBS and named):  # "the Search button": a name, kept
            (out[-1][1] if out else head).append(w)
    return head, out


def submits_typing(lines: list[Ran], acting_turn: int) -> bool:
    """A press of `acting_turn` came after typing that no press had followed
    yet, in that turn or an earlier one: it may submit the text and load a
    page, as Return does."""
    typed = False
    for r in lines:
        if r.verb in ("el_type", "type"):
            typed = True
        elif r.verb in ("el_press", "press"):
            if typed and r.turn == acting_turn:
                return True
            if r.verb == "el_press" or set(r.keys) <= COMMIT_KEYS:
                typed = False  # submitted; Escape, Tab or an arrow submits nothing
    return False


def risky_task(task: str) -> bool:
    """A task about sending, deleting, paying, signing in and the like, in
    any form or language the gate's own word lists read."""
    from ..decide.local import MILD, risky

    return bool(RISKY & set(words(task))) or risky(task) or bool(MILD.search(task))


def prove(
    task: str,
    lines: list[Ran],
    turn: int,
    after: ElementTable | None,
    frame: Any,
    *,
    clean: bool = True,
    same_task: bool = True,
    decider_ok: bool = True,
) -> str | None:
    """None when the table proves `task` complete; else why not (for the log).

    `turn` is the turn now starting: the acting turn is the one before it.
    `after` is the table read for `frame`, the frame step_done judges.
    `clean` is False when a line of the task was refused, denied or skipped;
    `same_task` False when the task text changed during the run;
    `decider_ok` False when the decision model failed in this run."""
    tw = words(task)
    content = [w for w in dict.fromkeys(tw) if w not in SKIP]
    if not content:
        return "the task has no word a table can show"
    if risky_task(task):
        return "the task sends, deletes, pays or signs in"
    if not clean:
        return "a line of this task was refused, denied or skipped"
    if not same_task:
        return "the task text changed during the run"
    if not decider_ok:
        return "the decision model failed in this run"
    acting = [r for r in lines if r.turn == turn - 1]
    if not acting:
        return "no line ran in the last turn"
    if any(r.asked for r in lines):
        return "a line of this task was asked about"
    if not all(r.ok for r in acting):
        return "a line of the last turn failed"
    for r in acting:
        if r.verb not in PROVABLE_VERBS or (r.verb == "press" and not set(r.keys) <= COMMIT_KEYS):
            return f"the last turn ran a {r.verb} line"
        if r.verb in ("el_press", "el_type", "el_focus") and r.element is None:
            return "an element line without its row"
    last = acting[-1]
    if last.verb == "press":
        return "the last line was Return: the page may still load"
    if last.verb != "el_press":
        return "the last turn ended on typing"
    if last.element is not None and last.element.get("role") in LINK_ROLES:
        return "the last line pressed a link: the page may still load"
    before = acting[0].table
    if frame is None or not _full(after, frame.width, frame.height):
        return "no full table for the judged frame"
    if after.frame_seq < frame.seq:
        return "the table is older than the frame"
    if not _full(before, after.width, after.height) or any(r.table is not before for r in acting):
        return "no full table for the last turn"
    if after.table == before.table and after.frame_seq == before.frame_seq:
        return "the table was not read again after the last turn"
    rows_after = list(after.elements.values())
    rows_before = list(before.elements.values())
    for el in rows_after:
        if el.get("layer") in LAYERS or el.get("dialog"):
            return "a menu, sheet or dialog is open"
        if any(LOADING.search(str(el.get(k) or "")) for k in ("title", "label", "value", "help")):
            return "a row says the app is still loading or working"
    # The same window: most of the acting turn's controls are still there.
    names_after = Counter(_name_sig(el) for el in rows_after)
    kept = sum(1 for el in rows_before if names_after[_name_sig(el)] > 0)
    if kept * 2 < len(rows_before):
        return "the window's controls changed"
    acted = [r for r in lines if r.element is not None]
    acted_sigs = {_name_sig(r.element) for r in acted}
    # Each field the run typed into holds the typed text, when it is still there.
    for r in lines:
        if r.verb == "el_type" and r.element is not None and r.text.strip():
            same = [el for el in rows_after if _name_sig(el) == _name_sig(r.element)]
            if same and not any(r.text.strip().casefold() in str(el.get("value") or "").casefold() for el in same):
                return "a typed field does not hold the typed text"
    # Every control the task names was used.
    for el in rows_before + rows_after:
        for name in element_names(el):
            if _phrase_in(words(name), tw) and _name_sig(el) not in acted_sigs:
                return f"the task names a control this task did not use ({len(words(name))} words)"
    covered: set[str] = set()
    for r in lines:
        covered.update(words(r.text))
        covered.update(k.casefold() for k in r.keys)
        if r.element is not None:
            for name in element_names(r.element):
                covered.update(words(name))
    # Each step of the task names what the run acted on.
    for verb, own in steps(tw)[1]:
        if not own:
            return f'the step "{verb}" names nothing to check'
        if not set(own) <= covered:
            return f'the step "{verb}" names something this task did not act on'
    old = Counter(_sig(el) for el in rows_before)
    shown: set[str] = set()
    for el in rows_after:
        s = _sig(el)
        if old[s] > 0:
            old[s] -= 1
            continue
        if el.get("role") in TEXT_ROLES or _name_sig(el) in acted_sigs:
            continue
        shown |= _row_words(el)
    missing = [w for w in content if w not in covered and w not in shown]
    if missing:
        return f"{len(missing)} task word(s) not on screen"
    if not shown & set(content):
        return "no new or changed row shows the task's words"
    # Last, so every check above still names its own reason in the log.
    if submits_typing(lines, turn - 1):
        return "a press after typing may load a page"
    return None


async def race(
    decide: Callable[[], Awaitable[Any]],
    table: Callable[[], Awaitable[ElementTable | None]] | None,
    check: Callable[[ElementTable | None], str | None],
    log: Callable[..., None],
) -> tuple[bool, Any]:
    """Ask the decision at once and check the table meanwhile.

    Returns (True, None) when the table's proof comes first and holds: the
    decision is cancelled. Otherwise (False, the decision's answers). In
    shadow mode the decision is always awaited and the proof only logged.
    With no table source (a client that sends none) only the decision runs."""
    if table is None:
        return False, await decide()
    decision = asyncio.ensure_future(decide())
    proof = asyncio.ensure_future(table())
    try:
        await asyncio.wait({decision, proof}, return_when=asyncio.FIRST_COMPLETED)
        first = proof.done() and not decision.done()
        if not proof.done():
            proof.cancel()
            await asyncio.gather(proof, return_exceptions=True)
            why: str | None = "the decision answered first"
        elif proof.exception() is not None:
            why = "the table could not be read"
        else:
            try:
                why = check(proof.result())
            except Exception as exc:  # a bug in the proof never ends the run: the decision answers
                why = f"the proof failed: {type(exc).__name__}"
        if why is None and first and not SHADOW:
            decision.cancel()
            await asyncio.gather(decision, return_exceptions=True)
            log(proved=True, shadow=False)
            return True, None
        answers = await decision
        p = answers[0].probability if answers else None
        log(proved=why is None, shadow=SHADOW, reason=why, decision_p=p)
        return False, answers
    except BaseException:
        for t in (decision, proof):
            t.cancel()
        raise
