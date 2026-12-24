"""
Circuit breaker, one per provider.

CLOSED    normal; the last `window_s` seconds of outcomes are kept.
OPEN      the provider is not called at all (costs 0 ms) until `open_until`.
HALF_OPEN after the wait, exactly one probe call is let through: success closes the breaker,
          failure opens it again for twice as long (capped).
It opens when, in the window, there are at least `min_calls` outcomes and the failure rate is
at least `failure_rate`. A retired model (404) or a 429 with Retry-After opens it straight away.
With shared state (breaker_shared.py) an open window set by another process is adopted here, and a close by that
process (its probe succeeded) closes a window adopted from it, but never one this process opened itself.
"""
from __future__ import annotations

import time
from collections import deque
from typing import Callable


class CircuitBreaker:
    def __init__(
        self,
        window_s: float = 30,
        min_calls: int = 10,
        failure_rate: float = 0.5,
        open_s: float = 30,
        max_open_s: float = 300,
        clock: Callable[[], float] = time.monotonic,
        shared=None,            # app.llm.breaker_shared.SharedBreakerState, or None = per process only
        name: str = "",         # key under which `shared` stores this breaker's open window
        wall: Callable[[], float] = time.time,
    ):
        self.window_s = window_s
        self.min_calls = min_calls
        self.failure_rate = failure_rate
        self.base_open_s = open_s
        self.max_open_s = max_open_s
        self._clock = clock
        self._events: deque[tuple[float, bool]] = deque()   # (time, ok)
        self._open_until = 0.0
        self._open_s = open_s
        self._probing = False
        self._shared = shared
        self._name = name
        self._wall = wall
        self._adopted = False   # the current open window came from another process, not from this one

    def _adopt_shared(self) -> None:
        """If another process has opened this provider, open here too for what is left of that window.
        Reads a local copy only (SharedBreakerState.open_until), so it is cheap and cannot fail."""
        if self._shared is None:
            return
        until = self._shared.open_until(self._name)
        if until <= 0.0:
            # The other process closed the breaker (its probe succeeded), so the shared window is gone. Close here
            # too, but only a window that was adopted from it: one this process opened itself (its own publish may
            # simply not have landed in Redis yet) is never closed by a missing key.
            if self._adopted and self._open_until > 0.0 and self._clock() < self._open_until:
                self._open_until = 0.0
                self._open_s = self.base_open_s
                self._adopted = False
            return
        left = until - self._wall()
        if left > 0 and self._clock() + left > self._open_until:
            self._open_until = self._clock() + left
            self._adopted = True

    def _publish_open(self) -> None:
        self._adopted = False       # this process opened it (or extended it), so it is ours now
        if self._shared is not None:
            self._shared.publish_open(self._name, self._wall() + (self._open_until - self._clock()))

    @property
    def state(self) -> str:
        self._adopt_shared()
        now = self._clock()
        if self._open_until == 0.0:
            return "closed"
        if now < self._open_until:
            return "open"
        return "half_open"

    def allow(self) -> bool:
        """True when a call may be made now. In HALF_OPEN only the first caller gets True."""
        state = self.state
        if state == "closed":
            return True
        if state == "open":
            return False
        if self._probing:
            return False
        self._probing = True
        return True

    def record(self, ok: bool) -> None:
        now = self._clock()
        if self.state == "half_open" and self._probing:
            self._probing = False
            if ok:
                self._close()
            else:
                self._open_s = min(self._open_s * 2, self.max_open_s)
                self._open_until = now + self._open_s
                self._publish_open()
            return
        self._events.append((now, ok))
        cutoff = now - self.window_s
        while self._events and self._events[0][0] < cutoff:
            self._events.popleft()
        total = len(self._events)
        if total >= self.min_calls:
            failures = sum(1 for _, good in self._events if not good)
            if failures / total >= self.failure_rate:
                self._open_until = now + self._open_s
                self._events.clear()
                self._publish_open()

    def release_probe(self) -> None:
        """Give back the half-open probe slot when the call it was handed out for never happened."""
        self._probing = False

    def trip(self, seconds: float) -> None:
        """Open straight away for `seconds` (retired model, or a 429's Retry-After)."""
        now = self._clock()
        self._probing = False
        self._open_until = max(self._open_until, now + seconds)
        self._events.clear()
        self._publish_open()

    def _close(self) -> None:
        self._open_until = 0.0
        self._open_s = self.base_open_s
        self._adopted = False
        self._events.clear()
        if self._shared is not None:
            self._shared.publish_closed(self._name)
