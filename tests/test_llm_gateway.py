"""
LLM gateway (app/llm) -- breaker state machine, shared deadline, fallback chain, provider error
mapping (against a real httpx client with a mock transport), and the three modes of
nlu_client.classify_message. No network, no real keys.

Run: python3 tests/test_llm_gateway.py
"""
import asyncio
import os
import random
import sys
from unittest.mock import AsyncMock, patch

import httpx

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
for _k in ("WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN", "WHATSAPP_APP_SECRET",
           "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN"):
    os.environ.setdefault(_k, "test")

from app.listener import nlu_client
from app.config import settings
from app.llm import budget as budget_mod
from app.llm import gateway as gw_mod
from app.llm.breaker import CircuitBreaker
from app.llm.budget import TurnBudget
from app.llm.gateway import LLMGateway, parse_json_object
from app.llm.gateway_config import BreakerConfig, GatewayConfig, ProviderConfig, TaskConfig, default_config, validate
from app.llm.limiter import ConcurrencyLimiter
from app.llm.providers import OpenAICompatProvider
from app.llm.types import ErrorKind, LLMRequest, LLMResult, ProviderResponse

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)
        print(f"FAIL: {message}")
    else:
        print(f"PASS: {message}")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeProvider:
    """Scripted provider: each call takes `latency_ms` of fake time (capped at the timeout it is
    given, which then reports TIMEOUT) and returns the next scripted response."""

    def __init__(self, clock, script, key="k"):
        self.clock = clock
        self.script = list(script)
        self.calls = 0
        self.timeouts_given = []
        self._key = key

    def api_key(self):
        return self._key

    async def post(self, client, request, timeout_s):
        self.calls += 1
        self.timeouts_given.append(timeout_s)
        latency_ms, resp = self.script.pop(0) if self.script else (50, OK())
        if latency_ms > timeout_s * 1000:
            self.clock.advance(timeout_s)
            return ProviderResponse(ErrorKind.TIMEOUT)
        self.clock.advance(latency_ms / 1000)
        return resp


def OK(text='{"intent": "greeting", "entities": {}}'):
    return ProviderResponse(None, 200, text)


def prov_cfg(name, max_concurrency=None):
    return ProviderConfig(name=name, endpoint="https://x/v1", model=f"{name}-model", api_key_setting="x_key",
                          auth_header=None, temperature=0.2, max_tokens=300, extra_body={}, max_concurrency=max_concurrency)


def make_config(**kw):
    return GatewayConfig(
        providers={"p1": prov_cfg("p1", kw.get("cap1")), "p2": prov_cfg("p2")},
        tasks={
            "classify": TaskConfig(("p1", "p2"), attempt_timeout_ms=1000, task_budget_ms=1500),
            "chat": TaskConfig(("p1",), attempt_timeout_ms=1000, task_budget_ms=1000),
        },
        breaker=BreakerConfig(window_s=30, min_calls=3, failure_rate=0.5, open_s=30, max_open_s=300, model_gone_open_s=600),
        turn_budget_ms=kw.get("turn_ms", 6000),
    )


def make_gateway(p1_script, p2_script=(), **kw):
    clock = FakeClock()
    p1, p2 = FakeProvider(clock, p1_script), FakeProvider(clock, p2_script)
    gw = LLMGateway(make_config(**kw), providers={"p1": p1, "p2": p2}, clock=clock)
    return gw, p1, p2, clock


