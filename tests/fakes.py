"""Offline stand-ins for OpenAI Realtime, Twilio's media stream and the owner page, plus an app runner.

Everything runs on the test's event loop except the app itself, which runs under uvicorn in a thread
(exactly as in production: real sockets, real Host header checks).
"""

from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

import uvicorn
import websockets

Pred = Callable[[dict], bool] | None


async def poll(cond: Callable[[], object], timeout: float = 3.0, what: str = "condition"):
    """Polls `cond` until it returns something truthy; returns that value."""
    deadline = time.monotonic() + timeout
    while True:
        value = cond()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.01)


def _match(items: list[dict], type_: str | None, pred: Pred, after: int, key: str = "type") -> dict | None:
    for item in items[after:]:
        if (type_ is None or item.get(key) == type_) and (pred is None or pred(item)):
            return item
    return None


# ---------------------------------------------------------------- OpenAI Realtime


@dataclass
class FakeConn:
    path: str
    model: str
    ws: object
    role: str | None = None  # call | assistant | translator
    events: list[dict] = field(default_factory=list)

    def of_type(self, type_: str) -> list[dict]:
        return [e for e in self.events if e.get("type") == type_]


class FakeOpenAI:
    """Serves /realtime and /realtime/translations; records client events, lets the test push server events."""

    def __init__(self):
        self.conns: list[FakeConn] = []
        self._server = None
        self.port = 0
        self._ids = 0

    async def __aenter__(self) -> FakeOpenAI:
        self._server = await websockets.serve(self._handle, "127.0.0.1", 0, max_size=None)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        self._server.close()
        await self._server.wait_closed()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def new_id(self, prefix: str) -> str:
        self._ids += 1
        return f"{prefix}_{self._ids}"

    async def _handle(self, ws) -> None:
        url = urlsplit(ws.request.path)
        model = parse_qs(url.query).get("model", [""])[0]
        conn = FakeConn(url.path, model, ws, "translator" if url.path.endswith("/translations") else None)
        self.conns.append(conn)
        await ws.send(json.dumps({"type": "session.created", "event_id": self.new_id("evt"), "session": {"model": model}}))
        try:
            async for raw in ws:
                ev = json.loads(raw)
                if conn.role is None and ev.get("type") == "session.update":
                    tools = {t.get("name") for t in ev["session"].get("tools", [])}
                    conn.role = "call" if "ask_owner" in tools else "assistant" if "pass_to_caller" in tools else "other"
                conn.events.append(ev)
        except websockets.ConnectionClosed:
            pass

    # -- lookup

    def conn(self, role: str) -> FakeConn | None:
        if role in ("tr_callee", "tr_bot"):
            # Both translators get the same session.update; the session connects the callee's one first.
            trs = [c for c in self.conns if c.role == "translator"]
            i = 0 if role == "tr_callee" else 1
            return trs[i] if len(trs) > i else None
        return next((c for c in self.conns if c.role == role), None)

    async def wait_conn(self, role: str, timeout: float = 3.0) -> FakeConn:
        return await poll(lambda: self.conn(role), timeout, f"{role} connection")

    def cursor(self, role: str) -> int:
        c = self.conn(role)
        return len(c.events) if c else 0

    async def wait_for(self, role: str, type_: str, pred: Pred = None, timeout: float = 3.0, after: int = 0) -> dict:
        def find():
            c = self.conn(role)
            return c and _match(c.events, type_, pred, after)

        return await poll(find, timeout, f"{role} ← {type_}")

    async def assert_none(self, role: str, type_: str, pred: Pred = None, within: float = 0.3, after: int = 0) -> None:
        await asyncio.sleep(within)
        c = self.conn(role)
        got = c and _match(c.events, type_, pred, after)
        assert not got, f"unexpected {type_} to {role}: {got}"

    # -- server → client

    async def send(self, role: str, event: dict) -> None:
        c = await self.wait_conn(role)
        await c.ws.send(json.dumps({"event_id": self.new_id("evt"), **event}))

    async def response_created(self, role: str = "call") -> str:
        rid = self.new_id("resp")
        await self.send(role, {"type": "response.created", "response": {"id": rid, "status": "in_progress"}})
        return rid

    async def response_done(self, role: str = "call", rid: str = "resp_x") -> None:
        await self.send(role, {"type": "response.done", "response": {"id": rid, "status": "completed", "usage": USAGE}})

    async def bot_says(self, text: str, ulaw: bytes, item_id: str | None = None) -> str:
        """Audio + transcript of one bot item, inside an already created response."""
        item_id = item_id or self.new_id("item")
        await self.send("call", {"type": "response.output_audio_transcript.delta", "item_id": item_id, "content_index": 0, "delta": text})
        await self.send("call", {"type": "response.output_audio.delta", "item_id": item_id, "content_index": 0, "delta": b64(ulaw)})
        await self.send("call", {"type": "response.output_audio_transcript.done", "item_id": item_id, "content_index": 0, "transcript": text})
        return item_id

    async def tool_call(self, role: str, name: str, args: dict) -> str:
        call_id = self.new_id("call")
        await self.send(
            role,
            {"type": "response.function_call_arguments.done", "item_id": self.new_id("item"), "call_id": call_id, "name": name, "arguments": json.dumps(args)},
        )
        return call_id

    async def callee_says(self, text: str) -> str:
        item_id = self.new_id("item")
        await self.send("call", {"type": "input_audio_buffer.speech_started", "audio_start_ms": 0, "item_id": item_id})
        await self.send("call", {"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 800, "item_id": item_id})
        await self.send("call", {"type": "conversation.item.input_audio_transcription.delta", "item_id": item_id, "content_index": 0, "delta": text})
        await self.send(
            "call",
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": item_id,
                "content_index": 0,
                "transcript": text,
                "usage": {"type": "duration", "seconds": 2},
            },
        )
        return item_id


USAGE = {
    "total_tokens": 420,
    "input_tokens": 300,
    "output_tokens": 120,
    "input_token_details": {
        "text_tokens": 220,
        "audio_tokens": 80,
        "cached_tokens": 64,
        "cached_tokens_details": {"text_tokens": 64, "audio_tokens": 0},
    },
    "output_token_details": {"text_tokens": 30, "audio_tokens": 90},
}


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def ulaw_frame(seed: int, n: int = 160) -> bytes:
    return bytes((seed * 7 + k) % 256 for k in range(n))


# ---------------------------------------------------------------- app under uvicorn


class AppServer:
    """Runs the FastAPI app on a free loopback port in a background thread."""

    def __init__(self, app):
        self.app = app
        self._sock = socket.socket()
        self._sock.bind(("127.0.0.1", 0))
        self.port = self._sock.getsockname()[1]
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off", timeout_graceful_shutdown=1)
        )
        self._thread = threading.Thread(target=self.server.run, kwargs={"sockets": [self._sock]}, daemon=True)

    @property
    def http(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def ws(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def __aenter__(self) -> AppServer:
        self._thread.start()
        await poll(lambda: self.server.started, 5, "uvicorn start")
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.should_exit = True
        await asyncio.to_thread(self._thread.join, 5)
        self._sock.close()


# ---------------------------------------------------------------- Twilio media stream + owner page


class _WsClient:
    def __init__(self, ws):
        self.ws = ws
        self.messages: list[dict] = []
        self.binary: list[bytes] = []
        self.closed = asyncio.Event()
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    self.binary.append(raw)
                else:
                    self.messages.append(json.loads(raw))
                    self.on_message(self.messages[-1])
        except websockets.ConnectionClosed:
            pass
        finally:
            self.closed.set()

    def on_message(self, msg: dict) -> None:
        pass

    async def close(self) -> None:
        await self.ws.close()
        self._reader.cancel()


class TwilioStream(_WsClient):
    """Plays Twilio's side of a bidirectional Media Stream."""

    def __init__(self, ws, stream_sid: str, auto_mark: bool):
        super().__init__(ws)
        self.stream_sid = stream_sid
        self.auto_mark = auto_mark
        self.ms = 0
        self.frames: list[str] = []

    @classmethod
    async def connect(cls, app: AppServer, call_id: str, token: str, auto_mark: bool = True) -> TwilioStream:
        ws = await websockets.connect(f"{app.ws}/twilio/stream")
        sid = "MZ" + call_id[-6:]
        await ws.send(json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"}))
        await ws.send(
            json.dumps(
                {
                    "event": "start",
                    "sequenceNumber": "1",
                    "streamSid": sid,
                    "start": {
                        "streamSid": sid,
                        "callSid": "CA123",
                        "tracks": ["inbound"],
                        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000, "channels": 1},
                        "customParameters": {"call_id": call_id, "token": token},
                    },
                }
            )
        )
        return cls(ws, sid, auto_mark)

    def on_message(self, msg: dict) -> None:
        # Twilio echoes a mark once everything before it has been played.
        if self.auto_mark and msg.get("event") == "mark":
            asyncio.create_task(self.echo_mark(msg["mark"]["name"]))

    async def echo_mark(self, name: str) -> None:
        await self.ws.send(json.dumps({"event": "mark", "streamSid": self.stream_sid, "mark": {"name": name}}))

    async def send_media(self, frames: int = 1) -> list[str]:
        sent = []
        for _ in range(frames):
            payload = b64(ulaw_frame(len(self.frames)))
            self.frames.append(payload)
            sent.append(payload)
            await self.ws.send(
                json.dumps({"event": "media", "streamSid": self.stream_sid, "media": {"track": "inbound", "chunk": str(len(self.frames)), "timestamp": str(self.ms), "payload": payload}})
            )
            self.ms += 20
        return sent

    async def stop(self) -> None:
        await self.ws.send(json.dumps({"event": "stop", "streamSid": self.stream_sid, "stop": {"callSid": "CA123"}}))

    async def wait_for(self, event: str, pred: Pred = None, timeout: float = 3.0, after: int = 0) -> dict:
        return await poll(lambda: _match(self.messages, event, pred, after, key="event"), timeout, f"twilio ← {event}")


class OwnerPage(_WsClient):
    @classmethod
    async def connect(cls, app: AppServer, call_id: str) -> OwnerPage:
        return cls(await websockets.connect(f"{app.ws}/ws/calls/{call_id}", max_size=None))

    def events(self, type_: str | None = None) -> list[dict]:
        return [m for m in self.messages if m.get("kind") == "event" and (type_ is None or m["type"] == type_)]

    async def wait_event(self, type_: str, pred: Pred = None, timeout: float = 3.0) -> dict:
        return await poll(
            lambda: next((m for m in self.events(type_) if pred is None or pred(m["data"])), None), timeout, f"owner ← event {type_}"
        )

    async def wait_live(self, pred: Pred, timeout: float = 3.0) -> dict:
        return await poll(lambda: next((m for m in self.messages if m.get("kind") == "live" and pred(m)), None), timeout, "owner ← live")

    async def wait_binary(self, channel: int, timeout: float = 3.0) -> bytes:
        return await poll(lambda: next((b for b in self.binary if b[0] == channel), None), timeout, f"owner ← binary ch{channel}")
