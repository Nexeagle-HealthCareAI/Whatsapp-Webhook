"""
GET /internal/obs/summary and app/llm/obs_summary.py: the numbers the CMS dashboard shows, and who may ask.
A fake in place of SQL Server. No network, no real keys.

Run: python3 tests/test_obs_summary.py
"""
import json
import os
import sys
from datetime import datetime
from unittest.mock import AsyncMock, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET",
           "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN"):
    os.environ.setdefault(_k, "test")

import types

# Stub the two packages the app imports at start-up but this test never uses (same approach as test_booking_confirm.py),
# so the test runs without a SQL Server driver or a Redis client installed.
for _name in ("aioodbc", "redis", "redis.asyncio"):
    if _name not in sys.modules:
        try:
            __import__(_name)
        except ImportError:
            _m = types.ModuleType(_name)
            _m.Pool = object
            _m.Redis = object
            _m.from_url = lambda *a, **k: None
            sys.modules[_name] = _m
if hasattr(sys.modules["redis"], "asyncio") is False:
    sys.modules["redis"].asyncio = sys.modules["redis.asyncio"]

from fastapi.testclient import TestClient

from app.config import settings
from app.front_door import obs
from app.llm.obs_summary import build_summary, percentile

failures = []
NOW = datetime(2026, 12, 22, 12, 0, 0)


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL: {message}")
    else:
        print(f"PASS: {message}")


def row(minute_offset=0, task="classify", ok=True, provider="groq", fell_back=False, ms=300, attempts=None):
    created = datetime(2026, 12, 22, 10, 30).replace(minute=30) if minute_offset == 0 else datetime(2026, 12, 22, 11, minute_offset)
    if attempts is None:
        attempts = [{"p": provider, "ms": ms, "err": None, "status": 200}] if provider else []
    return (created, task, 1 if ok else 0, provider if ok else None, 1 if fell_back else 0, ms, json.dumps(attempts))


def test_percentile():
    check(percentile([], 95) is None, "percentile of nothing is None")
    check(percentile([100, 200, 300, 400], 50) == 200, "p50 of four values is the second (nearest rank)")
    check(percentile(list(range(1, 101)), 95) == 95, "p95 of 1..100 is 95")


def test_summary_numbers():
    rows = [row(ms=100), row(ms=200), row(ms=300), row(ms=4000, ok=False, provider="groq",
            attempts=[{"p": "groq", "ms": 4000, "err": "timeout", "status": None},
                      {"p": "sarvam", "ms": 10, "err": "no_key", "status": None}]),
            row(task="phrase", ms=500, fell_back=True, provider="sarvam")]
    s = build_summary(rows, 24, NOW, True)
    check(s["window_hours"] == 24 and s["rows_in_window"] == 5 and s["call_log_enabled"] is True, "window, row count and flag are reported")
    check(s["generated_at"] == "2026-12-22T12:00:00Z" and s["target"] == {"p95_ms": 3000}, "timestamp and the 3 s target are reported")
    c = next(t for t in s["by_task"] if t["task"] == "classify")
    check(c["calls"] == 4 and c["ok_rate"] == 0.75 and c["p50_ms"] == 200 and c["p95_ms"] == 4000, "classify: calls, ok rate and percentiles")
    p = next(t for t in s["by_task"] if t["task"] == "phrase")
    check(p["fallback_rate"] == 1.0 and p["calls"] == 1, "phrase: fallback rate")
    groq = next(x for x in s["by_provider"] if x["provider"] == "groq")
    sarvam = next(x for x in s["by_provider"] if x["provider"] == "sarvam")
    check(groq["calls_as_final"] == 3 and groq["errors"] == {"timeout": 1}, "groq: answered 3 times, 1 timeout")
    check(sarvam["calls_as_final"] == 1 and sarvam["errors"] == {"no_key": 1}, "sarvam: answered once, 1 no_key")
    check(sum(h["calls"] for h in s["hourly"]) == 5 and sum(h["errors"] for h in s["hourly"]) == 1, "hourly buckets add up to the rows and errors")
    check(all(h["hour"].endswith(":00:00Z") for h in s["hourly"]), "hourly keys are whole hours")