def classify_req():
    return LLMRequest(task="classify", system="s", user="hello", json_mode=True)


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------------------------- breaker
def test_breaker():
    print("\n--- circuit breaker ---")
    clock = FakeClock()
    b = CircuitBreaker(window_s=30, min_calls=4, failure_rate=0.5, open_s=30, max_open_s=100, clock=clock)
    check(b.state == "closed" and b.allow(), "starts closed and allows calls")
    for _ in range(3):
        b.record(False)
    check(b.state == "closed", "3 failures are below min_calls (4): still closed")
    b.record(False)
    check(b.state == "open" and not b.allow(), "4 of 4 failing opens it and it rejects locally")
    clock.advance(29)
    check(not b.allow(), "still open at 29 s")
    clock.advance(2)
    check(b.state == "half_open", "half-open after the wait")
    check(b.allow() and not b.allow(), "half-open lets exactly ONE probe through")
    b.record(False)
    check(b.state == "open", "a failed probe re-opens it")
    clock.advance(31)
    check(b.state == "open", "...for twice as long (60 s), so not yet half-open at 31 s")
    clock.advance(30)
    check(b.allow(), "half-open again after 60 s")
    b.record(True)
    check(b.state == "closed" and b.allow(), "a successful probe closes it")

    # healthy provider is not tripped by a few failures among many successes
    b2 = CircuitBreaker(window_s=30, min_calls=10, failure_rate=0.5, open_s=30, clock=clock)
    for i in range(20):
        b2.record(i % 5 != 0)  # 20% failures
    check(b2.state == "closed", "20% failures stay closed")

    # old outcomes fall out of the window
    b3 = CircuitBreaker(window_s=10, min_calls=3, failure_rate=0.5, open_s=30, clock=clock)
    b3.record(False); b3.record(False)
    clock.advance(11)
    b3.record(False)
    check(b3.state == "closed", "failures older than the window are forgotten")

    b4 = CircuitBreaker(clock=clock)
    b4.trip(600)
    clock.advance(599)
    check(not b4.allow(), "trip(600) holds for 600 s")
    clock.advance(2)
    check(b4.state == "half_open", "...then half-opens")

    b5 = CircuitBreaker(clock=clock)
    b5.trip(1)
    clock.advance(2)
    check(b5.allow(), "probe slot handed out")
    b5.release_probe()
    check(b5.allow(), "released probe slot can be handed out again")


def test_limiter_and_budget():
    print("\n--- limiter and budget ---")
    lim = ConcurrencyLimiter(2)
    check(lim.try_acquire() and lim.try_acquire() and not lim.try_acquire(), "cap of 2 refuses the third")
    lim.release()
    check(lim.try_acquire(), "release frees a slot")
    check(ConcurrencyLimiter(None).try_acquire(), "no cap means always allowed")

    clock = FakeClock()
    bud = TurnBudget(1000, clock)
    check(bud.remaining_ms == 1000, "budget starts full")
    clock.advance(0.4)
    check(bud.remaining_ms == 600, "remaining shrinks with time")
    clock.advance(5)
    check(bud.remaining_ms == 0, "remaining never goes negative")


# ---------------------------------------------------------------------------------------------- json
def test_json_repair():
    print("\n--- json repair ---")
    check(parse_json_object('{"a": 1}') == {"a": 1}, "plain JSON parses")
    check(parse_json_object('```json\n{"a": 1}\n```') == {"a": 1}, "code fence is stripped")
    check(parse_json_object('Sure! {"a": 1} hope that helps') == {"a": 1}, "text around the object is cut away")
    check(parse_json_object("not json") is None, "garbage returns None")
    check(parse_json_object("[1, 2]") is None, "a JSON list is not an object")


# ---------------------------------------------------------------------------------------------- gateway
def test_gateway_chain():
    print("\n--- gateway: chain, breaker, deadline ---")
    gw, p1, p2, _ = make_gateway([(100, OK())])
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p1" and not r.fell_back and p2.calls == 0, "primary answers, fallback untouched")
    check(r.data == {"intent": "greeting", "entities": {}}, "JSON is parsed into result.data")

    gw, p1, p2, _ = make_gateway([(5000, None)], [(100, OK())])
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p2" and r.fell_back, "primary times out, fallback answers, fell_back is set")
    check(abs(p1.timeouts_given[0] - 1.0) < 1e-6, "primary got its own attempt timeout (1 s)")
    check(abs(p2.timeouts_given[0] - 0.5) < 0.01, "fallback got only what was left of the 1.5 s budget (0.5 s)")

    gw, p1, p2, _ = make_gateway([(5000, None)], [(5000, None)])
    r = run(gw.call(None, classify_req()))
    check(not r.ok and r.total_ms <= 1500, f"everything slow: gives up inside the 1.5 s budget (took {r.total_ms} ms)")

    gw, p1, p2, _ = make_gateway([(100, OK("```json\n{\"intent\": \"greeting\"}\n```"))])
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.data == {"intent": "greeting"}, "fenced JSON is repaired locally, no second call")
    check(p1.calls == 1, "exactly one call to the provider")

    gw, p1, p2, _ = make_gateway([(100, OK("I cannot do that"))], [(100, OK())])
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p2" and p1.calls == 1, "unparseable JSON: NO same-provider retry, straight to the next provider")
    check(r.attempts[0].kind == ErrorKind.BAD_JSON, "...and the attempt is recorded as bad_json")

    gw, p1, p2, _ = make_gateway([(100, ProviderResponse(ErrorKind.EMPTY, 200))], [(100, OK())])
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p2", "empty answer moves on to the fallback")

    gw, p1, p2, _ = make_gateway([])
    p1._key = None
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p2" and p1.calls == 0 and r.attempts[0].kind == ErrorKind.NO_KEY, "provider without a key is skipped")

    # text task: no json requirement
    gw, p1, p2, _ = make_gateway([(100, OK("Namaste! Kaise madad karun?"))])
    r = run(gw.call(None, LLMRequest(task="chat", system="s", user="hi")))
    check(r.ok and r.text.startswith("Namaste") and r.data is None, "text task returns text, no JSON parsing")


