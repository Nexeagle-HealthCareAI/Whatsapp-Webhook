"""
One provider adapter for every OpenAI-compatible chat-completions API (Groq, Sarvam, a
self-hosted model on E2E): the endpoint, model, key setting, auth header and extra body all come
from config, exactly as app/listener/nlu_client.py built them before. This class only sends the
request and turns what comes back into an ErrorKind.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Callable

import httpx

from app.llm.gateway_config import ProviderConfig
from app.llm.types import ErrorKind, LLMRequest, ProviderResponse

logger = logging.getLogger("llm_gateway")


def _settings_key(setting_name: str) -> str | None:
    from app.config import settings
    key = getattr(settings, setting_name, None)
    # "test" is the placeholder test fixtures use for required settings: treated as not configured.
    return key if key and key != "test" else None


class OpenAICompatProvider:
    def __init__(self, cfg: ProviderConfig, key_getter: Callable[[str], str | None] = _settings_key):
        self.cfg = cfg
        self._key_getter = key_getter

    def api_key(self) -> str | None:
        return self._key_getter(self.cfg.api_key_setting)

    def _headers(self, key: str) -> dict:
        if self.cfg.auth_header:
            return {self.cfg.auth_header: key, "Content-Type": "application/json"}
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _body(self, request: LLMRequest) -> dict:
        body = {
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.user},
            ],
            "model": self.cfg.model,
            "temperature": request.temperature if request.temperature is not None else self.cfg.temperature,
            "max_tokens": request.max_tokens if request.max_tokens is not None else self.cfg.max_tokens,
        }
        body.update(self.cfg.extra_body)
        return body

    async def post(self, client: httpx.AsyncClient, request: LLMRequest, timeout_s: float) -> ProviderResponse:
        key = self.api_key()
        if not key:
            return ProviderResponse(ErrorKind.NO_KEY)
        try:
            # httpx's timeout is per phase (connect, read, ...), not total, so the real deadline is wait_for.
            resp = await asyncio.wait_for(
                client.post(self.cfg.endpoint, headers=self._headers(key), json=self._body(request), timeout=timeout_s),
                timeout=timeout_s,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            return ProviderResponse(ErrorKind.TIMEOUT)
        except httpx.HTTPError as exc:
            logger.warning("LLM %s network error: %s", self.cfg.name, exc)
            return ProviderResponse(ErrorKind.NETWORK)

        status = resp.status_code
        if status == 200:
            try:
                text = resp.json()["choices"][0]["message"]["content"]
            except (KeyError, IndexError, ValueError, TypeError):
                return ProviderResponse(ErrorKind.EMPTY, status)
            if not text or not text.strip():
                return ProviderResponse(ErrorKind.EMPTY, status)
            return ProviderResponse(None, status, text.strip())
        if status == 429:
            retry_after = None
            try:
                retry_after = float(resp.headers.get("retry-after"))
            except (TypeError, ValueError):
                pass
            return ProviderResponse(ErrorKind.RATE_LIMITED, status, retry_after_s=retry_after)
        body_text = (resp.text or "")[:300].lower()
        if status == 410 or (status == 404 and "model" in body_text):
            logger.error("LLM %s model gone (%d): %s", self.cfg.name, status, body_text)
            return ProviderResponse(ErrorKind.MODEL_GONE, status)
        if status >= 500:
            return ProviderResponse(ErrorKind.SERVER_5XX, status)
        logger.warning("LLM %s returned %d: %s", self.cfg.name, status, body_text)
        return ProviderResponse(ErrorKind.CLIENT_4XX, status)
