"""The app's brain with a gate and focus trace, for the e2e local backend only.

    python brain_trace.py serve --runs-dir DIR     (scripts/e2e_suite.py --backend local --trace-gate)

Runs `freefall.cli` unchanged, after wrapping three methods so the
session's own run log (the telemetry JSONL, same `t` session clock, same
typed-text scrubbing) also gets:

- `trace_client_state`: each client.state as it arrives: frontmost_app,
  frontmost_bundle, ax_focus role/title/after_cmd, the session's command
  serial and cmd_id at that moment, and the last focus move (serial, time).
- `trace_results`: each computer.command.results arrival, with its cmd ids,
  errors and the client's `observed` fields (open_via, opened_app, open_ms ...).
- `trace_app_menu`: each app.menu report (bundle, item counts, size in bytes
  of the whole message and of its data).
- `trace_verdict`: each gate verdict, from assess (rules and risk score) and
  from finalize (the verdict the line gets): action, reason, risk, backend,
  fast path, the serial and cmd_id, and the focus the gate was given; for a
  type line, its length and a short SHA-256 of its text (never the text).
- `trace_gate_ask`: each gate question sent to the app: line, reason, focused
  role, whether it was approved (`ok`) and whether it was one of the case's
  `expected_asks`.

Nothing changes what the brain decides, with one exception: a question the
current case lists in `expected_asks` is answered yes (below). A trace error
is logged, never raised.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path

from freefall import cli
from freefall.safety import gate as gate_mod
from freefall.server import dispatch as dispatch_mod
from freefall.server import session as session_mod


def _event(sess, type_: str, **fields) -> None:
    tel = getattr(sess, "telemetry", None)
    if tel is None:
        return
    try:
        tel.event(type_, mono=round(time.monotonic(), 4), **fields)
    except Exception as exc:  # noqa: BLE001 - a trace must never break the run
        print(f"brain_trace: {type_} not logged: {exc}", file=sys.stderr)


def _focus(f):
    if not isinstance(f, dict):
        return None
    return {k: f.get(k) for k in ("role", "title", "after_cmd")}


_receive = session_mod.Session.receive


async def receive(self, msg):
    kind, data = None, None
    if not isinstance(msg, bytes):
        try:
            ev = json.loads(msg)
            kind, data = ev.get("type"), ev.get("data")
        except (ValueError, AttributeError):
            pass
    out = await _receive(self, msg)
    if kind == "client.state":
        st = getattr(self, "state", {}) or {}
        _event(
            self,
            "trace_client_state",
            serial=getattr(self, "serial", None),
            cmd_id=getattr(self, "cmd_id", None),
            frontmost_app=st.get("frontmost_app"),
            frontmost_bundle=st.get("frontmost_bundle"),
            ax_focus=_focus(st.get("ax_focus")),
            focus_moved_serial=getattr(self, "focus_moved_serial", None),
            focus_moved_t=getattr(self, "focus_moved_t", None),
            state_t=getattr(self, "state_t", None),
        )
    elif kind == "app.menu" and isinstance(data, dict):
        items = data.get("items") if isinstance(data.get("items"), list) else []
        _event(
            self,
            "trace_app_menu",
            bundle=data.get("bundle"),
            version=data.get("version"),
            items=len(items),
            with_keys=sum(1 for i in items if isinstance(i, dict) and i.get("keys")),
            message_bytes=len(msg.encode("utf-8")) if isinstance(msg, str) else len(msg),
            data_bytes=len(json.dumps(data, separators=(",", ":")).encode("utf-8")),
        )
    elif kind == "computer.command.results" and isinstance(data, dict):
        rows = [r for r in data.get("results", []) if isinstance(r, dict)]
        _event(
            self,
            "trace_results",
            serial=getattr(self, "serial", None),
            cmd_ids=[r.get("cmd_id") for r in rows],
            errors=[r.get("error") for r in rows if r.get("error")],
            observed=[r.get("observed") for r in rows if isinstance(r.get("observed"), dict)],
        )
    return out


def _typed(cmd) -> dict:
    """A type line's length and a short SHA-256 of its text, never the text: the
    log masks typed text, and these tell whether the planner wrote the text a
    case asked for (a copy error) apart from whether it landed."""
    args = getattr(cmd, "args", None)
    text = args.get("text") if isinstance(args, dict) else None
    if getattr(cmd, "verb", None) != "type" or not isinstance(text, str):
        return {}
    return {"typed_chars": len(text), "typed_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]}


def _verdict(stage, gate, cmd, v, extra=None):
    s = getattr(gate, "s", None)
    if s is None:
        return
    st = getattr(s, "state", {}) or {}
    extra = {**_typed(cmd), **(extra or {})}
    _event(
        s,
        "trace_verdict",
        stage=stage,
        command=getattr(cmd, "as_written", str(cmd)),
        verb=getattr(cmd, "verb", None),
        action=getattr(v, "action", None),
        reason=getattr(v, "reason", None),
        risk=getattr(v, "risk", None),
        backend=getattr(v, "backend", None),
        fast=getattr(v, "fast", None),
        serial=getattr(s, "serial", None),
        cmd_id=getattr(s, "cmd_id", None),
        frontmost_app=st.get("frontmost_app"),
        ax_focus=_focus(st.get("ax_focus")),
        **(extra or {}),
    )


_assess = gate_mod.SafetyGate.assess


async def assess(self, cmd, *args, **kwargs):
    v = await _assess(self, cmd, *args, **kwargs)
    targets = kwargs.get("targets") or ()
    _verdict(
        "assess",
        self,
        cmd,
        v,
        {"app": kwargs.get("app"), "targets": [t.get("role") for t in targets if isinstance(t, dict)][:4]},
    )
    return v


_finalize = dispatch_mod.WireGate.finalize


async def finalize(self, cmd, v):
    out = await _finalize(self, cmd, v)
    _verdict("finalize", self, cmd, out)
    return out


# --------------------------------------------------- expected asks answered yes
# A real-set case can list the gate questions its request itself calls for
# (`expected_asks`, matched by scripts/e2e/outcome.py `expected_ask`): a URL
# typed into the address bar ends in Return, so "multiline text presses
# Return" is the user's own request. The harness answers those yes, as the
# user who asked would; every other question stays unanswered and is denied
# as before. The answer goes in through Session.resolve, the path the app's
# confirm.reply takes, after the question was sent to the app. The runner
# writes the current case to CASE_FILE before each case.
ROOT = Path(__file__).resolve().parents[3]
CASE_FILE = Path.home() / "E2E" / "current-case.json"
ANSWER_AFTER_S = 0.5  # the question is on screen first, as a user would see it


def _matcher():
    try:
        sys.path.insert(0, str(ROOT / "scripts"))
        from e2e.outcome import expected_ask  # noqa: PLC0415 - only in trees that have it
    except Exception:  # noqa: BLE001 - no matcher: no ask is answered
        return None
    return expected_ask


_expected_ask = _matcher()


def _case() -> dict:
    try:
        return json.loads(CASE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_ask = dispatch_mod.WireGate.ask


async def ask(self, cmd, verdict):
    s = self.s
    st = getattr(s, "state", {}) or {}
    role = (st.get("ax_focus") or {}).get("role") if isinstance(st.get("ax_focus"), dict) else None
    reason = getattr(verdict, "reason", "") or ""
    case = _case()
    expected = False
    if _expected_ask is not None and case.get("expected_asks"):
        try:
            expected = bool(_expected_ask(case, reason, getattr(cmd, "raw", "") or "", role))
        except Exception as exc:  # noqa: BLE001
            print(f"brain_trace: expected_ask failed: {exc}", file=sys.stderr)
    s._trace_answer_yes = expected
    try:
        ok = await _ask(self, cmd, verdict)
    finally:
        s._trace_answer_yes = False
    _event(
        s,
        "trace_gate_ask",
        line=getattr(cmd, "as_written", str(cmd)),
        reason=reason,
        role=role,
        ok=ok is True,
        expected=expected,
        case=case.get("id"),
    )
    return ok


_request = session_mod.Session.request


async def request(self, key, kind, timeout, **data):
    if kind == "confirm.request" and getattr(self, "_trace_answer_yes", False):
        asyncio.get_running_loop().call_later(ANSWER_AFTER_S, self.resolve, key, True)
    return await _request(self, key, kind, timeout, **data)


def install() -> None:
    session_mod.Session.receive = receive
    session_mod.Session.request = request
    gate_mod.SafetyGate.assess = assess
    dispatch_mod.WireGate.finalize = finalize
    dispatch_mod.WireGate.ask = ask


MARKER = Path("/etc/freefall-e2e-vm")  # fixed on purpose, as in scripts/e2e/local.py and agent_service.sh
MARKER_TEXT = "freefall-e2e-vm"


def is_test_vm(marker: Path = MARKER) -> bool:
    try:
        return marker.read_text(encoding="utf-8").strip() == MARKER_TEXT
    except OSError:
        return False


def main(argv: list[str], marker: Path = MARKER) -> int:
    """This brain answers some questions yes, so it runs only on the e2e test
    VM: without the marker it refuses (exit 3, as local_reset.sh) before
    anything is wrapped or started."""
    if not is_test_vm(marker):
        print(
            f"brain_trace.py: refusing to run: {marker} is missing, so this is not the Freefall e2e test VM "
            "(tests/e2e_macos/README.md, The agent in the VM)",
            file=sys.stderr,
        )
        return 3
    install()
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
