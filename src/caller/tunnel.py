"""ngrok tunnel, opened only while a call is in progress (so several Macs can share one ngrok account)."""

from __future__ import annotations

import asyncio
import logging

from .config import Settings

log = logging.getLogger(__name__)

_listener = None

ALREADY_ONLINE = "another machine/session holds the tunnel - is a call in progress there?"


def explain(e: Exception) -> str:
    """ngrok's error text, plus a plain-words hint for the common 'endpoint already online' case."""
    text = str(e)
    if "ERR_NGROK_334" in text or "already online" in text.lower():
        return f"{ALREADY_ONLINE} ({text.splitlines()[0] if text else 'ERR_NGROK_334'})"
    return text


def forward_sync(s: Settings, port: int | None = None):
    import ngrok

    if not s.ngrok_authtoken:
        raise RuntimeError("NGROK_AUTHTOKEN is empty")
    kwargs = {"authtoken": s.ngrok_authtoken}
    if s.ngrok_domain:
        kwargs["domain"] = s.ngrok_domain
    try:
        return ngrok.forward(port or s.port, **kwargs)
    except Exception as e:
        raise RuntimeError(explain(e)) from e


def host_of(listener) -> str:
    return listener.url().split("://", 1)[-1].rstrip("/")


async def open(s: Settings) -> str:  # noqa: A001 - module-level API: tunnel.open / tunnel.close
    """Open the tunnel if needed; returns the public host (no scheme)."""
    global _listener
    if _listener is None:
        _listener = await asyncio.to_thread(forward_sync, s)
        log.info("tunnel open: %s", _listener.url())
    return host_of(_listener)


async def close() -> None:
    global _listener
    listener, _listener = _listener, None
    if listener is None:
        return
    try:
        await asyncio.to_thread(_close_sync, listener)
        log.info("tunnel closed")
    except Exception as e:
        log.warning("tunnel close failed: %r", e)


def _close_sync(listener) -> None:
    import ngrok

    # kill(), not disconnect(): disconnect leaves the agent session online, which would keep this Mac
    # counted as a connected agent and could block another Mac sharing the account.
    ngrok.kill()
