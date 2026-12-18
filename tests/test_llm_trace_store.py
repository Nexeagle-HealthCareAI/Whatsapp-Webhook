"""
app/llm/trace_store.py: saving gateway calls to our own store without ever touching the message path.
Uses a fake writer in place of SQL Server. No network, no real keys.

Run: python3 tests/test_llm_trace_store.py
"""
import asyncio
import json
import os
import sys
from unittest.mock import patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET",
           "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN"):
    os.environ.setdefault(_k, "test")

import httpx

from app.config import settings
from app.llm import trace, trace_store
from app.llm.trace import AttemptTrace, CallTrace
from app.llm.trace_store import SqlTraceSink, to_row
from test_llm_gateway import OK, classify_req, make_gateway  # noqa: E402

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL: {message}")
    else:
        print(f"PASS: {message}")


def event(ms=300, ok=True, provider="groq", fell_back=False, err=None):
    return CallTrace("classify", ok, provider if ok else None, "m1" if ok else None, fell_back, ms,
                     [AttemptTrace("groq", "m1", ms, err, 200 if not err else 500)])


class Collect:
    def __init__(self, fail=False, delay=0.0):
        self.batches, self.fail, self.delay = [], fail, delay

    async def __call__(self, rows):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("sql server is down")
        self.batches.append(list(rows))


def test_row_shape():
    with patch("app.llm.trace_store._origin", return_value="shadow"):
        row = to_row(event(ms=250, fell_back=True), "shadow")
    check(row[:3] == ("shadow", "classify", 1), "row starts with origin, task, ok")
    check(row[3] == "groq" and row[4] == "m1" and row[5] == 1 and row[6] == 250, "row carries provider, model, fell_back, total_ms")
    attempts = json.loads(row[7])
    check(attempts == [{"p": "groq", "ms": 250, "err": None, "status": 200}], "attempts are stored as JSON")
    failed = to_row(event(ok=False, err="timeout"), "on")
    check(failed[2] == 0 and failed[3] is None and failed[4] is None, "a failed call stores no provider or model")
    check(len(row) == 8, "no text or phone column: eight fields only")


def test_writes_in_batches_off_the_call_path():
    async def go():
        w = Collect()
        sink = SqlTraceSink(writer=w, batch_size=3, flush_s=0.05)
        with patch("app.llm.trace_store._origin", return_value="shadow"):
            for i in range(7):
                sink.record(event(ms=100 + i))
        check(w.batches == [], "record() only queues: nothing is written during the call itself")
        await sink.flush()
        await asyncio.sleep(0.2)
        return w, sink

    w, sink = asyncio.run(go())
    flat = [r for b in w.batches for r in b]
    check(len(flat) == 7 and sink.written == 7, "all 7 rows are written")
    check(max(len(b) for b in w.batches) <= 3, "writes are in batches of at most batch_size")
    check([r[6] for r in flat] == list(range(100, 107)), "rows keep their order")


def test_full_queue_drops_and_counts():
    async def go():
        w = Collect(delay=0.3)
        sink = SqlTraceSink(writer=w, max_queue=2, batch_size=1, flush_s=0.01)
        with patch("app.llm.trace_store._origin", return_value="on"):
            for _ in range(6):
                sink.record(event())
        return sink

    sink = asyncio.run(go())
    check(sink.dropped >= 3, f"a full queue drops rows and counts them (dropped={sink.dropped})")


def test_failed_write_never_raises():
    async def go():
        sink = SqlTraceSink(writer=Collect(fail=True), batch_size=2, flush_s=0.01)
        with patch("app.llm.trace_store._origin", return_value="on"):
            for _ in range(4):
                sink.record(event())
            await asyncio.sleep(0.2)
        return sink

    sink = asyncio.run(go())
    check(sink.failed_rows == 4 and sink.written == 0, "failed writes are counted, nothing crashes")


def test_no_event_loop_is_skipped():
    sink = SqlTraceSink(writer=Collect())
    sink.record(event())  # called outside asyncio: must neither raise nor block
    check(sink._queue is None, "outside an event loop nothing is queued")


def test_gateway_call_feeds_the_sink_and_is_not_slowed():
    async def go():
        w = Collect(delay=0.5)               # a slow database
        sink = SqlTraceSink(writer=w, batch_size=10, flush_s=0.01)
        trace.register(sink)
        try:
            gw, _, _, _ = make_gateway([(100, OK())])
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            async with httpx.AsyncClient() as client:
                result = await gw.call(client, classify_req())
            took = loop.time() - t0
            await asyncio.sleep(0.8)
        finally:
            trace.unregister(sink)
        return result, took, w, sink

    with patch("app.llm.trace_store._origin", return_value="shadow"):
        result, took, w, sink = asyncio.run(go())
    check(result.ok, "the gateway call succeeds with a slow store behind it")
    check(took < 0.3, f"a slow database does not slow the call (took {took:.3f}s)")
    check(sink.written == 1 and w.batches[0][0][0] == "shadow", "the call reaches the store once, tagged with the mode")


def test_switch():
    trace_store._enabled = None
    with patch.object(settings, "llm_call_log", False):
        check(trace_store.enable_if_configured() is None, "off by default: nothing registered")
    before = len(trace._sinks)
    with patch.object(settings, "llm_call_log", True):
        s1 = trace_store.enable_if_configured()
        s2 = trace_store.enable_if_configured()
    check(s1 is not None and s1 is s2, "turned on: one sink, created once")
    check(len(trace._sinks) == before + 1, "exactly one sink was registered")
    trace.unregister(s1)
    trace_store._enabled = None


if __name__ == "__main__":
    test_row_shape()
    test_writes_in_batches_off_the_call_path()
    test_full_queue_drops_and_counts()
    test_failed_write_never_raises()
    test_no_event_loop_is_skipped()
    test_gateway_call_feeds_the_sink_and_is_not_slowed()
    test_switch()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM TRACE STORE TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM TRACE STORE TESTS PASSED")
