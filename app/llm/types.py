from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ErrorKind(str, Enum):
    TIMEOUT = "timeout"
    NETWORK = "network"
    RATE_LIMITED = "rate_limited"      # 429 from the provider, or our own concurrency cap
    SERVER_5XX = "server_5xx"
    CLIENT_4XX = "client_4xx"          # bad request / auth: our side, not counted against the provider
    MODEL_GONE = "model_gone"          # 404 model_not_found / 410: the model was retired
    EMPTY = "empty"                    # 200 with no text (gpt-oss spending its whole budget reasoning)
    BAD_JSON = "bad_json"              # classify only: not JSON even after the local repair
    BREAKER_OPEN = "breaker_open"
    NO_KEY = "no_key"
    BUDGET = "budget"                  # the shared deadline has no time left for another attempt


@dataclass
class LLMRequest:
    task: str                          # "classify" | "phrase" | "chat" | "disambiguate"
    system: str
    user: str
    json_mode: bool = False            # classify expects a JSON object back
    # None means "use the provider's own configured value" (classify keeps today's per-provider
    # max_tokens/temperature exactly; the text tasks pass 150 / 0.5 like _query_llm_text did).
    max_tokens: int | None = None
    temperature: float | None = None


@dataclass
class ProviderResponse:
    kind: ErrorKind | None             # None means success
    status: int | None = None
    text: str | None = None
    retry_after_s: float | None = None


@dataclass
class Attempt:
    provider: str
    model: str | None
    latency_ms: int
    kind: ErrorKind | None             # None means this attempt answered
    status: int | None = None


@dataclass
class LLMResult:
    ok: bool
    text: str | None = None
    data: dict | None = None           # parsed JSON when json_mode succeeded
    provider: str | None = None
    model: str | None = None
    attempts: list[Attempt] = field(default_factory=list)
    total_ms: int = 0
    fell_back: bool = False
