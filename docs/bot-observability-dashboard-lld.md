# Bot observability dashboard in the CMS: low-level design (v1, read-only)

Board: WHATSAPP-8. Status: **v2 of this design (direct read, section 2). Slice 1 and the first part of slice 2 are written; see section 7.**
Related: `docs/llm-gateway-and-tier-router-lld.md` (call log, section 4.6), `docs/pii-detector-design.md`.

## 1. Goal and scope

Show the health of the WhatsApp bot's LLM calls inside the CMS, so nobody has to read container logs.

**In v1:** a read-only page in the CMS with call volume, latency (p50 / p95 / p99), fallback rate and provider errors, for a chosen time window. Source: the table `dbo.llm_call_log` that the gateway already fills.

**Not in v1:** changing bot config from the CMS (v2, needs the bot to read config at run time), Langfuse or any external tracing tool, alerts, per-user data, message text.

## 2. Decision taken (changed on 23 Dec)

**The CMS API reads `dbo.llm_call_log` directly and works out the numbers itself.** It already opens the bot's own database for the Insights page (`SqlWhatsAppBotStore`, `WhatsAppBotConnection`: the bot's catalog, `WhatsAppBookingDev` on dev and `WhatsAppBookingProd` on prod, on the same server and login). The table holds timings, providers, models and error kinds only (no message text, no phone number), so the CMS gets nothing it could not already read.

```
CMS Web page  ->  CMS API: GET /api/v1/bot-observability/summary?hours=  ->  SELECT TOP n ... FROM dbo.llm_call_log (bot DB)
 (draws)           (permission, 30 s cache, aggregation in C#)               (read only, bounded by time and rows)
```

**Why this replaces the first design.** The first version of this document said the CMS has no access to the bot's database and added a bot endpoint (`GET /internal/obs/summary`) behind a token and a Caddy block. That premise was wrong, and the endpoint needs a Caddy change on both VMs, a secret per environment and a network path. Reading the table directly needs none of those.

**What stays from the first design:** aggregates only, fixed windows (1, 6, 24, 72, 168 hours), admin-only permission, a 3 s p95 target on the page, no config changes from the CMS in v1.

**Slice 1 (bot endpoint, bot PR #20) is merged but stays off.** With no `OBS_INTERNAL_TOKEN` set it answers 404. It is not used by the CMS. Keep it only if something other than the CMS needs these numbers; otherwise remove it in a later clean-up PR.

## 3. What the CMS reads

- One bounded SELECT per request: `TOP (100,000)` newest rows of the last `hours` hours (`created_at >=`), columns `created_at, task, ok, provider, fell_back, total_ms, attempts_json`. Read only. More rows than the cap: the answer says `truncated`.
- If the table does not exist in that database (the bot's schema script has not run there, or the call log was never set up), the answer says `callLogAvailable: false` instead of failing. An empty table gives `rowsInWindow: 0`.
- If the CMS database login cannot read the table (no SELECT right), the page shows "call log cannot be read" (503) with the database's message, and nothing else on the CMS is affected.

## 4. CMS API

- New controller `BotObservabilityController`, `GET /api/v1/bot-observability/summary?hours=24` (1, 6, 24, 72 or 168; anything else is 400). No `env` parameter: the CMS API on dev reads the dev bot's database and on prod the prod bot's.
- Permission `bot-observability.view` (key style of the existing permissions, e.g. `insights.contacts`), seeded by `schema/56_CMSDatabase_Bot_Observability_Permission.sql` in the CMS database repo and granted to the Administrator role only. People sign in again to pick it up.
- `BotObservabilityService`: 30 s in-memory cache per window (a failed read is not cached), pure aggregation (nearest-rank percentiles, error kinds counted from `attempts_json`), tests without a database.
- Response (JSON, camelCase): `windowHours`, `generatedAt`, `callLogAvailable`, `rowsInWindow`, `truncated`, `byTask[]` (`task`, `calls`, `okRate`, `p50Ms`, `p95Ms`, `p99Ms`, `fallbackRate`), `byProvider[]` (`provider`, `callsAsFinal`, `errors` as a map of error kind to count), `hourly[]` (`hour`, `calls`, `p95Ms`, `fallbacks`, `errors`), `target` (`p95Ms: 3000`).
- Failure: the bot's database cannot be read: 503 with a clear message, not a 500.

## 5. CMS Web

- New feature folder `features/botObservability` (same layout as `insights`), route behind `RequirePermission`.
- Page: window selector (1 h, 6 h, 24 h, 3 d, 7 d); cards for calls, ok rate, p95 against the 3 s target, fallback rate; a table per task; a provider error table; an hourly chart. Empty and unreachable states as above.
- Read only. No buttons that change anything.

## 6. Known gaps in v1

- **Shadow agreement is not in the table.** The `llm_shadow` comparison and the Tier 1 shadow line exist only as log lines. v1 therefore shows call health, not "does the gateway agree with the live path". v2 can store the comparison in a second table (counts only, no text).
- The bot's in-memory counters (`dropped`, `failed_rows`) live in the worker process, not in the API container that serves this endpoint, so they are not shown.
- On prod the call log is off today (`PROD_LLM_CALL_LOG` unset) and the table may not exist yet, so the prod page starts empty (or "call log not set up") by design.

## 7. Build plan (each slice is its own dev PR, prod in one batch)

1. Bot: endpoint `/internal/obs/summary` (bot PR #20). Removed again on 24 Dec 2026: the CMS reads the table directly, so the endpoint, its token and its helper were dead code.
2. CMS database: `schema/56_CMSDatabase_Bot_Observability_Permission.sql` and its rollback.
3. CMS API: store, service, controller, tests.
4. CMS Web: page, service, empty and error states, tests.

## 8. Decisions taken

| # | Question | Decision |
|---|---|---|
| 1 | How does the CMS get the numbers? | The CMS API reads `dbo.llm_call_log` directly (section 2). No bot endpoint, token, Caddy block or network path. |
| 2 | Token per environment? | Not needed. |
| 3 | Who gets `bot-observability.view`? | Administrator role only. |
| 4 | Fixed windows or a custom range? | Fixed windows (1 h to 7 d) in v1. |

## 9. Risks and checks

- **The CMS login must be able to SELECT `dbo.llm_call_log`.** It reads other tables of the same database today; the new table may carry different rights. Check on dev first. If it fails, the page shows the 503 message and the fix is a GRANT SELECT on that table for that login (the DBA's call).
- **Schema coupling:** the CMS now depends on the columns of `dbo.llm_call_log`, as it already does for the other bot tables. A change to that table in the bot repo must be checked against `SqlBotCallLogStore` in the CMS API.
- **Load:** one bounded read per window per 30 s, at most 100,000 small rows. The bot's message path is not involved.
- **Prod:** the table is created on prod by the bot's schema script when the prod release goes out. Until `PROD_LLM_CALL_LOG` is set the table stays empty.
