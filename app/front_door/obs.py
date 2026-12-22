"""
GET /internal/obs/summary: aggregate numbers about the LLM gateway's calls, for the CMS dashboard
(docs/bot-observability-dashboard-lld.md). Read only, aggregates only.

Off by default: with no OBS_INTERNAL_TOKEN set it answers 404, as if the route did not exist. The Caddy in front of the
bot must also block /internal/* from the internet (the CMS API calls it on the same VM at 127.0.0.1:8001).
"""
import hmac
import logging
import time
from datetime import datetime, timezone

from fastapi import APIRouter, Header, HTTPException

from app.config import settings
from app.llm.obs_summary import WINDOWS_HOURS, build_summary

logger = logging.getLogger("webhook.obs")
router = APIRouter()

MAX_ROWS = 100_000          # one request never reads more than this many rows
MIN_SECONDS_BETWEEN = 1.0   # the CMS caches for 30 s; this only stops a loop or a script from hammering the table
_last_served = 0.0


def _calls_are_saved() -> bool:
    return bool(settings.llm_call_log) and settings.llm_gateway_mode in ("shadow", "on")


@router.get("/internal/obs/summary")
async def obs_summary(hours: int = 24, x_internal_token: str | None = Header(default=None)):
    global _last_served
    expected = settings.obs_internal_token
    if not expected:
        raise HTTPException(status_code=404)
    if not x_internal_token or not hmac.compare_digest(x_internal_token.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid token")
    if hours not in WINDOWS_HOURS:
        raise HTTPException(status_code=400, detail=f"hours must be one of {list(WINDOWS_HOURS)}")
    now_s = time.monotonic()
    if now_s - _last_served < MIN_SECONDS_BETWEEN:
        raise HTTPException(status_code=429, detail="Too many requests", headers={"Retry-After": "1"})
    _last_served = now_s

    from app.db.llm_call_log import fetch_recent_calls
    try:
        rows = await fetch_recent_calls(hours, MAX_ROWS + 1)
    except Exception:  # noqa: BLE001 - the CMS shows "unreachable"; the detail stays in our log
        logger.exception("obs summary: reading dbo.llm_call_log failed")
        raise HTTPException(status_code=503, detail="call log unavailable")
    truncated = len(rows) > MAX_ROWS
    return build_summary(rows[:MAX_ROWS], hours, datetime.now(timezone.utc).replace(tzinfo=None), _calls_are_saved(), truncated)
