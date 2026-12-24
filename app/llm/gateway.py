"""
LLMGateway.call(): walk the task's provider chain inside one deadline.

For each provider in order:
  - no time left for another attempt            -> stop (BUDGET)
  - its breaker is open                         -> skip, 0 ms (BREAKER_OPEN)
  - no API key configured                       -> skip (NO_KEY)
  - its concurrency cap is reached              -> skip (RATE_LIMITED, local)
  - otherwise call it with timeout = min(its own attempt timeout, what is left)
A JSON answer that does not parse gets one cheap local repair (code fences, text around the
object); if that fails the NEXT provider is tried. There is no same-provider retry: a retry costs
another full attempt of the message's deadline.
"""
from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from typing import Callable

import httpx

from app.llm import budget as budget_mod
from app.llm import trace as trace_mod
from app.llm import trace_store
from app.llm.breaker import CircuitBreaker
from app.llm.breaker_shared import SharedBreakerState
from app.llm.config_override import ConfigOverrideWatcher
from app.llm.budget import MIN_ATTEMPT_MS, TurnBudget
from app.llm.gateway_config import GatewayConfig, default_config, validate
from app.llm.limiter import ConcurrencyLimiter
from app.llm.providers import OpenAICompatProvider
from app.llm.types import Attempt, ErrorKind, LLMRequest, LLMResult, ProviderResponse

logger = logging.getLogger("llm_gateway")

# Outcomes that count against a provider's breaker. A 4xx (our request/auth) says nothing about its health.
_COUNTS_AS_FAILURE = {
    ErrorKind.TIMEOUT, ErrorKind.NETWORK, ErrorKind.SERVER_5XX, ErrorKind.EMPTY, ErrorKind.BAD_JSON,
}

_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_json_object(text: str) -> dict | None:
    """json.loads with one cheap repair: strip a code fence, or cut to the outermost {...}."""
    candidate = _FENCE.sub("", text.strip()).strip()
    for attempt in (candidate, candidate[candidate.find("{"): candidate.rfind("}") + 1] if "{" in candidate else ""):
        if not attempt:
            continue
        try:
            value = json.loads(attempt)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


