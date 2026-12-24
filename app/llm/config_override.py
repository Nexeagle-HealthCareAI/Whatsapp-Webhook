"""
Redis override for the gateway config (LLD D3 / line 156): change the numbers and the provider chain
of a running gateway without a deploy.

The repo file (gateway_config.default_config) stays the default and the safe fallback. An operator
writes ONE JSON document to the Redis key `llm:gateway:config`; every worker reads it every
`refresh_s` (30 s) and applies it on top of the default. Example:

    {"tasks": {"classify": {"chain": ["fallback"], "attempt_timeout_ms": 2000, "task_budget_ms": 3000}},
     "breaker": {"open_s": 60},
     "turn_budget_ms": 5000,
     "providers": {"primary": {"max_concurrency": 15}}}

What can be overridden (nothing else is accepted, an unknown key rejects the whole document):
  tasks.<task>.chain / attempt_timeout_ms / task_budget_ms   (the task must exist, chain = existing role names)
  breaker.window_s / min_calls / failure_rate / open_s / max_open_s / model_gone_open_s
  turn_budget_ms
  providers.<role>.max_concurrency
Endpoints, models, keys and headers are NOT overridable: a Redis write must never be able to point
the bot's traffic (or its API keys) somewhere else.

Failure rules: the document is validated like the file config. If it is invalid, the last good
config stays and a warning is logged (once a minute). If Redis cannot be read, the last good config
stays too. If the key is absent or deleted, the gateway goes back to the file default.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import replace

from app.llm.gateway_config import GatewayConfig, validate

logger = logging.getLogger("llm_gateway")

KEY = "llm:gateway:config"

_TASK_FIELDS = {"chain", "attempt_timeout_ms", "task_budget_ms"}
_BREAKER_FIELDS = {"window_s", "min_calls", "failure_rate", "open_s", "max_open_s", "model_gone_open_s"}
_PROVIDER_FIELDS = {"max_concurrency"}
_TOP = {"tasks", "breaker", "turn_budget_ms", "providers"}
_ERROR_LOG_EVERY_S = 60.0


def _number(value, what: str, integer: bool = False):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{what} must be a number")
    if integer and int(value) != value:
        raise ValueError(f"{what} must be a whole number")
    return int(value) if integer else float(value)


def apply_override(base: GatewayConfig, raw) -> GatewayConfig:
    """`base` with the JSON document `raw` laid over it. Raises ValueError for anything not acceptable."""
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError):
        raise ValueError("override is not valid JSON")
    if not isinstance(doc, dict):
        raise ValueError("override must be a JSON object")
    unknown = set(doc) - _TOP
    if unknown:
        raise ValueError(f"unknown override key(s): {sorted(unknown)}")

    tasks = dict(base.tasks)
    for name, patch in (doc.get("tasks") or {}).items():
        if name not in tasks:
            raise ValueError(f"unknown task {name!r}")
        if not isinstance(patch, dict) or set(patch) - _TASK_FIELDS:
            raise ValueError(f"task {name!r}: allowed keys are {sorted(_TASK_FIELDS)}")
        changes = {}
        if "chain" in patch:
            chain = patch["chain"]
            if not isinstance(chain, list) or not all(isinstance(p, str) for p in chain):
                raise ValueError(f"task {name!r}: chain must be a list of provider names")
            changes["chain"] = tuple(chain)
        for f in ("attempt_timeout_ms", "task_budget_ms"):
            if f in patch:
                changes[f] = _number(patch[f], f"task {name!r} {f}", integer=True)
        tasks[name] = replace(tasks[name], **changes)

    providers = dict(base.providers)
    for role, patch in (doc.get("providers") or {}).items():
        if role not in providers:
            raise ValueError(f"unknown provider {role!r}")
        if not isinstance(patch, dict) or set(patch) - _PROVIDER_FIELDS:
            raise ValueError(f"provider {role!r}: allowed keys are {sorted(_PROVIDER_FIELDS)}")
        if "max_concurrency" in patch:
            v = patch["max_concurrency"]
            if v is not None:
                v = _number(v, f"provider {role!r} max_concurrency", integer=True)
                if v < 1:
                    raise ValueError(f"provider {role!r}: max_concurrency must be at least 1")
            providers[role] = replace(providers[role], max_concurrency=v)

    breaker = base.breaker
    bpatch = doc.get("breaker") or {}
    if not isinstance(bpatch, dict) or set(bpatch) - _BREAKER_FIELDS:
        raise ValueError(f"breaker: allowed keys are {sorted(_BREAKER_FIELDS)}")
    if bpatch:
        values = {k: _number(v, f"breaker {k}", integer=(k == "min_calls")) for k, v in bpatch.items()}
        breaker = replace(breaker, **values)
        if not (0 < breaker.failure_rate <= 1) or breaker.window_s <= 0 or breaker.min_calls < 1:
            raise ValueError("breaker: need 0 < failure_rate <= 1, window_s > 0, min_calls >= 1")
        if breaker.open_s <= 0 or breaker.max_open_s < breaker.open_s or breaker.model_gone_open_s <= 0:
            raise ValueError("breaker: need open_s > 0, max_open_s >= open_s, model_gone_open_s > 0")

    turn = base.turn_budget_ms
    if "turn_budget_ms" in doc:
        turn = _number(doc["turn_budget_ms"], "turn_budget_ms", integer=True)

    cfg = replace(base, tasks=tasks, providers=providers, breaker=breaker, turn_budget_ms=turn)
    validate(cfg)
    return cfg


class ConfigOverrideWatcher:
    """Reads the override key every `refresh_s` and hands the resulting config to `gateway.apply_config`."""

    def __init__(self, redis, gateway, base: GatewayConfig, refresh_s: float = 30.0, wall=time.time):
        self._redis = redis
        self._gateway = gateway
        self._base = base
        self._refresh_s = refresh_s
        self._wall = wall
        self._task: asyncio.Task | None = None
        self._last_raw = None            # the document currently applied (None = the file default)
        self._last_error_log = 0.0
        self.errors = 0                  # for tests and for a future health line

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            self._task = asyncio.get_running_loop().create_task(self._run())
        except RuntimeError:
            self._task = None

    async def _run(self) -> None:
        while True:
            await self.refresh_once()
            await asyncio.sleep(self._refresh_s)

    async def refresh_once(self) -> None:
        try:
            raw = await self._redis.get(KEY)
        except Exception:
            self._note_error("redis read failed, keeping the current config", exc_info=True)
            return
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if raw == self._last_raw:
            return
        if raw is None:
            self._gateway.apply_config(self._base)
            self._last_raw = None
            logger.info("llm gateway config: override removed, back to the file default")
            return
        try:
            cfg = apply_override(self._base, raw)
        except ValueError as e:
            self._note_error(f"override rejected ({e}), keeping the current config")
            self._last_raw = raw          # do not re-parse (and re-log) the same bad document every cycle
            return
        self._gateway.apply_config(cfg)
        self._last_raw = raw
        logger.info("llm gateway config: override applied")

    def _note_error(self, message: str, exc_info: bool = False) -> None:
        self.errors += 1
        now = self._wall()
        if now - self._last_error_log >= _ERROR_LOG_EVERY_S:
            self._last_error_log = now
            logger.warning("llm gateway config: %s", message, exc_info=exc_info)
