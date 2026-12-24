"""
Shared circuit-breaker state (WHATSAPP-8, slice 1b).

Each worker process has its own CircuitBreaker, so when one provider rate-limits (a 429 is about the
whole API key, not one process) only the process that saw it backs off; the others keep sending
traffic into the limit. This module shares ONE thing between processes through Redis: "this provider
is open until <time>".

What is shared:   the open window (set when a breaker opens or trips, removed when a probe closes it).
What is NOT:      the per-process failure-rate window and the half-open probe slot. Each process still
                  decides for itself when to open from its own outcomes; once any process has opened,
                  all of them stop calling. When the window ends every process may send one probe.

Design rules (same spirit as trace_store.py):
  - Off by default (LLM_BREAKER_SHARED=1 turns it on). Off = exactly today's per-process behaviour.
  - Never on the message path: breaker.allow() only reads a local dict. A background task copies the
    Redis keys into that dict about once a second, and writes happen as fire-and-forget tasks.
  - Fails open: if Redis is down, nothing is shared and every process behaves as it does today.
  - A stale local copy can never keep a provider closed off for longer than the time it was stored
    with: values are wall-clock timestamps that simply run out.
Values are wall-clock seconds (time.time()), not time.monotonic(), because they are compared across
processes; CircuitBreaker converts them to its own clock.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable, Iterable

logger = logging.getLogger("llm_breaker_shared")

KEY_PREFIX = "llm:breaker:open_until:"
REFRESH_S = 1.0
MAX_TTL_S = 900          # a key never outlives this, whatever it was asked to store
_ERROR_LOG_EVERY_S = 60


class SharedBreakerState:
    def __init__(self, redis, names: Iterable[str], wall: Callable[[], float] = time.time, refresh_s: float = REFRESH_S):
        self._redis = redis
        self._names = list(names)
        self._wall = wall
        self._refresh_s = refresh_s
        self._cache: dict[str, float] = {}   # name -> wall-clock time the provider stays open until
        self._task: asyncio.Task | None = None
        self._pending: set[asyncio.Task] = set()
        self._last_error_log = 0.0
        self.errors = 0

    # ---- read side: local only, safe to call on the message path ------------------------------
    def open_until(self, name: str) -> float:
        """Wall-clock time until which `name` is open according to the last refresh, or 0.0."""
        return self._cache.get(name, 0.0)

    # ---- write side: never raises, never waits ------------------------------------------------
    def publish_open(self, name: str, until: float) -> None:
        if until > self._cache.get(name, 0.0):
            self._cache[name] = until
        self._spawn(self._set(name, until))

    def publish_closed(self, name: str) -> None:
        self._cache.pop(name, None)
        self._spawn(self._delete(name))

    def start(self) -> None:
        """Start the refresh loop once. Needs a running event loop; without one it does nothing."""
        if self._task is not None and not self._task.done():
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._run())
        except RuntimeError:
            self._task = None

    async def refresh_once(self) -> None:
        if not self._names:
            return
        try:
            values = await self._redis.mget([KEY_PREFIX + n for n in self._names])
        except Exception:
            self._note_error("refresh")
            return
        now = self._wall()
        for name, raw in zip(self._names, values):
            try:
                until = float(raw) if raw else 0.0
            except (TypeError, ValueError):
                until = 0.0
            if until > now:
                self._cache[name] = until
            else:
                self._cache.pop(name, None)

    # ---- internals ----------------------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            await self.refresh_once()
            await asyncio.sleep(self._refresh_s)

    def _spawn(self, coro) -> None:
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:      # no event loop (a sync caller): the local copy is all we can update
            coro.close()
            return
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _set(self, name: str, until: float) -> None:
        ttl_ms = int(min(until - self._wall(), MAX_TTL_S) * 1000) + 1000
        if ttl_ms <= 0:
            return
        key = KEY_PREFIX + name
        try:
            current = await self._redis.get(key)
            if current and float(current) >= until:
                return                     # someone already stored a later end time
            await self._redis.set(key, repr(until), px=ttl_ms)
        except Exception:
            self._note_error("publish")

    async def _delete(self, name: str) -> None:
        try:
            await self._redis.delete(KEY_PREFIX + name)
        except Exception:
            self._note_error("clear")

    def _note_error(self, what: str) -> None:
        self.errors += 1
        now = self._wall()
        if now - self._last_error_log >= _ERROR_LOG_EVERY_S:
            self._last_error_log = now
            logger.warning("shared breaker state: redis %s failed, running per process meanwhile", what, exc_info=True)
