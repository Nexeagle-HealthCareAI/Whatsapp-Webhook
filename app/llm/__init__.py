"""
app/llm/
---------
The LLM gateway: every model call the bot makes goes through here once it is switched on
(settings.llm_gateway_mode). It owns the things a single provider call cannot: one shared
deadline per message, a circuit breaker per provider, a per-provider concurrency cap, a
fallback chain and one structured log line per call. No business logic lives here.

Design: docs/llm-gateway-and-tier-router-lld.md (section 4).
"""
