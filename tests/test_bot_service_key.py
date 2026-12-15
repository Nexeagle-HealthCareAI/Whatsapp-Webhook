"""The bot sends easyHMSAPI's bot-tier key (X-Bot-Service-Key) on every call to /public/*, and sends
nothing when the key is not configured. Offline -- no pytest, run directly:
python3 test_bot_service_key.py
"""

import asyncio
import os
import sys

import httpx

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

for _key in [
    "WHATSAPP_TOKEN", "WHATSAPP_PHONE_NUMBER_ID", "WHATSAPP_VERIFY_TOKEN",
    "WHATSAPP_APP_SECRET", "SQLSERVER_CONN_STRING", "INTERNAL_EVENTS_TOKEN",
]:
    os.environ.setdefault(_key, "test")

from app.config import settings  # noqa: E402
from app.messengers import city_index, hms_client  # noqa: E402

failures = 0


def check(name: str, ok: bool) -> None:
    global failures
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        failures += 1


HEADER = "X-Bot-Service-Key"
orig_bot, orig_api = settings.hms_bot_service_key, settings.hms_api_key

try:
    settings.hms_bot_service_key = None
    check("hms_client: no key configured -> header not sent", HEADER not in hms_client._headers())
    check("city_index: no key configured -> header not sent", HEADER not in city_index._headers())

    settings.hms_bot_service_key = ""
    check("hms_client: empty key (unset secret in the deploy) -> header not sent", HEADER not in hms_client._headers())

    settings.hms_bot_service_key = "bot-key-123"
    settings.hms_api_key = None
    check("hms_client: key configured -> header sent", hms_client._headers().get(HEADER) == "bot-key-123")
    check("city_index: key configured -> header sent", city_index._headers().get(HEADER) == "bot-key-123")
    check("the anonymous caller still sends no X-Api-Key", "X-Api-Key" not in hms_client._headers())

    settings.hms_api_key = "public-key"
    h = hms_client._headers()
    check("both keys can be sent together", h.get("X-Api-Key") == "public-key" and h.get(HEADER) == "bot-key-123")

    # End to end: the header really reaches the wire on a call.
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["key"] = request.headers.get(HEADER)
        return httpx.Response(200, json={"success": True, "data": []})

    async def run() -> None:
        client = httpx.AsyncClient(base_url="http://test", transport=httpx.MockTransport(handler))
        hms_client._get_client.cache_clear()
        hms_client._get_client = lambda: client  # type: ignore[assignment]
        await hms_client.list_specialties()

    asyncio.run(run())
    check("list_specialties puts the key on the request", seen.get("key") == "bot-key-123")
finally:
    settings.hms_bot_service_key, settings.hms_api_key = orig_bot, orig_api

sys.exit(1 if failures else 0)
