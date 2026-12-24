"""
app/llm/breaker_shared.py: circuit-breaker open windows shared between worker processes through Redis.
Uses a fake in-memory Redis and fake clocks. No network, no real keys.

Run: python3 tests/test_llm_breaker_shared.py
"""
import asyncio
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
from app.llm.breaker import CircuitBreaker
from app.llm.breaker_shared import KEY_PREFIX, SharedBreakerState
from app.llm.gateway import LLMGateway
from app.llm.types import ErrorKind, ProviderResponse
from test_llm_gateway import FakeClock, FakeProvider, OK, check, classify_req, failures, make_config

WALL0 = 1_700_000_000.0


class FakeRedis:
    """Just the calls SharedBreakerState makes. Keys expire against the same fake wall clock."""

    def __init__(self, wall):
        self.wall = wall
        self.data = {}          # key -> (value, expires_at wall time)
        self.down = False

    def _alive(self, key):
        item = self.data.get(key)
        if item is None or item[1] <= self.wall():
            self.data.pop(key, None)
            return None
        return item[0]

    async def get(self, key):
        if self.down:
            raise ConnectionError("redis down")
        return self._alive(key)

    async def mget(self, keys):
        if self.down:
            raise ConnectionError("redis down")
        return [self._alive(k) for k in keys]

    async def set(self, key, value, px=None):
        if self.down:
            raise ConnectionError("redis down")
        self.data[key] = (value, self.wall() + (px or 10**9) / 1000)

    async def delete(self, key):
        if self.down:
            raise ConnectionError("redis down")
        self.data.pop(key, None)


def world():
    """Two 'processes' (A and B) that share one fake Redis and one fake clock."""
    clock = FakeClock()
    wall = lambda: WALL0 + (clock.now - 1000.0)
    redis = FakeRedis(wall)
    sa = SharedBreakerState(redis, ["prov"], wall=wall)
    sb = SharedBreakerState(redis, ["prov"], wall=wall)
    mk = lambda s: CircuitBreaker(window_s=30, min_calls=3, failure_rate=0.5, open_s=30, max_open_s=300,
                                  clock=clock, shared=s, name="prov", wall=wall)
    return clock, wall, redis, sa, sb, mk(sa), mk(sb)


async def settle():
    """Let the fire-and-forget publish tasks run."""
    for _ in range(5):
        await asyncio.sleep(0)


def test_trip_in_one_process_opens_the_other():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        a.trip(60)                                  # e.g. a 429 with Retry-After: 60
        await settle()
        check(KEY_PREFIX + "prov" in redis.data, "the trip was written to Redis")
        check(b.allow() is True, "before B refreshes it still lets calls through (reads only its local copy)")
        await sb.refresh_once()
        check(b.state == "open" and b.allow() is False, "after B's refresh, B is open as well")
        clock.advance(61)
        check(b.state == "half_open", "when the window ends B goes half open")
        check(b.allow() is True and b.allow() is False, "B lets exactly one probe through")
        b.record(True)
        await settle()
        check(b.state == "closed", "a good probe closes B")
        check(KEY_PREFIX + "prov" not in redis.data, "closing removes the shared key")
    asyncio.run(go())


def test_close_in_one_process_closes_the_adopted_window_in_the_other():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        a.trip(120)
        await settle()
        await sb.refresh_once()
        check(b.state == "open", "B adopted A's window")
        a._close()                                  # A's probe succeeded
        await settle()
        await sb.refresh_once()
        check(b.state == "closed" and b.allow() is True, "A closing closes the window B adopted from it, without waiting for its end")
        check(b._open_s == b.base_open_s, "and B's next window starts from the base length again")
    asyncio.run(go())


def test_a_window_this_process_opened_is_not_closed_by_a_missing_key():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        b.trip(60)                                  # B's own publish has not run yet: no key in Redis
        await sb.refresh_once()
        check(b.state == "open", "B's own window survives a refresh that finds no key")
        await settle()
        a.trip(30)
        await settle()
        await sb.refresh_once()
        b.trip(200)                                 # B extends it itself: now it is B's own window
        await settle()
        a._close()
        await settle()
        await sb.refresh_once()
        check(b.state == "open", "a window B extended itself is not closed by A's close")
    asyncio.run(go())


def test_close_is_ignored_when_redis_is_down():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        a.trip(120)
        await settle()
        await sb.refresh_once()
        redis.down = True
        await sb.refresh_once()                     # a failed refresh leaves the local copy alone
        check(b.state == "open", "Redis down: an adopted window stays open (no close is invented from an error)")
    asyncio.run(go())


def test_failure_rate_open_is_shared():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        for _ in range(3):
            a.record(False)
        await settle()
        await sb.refresh_once()
        check(a.state == "open" and b.state == "open", "A opened on its own failures, and B follows")
        clock.advance(31)
        a.allow()
        a.record(False)                             # the probe fails: the window doubles to 60 s
        await settle()
        await sb.refresh_once()
        clock.advance(45)
        check(b.state == "open", "the longer second window reached B (still open after 45 s)")
        clock.advance(20)
        check(b.state == "half_open", "and it ends when it should")
    asyncio.run(go())


