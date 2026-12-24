# LLM Gateway + Tier Router: Low-Level Design (v1 for review)

Status: v1 for review. Nothing here is built yet. Grounded in `origin/dev` at b7c323a.
Parent: the production HLD (70 msg/s peak, 40 avg, p95 < 3 s webhook-in to Send-API-out, India hosting, HITL off).

## At a glance

**Problem.** Every text message to the WhatsApp bot makes one LLM call. If the primary provider is slow or down, one message can take about 20 s (two providers x 5 s timeout x one parse retry each), against a 3 s p95 target. There is no cache, no circuit breaker and no concurrency cap, and four other LLM touchpoints have no fallback at all.

**Proposal.** (1) An LLM gateway that gives each message one shared deadline, trips a per-provider circuit breaker, and walks a configurable fallback chain. (2) A tier router that answers simple messages without the LLM (deterministic rules, then a PII-free cache) and sends only the rest to the gateway.

**Risk control.** Every piece is behind a flag, runs in shadow mode for a few days against a golden set built from real logs, and is switched on only after the numbers are reviewed. Existing function signatures and the `classify_message` return shape do not change.

**Decisions and inputs needed.** Q1 (Param 2 endpoint/auth/model id), Q2 (provider rate limits on our accounts), Q4 (Langfuse self-hosted in India or not), Q6 (permission to compress the classify prompt). Slice 1 does not wait on any of them.

## 0. Decisions confirmed by the product owner (2026-12-14)

| # | Decision |
|---|---|
| D1 | Build order: the **gateway first** (slice 1), then tier 1 in shadow, then tier 2 cache. |
| D2 | Tier 2 may cache **PII-free** message text for **24 h** (see 5.3). Text that the PII mask would change is never cached. |
| D3 | Gateway config lives in a **repo file for now**; the Redis override hook is kept but there is no admin screen yet. |
| D4 | Everything new runs in **shadow mode for a few days against a golden set** (built from `nlu_logs`) before it is switched live; numbers are shown first, flag is turned on only on approval. |
| D5 | Param 2 is **left out of the chain** until its endpoint/auth/model id are provided (Q1); provider limits stay `null` until Q2 is answered. Neither blocks slice 1. |

## Goals and success measures

| Goal | Measure | Today | Target |
|---|---|---|---|
| Replies stay fast | p95 of the understanding step (classify) | Not measured. Worst case about 20 s | Fits the 1.2 s LLM share of the 3 s end-to-end budget; real number set in slice 1 |
| One provider outage does not stop the bot | Messages answered during a provider outage | Each message waits through retries | Fallback or menu answer within the deadline; no per-message retry of a dead provider |
| Fewer LLM calls | Share of text messages answered without the LLM | 0% | Measured in shadow mode first; no target is promised before that data exists |
| No loss of accuracy | Agreement with the LLM on the golden set | n/a | Tier 1 rules at least 99% precision; cache results equal to live results at least 99% |
| Safe to operate | Time to switch a change off | Redeploy | One flag, no redeploy |

## Options considered

| Option | Why not (or when) |
|---|---|
| Keep the code as it is and only shorten timeouts | Cuts the worst case but gives no fallback for the four unprotected touchpoints, no memory of a dead provider, and no way to measure. Not enough on its own |
| Fine-tune or self-host a small model on E2E GPUs now | Attractive for residency and cost at high volume, but needs infrastructure, evaluation data and an owner. The gateway is built so such a model is just another provider entry later; nothing here blocks it |
| One provider only (no fallback chain) | Simplest, but a provider outage or a retired model (this has already happened once) takes the whole bot down |
| **Chosen:** gateway + tier router, flag-gated, shadow first | Fixes the failure mode first (slice 1), saves calls second, and each step can be measured and switched off |

## Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| A rule or cache entry returns a wrong intent | A patient is misrouted (for example a wrong cancel) | Rules only where precision is at least 99% on the golden set; low-confidence and hallucinated results are never cached; cancel-type intents keep their existing confidence gate; shadow mode before live |
| Cached text contains personal data | Privacy exposure | PII mask check before read and write; 6+ digit texts skipped; 24 h expiry; cache key is a hash |
| Fallback model behaves differently from the primary | Different intents for the same message | Every provider's output passes the same validator; fallback rate is alerted on; golden-set comparison per provider before it joins the chain |
| Wrong timeouts | Needless fallbacks, or slow replies | Values are starting estimates; slice 1 measures real latency before they are fixed |
| Provider rate limits lower than assumed | Throttled calls at peak | Per-provider concurrency cap and quota; limits to be confirmed (Q2) before peak sizing |
| Config change breaks the gateway | Outage | Config is validated on load; the last good config is kept; a flag disables the gateway |

## 1. Scope

In scope: how a text message gets *understood* (tier router) and how every model call is made (LLM gateway).
Out of scope: queue/worker/sender, 1HMS service-auth tier, scheduler, observability stack (only the hooks this layer needs are listed).

Hard constraints (do not break):
- `classify_message(client, text) -> dict` keeps its return shape (`intent, entities, confidence, detected_language, language_confidence, _validated, _had_hallucination`). Callers: `app/conversation/__init__.py:520`.
- `generate_conversational_response`, `generate_step_prompt`, `disambiguate_specialty` keep their signatures and their "return None on failure" behaviour; callers already have template fallbacks.
- Everything new is behind flags and first runs in shadow mode (computed, logged, not used).
- The model's output is never trusted: `validate_nlu_response` stays the single gate for every provider and for tier 1/2 results too.

## 2. As-is (read from the code)

| Fact | Where |
|---|---|
| Every text message that passes safety triage calls the LLM once for classification | `conversation/__init__.py:495-520` |
| Provider order is hard-coded: Groq `openai/gpt-oss-120b` (5 s), then Sarvam `sarvam-105b` (5 s) | `listener/model_config.py`, `nlu_client.classify_message` |
| One JSON-parse retry per provider, so the worst case is 4 calls, about 20 s | `_query_nlu_classification` |
| 4 other touchpoints use `PRIMARY_NLU` only, no fallback: step phrasing 2.5 s, chat reply 5 s, specialty disambiguation 3 s, follow-up chat | `_query_llm_text` |
| System prompt is about 14.6k chars (3.5-4k tokens), sent on every classify call | `listener/nlu_config.py` |
| No cache, no circuit breaker, no concurrency cap, no per-call metrics | n/a |
| Button/list replies are not `input_type == "text"`, so they already skip the LLM | `_run_nlu_and_maybe_handle` |
| Emergency triage runs before NLU, with no LLM | `_maybe_handle_safety_triage`, `safety.py` |
| `app/pii.py` only masks a phone number for log lines; there is no PII detector for message text | `app/pii.py` |
| `app/nlu_client.py` is a re-export shim of `app/listener/nlu_client.py` (same for config files); tests patch `conversation.nlu_client.classify_message` | tests, `specialty_browsing.py` |

