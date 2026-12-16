"""
Gateway configuration: a repo file for now (decision D3 in the LLD). The providers are built from
the existing PRIMARY_NLU / FALLBACK_NLU dicts in app/listener/model_config.py, so the endpoints,
models, key settings, auth headers and extra_body there stay the single source of truth.

Slice 1 keeps today's providers and today's chains (classify: Groq then Sarvam; the text tasks:
Groq only). Param 2 is NOT here until its endpoint/auth/model id are known (LLD, question Q1).

Every number below is a conservative starting value, at or under what the code did before, NOT a
tuned target: slice 1 measures real per-provider latency first, and these are tightened from
that data (the HLD gives the LLM about 1200 ms of the 3 s budget).
"""
from __future__ import annotations

from dataclasses import dataclass, field

from app.listener.model_config import FALLBACK_NLU, PRIMARY_NLU


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    endpoint: str
    model: str
    api_key_setting: str
    auth_header: str | None
    temperature: float
    max_tokens: int
    extra_body: dict = field(default_factory=dict)
    max_concurrency: int | None = None   # per process; the number of worker processes is not known here


@dataclass(frozen=True)
class TaskConfig:
    chain: tuple[str, ...]               # provider names, in order
    attempt_timeout_ms: int
    task_budget_ms: int


@dataclass(frozen=True)
class BreakerConfig:
    window_s: float = 30
    min_calls: int = 10
    failure_rate: float = 0.5
    open_s: float = 30
    max_open_s: float = 300
    model_gone_open_s: float = 600       # a retired model will not come back in the next minute


@dataclass(frozen=True)
class GatewayConfig:
    providers: dict[str, ProviderConfig]
    tasks: dict[str, TaskConfig]
    breaker: BreakerConfig = BreakerConfig()
    turn_budget_ms: int = 6000           # LLM time allowed for all calls of one message (today: unbounded)


def _provider(name: str, src: dict, max_concurrency: int) -> ProviderConfig:
    return ProviderConfig(
        name=name,
        endpoint=src["endpoint"],
        model=src["model"],
        api_key_setting=src["api_key_setting"],
        auth_header=src.get("auth_header"),
        temperature=src["temperature"],
        max_tokens=src["max_tokens"],
        extra_body=dict(src.get("extra_body") or {}),
        max_concurrency=max_concurrency,
    )


def default_config() -> GatewayConfig:
    providers = {}
    if PRIMARY_NLU:
        providers["primary"] = _provider(PRIMARY_NLU.get("provider", "primary"), PRIMARY_NLU, 25)
    if FALLBACK_NLU:
        providers["fallback"] = _provider(FALLBACK_NLU.get("provider", "fallback"), FALLBACK_NLU, 10)
    # Provider keys in `providers` are the stable role names; ProviderConfig.name is the label
    # used in logs (e.g. "groq", "sarvam"), so a swap in model_config.py changes the label only.
    classify_chain = tuple(k for k in ("primary", "fallback") if k in providers)
    text_chain = tuple(k for k in ("primary",) if k in providers)
    return GatewayConfig(
        providers=providers,
        tasks={
            "classify":     TaskConfig(classify_chain, attempt_timeout_ms=3000, task_budget_ms=4500),
            "chat":         TaskConfig(text_chain,     attempt_timeout_ms=5000, task_budget_ms=5000),
            "phrase":       TaskConfig(text_chain,     attempt_timeout_ms=2500, task_budget_ms=2500),
            "disambiguate": TaskConfig(text_chain,     attempt_timeout_ms=3000, task_budget_ms=3000),
        },
    )


def validate(cfg: GatewayConfig) -> None:
    """Raises ValueError on a config the gateway cannot run with."""
    if not cfg.providers:
        raise ValueError("gateway config has no providers")
    for task, t in cfg.tasks.items():
        if not t.chain:
            raise ValueError(f"task {task!r} has an empty provider chain")
        for p in t.chain:
            if p not in cfg.providers:
                raise ValueError(f"task {task!r} names unknown provider {p!r}")
        if t.attempt_timeout_ms <= 0 or t.task_budget_ms < t.attempt_timeout_ms:
            raise ValueError(f"task {task!r}: need 0 < attempt_timeout_ms <= task_budget_ms")
    if cfg.turn_budget_ms <= 0:
        raise ValueError("turn_budget_ms must be positive")
