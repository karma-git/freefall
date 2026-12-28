"""Timing checks that hold on a busy Windows runner.

Windows' monotonic clock ticks every 15.6 ms, and a loaded runner can stall
the process for 150 ms or more. So:

- `eventually` waits on a condition instead of a fixed sleep that races a
  timer: it polls up to a generous limit and returns either way, so the
  caller's own assert fails with its usual message if the condition never
  came true.
- `at_once` checks that a coroutine finished without waiting at all (it
  never suspended), instead of bounding its elapsed time by a few ticks.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from typing import Any


async def eventually(check: Callable[[], object], timeout_s: float = 5.0, step_s: float = 0.01) -> None:
    deadline = time.monotonic() + timeout_s
    while not check() and time.monotonic() < deadline:
        await asyncio.sleep(step_s)


def at_once(coro: Coroutine[Any, Any, Any]) -> Any:
    """The coroutine's result, if it returns without suspending even once."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError(f"{coro.__qualname__} waited instead of returning at once")
