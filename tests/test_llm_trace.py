"""
LLM gateway observability (app/llm/trace.py): the llm_call log line, the metrics, custom sinks,
and that a broken sink never breaks a call. No network, no real keys.

Run: python3 tests/test_llm_trace.py
"""
import asyncio
import json
import logging
import os
import sys

import httpx

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET",
           "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN"):
    os.environ.setdefault(_k, "test")

from app.llm import trace
from app.llm.types import ErrorKind, ProviderResponse
from test_llm_gateway import OK, classify_req, make_gateway  # noqa: E402  (reuse the scripted providers)

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL: {message}")
    else:
        print(f"PASS: {message}")


class ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def run_call(gw):
    async def go():
        async with httpx.AsyncClient() as client:
            return await gw.call(client, classify_req())
    return asyncio.run(go())


def test_log_line_and_metrics():
    trace.metrics.reset()
    handler = ListHandler()
    log = logging.getLogger("llm_gateway")
    log.setLevel(logging.INFO)
    log.addHandler(handler)
    try:
        gw, _, _, _ = make_gateway([(100, ProviderResponse(ErrorKind.SERVER_5XX, 503))], [(300, OK())])
        result = run_call(gw)
    finally:
        log.removeHandler(handler)

    check(result.ok and result.fell_back, "the call fell back to p2 and answered")
    lines = [l for l in handler.lines if l.startswith("llm_call ")]
    check(len(lines) == 1, "one llm_call line per call")
    body = json.loads(lines[0][len("llm_call "):])
    check(set(body) == {"task", "ok", "provider", "model", "fell_back", "total_ms", "attempts"}, "log line keeps the same fields as before")
    check(body["provider"] == "p2" and body["fell_back"] is True, "log line names the answering provider and the fallback")
    check([a["err"] for a in body["attempts"]] == ["server_5xx", None], "log line lists each attempt with its error kind")
    check("hello" not in lines[0], "message text is not in the log line")

    snap = trace.metrics.snapshot()
    check(snap["llm_call_total"] == {"classify|p1|server_5xx": 1, "classify|p2|ok": 1}, "call counter has one entry per attempt")
    check(snap["llm_fallback_total"] == {"classify": 1}, "fallback counter went up")
    check(snap["llm_failed_total"] == {}, "no failed call when a provider answered")
    h = snap["llm_latency_ms"]["classify|p2"]
    # the fake clock's float seconds can read 299 ms, so the sum is checked within 1 ms
    check(h["count"] == 1 and abs(h["sum_ms"] - 300) <= 1 and h["buckets_le_ms"]["500"] == 1, "300 ms answer lands in the 500 ms bucket")
    check("classify|p1" not in snap["llm_latency_ms"], "a failed attempt is not in the latency histogram")


def test_failed_call_counted():
    trace.metrics.reset()
    bad = ProviderResponse(ErrorKind.SERVER_5XX, 500)
    gw, _, _, _ = make_gateway([(50, bad)], [(50, bad)])
    result = run_call(gw)
    snap = trace.metrics.snapshot()
    check(not result.ok, "both providers failed")
    check(snap["llm_failed_total"] == {"classify": 1}, "failed call counter went up")
    check(snap["llm_fallback_total"] == {}, "a failed call is not counted as a fallback")


def test_latency_overflow_bucket():
    sink = trace.MetricsSink()
    sink.record(trace.CallTrace("chat", True, "p1", "m", False, 9000, [trace.AttemptTrace("p1", "m", 9000, None)]))
    snap = sink.snapshot()
    check(snap["llm_latency_ms"]["chat|p1"]["buckets_le_ms"]["+Inf"] == 1, "a call slower than the last bound goes to +Inf")


def test_custom_sink_and_broken_sink():
    trace.metrics.reset()
    seen = []

    class Collect:
        def record(self, event):
            seen.append(event)

    class Boom:
        def record(self, event):
            raise RuntimeError("sink is down")

    collect, boom = Collect(), Boom()
    trace.register(boom)
    trace.register(collect)
    trace.register(collect)  # twice: still one
    try:
        gw, _, _, _ = make_gateway([(100, OK())])
        result = run_call(gw)
    finally:
        trace.unregister(boom)
        trace.unregister(collect)

    check(result.ok, "a sink that raises does not break the call")
    check(len(seen) == 1 and seen[0].provider == "p1" and abs(seen[0].total_ms - 100) <= 1, "a custom sink receives the event once")
    check(trace.metrics.snapshot()["llm_call_total"] == {"classify|p1|ok": 1}, "the metrics sink still ran after the broken one")
    check(collect not in trace._sinks and boom not in trace._sinks, "unregister removes a sink")


if __name__ == "__main__":
    test_log_line_and_metrics()
    test_failed_call_counted()
    test_latency_overflow_bucket()
    test_custom_sink_and_broken_sink()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM TRACE TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM TRACE TESTS PASSED")