def test_later_end_time_is_not_overwritten():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        a.trip(100)
        await settle()
        b.trip(10)                                  # B's own, shorter window
        await settle()
        stored = float(redis.data[KEY_PREFIX + "prov"][0])
        check(abs(stored - (WALL0 + 100)) < 0.01, "the shorter end time did not replace the longer one in Redis")
        check(b.state == "open", "B itself is open for its own window")
    asyncio.run(go())


def test_redis_down_changes_nothing():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        redis.down = True
        for _ in range(3):
            a.record(False)                         # must not raise
        await settle()
        await sa.refresh_once()
        check(a.state == "open", "A still opens from its own outcomes")
        check(sa.errors >= 1, "the failed Redis calls were counted")
        check(b.state == "closed" and b.allow() is True, "B knows nothing (per process, as before) and keeps calling")
        redis.down = False
        await sb.refresh_once()
        check(b.state == "closed", "nothing was half written while Redis was down")
    asyncio.run(go())


def test_stale_copy_cannot_hold_a_breaker_open():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        a.trip(30)
        await settle()
        await sb.refresh_once()
        redis.down = True                           # B can no longer refresh
        clock.advance(31)
        check(b.state in ("half_open", "closed"), "the stored end time simply ran out, no refresh needed")
        check(b.allow() is True, "B may send a probe after it")
    asyncio.run(go())


def test_expired_redis_key_is_ignored():
    async def go():
        clock, wall, redis, sa, sb, a, b = world()
        redis.data[KEY_PREFIX + "prov"] = (repr(wall() - 5), wall() + 100)   # an end time already in the past
        await sb.refresh_once()
        check(b.state == "closed", "an end time in the past opens nothing")
        redis.data[KEY_PREFIX + "prov"] = ("garbage", wall() + 100)
        await sb.refresh_once()
        check(b.state == "closed", "an unreadable value opens nothing and does not raise")
    asyncio.run(go())


def test_without_shared_state_nothing_changes():
    clock = FakeClock()
    b = CircuitBreaker(window_s=30, min_calls=3, failure_rate=0.5, open_s=30, clock=clock)
    for _ in range(3):
        b.record(False)
    check(b.state == "open", "no shared state: opens on its own failures as before")
    clock.advance(31)
    b.allow()
    b.record(True)
    check(b.state == "closed", "and closes on a good probe as before")


def test_gateway_second_process_skips_the_limited_provider():
    async def go():
        clock = FakeClock()
        wall = lambda: WALL0 + (clock.now - 1000.0)
        redis = FakeRedis(wall)
        limited = ProviderResponse(ErrorKind.RATE_LIMITED, 429, retry_after_s=45)

        def build(p1_script):
            p1, p2 = FakeProvider(clock, p1_script), FakeProvider(clock, [])
            return LLMGateway(make_config(), providers={"p1": p1, "p2": p2}, clock=clock, shared_redis=redis), p1, p2

        gw_a, a1, a2 = build([(50, limited)])
        gw_b, b1, b2 = build([])
        gw_a._shared._wall = gw_b._shared._wall = wall
        for g in (gw_a, gw_b):
            for br in g.breakers.values():
                br._wall = wall
        r = await gw_a.call(None, classify_req())
        check(r.ok and r.fell_back and a1.calls == 1, "process A: p1 answered 429, the call fell back to p2")
        await settle()
        await gw_b._shared.refresh_once()
        r = await gw_b.call(None, classify_req())
        check(b1.calls == 0, "process B never called p1: its breaker was opened by A's 429")
        check(r.ok and r.fell_back and b2.calls == 1, "process B went straight to p2")
        check(r.attempts[0].kind == ErrorKind.BREAKER_OPEN, "and the attempt is recorded as breaker_open")
        for g in (gw_a, gw_b):
            if g._shared._task:
                g._shared._task.cancel()
    asyncio.run(go())


def test_switch():
    with patch.object(settings, "llm_breaker_shared", False):
        check(gateway_mod._shared_redis_if_configured() is None, "off by default: no Redis client is used")
    check(LLMGateway(make_config(), providers={"p1": FakeProvider(FakeClock(), []), "p2": FakeProvider(FakeClock(), [])})._shared is None,
          "a gateway built without a Redis client has no shared state")


if __name__ == "__main__":
    test_trip_in_one_process_opens_the_other()
    test_close_in_one_process_closes_the_adopted_window_in_the_other()
    test_a_window_this_process_opened_is_not_closed_by_a_missing_key()
    test_close_is_ignored_when_redis_is_down()
    test_failure_rate_open_is_shared()
    test_later_end_time_is_not_overwritten()
    test_redis_down_changes_nothing()
    test_stale_copy_cannot_hold_a_breaker_open()
    test_expired_redis_key_is_ignored()
    test_without_shared_state_nothing_changes()
    test_gateway_second_process_skips_the_limited_provider()
    test_switch()
    print("\n" + "=" * 50)
    if failures:
        print(f"LLM SHARED BREAKER TESTS FAILED: {len(failures)}")
        for f in failures:
            print(" -", f)
        sys.exit(1)
    print("ALL LLM SHARED BREAKER TESTS PASSED")
