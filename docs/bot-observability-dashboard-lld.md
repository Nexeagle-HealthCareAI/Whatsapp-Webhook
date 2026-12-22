# Bot observability dashboard in the CMS: low-level design (v1, read-only)

Board: WHATSAPP-8. Status: **design for sign-off, no code written.**
Related: `docs/llm-gateway-and-tier-router-lld.md` (call log, section 4.6), `docs/pii-detector-design.md`.

## 1. Goal and scope

Show the health of the WhatsApp bot's LLM calls inside the CMS, so nobody has to read container logs.

**In v1:** a read-only page in the CMS with call volume, latency (p50 / p95 / p99), fallback rate and provider errors, for a chosen time window. Source: the table `dbo.llm_call_log` that the gateway already fills.

**Not in v1:** changing bot config from the CMS (v2, needs the bot to read config at run time), Langfuse or any external tracing tool, alerts, per-user data, message text.

## 2. Decision taken

The CMS does **not** read the bot's database. The bot exposes one small internal endpoint that returns **aggregates only**; the CMS API calls it and the CMS Web page draws it. Reason: the CMS gets no database access to the bot, no raw rows ever leave the bot, and the table can change without touching the CMS.

```
CMS Web page  ->  CMS API  ->  bot: GET /internal/obs/summary  ->  SELECT aggregates FROM dbo.llm_call_log
 (draws)          (permission,     (X-Internal-Token,                (read only, bounded window)
                   one call,        aggregates only)
                   30 s cache)
```

## 3. Bot endpoint

`GET /internal/obs/summary?hours=24` served by the FastAPI container, next to `hms_events` (same internal-token pattern).

- **Auth:** header `X-Internal-Token`, compared in constant time against a new secret `OBS_INTERNAL_TOKEN` (env only, never in code or logs). Missing or wrong token: 401. If the secret is not set, the endpoint answers 404, so it is off by default.
- **Window:** `hours` is one of 1, 6, 24, 72, 168; anything else is 400 (a value that is not a number is 422, FastAPI's own check). One request reads at most 100,000 rows; if there are more, `truncated` is `true`. The query always has a `created_at >=` bound and returns aggregates only, never rows.
- **Response (JSON):**
  - `window_hours`, `generated_at`, `call_log_enabled`, `rows_in_window`, `truncated`
  - `by_task[]`: `task`, `calls`, `ok_rate`, `p50_ms`, `p95_ms`, `p99_ms`, `fallback_rate`
  - `by_provider[]`: `provider`, `calls_as_final`, and `errors`, a map of every error kind seen to its count (timeout, rate_limited, no_key, client_4xx, model_gone, breaker_open, and so on), read from `attempts_json`
  - `hourly[]`: `hour`, `calls`, `p95_ms`, `fallbacks`, `errors`
  - `target`: `{ "p95_ms": 3000 }` from the design target, so the page can mark a miss
- **Privacy:** the table holds timings, providers, models and error kinds only (no message text, no phone number), and the endpoint returns counts and percentiles, so the response holds no personal data.
- **Cost:** one bounded read per request; the CMS caches 30 s; the bot also refuses more than 1 request per second (429).
- **Empty state:** if the call log is off or empty, `call_log_enabled=false` or `rows_in_window=0`, and the page says so instead of showing zeros.

## 4. CMS API

- New controller `BotObservabilityController`, `GET /api/v1/bot-observability/summary?env=dev|prod&hours=24`.
- Permission `BotObservability.View` (new row in the CMS permission seed, given to the admin role only at first).
- Calls the bot locally on the same VM (section 9) with a 5 s timeout, no retry; the bot's URL and token per environment come from CMS API configuration (secrets, never to the browser). CMS dev calls bot dev, CMS prod calls bot prod; `env` is not a free choice for a user who lacks access to it.
- Failure: bot unreachable, 401 or timeout becomes a clear `bot_unreachable` answer, not a 500.

## 5. CMS Web

- New feature folder `features/botObservability` (same layout as `insights`), route behind `RequirePermission`.
- Page: window selector (1 h, 6 h, 24 h, 3 d, 7 d); cards for calls, ok rate, p95 against the 3 s target, fallback rate; a table per task; a provider error table; an hourly chart. Empty and unreachable states as above.
- Read only. No buttons that change anything.

## 6. Known gaps in v1

- **Shadow agreement is not in the table.** The `llm_shadow` comparison and the Tier 1 shadow line exist only as log lines. v1 therefore shows call health, not "does the gateway agree with the live path". v2 can store the comparison in a second table (counts only, no text).
- The bot's in-memory counters (`dropped`, `failed_rows`) live in the worker process, not in the API container that serves this endpoint, so they are not shown.
- On prod the call log is off today (`PROD_LLM_CALL_LOG` unset), so the prod page starts empty by design.

## 7. Build plan (each slice is its own dev PR, prod in one batch)

1. Bot: endpoint, token check, SQL aggregates, tests (no DB needed: the aggregation is pure functions over rows).
2. CMS API: controller, permission seed in the CMS database repo, tests.
3. CMS Web: page, service, empty and error states, tests.

## 8. Decisions taken

| # | Question | Decision |
|---|---|---|
| 1 | How does the CMS API reach the bot? | Locally, on the same VM. See section 9. |
| 2 | One shared `OBS_INTERNAL_TOKEN` or one per environment? | One per environment. |
| 3 | Who gets `BotObservability.View`? | Admin role only. |
| 4 | Fixed windows or a custom date range? | Fixed windows (1 h to 7 d) in v1. |

## 9. Network path

**Facts (from the deploy files, not assumed):**

- Dev: bot and CMS API both run on the dev VM. Prod: both run on the prod app VM.
- The bot's FastAPI container listens on `127.0.0.1:8001` only.
- The CMS API container runs with `--network host` on both VMs, so `http://127.0.0.1:8001` from the CMS API reaches the bot. No Docker network or `host.docker.internal` is needed.
- The shared Caddy on each VM proxies **every path** of the bot's public host (`whatsapp-dev-api` / `whatsapp-prod-api`) to `127.0.0.1:8001`. A new `/internal/obs/summary` would therefore be reachable from the internet unless Caddy blocks it. The bot has no other route under `/internal/`, so blocking that prefix breaks nothing (its routes are `/webhook`, `/events/token-called`, `/c`, `/d`, `/rx`, `/rxv`, `/doc`, `/h`, `/start`, `/health`).

**Decision:**

- The CMS API calls the bot at `http://127.0.0.1:8001/internal/obs/summary`. The base URL and token are CMS API configuration per environment.
- Caddy on each VM blocks `/internal/*` on the bot's public host. This is done by the infra owner; the Caddy config is not in this repo.
- **Order matters:** the Caddy block goes live **before** the bot endpoint is deployed. The endpoint's own safety net stays: no `OBS_INTERNAL_TOKEN` set means 404.

**Acceptance checks (part of slice 1):**

1. From outside, `GET https://whatsapp-<env>-api.nexeagle.com/internal/obs/summary` answers 403 or 404.
2. From the VM, `GET http://127.0.0.1:8001/internal/obs/summary` without a token answers 401, and with the right token answers 200.
3. The existing routes still answer as before (`/health`, `/webhook` verification).

**Residual risks:** the token is the only protection on the local path (a process on the same VM could call it); keep it per environment and rotate it if it leaks. A Caddy reload mistake could affect the other subdomains served by the same Caddy, so the infra owner should test the config before reloading.