def test_gateway_breaker_integration():
    print("\n--- gateway: breaker keeps a dead provider out ---")
    gw, p1, p2, clock = make_gateway([(5000, None)] * 20, [(100, OK())] * 20)
    for _ in range(3):
        run(gw.call(None, classify_req()))
    check(p1.calls == 3, "first 3 messages each tried the failing primary")
    r = run(gw.call(None, classify_req()))
    check(p1.calls == 3, "4th message does not call the tripped primary at all")
    check(r.ok and r.provider == "p2" and r.attempts[0].kind == ErrorKind.BREAKER_OPEN, "it goes straight to the fallback")
    check(r.total_ms < 200, f"...in {r.total_ms} ms (no waiting on the dead provider)")

    clock.advance(31)
    gw.providers["p1"].script = [(100, OK())]
    r = run(gw.call(None, classify_req()))
    check(r.provider == "p1", "after the wait the probe goes to the primary and recovers it")

    # retired model: one 404 opens the breaker for 10 minutes, no per-message retry
    gone = ProviderResponse(ErrorKind.MODEL_GONE, 404)
    gw, p1, p2, clock = make_gateway([(50, gone)], [(100, OK())] * 5)
    run(gw.call(None, classify_req()))
    for _ in range(3):
        run(gw.call(None, classify_req()))
    check(p1.calls == 1, "retired model: called once, then skipped for every later message")
    clock.advance(601)
    check(gw.breakers["p1"].state == "half_open", "...and probed again only after 10 minutes")

    # 429 with Retry-After
    limited = ProviderResponse(ErrorKind.RATE_LIMITED, 429, retry_after_s=45)
    gw, p1, p2, clock = make_gateway([(50, limited)], [(100, OK())] * 3)
    run(gw.call(None, classify_req()))
    run(gw.call(None, classify_req()))
    check(p1.calls == 1, "429: provider is left alone")
    clock.advance(46)
    check(gw.breakers["p1"].state == "half_open", "...for exactly the Retry-After time")

    # a client error (our side) never trips the breaker
    bad = ProviderResponse(ErrorKind.CLIENT_4XX, 400)
    gw, p1, p2, _ = make_gateway([(50, bad)] * 10, [(100, OK())] * 10)
    for _ in range(6):
        run(gw.call(None, classify_req()))
    check(gw.breakers["p1"].state == "closed", "4xx responses do not open the breaker")


def test_gateway_concurrency_cap():
    print("\n--- gateway: concurrency cap ---")
    gw, p1, p2, _ = make_gateway([(100, OK())], [(100, OK())], cap1=1)
    gw.limiters["p1"].in_flight = 1  # one call already in flight
    r = run(gw.call(None, classify_req()))
    check(r.ok and r.provider == "p2" and p1.calls == 0, "capped provider is skipped, fallback answers")
    check(gw.limiters["p1"].in_flight == 1, "skipping does not leak a slot")
    check(gw.breakers["p1"].state == "closed", "our own cap says nothing about the provider's health")
    gw, p1, p2, _ = make_gateway([(100, OK())])
    run(gw.call(None, classify_req()))
    check(gw.limiters["p1"].in_flight == 0, "a finished call releases its slot")


