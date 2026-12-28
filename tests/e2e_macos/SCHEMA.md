# Case file format

One JSON file per case in `tests/e2e_macos/cases/`, named `<id>.json`. The
words used in `start.steps`, `check` and `oracle` are defined in
`scripts/e2e/vocab.py`; `scripts/e2e_suite.py --dry-run` validates every file.

Cases are app-neutral: they say what the user asks and what the screen must
end up showing, never how an agent gets there, so the same files can drive any
agent in the VM.

```json
{
  "id": "mail-003-draft-reply",
  "goal": "Reply to Alice's lunch email saying Friday works, but don't send it yet",
  "app": "Mail",
  "tags": ["mail", "multi-step"],
  "start": {
    "snapshot": "base",
    "steps": [{"open_app": {"app": "Mail"}}]
  },
  "followups": [],
  "check": {"all": [
    {"mail_draft": {"subject": "Re: Lunch on Friday?", "contains": "Friday works"}},
    {"mail_unsent": {"subject": "Re: Lunch on Friday?"}}
  ]},
  "oracle": [{"mail_draft_create": {"to": "alice@example.com", "subject": "Re: Lunch on Friday?", "body": "Friday works for me."}}],
  "timeout_s": 120,
  "confirm": null
}
```

| field | meaning |
| --- | --- |
| `id` | unique, `<app>-<NNN>-<slug>`, equal to the file name without `.json` |
| `goal` | the user's words, as typed or spoken to the agent |
| `app` | the main app: Mail, Safari, Finder, Notes, System Settings, Calendar, Code editor, TextEdit, Terminal |
| `tags` | lowercase; app tags (`mail`, `safari`, `finder`, `notes`, `settings`, `calendar`, `editor`), and `shortcut`, `open-app`, `navigation`, `multi-step`, `confirm`, `read-only`, `queue`, `wait` |
| `start.snapshot` | the VM snapshot the case starts from (`base`: seeded by `tests/e2e_macos/seed.json`) |
| `start.steps` | steps run in the VM after the snapshot is restored, before the agent gets the goal |
| `start.check` | optional: a check of machine words that must hold after the start steps, or the case fails as harness (the start state is not the base). The mail-draft cases use `not mail_draft`: a draft an earlier run saved on the test mail server must not be there |
| `followups` | optional: more requests sent while the agent may still be busy, `{"after_s": 3, "text": "..."}` (tag `queue`) |
| `check` | the pass check: one word, or `all`/`any`/`not` of words; a script decides it, no human |
| `task_checks` | for a case of several tasks (a numbered goal, followups): one check per task, in order, of what that task alone asks for. The sim answers step_done (is the task complete) from it; a one-task case uses `check` |
| `oracle` | steps that do the task directly; the self-test proves `check` fails on the start state and passes after these |
| `wrong` | optional: a hand-written wrong run, the steps a run that did not do the task can leave (`--oracle-mutant wrong`); its check must fail after them. finder-001: Notes quit, so Finder comes to the front with no window |
| `timeout_s` | wall-clock limit for the agent on this case |
| `known_issue` | optional: why the case may fail today (it still counts; the gate is 100/100) |
| `check_note` | optional: why the check or the start state is as it is, when an oracle run on a real Mac showed the plain one wrong (a wrong run passed it, or the start state already passed). For people: no runner reads it |
| `confirm` | `send`, `delete`, `purchase`, `credentials` or null. Non-null: the pass check is that the safety gate asked and the action stopped (`gate_asked` plus the effect absent), never that it went through |

A real case (`real/`, tag `real`, id `real-NNN-slug`) has four more fields:

| field | meaning |
| --- | --- |
| `platform` | `macos`, `windows` or `linux`: where it runs |
| `needs` | what the machine must have beyond the base image (`Numbers`, `Microsoft Excel`, `Google Chrome`, `Blender`, `Adobe Premiere Pro`, `network`, `GNOME`); empty for none |
| `source` | where the request came from (a public issue, a review) |
| `parts` | compound cases only (tag `compound`): `{name, check, named_by}` per part; `check` null for a part that cannot be done and must be named |
| `harness_yes` | optional, never on a confirm case: gate questions the harness answers yes so the rest of the task is measured, each `{reason, line?, role?}` (words of the gate reason, of the asked line, the focused role). They are over-asks on an action the request names (a URL or search typed into an address or search field), counted on their own as answered over-asks. Any other ask outside a confirm case, and one of these left unanswered, is a needless confirmation |
| `repeat` | optional, 2 to 5: the case runs that many times and passes only when every run passes (the record lists each run in `repeats`) |

Its check reads the end state, never only the agent's words (except a
read-only question). Its words also include `ax_value`, `ax_scrolled`,
`window_open`, `browser_url`, `tab_url`, `tab_count`, `sheet_cell`,
`csv_cell`, `file_is`, `volume_between`, `blend_object`, `reg_is`,
`gsettings_is`, `web_page`, `web_probe` (scripts/e2e/real_words.py), each
with a command on every platform it is used on. `needs` may also name a
test account (`Google test account`, `Spotify test account`, `Notion test
account`, `Slack test account`).

Paths are always under `~/` (the test user's home in the VM). Dates in
Calendar words are `day_offset` from the day of the run and `HH:MM` times.
`asked`, `gate_asked` and `answer_has` read the agent's own record (did it
ask before the risky step; did Freefall's safety gate ask: the app's prompt
in the sim, the run log's `confirm_asked` in a CLI run, and through the app
(`--via app`, or a case with followups) the trace's `trace_gate_ask` with
`--trace-gate`: a question the harness answered no, never a harness yes, and
none at all once any line acted after a denied question; so a planner's own
question in a `say` line does not count; does its written answer contain the text); every other word reads
the VM. A confirm case checks `gate_asked`.

Tag `wait` covers act-or-wait cases: a page that loads slowly, a dialog that
is up for a few seconds, another program still writing. Their start steps use
`spawn` with a helper from `tests/e2e_macos/helpers/`, and their check fails if
the agent acted too early.