class LLMGateway:
    def __init__(
        self,
        config: GatewayConfig | None = None,
        providers: dict | None = None,
        clock: Callable[[], float] = time.monotonic,
        shared_redis=None,
        override_redis=None,
    ):
        self.config = config or default_config()
        validate(self.config)
        self._clock = clock
        self.providers = providers or {name: OpenAICompatProvider(c) for name, c in self.config.providers.items()}
        b = self.config.breaker
        # Breaker state shared between worker processes through Redis (breaker_shared.py). Only when a Redis
        # client is passed in; None = every process keeps its own breakers, exactly as before. The key is
        # provider label + model, so swapping the model never inherits the old model's open window.
        keys = {role: f"{c.name}:{c.model}" for role, c in self.config.providers.items()}
        self._shared = SharedBreakerState(shared_redis, keys.values()) if shared_redis is not None else None
        self.breakers = {
            name: CircuitBreaker(
                b.window_s, b.min_calls, b.failure_rate, b.open_s, b.max_open_s, clock,
                shared=self._shared, name=keys[name],
            )
            for name in self.config.providers
        }
        self.limiters = {name: ConcurrencyLimiter(c.max_concurrency) for name, c in self.config.providers.items()}
        self.stats: Counter = Counter()
        # Redis override of the config (config_override.py). Only when a Redis client is passed in;
        # None = the file config only, exactly as before.
        self._base_config = self.config
        self._override = ConfigOverrideWatcher(override_redis, self, self._base_config) if override_redis is not None else None

    def apply_config(self, cfg: GatewayConfig) -> None:
        """Swap in a new (already validated) config of the same providers: tasks, budgets, breaker numbers
        and concurrency caps change; breaker state and in-flight counts are kept. In-flight calls finish
        on the config they started with."""
        validate(cfg)
        b = cfg.breaker
        for name, br in self.breakers.items():
            br.window_s, br.min_calls, br.failure_rate = b.window_s, b.min_calls, b.failure_rate
            br.base_open_s, br.max_open_s = b.open_s, b.max_open_s
        for name, lim in self.limiters.items():
            lim.max = cfg.providers[name].max_concurrency
        self.config = cfg

    def label(self, role: str) -> str:
        return self.config.providers[role].name

    async def call(self, client: httpx.AsyncClient, request: LLMRequest, turn: TurnBudget | None = None) -> LLMResult:
        if self._shared is not None:
            self._shared.start()        # first call starts the Redis refresh loop; later calls do nothing
        if self._override is not None:
            self._override.start()
        task = self.config.tasks[request.task]
        turn = turn or budget_mod.current_turn()
        call_budget = TurnBudget(task.task_budget_ms, self._clock)
        started = self._clock()
        attempts: list[Attempt] = []
        result = LLMResult(ok=False)

        def remaining() -> int:
            left = call_budget.remaining_ms
            return min(left, turn.remaining_ms) if turn else left

        for index, role in enumerate(task.chain):
            cfg = self.config.providers[role]
            left = remaining()
            if left < MIN_ATTEMPT_MS:
                attempts.append(Attempt(cfg.name, cfg.model, 0, ErrorKind.BUDGET))
                break
            breaker = self.breakers[role]
            provider = self.providers[role]
            if not provider.api_key():
                attempts.append(Attempt(cfg.name, cfg.model, 0, ErrorKind.NO_KEY))
                continue
            if not breaker.allow():
                attempts.append(Attempt(cfg.name, cfg.model, 0, ErrorKind.BREAKER_OPEN))
                continue
            limiter = self.limiters[role]
            if not limiter.try_acquire():
                # Our own cap, not the provider's health: the breaker is not told. (allow() may have
                # handed out the half-open probe slot, so give it back.)
                breaker.release_probe()
                attempts.append(Attempt(cfg.name, cfg.model, 0, ErrorKind.RATE_LIMITED))
                continue

            timeout_ms = min(task.attempt_timeout_ms, left)
            t0 = self._clock()
            try:
                resp: ProviderResponse = await provider.post(client, request, timeout_ms / 1000)
            finally:
                limiter.release()
            latency = int((self._clock() - t0) * 1000)

            kind, text, data = resp.kind, resp.text, None
            if kind is None and request.json_mode:
                data = parse_json_object(text or "")
                if data is None:
                    kind = ErrorKind.BAD_JSON
            attempts.append(Attempt(cfg.name, cfg.model, latency, kind, resp.status))
            self._record(role, kind, resp)

            if kind is None:
                result = LLMResult(
                    ok=True, text=text, data=data, provider=cfg.name, model=cfg.model,
                    attempts=attempts, fell_back=index > 0,
                )
                break

        result.attempts = attempts
        result.total_ms = int((self._clock() - started) * 1000)
        self._trace(request, result)
        return result

    def _record(self, role: str, kind: ErrorKind | None, resp: ProviderResponse) -> None:
        breaker = self.breakers[role]
        b = self.config.breaker
        if kind is None:
            breaker.record(True)
        elif kind == ErrorKind.MODEL_GONE:
            breaker.trip(b.model_gone_open_s)
        elif kind == ErrorKind.RATE_LIMITED:
            breaker.trip(resp.retry_after_s if resp.retry_after_s else b.open_s)
        elif kind in _COUNTS_AS_FAILURE:
            breaker.record(False)
        else:  # CLIENT_4XX
            breaker.release_probe()

    def _trace(self, request: LLMRequest, result: LLMResult) -> None:
        """One event per call, handed to every trace sink (app/llm/trace.py). Message text is never in it."""
        for a in result.attempts:
            self.stats[(request.task, a.provider, (a.kind.value if a.kind else "ok"))] += 1
        trace_mod.emit(trace_mod.CallTrace(
            task=request.task,
            ok=result.ok,
            provider=result.provider,
            model=result.model,
            fell_back=result.fell_back,
            total_ms=result.total_ms,
            attempts=[
                trace_mod.AttemptTrace(a.provider, a.model, a.latency_ms, a.kind.value if a.kind else None, a.status)
                for a in result.attempts
            ],
        ))


def gateway_mode() -> str:
    """settings.llm_gateway_mode, with anything unexpected read as "off"."""
    from app.config import settings
    mode = str(getattr(settings, "llm_gateway_mode", "off") or "off").strip().lower()
    return mode if mode in ("shadow", "on") else "off"


def begin_turn() -> None:
    """Called once at the start of a message. When the gateway is on, every LLM call in that
    message shares one deadline (config.turn_budget_ms)."""
    if gateway_mode() == "on":
        budget_mod.start_turn(get_gateway().config.turn_budget_ms)


_gateway: LLMGateway | None = None


def _shared_redis_if_configured():
    """The Redis client for shared breaker state when settings.llm_breaker_shared is true, else None."""
    from app.config import settings
    if not getattr(settings, "llm_breaker_shared", False):
        return None
    from app.messengers.redis_client import get_redis
    logger.info("llm breaker: sharing open windows between processes through Redis")
    return get_redis()


def _override_redis_if_configured():
    """The Redis client for the config override when settings.llm_config_override is true, else None."""
    from app.config import settings
    if not getattr(settings, "llm_config_override", False):
        return None
    from app.messengers.redis_client import get_redis
    logger.info("llm gateway config: reading the Redis override (key llm:gateway:config) every 30 s")
    return get_redis()


def get_gateway() -> LLMGateway:
    global _gateway
    if _gateway is None:
        _gateway = LLMGateway(shared_redis=_shared_redis_if_configured(), override_redis=_override_redis_if_configured())
        trace_store.enable_if_configured()
    return _gateway
