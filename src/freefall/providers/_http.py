"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Callable

import httpx

from ..config import _is_loopback
from ..redact import redact_provider_text
from .base import ProviderError, StreamTiming, parse_retry_after

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# A model server on this computer (Ollama, LM Studio, vLLM...) may need well
# over a minute before its first token on a modest GPU or the CPU, most of it
# reading a large screenshot (public #1225). Nothing is billed and nothing
# leaves the machine, so it gets longer; the task's own time limit
# (max_seconds) still ends a run that takes too long.
LOCAL_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


def timeout_for(url: str) -> httpx.Timeout:
    """LOCAL_TIMEOUT for a loopback server, DEFAULT_TIMEOUT for anything else."""
    try:
        host = httpx.URL(url).host
    except Exception:
        return DEFAULT_TIMEOUT
    return LOCAL_TIMEOUT if host and _is_loopback(host) else DEFAULT_TIMEOUT


USER_AGENT = "freefall/0.1"

# How long an idle pooled connection is kept for the next call. httpx's own
# default is 5 s, shorter than the pause between two requests of a user, so
# the first call of every task paid a new TCP and TLS setup (tens to
# hundreds of ms, depending on the network; BENCHMARKS.md, "Model calls"). A
# connection the server has closed in the meantime is seen as closed when it
# is next taken from the pool and replaced.
KEEPALIVE_S = 120.0
LIMITS = httpx.Limits(keepalive_expiry=KEEPALIVE_S)
WARM_TIMEOUT = httpx.Timeout(5.0)

# base URL -> (event loop, pooled client). An httpx.AsyncClient belongs to
# the loop that first used it (its pool holds loop-owned sockets and locks),
# so a client from a finished loop must never be handed to the next one: the
# CLI runs several asyncio.run() blocks in one process.
_clients: dict[str, tuple[asyncio.AbstractEventLoop, httpx.AsyncClient]] = {}


def _origin(url: str) -> str:
    """Keep local and remote pools separate without caching paths or query strings."""
    target = httpx.URL(url)
    return f"{target.scheme}://{target.netloc.decode('ascii')}"


