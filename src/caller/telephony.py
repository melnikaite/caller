"""Twilio REST calls (blocking SDK, so every call runs in a worker thread)."""

from __future__ import annotations

import asyncio
from xml.sax.saxutils import quoteattr

from twilio.rest import Client

from .config import Settings


def client(s: Settings) -> Client:
    return Client(s.twilio_api_key_sid, s.twilio_api_key_secret, s.twilio_account_sid)


def stream_twiml(s: Settings, call_id: str, token: str, host: str) -> str:
    url = f"wss://{host}/twilio/stream"
    return (
        "<Response><Connect>"
        f"<Stream url={quoteattr(url)}>"
        f"<Parameter name=\"call_id\" value={quoteattr(call_id)}/>"
        f"<Parameter name=\"token\" value={quoteattr(token)}/>"
        "</Stream></Connect></Response>"
    )


# Twilio errors for a destination blocked by Voice Geo Permissions: 21215 from the Calls API,
# 13227 when a dial fails ("No International Authorization"). https://www.twilio.com/docs/api/errors/21215
GEO_ERRORS = {21215, 13227}
GEO_HINT = "enable every destination country you will call in Twilio → Voice → Settings → Geo permissions"


class GeoPermissionError(RuntimeError):
    pass


# Two-digit ITU calling codes; country codes are prefix-free, so this set plus "1"/"7" decides the length.
_CC2 = set("20 27 30 31 32 33 34 36 39 40 41 43 44 45 46 47 48 49 51 52 53 54 55 56 57 58 60 61 62 63 64 65 66 "
           "81 82 84 86 90 91 92 93 94 95 98".split())


def calling_code(e164: str) -> str:
    """'+4915112345' → '49'. Used to complete national numbers ("030 …") typed in the UI."""
    d = (e164 or "").lstrip("+")
    if not d.isdigit():
        return ""
    if d[0] in "17":
        return d[0]
    return d[:2] if d[:2] in _CC2 else d[:3]


def country_of(s: Settings, number: str) -> str | None:
    """ISO country of a number via Twilio Lookup v2 (the basic lookup is free)."""
    try:
        return client(s).lookups.v2.phone_numbers(number).fetch().country_code
    except Exception:
        return None


async def place_call(s: Settings, number: str, call_id: str, token: str, host: str) -> str:
    def _create() -> str:
        call = client(s).calls.create(
            to=number,
            from_=s.caller_id,
            twiml=stream_twiml(s, call_id, token, host),
            status_callback=f"https://{host}/twilio/status?call_id={call_id}&token={token}",
            status_callback_event=["initiated", "ringing", "answered", "completed"],
            status_callback_method="POST",
            time_limit=s.max_call_minutes * 60,
        )
        return call.sid

    try:
        return await asyncio.to_thread(_create)
    except Exception as e:
        if getattr(e, "code", None) in GEO_ERRORS:
            country = await asyncio.to_thread(country_of, s, number)
            where = f"calls to {country}" if country else f"calls to {number}"
            raise GeoPermissionError(f"Twilio does not allow {where} (error {e.code}): {GEO_HINT}") from e
        raise


async def hangup(s: Settings, sid: str) -> None:
    await asyncio.to_thread(lambda: client(s).calls(sid).update(status="completed"))


async def call_price(s: Settings, sid: str) -> tuple[float | None, int | None]:
    """Twilio fills `price` a little after the call ends; returns (usd, duration_s)."""

    def _fetch():
        c = client(s).calls(sid).fetch()
        price = abs(float(c.price)) if c.price not in (None, "") else None
        return price, int(c.duration) if c.duration else None

    return await asyncio.to_thread(_fetch)


def caller_id_verified(s: Settings) -> bool:
    return bool(client(s).outgoing_caller_ids.list(phone_number=s.caller_id, limit=1))


def country_allowed(s: Settings, iso: str) -> bool:
    return bool(client(s).voice.v1.dialing_permissions.countries(iso).fetch().low_risk_numbers_enabled)