Consequence: a provider outage costs up to 20 s per message and a broken model id (it has happened: Groq decommissioned a model, every call 404'd) is retried on every message.

## 3. Target structure

```
app/llm/                      # the gateway (no business logic)
  types.py        LLMRequest, LLMResult, Attempt, ErrorKind
  config.py       load + validate gateway config (file default, Redis override)
  providers.py    OpenAICompatProvider (Groq, Sarvam, E2E-hosted), one class, config-driven
  breaker.py      CircuitBreaker per provider
  limiter.py      per-provider concurrency semaphore + token/min quota
  gateway.py      LLMGateway.call(task, request, budget) -> LLMResult
  budget.py       TurnBudget (deadline shared by every LLM call in one message)
  trace.py        structured log + metrics hooks (Langfuse/OTel adapters later)
app/tiering/                  # the router
  router.py       TierRouter.classify(text, ctx) -> ClassifyResult
  rules.py        Tier 1 deterministic rules + their corpus
  cache.py        Tier 2 exact cache (phase 2a), semantic cache (phase 2b)
  normalize.py    text normalisation for cache keys
app/listener/nlu_client.py    # becomes a thin adapter: same functions, calls router/gateway
```

`nlu_client.classify_message` calls `TierRouter.classify`, which returns the legacy dict. Behind `TIER_ROUTER_ENABLED=false` it runs the old code unchanged.

## 4. LLM Gateway

### 4.1 Types
```python
@dataclass
class LLMRequest:
    task: str                 # "classify" | "phrase" | "chat" | "disambiguate"
    system: str
    user: str
    max_tokens: int
    temperature: float
    json_mode: bool           # classify expects JSON

@dataclass
class LLMResult:
    ok: bool
    text: str | None
    provider: str | None      # which one finally answered
    model: str | None
    attempts: list[Attempt]   # provider, latency_ms, error_kind, status
    total_ms: int
    fell_back: bool

class ErrorKind(Enum):
    TIMEOUT; RATE_LIMITED; SERVER_5XX; CLIENT_4XX; MODEL_GONE; EMPTY; BAD_JSON; BREAKER_OPEN; NO_KEY; BUDGET
```

### 4.2 Config (data, not code)
```json
{
  "providers": {
    "groq":       {"endpoint": "https://api.groq.com/openai/v1/chat/completions", "model": "openai/gpt-oss-120b",
                   "key_setting": "groq_api_key", "extra_body": {"reasoning_effort": "low"},
                   "max_concurrency": 40, "tokens_per_min": null},
    "sarvam30":   {"endpoint": "https://api.sarvam.ai/v1/chat/completions", "model": "sarvam-30b",
                   "key_setting": "sarvam_api_key", "auth_header": "api-subscription-key", "max_concurrency": 20},
    "sarvam105":  {"model": "sarvam-105b", "...": "same endpoint as above"},
    "param2":     {"status": "TBD: endpoint, auth and model id not confirmed"}
  },
  "tasks": {
    "classify":    {"primary": "groq", "fallbacks": ["sarvam30", "param2"], "attempt_timeout_ms": 1200, "task_budget_ms": 1500, "max_tokens": 400},
    "phrase":      {"primary": "groq", "fallbacks": [], "attempt_timeout_ms": 800,  "task_budget_ms": 800,  "max_tokens": 120},
    "chat":        {"primary": "groq", "fallbacks": ["sarvam30"], "attempt_timeout_ms": 1500, "task_budget_ms": 2000, "max_tokens": 200},
    "disambiguate":{"primary": "groq", "fallbacks": [], "attempt_timeout_ms": 1500, "task_budget_ms": 1500, "max_tokens": 40}
  },
  "breaker": {"window_s": 30, "min_calls": 10, "failure_rate": 0.5, "open_s": 30},
  "shadow": false
}
```
- Existing `PRIMARY_NLU` / `FALLBACK_NLU` map one-to-one into `providers`, so the current keys, endpoints and the `auth_header` / `extra_body` mechanism are reused, not replaced.
- Source of truth: file in the repo (default) with an optional Redis override reloaded every 30 s. That is what an admin screen would write to. The file value is the safe fallback if Redis is empty or invalid (validate on load; reject and keep the last good config).

**Built (24 Dec 2026, `app/llm/config_override.py`, switch `LLM_CONFIG_OVERRIDE`, default off).** One JSON document in the Redis key `llm:gateway:config`, read by every worker every 30 s. Overridable: `tasks.<task>.chain / attempt_timeout_ms / task_budget_ms`, `breaker.*`, `turn_budget_ms`, `providers.<role>.max_concurrency`. Not overridable: endpoints, models, keys, headers (a Redis write must not be able to redirect traffic or keys). An invalid document is rejected whole and the last good config stays; Redis unreadable keeps the last good config; deleting the key returns to the file default. Operating it (dev VM, `<redis-password>` is the stack's Redis password):

```
redis-cli -a <redis-password> SET llm:gateway:config '{"tasks":{"classify":{"chain":["fallback"]}}}'   # applies within 30 s
redis-cli -a <redis-password> GET llm:gateway:config                                                     # what is set
redis-cli -a <redis-password> DEL llm:gateway:config                                                     # back to the file default
```

Provider roles are `primary` and `fallback`. Breaker state and in-flight calls are kept when the config changes.
- All numbers above are starting guesses. Slice 1 measures real p50/p95 per provider before they are fixed.

### 4.3 Call algorithm
```
call(task, request, budget):
  chain = [primary] + fallbacks                       # from config for this task
  for provider in chain:
      if budget.remaining_ms < MIN_ATTEMPT_MS: record BUDGET; break
      if breaker[provider].is_open():  record BREAKER_OPEN; continue
      if not key(provider):            record NO_KEY; continue
      if not limiter[provider].try_acquire(): record RATE_LIMITED(local); continue
      timeout = min(task.attempt_timeout_ms, budget.remaining_ms)
      r = provider.post(request, timeout)
      breaker.record(provider, r.kind)
      if r.ok and (not request.json_mode or parse_json(r.text) ok):   # one local repair: strip ``` fences, extract first {...}
          return success(provider)
      # no same-provider retry on BAD_JSON/EMPTY: go to the next provider (a retry costs a full attempt of latency)
  return failure(attempts)                            # caller uses its template / out_of_scope fallback
```
Rules:
- One deadline, not stacked timeouts. `TurnBudget` is created per message and shared by every LLM call in that turn. Per-attempt timeout is `min(configured, remaining)`. This is what replaces the 20 s worst case.
- No same-provider parse retry. The current retry costs another full timeout; instead do a cheap local JSON repair, then move on.
- `MODEL_GONE` (404 `model_not_found`, 410) opens that provider's breaker immediately for a long period and raises an alert. It must not be retried per message.
- `RATE_LIMITED` (429) honours `Retry-After` by opening the breaker for that duration.
- PII masking before a call is **not** part of slice 1. `app/pii.py` today only masks a phone number for log lines; there is no detector for personal data inside message text. Slice 1 therefore sends text to the providers exactly as the bot does today. A text-level PII detector is a separate piece to design and sign off (it can change what the model sees, for example a doctor or patient name), and tier 2 depends on it (see 5.3).

### 4.4 Circuit breaker (per provider)
States: `CLOSED` -> `OPEN` -> `HALF_OPEN` -> `CLOSED`.
- CLOSED: sliding window `window_s`; open when `calls >= min_calls` and failure rate >= `failure_rate` (TIMEOUT, 5xx, EMPTY, BAD_JSON count; 4xx other than 429 do not).
- OPEN: reject locally for `open_s` (no network call, so no latency).
- HALF_OPEN: allow 1 probe; success closes, failure re-opens with doubled `open_s` (cap 5 min).
- State lives in process memory per worker, plus a Redis counter so 4 workers agree within about a second (breaker events published to a Redis key `llm:breaker:{provider}`; each worker reads it with a short local cache). Start with in-process only; Redis sharing is slice 1b.

### 4.5 Concurrency and quota
- Per-provider semaphore (`max_concurrency`). Capacity sizing: tier 3 is about 25% of 70 msg/s = about 18 calls/s; at 1.2 s each, in-flight is about 21 across all workers, so 40 per provider is headroom. Per worker process it is `ceil(limit / worker_count)`.
- Provider-side rate limits (Groq tokens/min, requests/min) are not known to this design. Open question Q2: fetch the account's real limits before setting `tokens_per_min`.
- One shared `httpx.AsyncClient` with explicit `Limits` (max connections = sum of semaphores) and keep-alive, as today but with limits set.

### 4.6 Observability hooks (no stack choice made here)
Per call, one structured log line and metrics: `llm_call_total{task,provider,kind}`, `llm_latency_ms{task,provider}`, `llm_fallback_total{task}`, `llm_breaker_state{provider}`, `llm_tokens{provider,dir}`. Fields logged: `task, provider, model, attempts[], total_ms, fell_back, tier, prompt_version`. Message text is never logged unmasked.

## 5. Tier Router

### 5.1 Contract
```python
async def classify(client, text, ctx) -> ClassifyResult   # ctx: current step, lang, has_lang_init, input_type
# ClassifyResult.as_legacy_dict() adds _tier ("1"|"2"|"3"|"fallback") and _source ("rule:<id>"|"cache"|provider)
```
Decision order (stop at first hit):
```
0. (existing, unchanged) safety triage -> fixed emergency reply, never reaches here
1. Tier 1 rules    ~0 ms   high-precision deterministic match
2. Tier 2 cache    ~2-5 ms normalised-text exact match (phase 2a); semantic (phase 2b)
3. Tier 3 gateway  <=1.2 s task "classify" through the LLM gateway
4. fallback        out_of_scope (existing hard fallback), after 2 misses the flow shows the button menu
```
Every tier's output goes through `validate_nlu_response`. Tier 1/2 never invent entities the text does not contain.

### 5.2 Tier 1: rules
Only patterns where the answer is unambiguous. Each rule has an id, a regex set per language (en/hi/hg/bn), the intent it returns, the entities it extracts, and a corpus of positive and negative examples (tested; a rule ships only at >= 99% precision on the golden set).
Candidate starter set (to be confirmed against `nlu_logs`, not assumed):
- greeting (hi, hello, namaste, ...), thanks, bye
- yes/no confirmations at the confirm steps
- "back"/"menu"/"start over" -> `navigate_back`
- bare cancel/status words, only when the whole message is that word
Precision beats coverage: anything with an entity to resolve (doctor, date, symptom) goes to the cache or LLM unless a rule extracts it with a closed list.
Rules never fire in a step where the same words mean something else (rule table carries `valid_steps`).

### 5.3 Tier 2: cache
Key: `sha256(prompt_version | normalize(text))`, where `normalize` = NFKC, lowercase, strip punctuation/emoji, collapse spaces. No transliteration in phase 2a.
Value: the **raw** model JSON (before `_postprocess_entities`), because that step resolves relative dates ("kal") against today's date and must run at read time, not be cached.
Rules:
- Cache only if `confidence == "high"` and `_had_hallucination == False`.
- Skip the cache (read and write) if the text detector (to be built, see 4.3) finds personal data, or the text contains 6+ digits. Until that detector exists, tier 2 does not ship.
- TTL 24 h; key includes `prompt_version` and `model` so a prompt or model change invalidates itself.
- Redis, key prefix `nlu:v1:`. Memory cost is small (text keys are short); cap with `maxmemory-policy` on a dedicated DB number.
- Phase 2b (semantic): embedding similarity with a high threshold; needs an embedding model and a vector index, so it is only designed after 2a's hit rate is measured. If exact hit rate is already high, 2b may not be needed.

### 5.4 The other four touchpoints
- Phrasing (`generate_step_prompt`): optional polish. Under load shedding or when `TurnBudget.remaining_ms < phrase budget`, skip it and return `None` so the caller uses its template. Never block a reply on it.
- Chat (`generate_conversational_response`): tier 3 only, fallback chain, template reply on failure (exists).
- Disambiguation: already off the hot path; goes through the gateway with its own task config.

### 5.5 Turn budget
One message can trigger classify and then phrasing. They share a `TurnBudget` (default 1500 ms of LLM time per message; HLD gives LLM 1200 ms of the 3000 ms). If classify uses 1100 ms, phrasing gets what is left or is skipped.

### 5.6 Load shedding
Signals: queue lag or LLM p95 above threshold (set from slice 1 measurements). Shedding order: (1) skip phrasing, (2) skip chat polish, (3) route all non-critical text to the button menu. Classification is shed last.

## 6. Failure behaviour (what the patient sees)

| Situation | Behaviour |
|---|---|
| Primary down, fallback up | fallback answers, `fell_back=true`, alert on fallback rate |
| All providers down/breakers open | `out_of_scope` (existing), then button menu after the second miss; no waiting |
| JSON broken | local repair, else next provider |
| Redis cache down | skip tier 2, go to tier 3 (never an error) |
| Config invalid | keep last good config, log + alert |
| Budget exhausted | skip to template/fallback, no further LLM calls this turn |

## 7. Rollout (slices; each independently shippable, flag-gated)

1. **Gateway around the existing calls** (`LLM_GATEWAY_ENABLED`): deadline, breaker, no same-provider retry, per-call metrics. Same providers and prompts. Measure real latency per provider. This alone removes the 20 s worst case.
2. **Golden set + Tier 1 in shadow**: build the golden set from `nlu_logs`; run rules beside the LLM, log agreement, change nothing.
3. **Tier 2 exact cache**: shadow first (count would-be hits and check that cached result equals the live LLM result), then live.
4. **Config + admin override**: Redis-backed config, model/chain selectable without a deploy.
5. **Prompt compression** (separate, measured against the golden set; the 3.5-4k token prompt is the main token and latency cost).
6. **Semantic cache** only if the data says it is needed.

Go/no-go per slice: no regression on the golden set; tier 1 precision >= 99%; cache-vs-live agreement >= 99%; p95 of the classify step (not the whole message) reported before and after.

## 8. Tests
- Gateway: fake provider returning each `ErrorKind`; deadline never exceeded (property test on random latencies); breaker state machine; one test that a 404 `model_not_found` opens the breaker and is not retried per message.
- Router: rule corpus (positive and negative, per language); cache key normalisation; PII text never cached; relative date resolved at read time, not cached.
- Contract: existing `test_nlu_integration.py`, `test_specialty_disambiguation.py`, `test_prompt_isolation.py` pass unchanged with flags off and on.
- Load: replay a day of `nlu_logs` text at 70 msg/s against a fake provider with realistic latency; assert p95 of the classify step.

## 9. Open questions (need an answer before the slice that depends on them)

| # | Question | Needed for |
|---|---|---|
| Q1 | Param 2 (BharatGen): endpoint, auth, model id, India region? Not confirmed anywhere in the repo | slice 1 chain |
| Q2 | Real Groq and Sarvam limits on our accounts (req/min, tokens/min, concurrency) | 4.5 sizing |
| Q3 | (Deferred by D3) where the model-selector admin screen lives and who may change it | slice 4 |
| Q4 | Is Langfuse available self-hosted in India yet, or do we log to our own store first? | 4.6 |
| Q5 | (Answered by D2: PII-free text, 24 h.) Confirm with legal later if the retention period must change | tier 2 |
| Q6 | Prompt compression: allowed to change the classify prompt (needs golden-set sign-off)? | slice 5 |

## 10. Slice 1 as built (code on branch `feature/aquib-llm-gateway-slice1`, not yet merged)

What exists: `app/llm/` (types, deadline, circuit breaker, concurrency limiter, provider adapter, gateway, config) and the wiring in `app/listener/nlu_client.py` and `app/conversation/__init__.py`. Tests: `tests/test_llm_gateway.py` (97 checks, offline) plus all 28 existing offline test files unchanged and passing.

How it differs from, or fills in, this design:

| Topic | As built |
|---|---|
| Switch | `settings.llm_gateway_mode` = `off` (default, original code untouched), `shadow` (original code answers; the gateway runs beside it for classify only and its result is logged, never used; one extra classify call per text message while on) or `on`. Any other value means `off` |
| Providers and chains | Same as today: classify is Groq then Sarvam-105B; chat, phrasing and disambiguation are Groq only. Built from `PRIMARY_NLU` / `FALLBACK_NLU`, so there is one source of truth. Param 2 is not included (Q1) |
| Timeouts | Not the 1200 ms placeholders. Conservative values at or under today's: classify attempt 3 s within a 4.5 s budget; chat 5 s; phrasing 2.5 s; disambiguation 3 s; 6 s for all calls of one message. To be tightened from the shadow-mode measurements |
| Shared deadline | `begin_turn()` at the top of `handle_message` starts one budget per message when mode is `on`; every call in that message draws from it |
| Concurrency caps | 25 (Groq) and 10 (Sarvam) in flight per process; the worker count is not known to the config, so these are safety nets, not tuned numbers |
| Breaker | Per process, in memory. Redis-shared state is not built yet (slice 1b) |
| PII masking, tier router, cache | Not in slice 1 (see 4.3) |
| Logging | One `llm_call` line per call (task, provider, model, attempts with latency and error kind, fallback flag) and one `llm_shadow` line per shadow run (live vs gateway intent, match). Message text is never logged by the gateway |

Switching on: set `LLM_GATEWAY_MODE=shadow` first, read the `llm_call` / `llm_shadow` lines for a few days, then decide on `on` using the measured latencies.