def client(base_url: str = "") -> httpx.AsyncClient:
    """One pooled client per base URL and event loop so TLS sessions are reused."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(base_url)
    if entry is None or entry[0] is not loop or entry[1].is_closed:
        # Match doctor: a local model should not require NO_PROXY to be reachable.
        c = httpx.AsyncClient(
            timeout=timeout_for(base_url),
            headers={"user-agent": USER_AGENT},
            trust_env=not _is_loopback(httpx.URL(base_url).host),
            limits=LIMITS,
        )
        _clients[base_url] = (loop, c)
    else:
        c = entry[1]
    return c


async def warm(base_url: str) -> bool:
    """Open the pooled connection to a model server before its first call:
    one HEAD of the server's root, without a key, a model name or anything
    from the screen, so the next real request skips DNS, TCP and TLS setup.
    Servers on this computer gain nothing and are left alone. Any answer
    counts; any failure is ignored (the real request reports its own).
    True when the connection was opened."""
    if not base_url:
        return False
    try:
        target = httpx.URL(base_url)
        if target.scheme != "https" or not target.host or _is_loopback(target.host):
            return False
        resp = await client(base_url).head(_origin(base_url) + "/", timeout=WARM_TIMEOUT)
        await resp.aclose()
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


async def aclose_all() -> None:
    """Close this loop's pooled clients. Clients from another loop cannot be
    closed safely from here; they are dropped and reclaimed by the GC."""
    loop = asyncio.get_running_loop()
    for key in [k for k, (owner, _) in _clients.items() if owner is loop]:
        await _clients.pop(key)[1].aclose()


def _safe_error_text(body: bytes, limit: int = 400) -> str:
    """Error message only, with credentials scrubbed. Drops account ids and
    other echoed fields; keeps the error code when the body has one."""
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, list) and err and isinstance(err[0], dict):
            err = err[0].get("error", err[0])
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("type") or err.get("status") or err)
            code = err.get("code") or err.get("status")
            if isinstance(code, (str, int)) and str(code) not in text:
                # After the message, not before: "invalid_api_key: Incorrect..."
                # reads to redact() as "api_key: <value>" and loses a word.
                text = f"{text} ({code})"
        else:
            text = str(err)
    except (ValueError, AttributeError):
        pass
    # Scrub before cutting, so a key is never left half-visible at the limit.
    return redact_provider_text(text)[:limit]


# After a stream's last event only the end of the HTTP body is left (the
# chunked-encoding terminator, already on its way). Reading it gives the
# connection back to the pool; left unread, httpx closed the connection, so
# every streamed call paid a new TCP and TLS setup. It is read off the
# caller's path (finish_later): the reply is complete at its last event, and
# a server that keeps the body open after it delays nothing; past DRAIN_S
# the connection is closed as before. A stopped run (Esc) never gets here:
# its stream is closed at once.
DRAIN_S = 1.0
_finishing: set[asyncio.Task] = set()


async def drain(rest: AsyncIterator[Any]) -> None:
    """Read what is left of a stream whose last event has arrived."""
    try:
        async with asyncio.timeout(DRAIN_S):
            async for _ in rest:
                pass
    except (TimeoutError, httpx.HTTPError, ProviderError):
        pass


def finish_later(resp: httpx.Response, rest: AsyncIterator[Any]) -> None:
    """Read the rest of `resp` (its lines iterator `rest`) in the background,
    then close it. A fully read response has already gone back to the pool."""

    async def finish() -> None:
        try:
            await drain(rest)
        finally:
            await resp.aclose()

    task = asyncio.create_task(finish())
    _finishing.add(task)
    task.add_done_callback(_finishing.discard)


DONE = object()  # the `data: [DONE]` line: the server sends no more events


async def _sse_data(resp: httpx.Response, lines: AsyncIterator[str]) -> AsyncIterator[Any]:
    """Mark event boundaries with None, including a missing final blank line;
    DONE after `data: [DONE]`."""
    saw_data = False
    async for line in lines:
        if not line:
            yield None
        elif line.startswith("data:"):
            data = line[5:].strip()
            if not data:
                continue
            saw_data = True
            if data == "[DONE]":
                yield None
                yield DONE
                return
            yield data
    if not saw_data:
        kind = resp.headers.get("content-type", "").split(";")[0] or "no content type"
        raise ProviderError(f"{resp.url.host} sent no stream events (reply type {kind})")
    yield None


def model_not_found_hint(model_spec: str) -> str:
    """After a 404: which model Freefall asked for, and where that name is
    set (public #1276: a config model that was not the one used)."""
    vendor = model_spec.partition(":")[0]
    return (
        f' Freefall asked this server for the model "{model_spec}", from the `provider` setting.'
        " Pick a model the server has: in the app, Settings > Models; in ~/.config/freefall/config.toml,"
        f' provider = "{vendor}:<model name>".'
    )


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
    model_spec: str = "",
    last: Callable[[dict[str, Any]], bool] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives.
    `model_spec` ("ollama:qwen2.5vl:7b") is named when the server answers 404.
    `last` tells the event after which the server sends nothing more: it is
    the last one yielded, and the caller may stop there (the rest of the body
    is read in the background, finish_later)."""
    c = client(base_url or _origin(url))
    resp = await c.send(c.build_request("POST", url, headers=headers, json=payload), stream=True)
    handed_off = False
    try:
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            body = await resp.aread()
            text = f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(body)}"
            if resp.status_code == 404 and model_spec:
                text += model_not_found_hint(model_spec)
            raise ProviderError(
                text,
                status=resp.status_code,
                retry_after=parse_retry_after(resp.headers.get("retry-after")),
            )
        lines = resp.aiter_lines()
        pending: list[str] = []
        async for data in _sse_data(resp, lines):
            if data is DONE:
                handed_off = True
                finish_later(resp, lines)
                return
            if data is None:
                if not pending:
                    continue
                raw = "\n".join(pending)
                pending.clear()
            elif pending:
                pending.append(data)
                continue
            else:
                # Some compatible servers omit separators between complete objects.
                raw = data
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                # Only an incomplete first line can continue after a newline.
                if data is not None and exc.pos == len(raw):
                    pending.append(data)
                continue
            if isinstance(event, dict):
                if last is not None and last(event):
                    handed_off = True
                    finish_later(resp, lines)
                    yield event
                    return
                yield event
    finally:
        if not handed_off:
            await resp.aclose()


async def post_json(
    url: str, *, headers: dict[str, str], payload: dict[str, Any], base_url: str = "", timeout: float | None = None
) -> dict[str, Any]:
    c = client(base_url or _origin(url))
    resp = await c.post(url, headers=headers, json=payload, timeout=timeout or timeout_for(url))
    if resp.status_code >= 400:
        raise ProviderError(
            f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}",
            status=resp.status_code,
            retry_after=parse_retry_after(resp.headers.get("retry-after")),
        )
    try:
        data = resp.json()
    except ValueError:
        raise ProviderError(f"invalid JSON from {httpx.URL(url).host}") from None
    if not isinstance(data, dict):
        raise ProviderError(f"unexpected response from {httpx.URL(url).host}")
    return data
