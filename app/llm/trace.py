"""
Observability for the LLM gateway: one event per call, handed to every registered sink.

The gateway builds a CallTrace after each call and calls emit(). Sinks decide what to do with it:
  - LogSink      the `llm_call` JSON line (same fields as before this module existed)
  - MetricsSink  in-process counters and a latency histogram (LLD 4.6 names), read with snapshot()
A tracing stack (Langfuse, OpenTelemetry, our own store) is one more class with a record() method,
added with register(). No stack is chosen here (LLD Q4), and none is imported.

Rules:
  - A sink that raises never breaks a call or another sink: emit() catches and logs it.
  - Message text is never in an event. Only task, provider, model, timings and error kinds.
"""
from __future__ import annotations

import json
import logging
import threading
from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Protocol

logger = logging.getLogger("llm_gateway")

# Upper bounds (ms) of the latency histogram buckets; anything above the last one goes to "+Inf".
LATENCY_BUCKETS_MS = (100, 250, 500, 800, 1200, 2000, 4000, 8000)


@dataclass
class AttemptTrace:
    provider: str
    model: str | None
    ms: int
    err: str | None          # ErrorKind value, None when the attempt answered
    status: int | None = None


@dataclass
class CallTrace:
    task: str
    ok: bool
    provider: str | None
    model: str | None
    fell_back: bool
    total_ms: int
    attempts: list[AttemptTrace] = field(default_factory=list)


class Sink(Protocol):
    def record(self, event: CallTrace) -> None: ...


class LogSink:
    """The structured `llm_call` line. Same fields as the gateway wrote before this module."""

    def record(self, event: CallTrace) -> None:
        logger.info("llm_call %s", json.dumps({
            "task": event.task,
            "ok": event.ok,
            "provider": event.provider,
            "model": event.model,
            "fell_back": event.fell_back,
            "total_ms": event.total_ms,
            "attempts": [
                {"p": a.provider, "ms": a.ms, "err": a.err, "status": a.status} for a in event.attempts
            ],
        }))


class MetricsSink:
    """
    In-process metrics, per worker (LLD 4.6):
      llm_call_total{task,provider,kind}  one per attempt; kind is "ok" or the error kind
      llm_latency_ms{task,provider}       histogram of ATTEMPT latency, answered attempts only
      llm_fallback_total{task}            calls answered by a provider other than the first in the chain
      llm_failed_total{task}              calls where every provider failed
    Locked, because the gateway runs on one event loop per worker but tests and adapters may not.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._calls: Counter = Counter()
        self._fallbacks: Counter = Counter()
        self._failed: Counter = Counter()
        self._latency: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0] * (len(LATENCY_BUCKETS_MS) + 1))
        self._latency_sum: Counter = Counter()

    def record(self, event: CallTrace) -> None:
        with self._lock:
            for a in event.attempts:
                self._calls[(event.task, a.provider, a.err or "ok")] += 1
                if a.err is None:
                    self._latency[(event.task, a.provider)][bisect_left(LATENCY_BUCKETS_MS, a.ms)] += 1
                    self._latency_sum[(event.task, a.provider)] += a.ms
            if event.fell_back:
                self._fallbacks[event.task] += 1
            if not event.ok:
                self._failed[event.task] += 1

    def snapshot(self) -> dict:
        """A plain dict copy, safe to log or return from an admin endpoint."""
        with self._lock:
            latency = {}
            for (task, provider), buckets in self._latency.items():
                latency[f"{task}|{provider}"] = {
                    "buckets_le_ms": dict(zip([*map(str, LATENCY_BUCKETS_MS), "+Inf"], list(buckets))),
                    "count": sum(buckets),
                    "sum_ms": self._latency_sum[(task, provider)],
                }
            return {
                "llm_call_total": {"|".join(k): v for k, v in self._calls.items()},
                "llm_latency_ms": latency,
                "llm_fallback_total": dict(self._fallbacks),
                "llm_failed_total": dict(self._failed),
            }

    def reset(self) -> None:
        with self._lock:
            self._calls.clear()
            self._fallbacks.clear()
            self._failed.clear()
            self._latency.clear()
            self._latency_sum.clear()


metrics = MetricsSink()
_sinks: list[Sink] = [LogSink(), metrics]


def register(sink: Sink) -> None:
    """Add a sink (for example a Langfuse or OpenTelemetry adapter). Registering twice does nothing."""
    if sink not in _sinks:
        _sinks.append(sink)


def unregister(sink: Sink) -> None:
    if sink in _sinks:
        _sinks.remove(sink)


def emit(event: CallTrace) -> None:
    for sink in list(_sinks):
        try:
            sink.record(event)
        except Exception:  # noqa: BLE001 - tracing must never break a message
            logger.exception("llm trace sink %s failed", type(sink).__name__)
