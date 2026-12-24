"""
app/llm/config_override.py: the Redis override of the gateway config. Fake Redis, fake clocks. No network.

Run: python3 tests/test_llm_config_override.py
"""
import asyncio
import json
import os
import sys

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET",
           "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN"):
    os.environ.setdefault(_k, "test")

from unittest.mock import patch

from app.config import settings
from app.llm import gateway as gateway_mod
from app.llm.config_override import KEY, ConfigOverrideWatcher, apply_override
from app.llm.gateway import LLMGateway
from app.llm.types import ErrorKind, ProviderResponse
from test_llm_gateway import FakeClock, FakeProvider, OK, check, classify_req, failures, make_config


class FakeRedis:
    def __init__(self):
        self.value = None
        self.down = False

    async def get(self, key):
        if self.down:
            raise ConnectionError("redis down")
        assert key == KEY
        return self.value


def rejects(doc, what):
    raw = doc if isinstance(doc, str) else json.dumps(doc)
    try:
        apply_override(make_config(), raw)
    except ValueError:
        check(True, f"rejected: {what}")
        return
    check(False, f"rejected: {what}")


def test_apply_changes_only_what_was_named():
    base = make_config()
    cfg = apply_override(base, json.dumps({
        "tasks": {"classify": {"chain": ["p2"], "attempt_timeout_ms": 700, "task_budget_ms": 900}},
        "breaker": {"open_s": 60, "min_calls": 5},
        "turn_budget_ms": 4000,
        "providers": {"p1": {"max_concurrency": 7}},
    }))
    check(cfg.tasks["classify"].chain == ("p2",), "task chain overridden")
    check(cfg.tasks["classify"].attempt_timeout_ms == 700 and cfg.tasks["classify"].task_budget_ms == 900, "task timeouts overridden")
    check(cfg.tasks["chat"] == base.tasks["chat"], "a task that was not named is untouched")
    check(cfg.breaker.open_s == 60 and cfg.breaker.min_calls == 5 and cfg.breaker.window_s == base.breaker.window_s,
          "breaker: named numbers changed, the rest kept")
    check(cfg.turn_budget_ms == 4000, "turn budget overridden")
    check(cfg.providers["p1"].max_concurrency == 7 and cfg.providers["p2"] == base.providers["p2"], "concurrency overridden for one provider only")
    check(cfg.providers["p1"].endpoint == base.providers["p1"].endpoint and cfg.providers["p1"].model == base.providers["p1"].model,
          "endpoint and model are never touched")
    check(apply_override(base, "{}") == base, "an empty document changes nothing")


def test_rejections():
    rejects("not json", "not JSON")
    rejects("[1]", "not an object")
    rejects({"surprise": 1}, "unknown top-level key")
    rejects({"tasks": {"nope": {"chain": ["p1"]}}}, "unknown task")
    rejects({"tasks": {"classify": {"chain": ["ghost"]}}}, "chain names an unknown provider")
    rejects({"tasks": {"classify": {"chain": []}}}, "empty chain")
    rejects({"tasks": {"classify": {"endpoint": "http://evil"}}}, "endpoint is not overridable")
    rejects({"providers": {"p1": {"endpoint": "http://evil"}}}, "provider endpoint is not overridable")
    rejects({"providers": {"p1": {"api_key_setting": "x"}}}, "provider key setting is not overridable")
    rejects({"providers": {"ghost": {"max_concurrency": 3}}}, "unknown provider")
    rejects({"providers": {"p1": {"max_concurrency": 0}}}, "concurrency below 1")
    rejects({"tasks": {"classify": {"attempt_timeout_ms": 5000, "task_budget_ms": 100}}}, "timeout above the task budget")
    rejects({"tasks": {"classify": {"attempt_timeout_ms": "fast"}}}, "a number given as text")
    rejects({"tasks": {"classify": {"attempt_timeout_ms": True}}}, "a boolean given as a number")
    rejects({"breaker": {"failure_rate": 2}}, "failure rate above 1")
    rejects({"breaker": {"open_s": 100, "max_open_s": 50}}, "max_open_s below open_s")
    rejects({"breaker": {"bogus": 1}}, "unknown breaker key")
    rejects({"turn_budget_ms": 0}, "turn budget of zero")