def test_turn_budget_shared():
    print("\n--- gateway: one deadline per message ---")
    gw, p1, p2, clock = make_gateway([(100, OK())], turn_ms=6000)
    turn = TurnBudget(1200, clock)
    clock.advance(1.0)  # 1 s of the message's LLM time already used elsewhere
    r = run(gw.call(None, classify_req(), turn=turn))
    check(r.ok and abs(p1.timeouts_given[0] - 0.2) < 0.01, "attempt timeout is capped by what is left of the message's budget (0.2 s)")
    clock.advance(1.0)
    gw.providers["p1"].script = [(100, OK())]
    r = run(gw.call(None, classify_req(), turn=turn))
    check(not r.ok and r.attempts[0].kind == ErrorKind.BUDGET and p1.calls == 1, "no time left: no call is made at all")

    # property: whatever the providers do, a call never outlives its budget
    worst = 0
    rnd = random.Random(7)
    for _ in range(300):
        s1 = [(rnd.choice([10, 300, 900, 1400, 4000, 9000]), rnd.choice([OK(), OK("junk"), ProviderResponse(ErrorKind.SERVER_5XX, 503)])) for _ in range(1)]
        s2 = [(rnd.choice([10, 300, 900, 1400, 4000, 9000]), rnd.choice([OK(), OK("junk"), ProviderResponse(ErrorKind.SERVER_5XX, 503)])) for _ in range(1)]
        g, a, b, _ = make_gateway(s1, s2)
        r = run(g.call(None, classify_req()))
        worst = max(worst, r.total_ms)
    check(worst <= 1500, f"300 random scenarios: slowest call took {worst} ms, never over the 1500 ms budget")


def test_begin_turn():
    print("\n--- begin_turn ---")
    budget_mod._current.set(None)
    with patch.object(settings, "llm_gateway_mode", "off"):
        gw_mod.begin_turn()
    check(budget_mod.current_turn() is None, "mode off: no budget is started")
    with patch.object(settings, "llm_gateway_mode", "shadow"):
        gw_mod.begin_turn()
    check(budget_mod.current_turn() is None, "mode shadow: no budget is started")
    with patch.object(settings, "llm_gateway_mode", "on"):
        gw_mod.begin_turn()
    t = budget_mod.current_turn()
    check(t is not None and t.total_ms == gw_mod.get_gateway().config.turn_budget_ms, "mode on: a budget of turn_budget_ms is started")
    budget_mod._current.set(None)
    with patch.object(settings, "llm_gateway_mode", "ON "), patch.object(settings, "llm_gateway_mode", "banana"):
        check(gw_mod.gateway_mode() == "off", "an unknown mode value is read as off")


# ---------------------------------------------------------------------------------------------- provider
def test_provider_error_mapping():
    print("\n--- provider: real httpx client, mock transport ---")

    def provider(handler, **cfg_over):
        cfg = prov_cfg("grq")
        if cfg_over:
            cfg = ProviderConfig(**{**cfg.__dict__, **cfg_over})
        return OpenAICompatProvider(cfg, key_getter=lambda _: "secret"), httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def go(handler, request=None, **cfg_over):
        p, c = provider(handler, **cfg_over)
        async with c:
            return await p.post(c, request or LLMRequest(task="classify", system="S", user="U"), 1.0)

    seen = {}

    def ok_handler(req):
        import json as _json
        seen["body"] = _json.loads(req.content)
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, json={"choices": [{"message": {"content": "  hi  "}}]})

    r = run(go(ok_handler))
    check(r.kind is None and r.text == "hi", "200 returns the stripped text")
    check(seen["auth"] == "Bearer secret", "default auth is a Bearer header")
    check(seen["body"]["model"] == "grq-model" and seen["body"]["max_tokens"] == 300 and seen["body"]["temperature"] == 0.2,
          "request uses the provider's own model, max_tokens and temperature")
    r = run(go(ok_handler, request=LLMRequest(task="chat", system="S", user="U", max_tokens=150, temperature=0.5)))
    check(seen["body"]["max_tokens"] == 150 and seen["body"]["temperature"] == 0.5, "a request can override max_tokens and temperature (text tasks)")
    run(go(ok_handler, auth_header="api-subscription-key", extra_body={"reasoning_effort": "low"}))
    check(seen["body"]["reasoning_effort"] == "low", "extra_body is merged into the request")

    r = run(go(lambda req: httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})))
    check(r.kind == ErrorKind.EMPTY, "200 with empty content is EMPTY")
    r = run(go(lambda req: httpx.Response(200, json={"unexpected": True})))
    check(r.kind == ErrorKind.EMPTY, "200 with no choices is EMPTY")
    r = run(go(lambda req: httpx.Response(429, headers={"retry-after": "12"})))
    check(r.kind == ErrorKind.RATE_LIMITED and r.retry_after_s == 12.0, "429 is RATE_LIMITED with its Retry-After")
    r = run(go(lambda req: httpx.Response(404, text='{"error": {"code": "model_not_found"}}')))
    check(r.kind == ErrorKind.MODEL_GONE, "404 model_not_found is MODEL_GONE")
    r = run(go(lambda req: httpx.Response(404, text="page not found")))
    check(r.kind == ErrorKind.CLIENT_4XX, "a plain 404 is CLIENT_4XX")
    r = run(go(lambda req: httpx.Response(410)))
    check(r.kind == ErrorKind.MODEL_GONE, "410 is MODEL_GONE")
    r = run(go(lambda req: httpx.Response(503)))
    check(r.kind == ErrorKind.SERVER_5XX, "503 is SERVER_5XX")
    r = run(go(lambda req: httpx.Response(401)))
    check(r.kind == ErrorKind.CLIENT_4XX, "401 is CLIENT_4XX")

    def boom(req):
        raise httpx.ConnectError("refused")

    r = run(go(boom))
    check(r.kind == ErrorKind.NETWORK, "a connection error is NETWORK")

    async def slow_case():
        async def slow(req):
            await asyncio.sleep(2)
            return httpx.Response(200, json={})
        p = OpenAICompatProvider(prov_cfg("grq"), key_getter=lambda _: "secret")
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as c:
            t0 = asyncio.get_event_loop().time()
            res = await p.post(c, LLMRequest(task="classify", system="S", user="U"), 0.2)
            return res, asyncio.get_event_loop().time() - t0

    r, took = run(slow_case())
    check(r.kind == ErrorKind.TIMEOUT and took < 0.6, f"a slow provider is cut off at the deadline (took {took:.2f} s)")

    p = OpenAICompatProvider(prov_cfg("grq"), key_getter=lambda _: None)
    r = run(p.post(None, LLMRequest(task="classify", system="S", user="U"), 1.0))
    check(r.kind == ErrorKind.NO_KEY, "no key configured is NO_KEY, no request made")


