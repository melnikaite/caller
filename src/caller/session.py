"""One phone call: Twilio media stream ↔ OpenAI sessions, owner page, recordings, event log.

Sessions per call (see DESIGN.md):
  [1]  call       gpt-realtime-2.1(-mini), call language, audio/pcmu both ways; also transcribes the callee
  [2]  tr_callee  gpt-realtime-translate → owner language, callee audio
  [2'] tr_bot     gpt-realtime-translate → owner language, bot audio, paced to what the callee actually hears
  [3]  assistant  gpt-realtime-2.1-mini on the owner's mic (owner language), tool pass_to_caller
Languages: call_lang (per call, default CALL_LANGUAGE) and owner_lang (OWNER_LANGUAGE), stored on the call
row and in the `plan` event. When they are equal, [2]/[2'] are not opened (nothing to interpret).
Text side paths: the planner's plan (made before dialing, first event `plan`) is part of [1]'s instructions;
the supervisor (supervisor.py) reviews each callee turn against it and may relay to the owner or nudge [1].

Invariant: nothing here may delay [1]. Translators, assistant and UI are best-effort side paths.
"""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import secrets
import time
from dataclasses import dataclass, field

from fastapi import WebSocket, WebSocketDisconnect

from . import llm, supervisor, telephony, tunnel
from .audio import Resampler, b64, ulaw_to_pcm16, unb64
from .config import Settings
from .costs import CostMeter, realtime_usage_cost, transcription_usage_cost
from .languages import name as lang_name
from .prompts import assistant_instructions, assistant_tools, call_instructions, call_tools, first_name, now_text, wait_instruction
from .realtime import RealtimeSession
from .recorder import Recorder, voiced_segments
from .store import Store

log = logging.getLogger(__name__)

TERMINAL = {"completed", "busy", "no-answer", "failed", "canceled"}
# Binary frames to the owner page: first byte = channel, rest = PCM16 mono 24 kHz.
CH_CALLEE_TR, CH_BOT_TR, CH_ASSISTANT = 1, 2, 3
TR_CHUNK = 9600  # 200 ms of PCM16 @ 24 kHz, the chunk size the translate docs recommend
TIMELINE_TRACKS = ("callee", "bot", "owner", "tr_callee", "tr_bot")
BARGE_IN_GRACE_S = 0.6  # callee speech shorter than this ("ja", "okay") does not cut the bot
TR_LINE_IDLE_S = 1.5
OWNER_PREROLL_CHUNKS = 8  # ~0.8 s of 100 ms mic chunks kept before VAD reports speech
# The callee's interpreter is billed per audio minute, so it only gets audio around [1]'s VAD speech:
CALLEE_PREROLL_BYTES = 24000  # 0.5 s of PCM16 @ 24 kHz before speech_started (VAD reports late)
CALLEE_TAIL_MS = 600  # keep feeding after speech_stopped, so endings are not clipped
SUPERVISOR_LINES = 30
CALL_MAX_OUTPUT_TOKENS = 500  # ≈ 20 s of speech: a hard cap against monologues


def call_langs(events: list[dict]) -> tuple[str, str]:
    """(call_lang, owner_lang) of a call from its `plan` event; calls from before configurable languages: de/ru."""
    for ev in events:
        if ev["type"] == "plan":
            return ev["data"].get("call_lang") or "de", ev["data"].get("owner_lang") or "ru"
    return "de", "ru"


def transcript_text(events: list[dict]) -> str:
    """Plain-text transcript derived from the event log (original call language + owner hints).

    Reads old field names too (text_de, question_ru) so "Call back" works for calls stored before the rename.
    """
    call_lang, _ = call_langs(events)
    out = []
    for ev in events:
        d = ev["data"]
        if ev["type"] == "utterance" and d.get("speaker") in ("callee", "bot") and d.get("lang") == call_lang:
            out.append(f"{'Callee' if d['speaker'] == 'callee' else 'Bot'}: {d['text']}")
        elif ev["type"] == "owner_hint":
            out.append(f"[Owner hint] {d.get('text_call') or d.get('text_de', '')}")
        elif ev["type"] == "ask_owner":
            out.append(f"[Bot asked owner] {d.get('question') or d.get('question_ru', '')}")
    return "\n".join(out)


@dataclass
class Ask:
    id: str
    question: str
    asked_at: float
    stalls: int = 0
    task: asyncio.Task | None = None


@dataclass
class TrLine:
    """An interpreter (translation) line. Translate deltas have no turn boundaries; a pause closes the line."""

    speaker: str
    line_id: str = field(default_factory=lambda: secrets.token_hex(4))
    text: str = ""
    last: float = field(default_factory=time.time)
    t: float | None = None  # where its audio sits on the recording timeline
    t_end: float | None = None


class TunnelError(RuntimeError):
    pass


