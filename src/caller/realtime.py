"""Minimal OpenAI Realtime WebSocket client: connect, send JSON events, dispatch incoming events."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

log = logging.getLogger(__name__)

Handler = Callable[[dict], Awaitable[None] | None]


class RealtimeSession:
    """One WebSocket to /v1/realtime. `on_event` gets every server event; errors are logged, not raised."""

    def __init__(self, name: str, url: str, api_key: str, on_event: Handler, query: dict[str, str] | None = None):
        self.name = name
        q = "&".join(f"{k}={v}" for k, v in (query or {}).items())
        self.url = f"{url}?{q}" if q else url
        self.api_key = api_key
        self.on_event = on_event
        self._ws: Any = None
        self._reader: asyncio.Task | None = None
        self.closed = asyncio.Event()

    async def connect(self, session_update: dict | None = None) -> None:
        try:
            self._ws = await websockets.connect(
                self.url,
                additional_headers={"Authorization": f"Bearer {self.api_key}"},
                max_size=None,
                ping_interval=20,
            )
        except Exception:
            self.closed.set()
            raise
        if session_update is not None:
            await self.send({"type": "session.update", "session": session_update})
        self._reader = asyncio.create_task(self._read(), name=f"rt-{self.name}")

    async def send(self, event: dict) -> None:
        if self._ws is None or self.closed.is_set():
            return
        try:
            await self._ws.send(json.dumps(event))
        except websockets.ConnectionClosed:
            self.closed.set()

    async def _read(self) -> None:
        try:
            async for raw in self._ws:
                event = json.loads(raw)
                if event.get("type") == "error":
                    log.warning("%s error: %s", self.name, event.get("error"))
                try:
                    result = self.on_event(event)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    log.exception("%s handler failed on %s", self.name, event.get("type"))
        except websockets.ConnectionClosed as e:
            log.info("%s closed: %s", self.name, e)
        finally:
            self.closed.set()

    async def close(self) -> None:
        if self._ws is not None:
            await self._ws.close()
        if self._reader is not None:
            self._reader.cancel()
        self.closed.set()
