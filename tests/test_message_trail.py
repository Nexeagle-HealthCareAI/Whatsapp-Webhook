"""
app/db/dedup.py: the timing trail saved with each processed message (sent_at / received_at / input_type).
Loads dedup.py by path with a fake pool, so no database, no aioodbc. Run: python3 tests/test_message_trail.py
"""
import asyncio
import importlib.util
import os
import sys
import types
from datetime import datetime

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
failures = []


def check(cond, msg):
    if not cond:
        failures.append(msg)
        print(f"FAIL: {msg}")
    else:
        print(f"PASS: {msg}")


class Cursor:
    def __init__(self, fail_on):
        self.fail_on, self.executed = fail_on, []

    async def execute(self, sql, params=()):
        self.executed.append((sql, params))
        if self.fail_on(sql):
            raise RuntimeError("sql failed")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Conn:
    def __init__(self, cur):
        self.cur = cur

    def cursor(self):
        return self.cur

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class Pool:
    def __init__(self, cur):
        self.cur = cur

    def acquire(self):
        return Conn(self.cur)


def load(cursor):
    async def get_pool():
        return Pool(cursor)
    fake = types.ModuleType("app.db")
    fake.get_pool = get_pool
    sys.modules["app.db"] = fake
    spec = importlib.util.spec_from_file_location("dedup_under_test", os.path.join(ROOT, "app", "db", "dedup.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_utc():
    mod = load(Cursor(lambda s: False))
    check(mod._utc("1766540000") == datetime(2025, 12, 24, 1, 33, 20), "Meta's epoch text becomes a naive UTC datetime")
    check(mod._utc(1766540000.5).microsecond == 500000, "a float epoch keeps its fraction")
    check(mod._utc(None) is None and mod._utc("") is None and mod._utc("abc") is None and mod._utc(10**20) is None,
          "missing or garbage gives None, never an error")


def test_insert_with_trail():
    cur = Cursor(lambda s: False)
    mod = load(cur)
    asyncio.run(mod.mark_message_processed("m1", sent_at="1766540000", received_at=1766540003.0, input_type="text"))
    check(len(cur.executed) == 1 and "sent_at" in cur.executed[0][0], "one insert that carries the trail columns")
    p = cur.executed[0][1]
    check(p[0] == "m1" and p[1] == datetime(2025, 12, 24, 1, 33, 20) and p[2] == datetime(2025, 12, 24, 1, 33, 23) and p[3] == "text",
          "message id, sent time, received time and type are the parameters")


def test_old_call_style_still_works():
    cur = Cursor(lambda s: False)
    mod = load(cur)
    asyncio.run(mod.mark_message_processed("m2"))
    check(cur.executed[0][1] == ("m2", None, None, None), "called with only the id: trail columns are NULL")


def test_falls_back_when_columns_missing():
    cur = Cursor(lambda s: "sent_at" in s)
    mod = load(cur)
    asyncio.run(mod.mark_message_processed("m3", sent_at="1", received_at=2, input_type="text"))
    check(len(cur.executed) == 2 and cur.executed[1] == ("INSERT INTO dbo.processed_messages (message_id) VALUES (?)", ("m3",)),
          "columns missing (schema not applied): the plain insert still records the message, so duplicate protection holds")


def test_existing_row_is_a_noop():
    cur = Cursor(lambda s: True)
    mod = load(cur)
    try:
        asyncio.run(mod.mark_message_processed("m4", sent_at="1"))
        check(True, "a row that already exists raises nothing")
    except Exception:
        check(False, "a row that already exists raises nothing")


if __name__ == "__main__":
    test_utc()
    test_insert_with_trail()
    test_old_call_style_still_works()
    test_falls_back_when_columns_missing()
    test_existing_row_is_a_noop()
    if failures:
        print(f"\nMESSAGE TRAIL TESTS FAILED: {len(failures)}")
        sys.exit(1)
    print("\nALL MESSAGE TRAIL TESTS PASSED")