class CallSession:
    def __init__(self, settings: Settings, store: Store, call_id: str, plan: dict | None = None, plan_usage: dict | None = None):
        self.s = settings
        self.store = store
        self.id = call_id
        call = store.get_call(call_id)
        self.number, self.task, self.context = call["number"], call["task"], call["context"]
        self.call_lang, self.owner_lang = call["call_lang"], call["owner_lang"]
        self.interpret = self.call_lang != self.owner_lang  # same language: no translators [2]/[2']
        self.token = secrets.token_urlsafe(24)
        self.active = True
        self.status = "created"
        self.sid: str | None = None
        self.consent: bool | None = None
        self.costs = CostMeter()
        self.recorder = Recorder()
        self.owners: set[WebSocket] = set()
        self._finished = False
        self.post_done = asyncio.Event()  # summary + final cost written
        self._tasks: list[asyncio.Task] = []

        # [1] call-session state
        self.call: RealtimeSession | None = None
        self.twilio: WebSocket | None = None
        self.stream_sid: str | None = None
        self.latest_media_ms = 0
        self.callee_speaking = False
        self.callee_spoke = False
        self.response_active = False
        self._barge_timer: asyncio.Task | None = None
        self.response_had_audio = False
        self.want_response: str | bool | None = None  # True or per-response instructions
        self.playing_item: str | None = None
        self.playing_started_ms = 0
        self.marks: collections.deque[str] = collections.deque()
        self.end_pending: str | None = None
        self.asks: dict[str, Ask] = {}

        # side paths
        self.tr_callee: RealtimeSession | None = None
        self.tr_bot: RealtimeSession | None = None
        self.assistant: RealtimeSession | None = None
        self._up_callee = Resampler(8000, 24000)
        self._up_bot = Resampler(8000, 24000)
        self._tr_buf = {"callee": bytearray(), "bot": bytearray()}
        self._bot_pace: collections.deque[bytes] = collections.deque()
        self.tr_seconds = {"callee": 0.0, "bot": 0.0}
        self.tr_lines: dict[str, TrLine] = {}
        # Owner mic is recorded only while the assistant's VAD hears speech (plus a pre-roll), so the
        # owner track and its timeline are not a long stretch of room noise.
        self._owner_speaking = False
        self._owner_preroll: collections.deque[tuple[float, bytes]] = collections.deque(maxlen=OWNER_PREROLL_CHUNKS)
        # utterance timing on the recording timeline (seconds from Recorder.t0), keyed by item_id
        self._spans: dict[str, list] = {}
        self._bot_bytes: dict[str, int] = {}
        self._tr_pending: dict[str, tuple[float, float]] = {}
        # callee interpreter gating (see CALLEE_PREROLL_BYTES)
        self._callee_preroll = bytearray()
        self._tr_tail_until_ms: int | None = None

        # plan + supervisor
        self.plan = plan
        self.done_steps: set[int] = set()
        self._lines: collections.deque[str] = collections.deque(maxlen=SUPERVISOR_LINES)
        self._review_task: asyncio.Task | None = None
        self._review_latest = ""
        self._review_again = False
        self._supervisor_failed = False
        if plan is not None:
            self.event("plan", {"plan": plan, "call_lang": self.call_lang, "owner_lang": self.owner_lang})
            self.costs.chat("planner", self.s.planner_model, plan_usage or {})

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self.status_event("dialing")
        # Open the AI sessions while the phone rings, so the first reply is not delayed by connecting.
        connect = asyncio.gather(self._connect_call(), self._connect_translators(), self._connect_assistant(), return_exceptions=True)
        try:
            host = await tunnel.open(self.s)
        except Exception as e:
            log.warning("tunnel failed: %r", e)
            self.event("error", {"where": "tunnel", "message": f"could not open the ngrok tunnel: {e}"})
            await asyncio.gather(connect, return_exceptions=True)
            await self.finish("failed")
            raise TunnelError(str(e)) from e
        self.sid = await telephony.place_call(self.s, self.number, self.id, self.token, host)
        self.store.update_call(self.id, twilio_sid=self.sid)
        for res in await connect:
            if isinstance(res, Exception):
                log.warning("session connect failed: %r", res)
                self.event("error", {"where": "connect", "message": str(res)})
        if self.call is None or self.call.closed.is_set():
            await self.hangup("call model unavailable")
        self._spawn(self._tr_line_closer())
        self._spawn(self._bot_pacer())

    async def fail(self, message: str) -> None:
        if self._finished:
            return
        self.event("error", {"where": "dial", "message": message})
        await self.finish("failed")

    async def hangup(self, reason: str) -> None:
        self.event("hangup_requested", {"by": reason})
        if self.sid:
            try:
                await telephony.hangup(self.s, self.sid)
            except Exception as e:
                log.warning("hangup failed: %s", e)
        # Twilio's status callback normally finishes the call; make sure it ends even without it.
        self._spawn(self._finish_later(8))

    async def _finish_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        await self.finish("completed")

    async def on_twilio_status(self, form: dict) -> None:
        status = form.get("CallStatus", "")
        if status and status != self.status:
            self.status_event(status, {k: form[k] for k in ("CallDuration", "AnsweredBy") if k in form})
        if status in TERMINAL:
            await self.finish(status)

    def status_event(self, status: str, extra: dict | None = None) -> None:
        self.status = status
        self.store.update_call(self.id, status=status)
        if status == "in-progress":
            self.store.update_call(self.id, started_at=time.time())
        self.event("status", {"status": status, **(extra or {})})

    # ------------------------------------------------------------------ event log + owner page

    def event(self, type_: str, data: dict) -> dict:
        ev = self.store.append_event(self.id, type_, data)
        if type_ == "utterance" and data.get("speaker") in ("callee", "bot") and data.get("lang") == self.call_lang:
            self._lines.append(f"{'Callee' if data['speaker'] == 'callee' else 'Bot'}: {data['text']}")
        elif type_ == "owner_hint":
            self._lines.append(f"[Owner] {data['text_call']}")
        self._broadcast_json({"kind": "event", **ev})
        return ev

    def live(self, msg: dict) -> None:
        self._broadcast_json({"kind": "live", **msg})

    def _broadcast_json(self, msg: dict) -> None:
        text = json.dumps(msg, ensure_ascii=False)
        for ws in list(self.owners):
            self._spawn(self._safe_send(ws, text=text))

    def _broadcast_audio(self, channel: int, pcm24k: bytes) -> None:
        frame = bytes([channel]) + pcm24k
        for ws in list(self.owners):
            self._spawn(self._safe_send(ws, data=frame))

    async def _safe_send(self, ws: WebSocket, text: str | None = None, data: bytes | None = None) -> None:
        try:
            if text is not None:
                await ws.send_text(text)
            else:
                await ws.send_bytes(data)
        except Exception:
            self.owners.discard(ws)

    def state(self) -> dict:
        return {
            "kind": "state",
            "status": self.status,
            "active": self.active,
            "consent": self.consent,
            "cost": self.costs.as_dict(),
            "asks": [{"id": a.id, "question": a.question, "asked_at": a.asked_at} for a in self.asks.values()],
            "fallback_s": self.s.ask_owner_fallback_s,
        }

    async def attach_owner(self, ws: WebSocket) -> None:
        for ev in self.store.events(self.id):
            await ws.send_text(json.dumps({"kind": "event", **ev}, ensure_ascii=False))
        await ws.send_text(json.dumps(self.state(), ensure_ascii=False))
        if not self.active:
            if not self.post_done.is_set():  # ended, but summary/cost still coming: keep the page posted
                self.owners.add(ws)
                await self.post_done.wait()
                self.owners.discard(ws)
                await ws.send_text(json.dumps(self.state(), ensure_ascii=False))
            await ws.close()
            return
        self.owners.add(ws)
        try:
            while True:
                msg = await ws.receive()
                if msg["type"] == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    await self._owner_audio(msg["bytes"])
                elif msg.get("text"):
                    cmd = json.loads(msg["text"])
                    if cmd.get("type") == "hangup":
                        await self.hangup("owner")
                    elif cmd.get("type") == "mic":
                        self.event("mic", {"on": bool(cmd.get("on"))})
                        if not cmd.get("on") and self.assistant:
                            await self.assistant.send({"type": "input_audio_buffer.clear"})
        except WebSocketDisconnect:
            pass
        finally:
            self.owners.discard(ws)

    # ------------------------------------------------------------------ [1] call session

    async def _connect_call(self) -> None:
        self.call = RealtimeSession("call", self.s.realtime_url, self.s.openai_api_key, self._on_call_event, {"model": self.s.call_model})
        self._spawn(self._watch(self.call))
        await self.call.connect(
            {
                "type": "realtime",
                "instructions": self._instructions(),
                "output_modalities": ["audio"],
                "max_output_tokens": CALL_MAX_OUTPUT_TOKENS,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcmu"},
                        "transcription": {"model": self.s.transcribe_model, "language": self.call_lang, "delay": "low"},
                        "noise_reduction": {"type": "near_field"},
                        # Semantic VAD waits out mid-sentence pauses; barge-in is ours (see _speech_started).
                        "turn_detection": {"type": "semantic_vad", "eagerness": "medium", "create_response": True, "interrupt_response": False},
                    },
                    "output": {"format": {"type": "audio/pcmu"}, "voice": self.s.call_voice},
                },
                "tools": call_tools(self.owner_lang),
                "tool_choice": "auto",
                "reasoning": {"effort": "low"},
            }
        )

    def _instructions(self) -> str:
        return call_instructions(self.s, self.task, self.context, plan=self.plan, now=now_text(tz=self.s.timezone), call_lang=self.call_lang)

    def request_response(self, instructions: str | None = None) -> None:
        """Ask [1] to speak once it is free: no active response and the callee is not talking."""
        self.want_response = instructions or True
        self._spawn(self._maybe_respond())

    async def _maybe_respond(self) -> None:
        if self.want_response is None or self.response_active or self.callee_speaking or self.call is None:
            return
        instructions, self.want_response = self.want_response, None
        self.response_active = True  # optimistic; response.created confirms
        resp = {} if instructions is True else {"instructions": f"{self._instructions()}\n\n# Right now\n{instructions}"}
        await self.call.send({"type": "response.create", "response": resp})

    async def inject(self, text: str, role: str = "user") -> None:
        if self.call:
            await self.call.send(
                {"type": "conversation.item.create", "item": {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}}
            )

    async def _on_call_event(self, ev: dict) -> None:
        t = ev.get("type", "")
        if t == "response.output_audio.delta":
            await self._bot_audio(ev["item_id"], unb64(ev["delta"]))
        elif t == "response.output_audio_transcript.delta":
            self.live({"line_id": ev["item_id"], "speaker": "bot", "lang": self.call_lang, "text": ev["delta"]})
        elif t == "response.output_audio_transcript.done":
            if ev.get("transcript"):
                self.event("utterance", {"speaker": "bot", "lang": self.call_lang, "text": ev["transcript"], "line_id": ev["item_id"], **self._timing(ev["item_id"])})
        elif t == "conversation.item.input_audio_transcription.delta":
            self.live({"line_id": ev["item_id"], "speaker": "callee", "lang": self.call_lang, "text": ev.get("delta", "")})
        elif t == "conversation.item.input_audio_transcription.completed":
            self.costs.add("transcribe_call", transcription_usage_cost(self.s.transcribe_model, ev.get("usage")))
            if ev.get("transcript", "").strip():
                self.event("utterance", {"speaker": "callee", "lang": self.call_lang, "text": ev["transcript"].strip(), "line_id": ev["item_id"], **self._timing(ev["item_id"])})
                self._schedule_review(ev["transcript"].strip())
        elif t == "input_audio_buffer.speech_started":
            self._tr_tail_until_ms = None
            if self._callee_preroll:
                self._tr_feed(bytes(self._callee_preroll))
                self._callee_preroll.clear()
            if ev.get("item_id"):
                start = ev["audio_start_ms"] / 1000 if "audio_start_ms" in ev else self.recorder.now()
                self._spans[ev["item_id"]] = [start, None]
            self.callee_speaking = self.callee_spoke = True
            if self._barge_timer:
                self._barge_timer.cancel()
            self._barge_timer = self._spawn(self._barge_in_after_grace())
        elif t == "input_audio_buffer.speech_stopped":
            self._span_end(ev, ev["audio_end_ms"] / 1000 if "audio_end_ms" in ev else None)
            self._tr_tail_until_ms = self.latest_media_ms + CALLEE_TAIL_MS
            self.callee_speaking = False
            if self._barge_timer:
                self._barge_timer.cancel()  # a backchannel ("ja", "okay"): let the bot finish
                self._barge_timer = None
        elif t == "response.created":
            self.response_active = True
            self.response_had_audio = False
            self.want_response = None  # the new response already sees every injected item
        elif t == "response.function_call_arguments.done":
            await self._call_tool(ev["name"], ev.get("call_id", ""), ev.get("arguments") or "{}")
        elif t == "response.done":
            self.response_active = False
            resp = ev.get("response", {})
            self.costs.add("call", realtime_usage_cost(self.s.call_model, resp.get("usage") or {}))
            self.live({"type": "cost", "cost": self.costs.as_dict()})
            await self._maybe_respond()
        elif t == "error":
            err = ev.get("error", {})
            # With interrupt_response off the server may refuse an auto-response while one is active;
            # re-requesting would make the bot answer a backchannel afterwards, so just ignore it.
            if err.get("code") != "conversation_already_has_active_response":
                self.event("error", {"where": "call", "message": err.get("message", str(err))})

    def _span_end(self, ev: dict, end: float | None) -> None:
        span = self._spans.get(ev.get("item_id", ""))
        if span:
            span[1] = end if end is not None else self.recorder.now()

    def _timing(self, item_id: str) -> dict:
        """`t`/`t_end` of an utterance on the recording timeline, when known."""
        span = self._spans.get(item_id)
        if not span:
            return {}
        out = {"t": round(span[0], 2)}
        if span[1] is not None and span[1] >= span[0]:
            out["t_end"] = round(span[1], 2)
        return out

    async def _bot_audio(self, item_id: str, ulaw: bytes) -> None:
        self.response_had_audio = True
        if self.playing_item != item_id:
            self.playing_item = item_id
            self.playing_started_ms = self.latest_media_ms
            if item_id not in self._spans:
                self._spans[item_id] = [self.latest_media_ms / 1000, None]
        span = self._spans.get(item_id)
        if span:
            self._bot_bytes[item_id] = self._bot_bytes.get(item_id, 0) + len(ulaw)
            end = span[0] + self._bot_bytes[item_id] / 8000
            span[1] = min(end, span[2]) if len(span) > 2 else end
        if self.twilio and self.stream_sid:
            await self._twilio_send({"event": "media", "streamSid": self.stream_sid, "media": {"payload": b64(ulaw)}})
            await self._twilio_send({"event": "mark", "streamSid": self.stream_sid, "mark": {"name": item_id}})
            self.marks.append(item_id)
        pcm8 = ulaw_to_pcm16(ulaw)
        self.recorder.append_playback("bot", 8000, pcm8)
        self._bot_pace.append(self._up_bot(pcm8))

    async def _barge_in_after_grace(self) -> None:
        await asyncio.sleep(BARGE_IN_GRACE_S)
        self._barge_timer = None
        if self.callee_speaking:
            await self._barge_in()

    async def _barge_in(self) -> None:
        """Callee started talking over the bot: stop playback and cut the bot's item where it was heard."""
        if not self.marks or not self.playing_item:
            return
        played = max(0, self.latest_media_ms - self.playing_started_ms)
        if self.call and self.response_active:
            await self.call.send({"type": "response.cancel"})
        if self.call:
            await self.call.send({"type": "conversation.item.truncate", "item_id": self.playing_item, "content_index": 0, "audio_end_ms": played})
        if self.twilio and self.stream_sid:
            await self._twilio_send({"event": "clear", "streamSid": self.stream_sid})
        self.marks.clear()
        self._bot_pace.clear()
        self.recorder.clear_playback("bot")
        span = self._spans.get(self.playing_item)
        if span:
            cut = round(self.playing_started_ms / 1000 + played / 1000, 2)
            span[1] = min(span[1] or cut, cut)
            span.append(cut)  # later deltas of this item were never heard
        self.event("barge_in", {"played_ms": played, "line_id": self.playing_item})
        self.live({"type": "flush", "channel": CH_BOT_TR})  # the page drops the bot's translated backlog
        self.playing_item = None

    async def _call_tool(self, name: str, call_id: str, arguments: str) -> None:
        try:
            args = json.loads(arguments)
        except json.JSONDecodeError:
            args = {}
        output: dict = {"ok": True}
        respond = False
        if name == "ask_owner":
            output = {"status": "sent_to_owner", "note": "The answer will arrive later as an [Owner] message. Keep the conversation going meanwhile."}
            await self._ask_owner((args.get("question") or args.get("question_ru") or "").strip())
            respond = not self.response_had_audio  # it called the tool silently: let it say the wait phrase
        elif name == "set_recording_consent":
            self.consent = bool(args.get("granted"))
            self.store.update_call(self.id, consent=int(self.consent))
            self.event("consent", {"granted": self.consent})
            respond = True
        elif name == "end_call":
            self.end_pending = args.get("outcome", "")
            self.event("end_call", {"outcome": self.end_pending})
            self._spawn(self._hangup_after_playback())
        else:
            output = {"error": f"unknown tool {name}"}
        if self.call:
            await self.call.send({"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": call_id, "output": json.dumps(output)}})
        if respond:
            self.request_response(None if name != "ask_owner" else wait_instruction(self.call_lang, self.plan))

    async def _hangup_after_playback(self) -> None:
        deadline = time.time() + 15
        await asyncio.sleep(0.5)
        while (self.marks or self.response_active) and time.time() < deadline:
            await asyncio.sleep(0.2)
        await asyncio.sleep(0.6)
        await self.hangup("bot")

    # ------------------------------------------------------------------ ask_owner / pass_to_caller

    async def _ask_owner(self, question: str, source: str | None = None) -> None:
        ask = Ask(secrets.token_hex(4), question, time.time())
        self.asks[ask.id] = ask
        self.event("ask_owner", {"ask_id": ask.id, "question": question, "fallback_s": self.s.ask_owner_fallback_s, **({"source": source} if source else {})})
        ask.task = self._spawn(self._ask_timer(ask))
        if self.assistant:
            await self.assistant.send(
                {"type": "conversation.item.create", "item": {"type": "message", "role": "system", "content": [{"type": "input_text", "text": f"The bot asks the owner: {question}"}]}}
            )
            await self.assistant.send(
                {
                    "type": "response.create",
                    "response": {
                        "output_modalities": ["audio"],
                        "tool_choice": "none",
                        "instructions": f"Read this question out loud in {lang_name(self.owner_lang)}, verbatim, nothing else: «{question}»",
                    },
                }
            )

    async def _ask_timer(self, ask: Ask) -> None:
        stall, fallback = self.s.ask_owner_stall_s, self.s.ask_owner_fallback_s
        waited = 0
        while waited < fallback:
            await asyncio.sleep(min(stall, fallback - waited))
            waited += stall
            if ask.id not in self.asks:
                return
            if waited < fallback:
                ask.stalls += 1
                await self.inject("[System] The owner has not answered yet. If there is silence, briefly ask the callee to hold on a moment, or continue with other points.", "system")
                if not self.callee_speaking and not self.marks:
                    self.request_response()
        if ask.id in self.asks:
            del self.asks[ask.id]
            self.event("ask_timeout", {"ask_id": ask.id})
            await self.inject(
                "[System] The owner cannot answer right now. Tell the callee you will send that information by e-mail or SMS "
                "(or call back), then continue with what you can settle or wrap up.",
                "system",
            )
            self.request_response()

    async def pass_to_caller(self, text_call: str, note_owner: str, source: str = "voice") -> None:
        answered = list(self.asks)
        for ask in self.asks.values():
            if ask.task:
                ask.task.cancel()
        self.asks.clear()
        self.event("owner_hint", {"text_call": text_call, "note_owner": note_owner, "answers": answered, "source": source})
        await self.inject(f"[Owner] {text_call}")
        self.request_response()

    # ------------------------------------------------------------------ Twilio media stream

    async def _twilio_send(self, msg: dict) -> None:
        try:
            await self.twilio.send_text(json.dumps(msg))
        except Exception:
            pass

    async def attach_twilio(self, ws: WebSocket, start: dict) -> None:
        self.twilio = ws
        self.stream_sid = start.get("streamSid")
        self.recorder = Recorder()  # t=0 is when audio starts flowing
        self._spans.clear()
        self.event("stream_started", {"stream_sid": self.stream_sid})
        self._spawn(self._opening_if_silent())
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                ev = msg.get("event")
                if ev == "media":
                    await self._callee_audio(msg["media"])
                elif ev == "mark":
                    if self.marks:
                        self.marks.popleft()
                    if not self.marks:
                        self.playing_item = None
                elif ev == "stop":
                    break
        except WebSocketDisconnect:
            pass
        finally:
            self.twilio = None
            await self.finish("completed")

    async def _opening_if_silent(self) -> None:
        """Usually the callee answers with a greeting and VAD triggers the opening; if they stay silent, start."""
        await asyncio.sleep(2.0)
        if not self.callee_spoke and not self.response_active:
            self.request_response()

    async def _callee_audio(self, media: dict) -> None:
        ulaw = unb64(media["payload"])
        self.latest_media_ms = int(media.get("timestamp", self.latest_media_ms))
        if self.call:
            await self.call.send({"type": "input_audio_buffer.append", "audio": media["payload"]})
        pcm8 = ulaw_to_pcm16(ulaw)
        self.recorder.write_at("callee", 8000, self.latest_media_ms / 1000, pcm8)
        pcm24 = self._up_callee(pcm8)
        tail = self._tr_tail_until_ms
        if self.callee_speaking or (tail is not None and self.latest_media_ms <= tail):
            self._tr_feed(pcm24)
        else:
            if tail is not None:  # the tail just ended: send what is left, then wait for the next turn
                self._tr_tail_until_ms = None
                self._tr_feed(b"", flush=True)
            self._callee_preroll.extend(pcm24)
            del self._callee_preroll[:-CALLEE_PREROLL_BYTES]

    def _tr_feed(self, pcm24k: bytes, flush: bool = False) -> None:
        """Callee audio → [2] in 200 ms chunks; only called around speech (see _callee_audio)."""
        buf = self._tr_buf["callee"]
        buf.extend(pcm24k)
        while len(buf) >= TR_CHUNK or (flush and buf):
            chunk = bytes(buf[:TR_CHUNK])
            del buf[:TR_CHUNK]
            self._spawn(self._to_translator("callee", chunk))

    # ------------------------------------------------------------------ supervisor (side path)

    def _schedule_review(self, latest: str) -> None:
        """At most one review in flight; a turn that arrives meanwhile is reviewed right after (latest only)."""
        if self.plan is None or not self.active:
            return
        self._review_latest = latest
        if self._review_task and not self._review_task.done():
            self._review_again = True
            return
        self._review_task = self._spawn(self._review_loop())

    async def _review_loop(self) -> None:
        while self.active:
            self._review_again = False
            await self._review_once(self._review_latest)
            if not self._review_again:
                break

    async def _review_once(self, latest: str) -> None:
        pending = [a.question for a in self.asks.values()]
        try:
            out, usage = await supervisor.review(self.s, self.plan, list(self._lines), pending, latest, set(self.done_steps), call_lang=self.call_lang)
        except Exception as e:
            log.warning("supervisor failed: %r", e)
            if not self._supervisor_failed:
                self._supervisor_failed = True
                self.event("error", {"where": "supervisor", "message": str(e)})
            return
        self.costs.chat("supervisor", self.s.supervisor_model, usage)
        if not self.active:
            return
        relay, nudge = (out.get("relay_owner") or "").strip(), (out.get("nudge") or "").strip()
        valid = {st["id"] for st in self.plan.get("steps") or []}
        new_done = {i for i in out.get("done_steps") or [] if i in valid} - self.done_steps
        if relay or nudge or out.get("done_steps"):
            self.event("supervisor", {"relay_owner": relay, "nudge": nudge, "done_steps": list(out.get("done_steps") or [])})
        if new_done:
            self.done_steps |= new_done
            self.event("plan_progress", {"done": sorted(self.done_steps)})
        if relay and relay not in {a.question for a in self.asks.values()}:
            await self._ask_owner(relay, source="supervisor")
            first = first_name(self.s)
            await self.inject(
                f"[System] The app already passed this to {first}: «{relay}». Briefly tell them you'll pass it on; "
                "do not call ask_owner for it.",
                "system",
            )
            self.request_response()
        if nudge:
            await self.inject(f"[System] {nudge}", "system")

    # ------------------------------------------------------------------ [2] / [2'] interpreters

    async def _connect_translators(self) -> None:
        if not self.interpret:
            return
        url = self.s.realtime_url + "/translations"
        update = {"audio": {"input": {"noise_reduction": None}, "output": {"language": self.owner_lang}}}
        self.tr_callee = RealtimeSession("tr_callee", url, self.s.openai_api_key, lambda e: self._on_tr_event("callee", e), {"model": self.s.translate_model})
        self.tr_bot = RealtimeSession("tr_bot", url, self.s.openai_api_key, lambda e: self._on_tr_event("bot", e), {"model": self.s.translate_model})
        self._spawn(self._watch(self.tr_callee))
        self._spawn(self._watch(self.tr_bot))
        # One after the other (while the phone rings): a stable order keeps the two easy to tell apart in tests.
        await self.tr_callee.connect(update)
        await self.tr_bot.connect(update)

    async def _to_translator(self, who: str, pcm24k: bytes) -> None:
        sess = self.tr_callee if who == "callee" else self.tr_bot
        if sess and not sess.closed.is_set():
            self.tr_seconds[who] += len(pcm24k) / 2 / 24000
            await sess.send({"type": "session.input_audio_buffer.append", "audio": b64(pcm24k)})

    async def _bot_pacer(self) -> None:
        """Feeds the bot's audio to its translator at real-time speed, so a barge-in drops what was never heard."""
        pending = bytearray()
        while self.active:
            await asyncio.sleep(0.2)
            while self._bot_pace and len(pending) < TR_CHUNK:
                pending.extend(self._bot_pace.popleft())
            if pending:
                chunk, pending = bytes(pending[:TR_CHUNK]), pending[TR_CHUNK:]
                await self._to_translator("bot", chunk)

    async def _on_tr_event(self, who: str, ev: dict) -> None:
        t = ev.get("type", "")
        if t == "session.output_audio.delta":
            pcm = unb64(ev["delta"])
            self._broadcast_audio(CH_CALLEE_TR if who == "callee" else CH_BOT_TR, pcm)
            a, b = self.recorder.append_playback(f"tr_{who}", 24000, pcm)
            line = self.tr_lines.get(who)
            if line is None:
                prev = self._tr_pending.get(who)
                self._tr_pending[who] = (prev[0] if prev else a, b)
            else:
                line.t = a if line.t is None else line.t
                line.t_end = b
        elif t == "session.output_transcript.delta":
            line = self.tr_lines.get(who)
            if line is None:
                other = "bot" if who == "callee" else "callee"
                self._close_tr_line(other)  # the other side's line ends when this side starts
                line = self.tr_lines[who] = TrLine(who)
                pend = self._tr_pending.pop(who, None)
                line.t, line.t_end = pend if pend else (None, None)
                if line.t is None and self.recorder:
                    line.t = self.recorder.now()
            line.text += ev.get("delta", "")
            line.last = time.time()
            self.live({"line_id": line.line_id, "speaker": who, "lang": self.owner_lang, "text": ev.get("delta", "")})
        elif t == "error":
            self.event("error", {"where": f"translate_{who}", "message": ev.get("error", {}).get("message", "")})

    def _close_tr_line(self, who: str) -> None:
        line = self.tr_lines.pop(who, None)
        if line and line.text.strip():
            timing = {} if line.t is None else {"t": round(line.t, 2), **({"t_end": round(line.t_end, 2)} if line.t_end else {})}
            self.event("utterance", {"speaker": who, "lang": self.owner_lang, "text": line.text.strip(), "line_id": line.line_id, **timing})

    async def _tr_line_closer(self) -> None:
        while self.active:
            await asyncio.sleep(0.3)
            for who, line in list(self.tr_lines.items()):
                if time.time() - line.last > TR_LINE_IDLE_S:
                    self._close_tr_line(who)

    # ------------------------------------------------------------------ [3] owner assistant

    async def _connect_assistant(self) -> None:
        self.assistant = RealtimeSession("assistant", self.s.realtime_url, self.s.openai_api_key, self._on_assistant_event, {"model": self.s.assistant_model})
        self._spawn(self._watch(self.assistant))
        await self.assistant.connect(
            {
                "type": "realtime",
                "instructions": assistant_instructions(self.s, self.task, self.call_lang),
                "output_modalities": ["text"],
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": {"model": self.s.transcribe_model, "language": self.owner_lang, "delay": "low"},
                        "turn_detection": {"type": "server_vad", "silence_duration_ms": 600, "create_response": True, "interrupt_response": False},
                    },
                    "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "cedar"},
                },
                "tools": assistant_tools(self.call_lang, self.owner_lang),
                "tool_choice": "auto",
                "reasoning": {"effort": "low"},
            }
        )

    async def _owner_audio(self, pcm24k: bytes) -> None:
        start = self.recorder.now() - len(pcm24k) / 2 / 24000
        if self._owner_speaking:
            self.recorder.write_at("owner", 24000, start, pcm24k)
        else:
            self._owner_preroll.append((start, pcm24k))
        if self.assistant and not self.assistant.closed.is_set():
            await self.assistant.send({"type": "input_audio_buffer.append", "audio": b64(pcm24k)})

    async def _on_assistant_event(self, ev: dict) -> None:
        t = ev.get("type", "")
        if t == "response.output_audio.delta":
            pcm = unb64(ev["delta"])
            self._broadcast_audio(CH_ASSISTANT, pcm)
            self.recorder.append_playback("assistant", 24000, pcm)
        elif t == "input_audio_buffer.speech_started" and ev.get("item_id"):
            self._spans[ev["item_id"]] = [self.recorder.now(), None]
            self._owner_speaking = True
            while self._owner_preroll:
                start, pcm = self._owner_preroll.popleft()
                self.recorder.write_at("owner", 24000, start, pcm)
        elif t == "input_audio_buffer.speech_stopped":
            self._owner_speaking = False
            self._span_end(ev, self.recorder.now())
        elif t == "conversation.item.input_audio_transcription.delta":
            self.live({"line_id": ev["item_id"], "speaker": "owner", "lang": self.owner_lang, "text": ev.get("delta", "")})
        elif t == "conversation.item.input_audio_transcription.completed":
            self.costs.add("transcribe_owner", transcription_usage_cost(self.s.transcribe_model, ev.get("usage")))
            if ev.get("transcript", "").strip():
                self.event("utterance", {"speaker": "owner", "lang": self.owner_lang, "text": ev["transcript"].strip(), "line_id": ev["item_id"], **self._timing(ev["item_id"])})
        elif t == "response.function_call_arguments.done" and ev.get("name") == "pass_to_caller":
            try:
                args = json.loads(ev.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            await self.assistant.send(
                {"type": "conversation.item.create", "item": {"type": "function_call_output", "call_id": ev.get("call_id", ""), "output": '{"ok":true}'}}
            )
            if args.get("text_call"):
                await self.pass_to_caller(args["text_call"], args.get("note_owner", ""))
        elif t == "response.output_text.done":
            # Without a pending question the assistant's text is a reply to noise: drop it.
            if ev.get("text", "").strip() and self.asks:
                self.event("assistant_note", {"text": ev["text"].strip()})
        elif t == "response.done":
            self.costs.add("assistant", realtime_usage_cost(self.s.assistant_model, (ev.get("response") or {}).get("usage") or {}))
        elif t == "error":
            self.event("error", {"where": "assistant", "message": ev.get("error", {}).get("message", "")})

    async def _watch(self, sess: RealtimeSession) -> None:
        """A session dropping mid-call is reported; losing [1] ends the call (the callee would hear silence)."""
        await sess.closed.wait()
        if not self.active:
            return
        self.event("error", {"where": sess.name, "message": "disconnected"})
        if sess is self.call:
            await self.hangup("call model disconnected")

    # ------------------------------------------------------------------ end of call

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        self._tasks = [t for t in self._tasks if not t.done()]
        return task

    async def finish(self, status: str) -> None:
        if self._finished:
            return
        self._finished = True
        self.active = False
        for ask in self.asks.values():
            if ask.task:
                ask.task.cancel()
        for who in list(self.tr_lines):
            self._close_tr_line(who)
        for tr in (self.tr_callee, self.tr_bot):
            if tr:
                await tr.send({"type": "session.close"})
        await asyncio.gather(*(x.close() for x in (self.call, self.tr_callee, self.tr_bot, self.assistant) if x), return_exceptions=True)
        await tunnel.close()  # one call at a time (enforced in /api/calls), so nobody else needs it
        for who, secs in self.tr_seconds.items() if self.interpret else ():
            self.costs.add_minutes(f"translate_{who}", self.s.translate_model, secs)

        # Who spoke when: timing only, no audio, so it is kept even without consent.
        timeline = {n: voiced_segments(tr.buf, tr.rate) for n, tr in self.recorder.tracks.items() if n in TIMELINE_TRACKS}
        duration = round(max((len(tr.buf) / 2 / tr.rate for tr in self.recorder.tracks.values()), default=0.0), 2)
        if self.consent is not True:
            # No consent (or never asked): keep no audio derived from the callee's voice.
            self.recorder.drop("callee")
            self.recorder.drop("tr_callee")
        try:
            files = await asyncio.to_thread(self.recorder.save, self.s.recordings_dir / self.id)
        except Exception as e:
            log.exception("saving recordings failed")
            files = {}
            self.event("error", {"where": "recording", "message": str(e)})

        ended = time.time()
        if self.status not in TERMINAL:
            self.status_event(status)
        self.store.update_call(self.id, ended_at=ended)
        self.event("ended", {"status": self.status, "outcome": self.end_pending, "recordings": files, "timeline": timeline, "duration": duration})
        for ws in list(self.owners):
            self._spawn(self._safe_send(ws, text=json.dumps(self.state())))
        self._spawn(self._post_call())

    async def _post_call(self) -> None:
        """Summary and final cost; Twilio fills in the call price a little after hang-up."""
        transcript = transcript_text(self.store.events(self.id))
        if transcript.strip():
            try:
                summary, usage = await llm.summarize(self.s, self.task, transcript, owner_lang=self.owner_lang)
                self.costs.chat("summary", self.s.summary_model, usage)
                self.store.update_call(self.id, summary=summary.strip())
                self.event("summary", {"text": summary.strip()})
            except Exception as e:
                self.event("error", {"where": "summary", "message": str(e)})
        if self.sid:
            for _ in range(12):
                try:
                    price, _dur = await telephony.call_price(self.s, self.sid)
                except Exception as e:
                    log.warning("twilio price: %s", e)
                    price = None
                if price is not None:
                    self.costs.add("twilio", price)
                    break
                await asyncio.sleep(10)
        self.store.update_call(self.id, cost_usd=round(self.costs.total, 4), cost_json=json.dumps(self.costs.as_dict()))
        self.event("cost", self.costs.as_dict())
        self._broadcast_json(self.state())
        self.post_done.set()