def test_empty_and_odd_rows():
    s = build_summary([], 1, NOW, False)
    check(s["rows_in_window"] == 0 and s["by_task"] == [] and s["by_provider"] == [] and s["hourly"] == [], "empty window gives empty lists, no zeros invented")
    s = build_summary([row(attempts=None), (NOW, "classify", 1, "groq", 0, 5, "not json"), (NOW, "classify", 1, "groq", 0, 5, None)], 1, NOW, True)
    check(s["rows_in_window"] == 3, "broken attempts_json does not break the summary")
    check(build_summary([row()], 1, NOW, True, truncated=True)["truncated"] is True, "truncated flag is passed on")


def _client():
    from fastapi import FastAPI
    app = FastAPI()
    app.include_router(obs.router)
    return TestClient(app)


def test_route():
    rows = [row(ms=120)]
    fetch = AsyncMock(return_value=rows)
    with patch("app.db.llm_call_log.fetch_recent_calls", fetch):
        c = _client()
        with patch.object(settings, "obs_internal_token", ""):
            check(c.get("/internal/obs/summary", headers={"X-Internal-Token": "x"}).status_code == 404, "no secret set: 404 (off)")
        with patch.object(settings, "obs_internal_token", "s3cret"), patch.object(settings, "llm_call_log", True), \
                patch.object(settings, "llm_gateway_mode", "shadow"):
            obs._last_served = 0.0
            check(c.get("/internal/obs/summary").status_code == 401, "no token: 401")
            check(c.get("/internal/obs/summary", headers={"X-Internal-Token": "wrong"}).status_code == 401, "wrong token: 401")
            check(fetch.await_count == 0, "a rejected call never reads the table")
            check(c.get("/internal/obs/summary?hours=5", headers={"X-Internal-Token": "s3cret"}).status_code == 400, "hours outside the list: 400")
            obs._last_served = 0.0
            r = c.get("/internal/obs/summary?hours=24", headers={"X-Internal-Token": "s3cret"})
            check(r.status_code == 200 and r.json()["rows_in_window"] == 1 and r.json()["call_log_enabled"] is True, "right token: 200 with the summary")
            check(fetch.await_args.args == (24, obs.MAX_ROWS + 1), "the read is bounded by hours and by row count")
            r2 = c.get("/internal/obs/summary?hours=24", headers={"X-Internal-Token": "s3cret"})
            check(r2.status_code == 429 and r2.headers.get("retry-after") == "1", "a second call within a second: 429 with Retry-After")
            obs._last_served = 0.0
        with patch.object(settings, "obs_internal_token", "s3cret"), patch.object(settings, "llm_call_log", False):
            r = c.get("/internal/obs/summary", headers={"X-Internal-Token": "s3cret"})
            check(r.status_code == 200 and r.json()["call_log_enabled"] is False, "call log off: the summary says so")
            obs._last_served = 0.0
    with patch("app.db.llm_call_log.fetch_recent_calls", AsyncMock(side_effect=RuntimeError("db down"))), \
            patch.object(settings, "obs_internal_token", "s3cret"):
        r = _client().get("/internal/obs/summary", headers={"X-Internal-Token": "s3cret"})
        check(r.status_code == 503 and "db down" not in r.text, "database failure: 503 without the error detail")
        obs._last_served = 0.0
    big = [row()] * (obs.MAX_ROWS + 1)
    with patch("app.db.llm_call_log.fetch_recent_calls", AsyncMock(return_value=big)), patch.object(settings, "obs_internal_token", "s3cret"):
        r = _client().get("/internal/obs/summary", headers={"X-Internal-Token": "s3cret"})
        check(r.json()["truncated"] is True and r.json()["rows_in_window"] == obs.MAX_ROWS, "more rows than the cap: truncated, capped")
        obs._last_served = 0.0


def test_route_is_mounted():
    """On the real app: a mounted route answers 401 without a token (an unmounted one would answer 404)."""
    from app.main import app
    with patch.object(settings, "obs_internal_token", "s3cret"):
        r = TestClient(app).get("/internal/obs/summary")
    check(r.status_code == 401, "the route is part of the real app (401 without a token, not 404)")


if __name__ == "__main__":
    test_percentile()
    test_summary_numbers()
    test_empty_and_odd_rows()
    test_route()
    test_route_is_mounted()
    print()
    if failures:
        print(f"{len(failures)} FAILED")
        sys.exit(1)
    print("ALL PASSED")
