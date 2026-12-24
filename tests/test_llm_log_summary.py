"""
scripts/llm_log_summary.py: parsing real-looking log lines and the numbers it reports. No network.

Run: python3 tests/test_llm_log_summary.py
"""
import json
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
import llm_log_summary as ls  # noqa: E402

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL: {message}")
    else:
        print(f"PASS: {message}")


def call(total_ms, attempts, ok=True, fell_back=False, task="classify", provider="groq"):
    return "2026-12-18 10:00:00 INFO:llm_gateway:llm_call " + json.dumps({
        "task": task, "ok": ok, "provider": provider if ok else None, "model": "m", "fell_back": fell_back,
        "total_ms": total_ms, "attempts": [{"p": p, "ms": ms, "err": err, "status": 200 if not err else 500} for p, ms, err in attempts]})


def shadow(live, sh, ms=400, ok=True):
    return "INFO:app.listener.nlu_client:llm_shadow " + json.dumps({
        "ok": ok, "live_intent": live, "shadow_intent": sh if ok else None, "match": ok and live == sh,
        "provider": "groq", "total_ms": ms, "fell_back": False})


def test_percentile():
    check(ls.percentile([], 95) is None, "empty list has no percentile")
    check(ls.percentile([5], 95) == 5, "one value is every percentile")
    check(ls.percentile(list(range(1, 101)), 95) == 95, "nearest-rank p95 of 1..100 is 95")
    check(ls.percentile([30, 10, 20], 50) == 20, "unsorted input is sorted first")


def test_parse_ignores_noise():
    lines = [
        "uvicorn started",
        call(300, [("groq", 300, None)]),
        "INFO:llm_gateway:llm_call {not json",
        shadow("greeting", "greeting"),
        "some other line with llm_call in the middle but no brace",
    ]
    calls, shadows, bad = ls.parse_lines(lines)
    check(len(calls) == 1 and len(shadows) == 1, "one call and one shadow line found among noise")
    check(bad == 1, "a marked line with broken JSON is counted, not fatal")


def test_summary_numbers():
    lines = [call(100 * i, [("groq", 100 * i, None)]) for i in range(1, 11)]          # 100..1000 ms, all ok
    lines += [call(1500, [("groq", 1000, "timeout"), ("sarvam", 500, None)], fell_back=True, provider="sarvam")]
    lines += [call(2000, [("groq", 1000, "server_5xx"), ("sarvam", 1000, "timeout")], ok=False)]
    lines += [call(900, [("groq", 900, None)], task="chat")]
    calls, shadows, bad = ls.parse_lines(lines)
    s = ls.summarise(calls, shadows, bad)

    t = s["tasks"]["classify"]
    check(t["calls"] == 12 and t["ok_pct"] == 91.7, "classify: 12 calls, 11 answered")
    check(t["fell_back_pct"] == 8.3, "classify: one call of 12 fell back")
    check(t["total_ms"]["max"] == 2000 and t["total_ms"]["p50"] == 600, "classify total_ms p50 and max")
    check(s["tasks"]["chat"]["calls"] == 1, "tasks are counted separately")

    g = s["providers"]["groq"]
    check(g["attempts"] == 13 and g["errors"] == {"timeout": 1, "server_5xx": 1}, "groq: attempts and error kinds")
    check(g["answered_ms"]["max"] == 1000, "latency covers answered attempts only (failed attempts excluded)")
    check(s["providers"]["sarvam"]["errors"] == {"timeout": 1}, "sarvam: its own timeout")
    check(any("classify: only 91.7%" in f for f in s["flags"]), "a task under 99% answered is flagged")
    check(not any("p95" in f for f in s["flags"]), "p95 of 2000 ms is under the 3 s target, so not flagged")


def test_flags():
    slow = [call(3500, [("groq", 3500, None)]) for _ in range(20)]
    s = ls.summarise(*ls.parse_lines(slow)[:2])
    check(any("over the 3000 ms target" in f for f in s["flags"]), "p95 over 3 s is flagged")

    cfg = [call(10, [("groq", 0, "no_key"), ("sarvam", 10, None)], fell_back=True, provider="sarvam")]
    s = ls.summarise(*ls.parse_lines(cfg)[:2])
    check(any("no_key" in f and "configuration" in f for f in s["flags"]), "a missing key is called a configuration problem")

    timeouts = [call(1000, [("groq", 1000, "timeout" if i < 3 else None)]) for i in range(30)]
    s = ls.summarise(*ls.parse_lines(timeouts)[:2])
    check(any("time out" in f for f in s["flags"]), "10% timeouts on a provider is flagged")


def test_shadow():
    lines = [shadow("greeting", "greeting")] * 8 + [shadow("book", "greeting"), shadow("book", "greeting"), shadow("x", None, ok=False)]
    s = ls.summarise(*ls.parse_lines(lines)[:2])["shadow"]
    check(s["count"] == 11 and s["gateway_failed"] == 1, "shadow: 11 compared, 1 with no gateway answer")
    check(s["match_pct"] == 80.0, "shadow: agreement is measured on the answered ones (8 of 10)")
    check(s["top_mismatches"] == {"book -> greeting": 2}, "shadow: mismatches are grouped by intent pair")
    full = ls.summarise(*ls.parse_lines(lines)[:2])
    check(any("agree with the live path" in f for f in full["flags"]), "low agreement is flagged")


def test_render_and_main(tmp=None):
    lines = [call(300, [("groq", 300, None)]), shadow("greeting", "greeting")]
    text = ls.render(ls.summarise(*ls.parse_lines(lines)[:2]))
    check("Per task" in text and "Per provider" in text and "Shadow: 1 compared" in text, "text report has all sections")
    check("hello" not in text, "no message text can appear (none is in the logs)")
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".log", delete=False) as fh:
        fh.write("nothing useful here\n")
    try:
        check(ls.main([fh.name]) == 1, "a file with no gateway lines exits 1 with a hint")
    finally:
        os.unlink(fh.name)


if __name__ == "__main__":
    test_percentile()
    test_parse_ignores_noise()
    test_summary_numbers()
    test_flags()
    test_shadow()
    test_render_and_main()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM LOG SUMMARY TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM LOG SUMMARY TESTS PASSED")