def make_pair(**kw):
    clock = FakeClock()
    p1, p2 = FakeProvider(clock, kw.get("p1", [])), FakeProvider(clock, kw.get("p2", []))
    redis = FakeRedis()
    gw = LLMGateway(make_config(), providers={"p1": p1, "p2": p2}, clock=clock, override_redis=redis)
    return gw, p1, p2, redis, gw._override


def test_watcher_applies_keeps_and_reverts():
    gw, p1, p2, redis, w = make_pair()
    base = gw.config
    asyncio.run(w.refresh_once())
    check(gw.config is base, "no key in Redis: the file config stays")

    redis.value = json.dumps({"tasks": {"classify": {"chain": ["p2"]}}, "breaker": {"open_s": 90}, "providers": {"p1": {"max_concurrency": 3}}})
    asyncio.run(w.refresh_once())
    check(gw.config.tasks["classify"].chain == ("p2",), "key written: the new chain is live")
    check(all(b.base_open_s == 90 for b in gw.breakers.values()), "breaker numbers pushed into the running breakers")
    check(gw.limiters["p1"].max == 3, "concurrency cap pushed into the running limiter")

    good = gw.config
    redis.value = json.dumps({"tasks": {"classify": {"chain": ["ghost"]}}})
    asyncio.run(w.refresh_once())
    check(gw.config is good and w.errors == 1, "a bad document is rejected and the last good config stays")
    asyncio.run(w.refresh_once())
    check(w.errors == 1, "the same bad document is not parsed and logged again every cycle")

    redis.down = True
    asyncio.run(w.refresh_once())
    check(gw.config is good, "Redis down: the last good config stays")
    redis.down = False

    redis.value = None
    asyncio.run(w.refresh_once())
    check(gw.config is base and gw.limiters["p1"].max == base.providers["p1"].max_concurrency and gw.breakers["p1"].base_open_s == base.breaker.open_s,
          "key deleted: back to the file default, including breaker and limiter")

    redis.value = json.dumps({"turn_budget_ms": 3500}).encode()
    asyncio.run(w.refresh_once())
    check(gw.config.turn_budget_ms == 3500, "a bytes value from Redis is read too")


def test_override_changes_the_next_call():
    gw, p1, p2, redis, w = make_pair(p1=[(50, OK())], p2=[(50, OK())])
    redis.value = json.dumps({"tasks": {"classify": {"chain": ["p2"]}}})
    asyncio.run(w.refresh_once())
    result = asyncio.run(gw.call(None, classify_req()))
    check(result.ok and p1.calls == 0 and p2.calls == 1, "after the override the call goes to the new chain only (p1 never called)")


def test_breaker_state_survives_a_config_change():
    gw, p1, p2, redis, w = make_pair()
    gw.breakers["p1"].trip(120)
    redis.value = json.dumps({"breaker": {"open_s": 45}})
    asyncio.run(w.refresh_once())
    check(gw.breakers["p1"].state == "open", "an open breaker stays open when the config is swapped")


def test_switch():
    with patch.object(settings, "llm_config_override", False):
        check(gateway_mod._override_redis_if_configured() is None, "off by default: no Redis client is used")
    check(LLMGateway(make_config(), providers={"p1": FakeProvider(FakeClock(), []), "p2": FakeProvider(FakeClock(), [])})._override is None,
          "a gateway built without a Redis client has no override watcher")


if __name__ == "__main__":
    test_apply_changes_only_what_was_named()
    test_rejections()
    test_watcher_applies_keeps_and_reverts()
    test_override_changes_the_next_call()
    test_breaker_state_survives_a_config_change()
    test_switch()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM CONFIG OVERRIDE TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM CONFIG OVERRIDE TESTS PASSED")
