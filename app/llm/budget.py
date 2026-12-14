"""
One shared deadline per message.

Before: every LLM call had its own timeout, so a slow primary (5 s), a parse retry (5 s), a slow
fallback (5 s) and its retry (5 s) added up to about 20 s for one message. Now a message gets a
TurnBudget when it starts; every attempt is allowed `min(its own timeout, what is left)`.
"""
from __future__ import annotations

import contextvars
import time
from typing import Callable

# Time left below which another attempt is not worth starting (it would only time out).
MIN_ATTEMPT_MS = 200


class TurnBudget:
    def __init__(self, total_ms: int, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._start = clock()
        self.total_ms = total_ms

    @property
    def elapsed_ms(self) -> int:
        return int(round((self._clock() - self._start) * 1000))

    @property
    def remaining_ms(self) -> int:
        return max(0, self.total_ms - self.elapsed_ms)


_current: contextvars.ContextVar[TurnBudget | None] = contextvars.ContextVar("llm_turn_budget", default=None)


def start_turn(total_ms: int) -> TurnBudget:
    """Called once when a message starts being handled. Every gateway call in that message that
    does not pass its own budget shares this one."""
    budget = TurnBudget(total_ms)
    _current.set(budget)
    return budget


def current_turn() -> TurnBudget | None:
    return _current.get()