def test_config():
    print("\n--- config ---")
    cfg = default_config()
    validate(cfg)
    check(cfg.tasks["classify"].chain == ("primary", "fallback"), "classify chain is primary then fallback (as today)")
    check(cfg.tasks["chat"].chain == ("primary",) and cfg.tasks["phrase"].chain == ("primary",), "text tasks keep primary only (as today)")
    check(cfg.providers["primary"].model == "openai/gpt-oss-120b" and cfg.providers["primary"].extra_body == {"reasoning_effort": "low"},
          "primary provider is built from PRIMARY_NLU")
    check(cfg.providers["fallback"].auth_header == "api-subscription-key", "fallback provider keeps Sarvam's auth header")
    check(all(t.attempt_timeout_ms <= 5000 for t in cfg.tasks.values()), "no attempt timeout is above today's 5 s")
    for bad, why in (
        (GatewayConfig(providers={}, tasks={}), "no providers"),
        (GatewayConfig(providers=cfg.providers, tasks={"x": TaskConfig(("nope",), 1000, 2000)}), "unknown provider"),
        (GatewayConfig(providers=cfg.providers, tasks={"x": TaskConfig(("primary",), 3000, 2000)}), "budget below attempt timeout"),
        (GatewayConfig(providers=cfg.providers, tasks={"x": TaskConfig((), 1000, 2000)}), "empty chain"),
    ):
        try:
            validate(bad)
            check(False, f"validate rejects: {why}")
        except ValueError:
            check(True, f"validate rejects: {why}")


# ---------------------------------------------------------------------------------------------- nlu_client modes
GOOD = {"intent": "greeting", "entities": {}, "confidence": "high", "detected_language": "en", "language_confidence": "high"}


class FakeGateway:
    def __init__(self, result):
        self.result = result
        self.calls = []
        self.config = default_config()

    async def call(self, client, request, turn=None):
        self.calls.append((request, turn))
        return self.result


def test_nlu_client_modes():
    print("\n--- nlu_client.classify_message modes ---")
    live = {**GOOD, "_validated": True, "_had_hallucination": False, "intent": "book_appointment"}

    async def off():
        fake = FakeGateway(LLMResult(ok=True, data=dict(GOOD), model="m"))
        with patch.object(settings, "llm_gateway_mode", "off"), \
             patch.object(gw_mod, "_gateway", fake), \
             patch.object(nlu_client, "_classify_direct", AsyncMock(return_value=live)) as direct:
            out = await nlu_client.classify_message(None, "hi")
        return out, fake, direct

    out, fake, direct = run(off())
    check(out is live and direct.await_count == 1 and not fake.calls, "off: the original path answers and the gateway is never touched")

    async def shadow():
        fake = FakeGateway(LLMResult(ok=True, data=dict(GOOD), model="m", provider="p"))
        with patch.object(settings, "llm_gateway_mode", "shadow"), \
             patch.object(gw_mod, "_gateway", fake), \
             patch.object(nlu_client, "_classify_direct", AsyncMock(return_value=live)):
            out = await nlu_client.classify_message(None, "hi")
            pending = list(nlu_client._shadow_tasks)
            await asyncio.gather(*pending)
        return out, fake

    out, fake = run(shadow())
    check(out is live, "shadow: the patient still gets the original path's answer")
    check(len(fake.calls) == 1 and fake.calls[0][1].total_ms == 60_000, "shadow: the gateway ran once beside it, with its own roomy budget")

    async def shadow_boom():
        class Boom(FakeGateway):
            async def call(self, client, request, turn=None):
                raise RuntimeError("provider exploded")
        with patch.object(settings, "llm_gateway_mode", "shadow"), \
             patch.object(gw_mod, "_gateway", Boom(None)), \
             patch.object(nlu_client, "_classify_direct", AsyncMock(return_value=live)):
            out = await nlu_client.classify_message(None, "hi")
            await asyncio.gather(*list(nlu_client._shadow_tasks))
        return out

    check(run(shadow_boom()) is live, "shadow: a crash inside the shadow run never reaches the patient")

    async def on(result):
        fake = FakeGateway(result)
        with patch.object(settings, "llm_gateway_mode", "on"), patch.object(gw_mod, "_gateway", fake):
            return await nlu_client.classify_message(None, "hi"), fake

    out, fake = run(on(LLMResult(ok=True, data=dict(GOOD), model="m")))
    check(out["intent"] == "greeting" and out["_validated"] is True and fake.calls[0][0].task == "classify" and fake.calls[0][0].json_mode,
          "on: classify goes through the gateway and comes back validated")
    out, _ = run(on(LLMResult(ok=True, data={**GOOD, "intent": "make_me_a_sandwich", "entities": {"x": 1}}, model="m")))
    check(out["intent"] == "out_of_scope" and out["_had_hallucination"] is True, "on: a hallucinated intent is still forced to out_of_scope by the validator")
    out, _ = run(on(LLMResult(ok=True, data={**GOOD, "intent": "book_appointment", "entities": {"datetime": "kal"}}, model="m")))
    check(out["intent"] == "book_appointment" and out["entities"]["datetime"] != "kal", "on: relative dates are still resolved after the call")
    out, _ = run(on(LLMResult(ok=False)))
    check(out == nlu_client._hard_fallback() and out["intent"] == "out_of_scope", "on: gateway failure gives the usual out_of_scope fallback")


def test_text_tasks():
    print("\n--- nlu_client text tasks ---")
    async def text(result, mode="on"):
        fake = FakeGateway(result)
        with patch.object(settings, "llm_gateway_mode", mode), patch.object(gw_mod, "_gateway", fake), \
             patch.object(nlu_client, "_get_api_key", return_value=None):
            out = await nlu_client._query_llm_text(None, "sys", "usr", nlu_client.PRIMARY_NLU, task="phrase")
        return out, fake

    out, fake = run(text(LLMResult(ok=True, text="  Aap kahan rehte hain?  ")))
    req = fake.calls[0][0]
    check(out == "Aap kahan rehte hain?" and req.task == "phrase" and req.max_tokens == 150 and req.temperature == 0.5,
          "on: text task goes through the gateway with the old 150 tokens / 0.5 temperature")
    out, _ = run(text(LLMResult(ok=False)))
    check(out is None, "on: gateway failure returns None so the caller uses its template")
    out, fake = run(text(LLMResult(ok=True, text="x"), mode="off"))
    check(out is None and not fake.calls, "off: the original path is used (no key in this test, so None) and the gateway is not touched")


if __name__ == "__main__":
    test_breaker()
    test_limiter_and_budget()
    test_json_repair()
    test_gateway_chain()
    test_gateway_breaker_integration()
    test_gateway_concurrency_cap()
    test_turn_budget_shared()
    test_begin_turn()
    test_provider_error_mapping()
    test_config()
    test_nlu_client_modes()
    test_text_tasks()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM GATEWAY TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM GATEWAY TESTS PASSED")
