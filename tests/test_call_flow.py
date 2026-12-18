"""A whole call through the real app and the real CallSession, with OpenAI and Twilio faked (see fakes.py)."""

from __future__ import annotations

import asyncio
import base64
import time
from dataclasses import dataclass, field

import httpx
import pytest
import websockets

from caller import config, llm, planner, supervisor, telephony, tunnel
from caller import session as session_mod
from caller.config import Settings
from caller.prompts import WAIT_PHRASE
from caller.server import create_app
from caller.session import CallSession

from fakes import AppServer, FakeOpenAI, OwnerPage, TwilioStream, poll

BOT_ULAW = bytes(range(0, 256, 2)) * 6 + bytes(32)  # 800 bytes = 100 ms of μ-law
RU_PCM = b"\x10\x00\xf0\xff" * 1200  # 4800 bytes = 100 ms of PCM16 @ 24 kHz


PLAN = {
    "callee": {"who": "Zahnarztpraxis", "relation": "business", "address": "Sie"},
    "goal": "Book a dentist appointment.",
    "steps": [
        {"id": 1, "do": "Ask for an appointment Tue-Thu after 14:00.", "do_owner": "Спросить про запись вт–чт после 14:00."},
        {"id": 2, "do": "Confirm the slot.", "do_owner": "Подтвердить время."},
    ],
    "facts": [],
    "relay_to_owner": [],
    "done_when": "An appointment is booked.",
    "opening": "Guten Tag!",
    "missing_owner": ["дата рождения"],
    "summary_owner": "Запишу к зубному.",
}


def unb64(s: str) -> bytes:
    return base64.b64decode(s)


def text_of(ev: dict) -> str:
    return "".join(c.get("text", "") for c in ev.get("item", {}).get("content", []))


def message(role: str, prefix: str):
    return lambda e: e["item"].get("type") == "message" and e["item"]["role"] == role and text_of(e).startswith(prefix)


@dataclass
class Rig:
    oai: FakeOpenAI
    app: AppServer
    http: httpx.AsyncClient
    home: object
    hangups: list[str] = field(default_factory=list)
    clients: list = field(default_factory=list)
    tunnel: dict = field(default_factory=dict)
    reviews: list = field(default_factory=list)  # supervisor.review calls (args)
    review_results: list = field(default_factory=list)  # queued supervisor answers; empty answer otherwise
    plans: list = field(default_factory=list)  # planner.make_plan calls

    @property
    def store(self):
        return self.app.app.state.store

    def session(self, call_id: str) -> CallSession:
        return self.app.app.state.sessions[call_id]

    async def place_call(self) -> str:
        r = await self.http.post("/api/calls", json={"number": "+491701234567", "task": "Termin beim Zahnarzt buchen, Di–Do nach 14 Uhr."})
        assert r.status_code == 200, r.text
        for role in ("call", "assistant"):
            await self.oai.wait_for(role, "session.update")
        await poll(lambda: sum(1 for c in self.oai.conns if c.role == "translator") == 2, what="two translators")
        return r.json()["id"]

    async def owner(self, call_id: str) -> OwnerPage:
        page = await OwnerPage.connect(self.app, call_id)
        self.clients.append(page)
        await poll(lambda: any(m.get("kind") == "state" for m in page.messages), what="owner state")
        return page

    async def twilio(self, call_id: str, token: str | None = None, auto_mark: bool = True) -> TwilioStream:
        tw = await TwilioStream.connect(self.app, call_id, token or self.session(call_id).token, auto_mark)
        self.clients.append(tw)
        return tw

    async def start(self, auto_mark: bool = True) -> tuple[str, OwnerPage, TwilioStream]:
        call_id = await self.place_call()
        owner = await self.owner(call_id)
        tw = await self.twilio(call_id, auto_mark=auto_mark)
        await owner.wait_event("stream_started")
        return call_id, owner, tw


@pytest.fixture
def settings_overrides() -> dict:
    return {}


@pytest.fixture
async def rig(tmp_path, monkeypatch, settings_overrides):
    monkeypatch.setattr(config, "HOME", tmp_path)
    monkeypatch.setattr(session_mod, "TR_LINE_IDLE_S", 0.3)
    hangups: list[str] = []
    tunnel_state = {"open": False, "opened": 0}

    async def place_call(s, number, call_id, token, host):
        assert host == "caller.test"
        return "CA123"

    async def tunnel_open(s):
        tunnel_state["open"] = True
        tunnel_state["opened"] += 1
        return "caller.test"

    async def tunnel_close():
        tunnel_state["open"] = False

    async def hangup(s, sid):
        hangups.append(sid)

    async def call_price(s, sid):
        return 0.05, 60

    async def summarize(s, task, transcript, owner_lang=None):
        return "Записал на вторник 14:00.", {}

    monkeypatch.setattr(telephony, "place_call", place_call)
    monkeypatch.setattr(tunnel, "open", tunnel_open)
    monkeypatch.setattr(tunnel, "close", tunnel_close)
    monkeypatch.setattr(telephony, "hangup", hangup)
    monkeypatch.setattr(telephony, "call_price", call_price)
    monkeypatch.setattr(llm, "summarize", summarize)

    plans: list = []
    reviews: list = []
    review_results: list = []

    async def make_plan(s, task, context="", call_lang=None):
        plans.append(task)
        return dict(PLAN), {"prompt_tokens": 1000, "completion_tokens": 500}

    async def review(s, plan, lines, pending, latest, done=None, call_lang=None):
        reviews.append({"lines": list(lines), "pending": list(pending), "latest": latest})
        out = review_results.pop(0) if review_results else {}
        return {"relay_owner": "", "done_steps": [], "nudge": "", **out}, {"prompt_tokens": 100, "completion_tokens": 10}

    monkeypatch.setattr(planner, "make_plan", make_plan)
    monkeypatch.setattr(supervisor, "review", review)

    async with FakeOpenAI() as oai:
        settings = Settings(
            openai_api_key="sk-test",
            openai_base_url=oai.base_url,
            twilio_account_sid="ACtest",
            twilio_api_key_sid="SKtest",
            twilio_api_key_secret="secret",
            caller_id="+491700000000",
            ngrok_authtoken="ngrok-test",
            ngrok_domain="caller.test",
            owner_name="Max Mustermann",
            owner_email="max@example.com",
            **{"timezone": "Europe/Berlin", **settings_overrides},
        )
        async with AppServer(create_app(settings)) as app, httpx.AsyncClient(base_url=app.http) as http:
            rig = Rig(oai, app, http, tmp_path, hangups, tunnel=tunnel_state, reviews=reviews, review_results=review_results, plans=plans)
            try:
                yield rig
            finally:
                for c in rig.clients:
                    await c.close()


# ---------------------------------------------------------------- 1. happy path


async def test_happy_path(rig: Rig):
    oai = rig.oai
    call_id = await rig.place_call()
    call_conn = oai.conn("call")
    assert call_conn.path == "/realtime" and call_conn.model == "gpt-realtime-2.1-mini"
    assert all(c.path == "/realtime/translations" and c.model == "gpt-realtime-translate" for c in oai.conns if c.role == "translator")
    assert oai.conn("call").events[0]["session"]["audio"]["input"]["format"] == {"type": "audio/pcmu"}
    # Plan: made server-side before dialing, first event of the call, rendered into [1]'s instructions.
    assert rig.plans == ["Termin beim Zahnarzt buchen, Di–Do nach 14 Uhr."]
    sess = oai.conn("call").events[0]["session"]
    assert "1. Ask for an appointment Tue-Thu after 14:00." in sess["instructions"]
    assert "# Now" in sess["instructions"] and "(Europe/Berlin)" in sess["instructions"]
    assert sess["max_output_tokens"] == 500
    assert sum(1 for c in oai.conns if c.role == "translator") == 2

    owner = await rig.owner(call_id)
    t_stream = time.monotonic()
    tw = await rig.twilio(call_id)
    session = rig.session(call_id)

    # Callee audio: passthrough to [1]; [2] gets nothing while nobody speaks (it is billed per minute).
    sent = await tw.send_media(25)
    await poll(lambda: len(oai.conn("call").of_type("input_audio_buffer.append")) == 25, what="25 appends")
    assert [e["audio"] for e in oai.conn("call").of_type("input_audio_buffer.append")] == sent
    tr_callee = await oai.wait_conn("tr_callee")
    await asyncio.sleep(0.1)
    assert not tr_callee.of_type("session.input_audio_buffer.append")

    # The callee stays silent: the bot opens after ~2 s.
    opening = await oai.wait_for("call", "response.create", timeout=3.5)
    assert time.monotonic() - t_stream >= 1.9
    assert opening["response"] == {}

    rid = await oai.response_created()
    item = await oai.bot_says("Guten Tag, hier ist der KI-Assistent von Max Mustermann.", BOT_ULAW)
    await oai.response_done(rid=rid)
    await tw.wait_for("media", lambda m: m["media"]["payload"] == base64.b64encode(BOT_ULAW).decode())
    await tw.wait_for("mark", lambda m: m["mark"]["name"] == item)
    await owner.wait_live(lambda m: m.get("line_id") == item and m["speaker"] == "bot" and m["lang"] == "de")
    await owner.wait_event("utterance", lambda d: d["speaker"] == "bot" and d["lang"] == "de" and d["line_id"] == item)
    await poll(lambda: not session.marks, what="marks echoed")

    callee_item = await oai.callee_says("Ja, gerne. Wann passt es Ihnen?")
    await owner.wait_live(lambda m: m.get("line_id") == callee_item and m["speaker"] == "callee" and m["lang"] == "de")
    await owner.wait_event("utterance", lambda d: d.items() >= {"speaker": "callee", "lang": "de", "text": "Ja, gerne. Wann passt es Ihnen?", "line_id": callee_item}.items())
    assert not owner.events("barge_in")

    # Interpreter [2]: Russian audio on channel 1, live text, then a closed line after the idle gap.
    await oai.send("tr_callee", {"type": "session.output_transcript.delta", "delta": "Да, конечно. "})
    await oai.send("tr_callee", {"type": "session.output_audio.delta", "delta": base64.b64encode(RU_PCM).decode()})
    await oai.send("tr_callee", {"type": "session.output_transcript.delta", "delta": "Когда вам удобно?"})
    frame = await owner.wait_binary(1)
    assert frame[1:] == RU_PCM
    await owner.wait_live(lambda m: m.get("speaker") == "callee" and m.get("lang") == "ru")
    await owner.wait_event("utterance", lambda d: d["speaker"] == "callee" and d["lang"] == "ru" and d["text"] == "Да, конечно. Когда вам удобно?")

    # Consent: tool output right away, the follow-up response only after response.done.
    rid = await oai.response_created()
    cur = oai.cursor("call")
    fc = await oai.tool_call("call", "set_recording_consent", {"granted": True})
    await owner.wait_event("consent", lambda d: d == {"granted": True})
    await oai.wait_for("call", "conversation.item.create", lambda e: e["item"].get("call_id") == fc and e["item"]["type"] == "function_call_output", after=cur)
    await oai.assert_none("call", "response.create", within=0.2, after=cur)
    await oai.response_done(rid=rid)
    await oai.wait_for("call", "response.create", after=cur)

    # Goodbye + end_call → Twilio hang-up once playback is done.
    rid = await oai.response_created()
    await oai.bot_says("Auf Wiederhören!", BOT_ULAW)
    await oai.tool_call("call", "end_call", {"outcome": "Appointment booked for Tuesday 14:00."})
    await oai.response_done(rid=rid)
    await owner.wait_event("end_call")
    await poll(lambda: rig.hangups == ["CA123"], timeout=4, what="telephony.hangup")

    await tw.stop()
    ended = await owner.wait_event("ended")
    assert ended["data"]["status"] == "completed"
    # Timing on the recording timeline: every utterance has a start, spans are sane.
    utts = [e["data"] for e in owner.events("utterance")]
    assert all(0 <= u["t"] <= u.get("t_end", u["t"]) < 10 for u in utts), utts
    callee_de = next(u for u in utts if u["speaker"] == "callee" and u["lang"] == "de")
    callee_ru = next(u for u in utts if u["speaker"] == "callee" and u["lang"] == "ru")
    assert (callee_de["t"], callee_de["t_end"]) == (0.0, 0.8) and callee_ru["t"] >= callee_de["t"]
    timeline = ended["data"]["timeline"]
    assert timeline["callee"] and timeline["bot"] and "tr_callee" in timeline
    assert all(a < b <= ended["data"]["duration"] + 0.01 for segs in timeline.values() for a, b in segs)
    assert rig.tunnel == {"open": False, "opened": 1}, "tunnel must be closed once the call ends"
    assert {"call", "callee", "bot", "tr_callee"} <= set(ended["data"]["recordings"])
    rec = rig.home / "recordings" / call_id
    for name in ("call.mp3", "callee.mp3", "bot.mp3", "tr_callee.mp3"):
        assert (rec / name).stat().st_size > 0, name
    summary = await owner.wait_event("summary")
    assert summary["data"]["text"] == "Записал на вторник 14:00."
    cost = await owner.wait_event("cost")
    assert cost["data"]["twilio"] == 0.05 and cost["data"]["call"] > 0 and cost["data"]["translate_callee"] > 0

    assert cost["data"]["planner"] > 0
    assert rig.store.events(call_id)[0]["type"] == "plan"
    assert rig.store.events(call_id)[0]["data"]["plan"]["steps"][0]["id"] == 1

    row = rig.store.get_call(call_id)
    assert row["status"] == "completed" and row["consent"] is True
    assert row["summary"] == "Записал на вторник 14:00."
    assert row["cost_usd"] > 0.05
    # Translators were closed politely.
    assert oai.conn("tr_callee").of_type("session.close")


# ---------------------------------------------------------------- 2. ask_owner → voice answer


async def test_ask_owner_voice_answer(rig: Rig):
    oai = rig.oai
    call_id, owner, tw = await rig.start()
    await oai.callee_says("Wie ist Ihr Geburtsdatum?")  # the callee spoke: no silent-opening response

    rid = await oai.response_created()
    await oai.bot_says(WAIT_PHRASE, BOT_ULAW)
    await oai.tool_call("call", "ask_owner", {"question": "Какая у вас дата рождения?"})
    ask = await owner.wait_event("ask_owner", lambda d: d["question"] == "Какая у вас дата рождения?")
    await oai.wait_for("assistant", "conversation.item.create", message("system", "The bot asks the owner: Какая у вас дата рождения?"))
    read_out = await oai.wait_for("assistant", "response.create")
    assert read_out["response"]["output_modalities"] == ["audio"]

    cur = oai.cursor("call")
    fc = await oai.tool_call("assistant", "pass_to_caller", {"text_call": "Geburtsdatum: 3. März 1985", "note_owner": "дата рождения"})
    hint = await owner.wait_event("owner_hint")
    assert hint["data"]["text_call"] == "Geburtsdatum: 3. März 1985" and hint["data"]["note_owner"] == "дата рождения"
    assert hint["data"]["answers"] == [ask["data"]["ask_id"]]
    await oai.wait_for("assistant", "conversation.item.create", lambda e: e["item"].get("call_id") == fc)
    await oai.wait_for("call", "conversation.item.create", message("user", "[Owner] Geburtsdatum: 3. März 1985"), after=cur)

    # [1] is still speaking: the answer waits for response.done.
    await oai.assert_none("call", "response.create", within=0.3, after=cur)
    await oai.response_done(rid=rid)
    await oai.wait_for("call", "response.create", after=cur)
    assert not owner.events("ask_timeout")


# ---------------------------------------------------------------- 3. ask_owner timeout


@pytest.mark.parametrize("settings_overrides", [{"ask_owner_stall_s": 0.3, "ask_owner_fallback_s": 0.9}])
async def test_ask_owner_timeout(rig: Rig):
    oai = rig.oai
    call_id, owner, tw = await rig.start()
    await oai.callee_says("Und Ihre Versichertennummer?")
    rid = await oai.response_created()
    await oai.tool_call("call", "ask_owner", {"question": "Какой у вас номер страховки?"})
    await oai.response_done(rid=rid)
    ask = await owner.wait_event("ask_owner")

    await oai.wait_for("call", "conversation.item.create", message("system", "[System] The owner has not answered yet"))
    timeout = await owner.wait_event("ask_timeout", timeout=2)
    assert timeout["data"]["ask_id"] == ask["data"]["ask_id"]
    await oai.wait_for("call", "conversation.item.create", message("system", "[System] The owner cannot answer right now"))


# ---------------------------------------------------------------- 4. barge-in


async def test_barge_in(rig: Rig, monkeypatch):
    monkeypatch.setattr(session_mod, "BARGE_IN_GRACE_S", 0.15)
    oai = rig.oai
    call_id, owner, tw = await rig.start(auto_mark=False)  # Twilio has not played the bot audio yet
    await tw.send_media(5)
    await poll(lambda: len(oai.conn("call").of_type("input_audio_buffer.append")) == 5, what="appends")

    rid = await oai.response_created()
    item = await oai.bot_says("Wir hätten Dienstag um vierzehn Uhr frei, oder", BOT_ULAW)
    await tw.wait_for("mark", lambda m: m["mark"]["name"] == item)
    last = (await tw.send_media(10))[-1]  # 200 ms of the call go by while the bot is heard
    await oai.wait_for("call", "input_audio_buffer.append", lambda e: e["audio"] == last)

    # A backchannel ("Ja") that stops within the grace period does not cut the bot.
    cur = len(tw.messages)
    await oai.send("call", {"type": "input_audio_buffer.speech_started", "audio_start_ms": 260, "item_id": "item_ja"})
    await oai.send("call", {"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 270, "item_id": "item_ja"})
    await asyncio.sleep(0.3)
    assert not any(m.get("event") == "clear" for m in tw.messages[cur:])
    assert not oai.conn("call").of_type("conversation.item.truncate")
    assert not owner.events("barge_in")

    # Speech that goes on past the grace period does.
    await oai.send("call", {"type": "input_audio_buffer.speech_started", "audio_start_ms": 280, "item_id": "item_callee"})
    await tw.wait_for("clear", after=cur)
    await oai.wait_for("call", "response.cancel")
    trunc = await oai.wait_for("call", "conversation.item.truncate")
    assert trunc["item_id"] == item and trunc["content_index"] == 0 and trunc["audio_end_ms"] == 200
    barge = await owner.wait_event("barge_in")
    assert barge["data"]["played_ms"] == 200
    await owner.wait_live(lambda m: m.get("type") == "flush" and m.get("channel") == 2)
    await oai.response_done(rid=rid)


# ---------------------------------------------------------------- 5. no consent


@pytest.mark.parametrize("granted", [False, None])
async def test_no_consent_keeps_no_callee_audio(rig: Rig, granted):
    oai = rig.oai
    call_id, owner, tw = await rig.start()
    await tw.send_media(25)
    await oai.wait_conn("tr_callee")
    rid = await oai.response_created()
    await oai.bot_says("Ist es in Ordnung, wenn das Gespräch aufgezeichnet wird?", BOT_ULAW)
    if granted is not None:
        await oai.tool_call("call", "set_recording_consent", {"granted": granted})
        await owner.wait_event("consent", lambda d: d == {"granted": False})
    await oai.response_done(rid=rid)
    await oai.send("tr_callee", {"type": "session.output_transcript.delta", "delta": "Нет, не надо."})
    await oai.send("tr_callee", {"type": "session.output_audio.delta", "delta": base64.b64encode(RU_PCM).decode()})
    await owner.wait_binary(1)

    await tw.stop()
    ended = await owner.wait_event("ended")
    rec = rig.home / "recordings" / call_id
    assert (rec / "bot.mp3").exists() and "bot" in ended["data"]["recordings"]
    assert not (rec / "callee.mp3").exists() and not (rec / "tr_callee.mp3").exists()
    assert not {"callee", "tr_callee"} & set(ended["data"]["recordings"])


# ---------------------------------------------------------------- 6. security


async def test_security(rig: Rig):
    call_id = await rig.place_call()
    session = rig.session(call_id)

    tw = await rig.twilio(call_id, token="wrong")
    await poll(lambda: tw.closed.is_set(), what="stream closed")
    assert tw.ws.close_code == 1008
    assert session.twilio is None

    r = await rig.http.post("/twilio/status", params={"call_id": call_id, "token": "wrong"}, data={"CallStatus": "completed"})
    assert r.status_code == 403
    r = await rig.http.post("/twilio/status", params={"call_id": call_id, "token": session.token}, data={"CallStatus": "ringing"})
    assert r.status_code == 204 and session.status == "ringing"

    tunnel = {"x-forwarded-for": "203.0.113.7"}
    r = await rig.http.post("/api/calls", json={"number": "+49", "task": "x"}, headers=tunnel)
    assert r.status_code == 404
    assert (await rig.http.get("/api/calls", headers=tunnel)).status_code == 404
    assert (await rig.http.get("/healthz", headers=tunnel)).status_code == 200
    with pytest.raises(websockets.InvalidStatus):
        await websockets.connect(f"{rig.app.ws}/ws/calls/{call_id}", additional_headers=tunnel)


# ---------------------------------------------------------------- 7. callee interpreter only around speech


async def test_callee_translation_only_around_speech(rig: Rig, monkeypatch):
    monkeypatch.setattr(session_mod, "CALLEE_TAIL_MS", 100)
    oai = rig.oai
    call_id, owner, tw = await rig.start()
    tr = await oai.wait_conn("tr_callee")
    await tw.send_media(50)  # 1 s of silence: only the 0.5 s pre-roll ring buffer is kept
    await poll(lambda: len(oai.conn("call").of_type("input_audio_buffer.append")) == 50, what="appends")
    await asyncio.sleep(0.1)
    assert not tr.of_type("session.input_audio_buffer.append")

    await oai.send("call", {"type": "input_audio_buffer.speech_started", "audio_start_ms": 900, "item_id": "it1"})
    # The pre-roll (0.5 s = 2.5 chunks) goes out at once, in 200 ms chunks.
    await poll(lambda: len(tr.of_type("session.input_audio_buffer.append")) == 2, what="pre-roll chunks")
    await tw.send_media(20)  # 0.4 s of speech
    await poll(lambda: len(tr.of_type("session.input_audio_buffer.append")) >= 4, what="speech chunks")
    await oai.send("call", {"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 1400, "item_id": "it1"})
    await asyncio.sleep(0.05)
    await tw.send_media(25)  # 0.1 s tail, then the remainder is flushed and feeding stops
    await asyncio.sleep(0.2)
    n = len(tr.of_type("session.input_audio_buffer.append"))
    await tw.send_media(25)
    await asyncio.sleep(0.2)
    assert len(tr.of_type("session.input_audio_buffer.append")) == n
    secs = rig.session(call_id).tr_seconds["callee"]
    assert 0.9 < secs < 1.3, secs  # 0.5 pre-roll + 0.4 speech + ~0.1 tail, not the 2.4 s of the stream


# ---------------------------------------------------------------- 8. supervisor


async def test_supervisor_relay_nudge_progress(rig: Rig):
    oai = rig.oai
    call_id, owner, tw = await rig.start()
    session = rig.session(call_id)

    # Relay: the callee asked the owner something; [1] is idle → ask card + system item + response.create.
    rig.review_results.append({"relay_owner": "Спрашивают: тебе подходит вторник?", "done_steps": [1]})
    cur = oai.cursor("call")
    await oai.callee_says("Passt Max der Dienstag?")
    ask = await owner.wait_event("ask_owner")
    assert ask["data"]["source"] == "supervisor" and ask["data"]["question"] == "Спрашивают: тебе подходит вторник?"
    assert rig.reviews[0]["latest"] == "Passt Max der Dienstag?"
    assert "Callee: Passt Max der Dienstag?" in rig.reviews[0]["lines"]
    await oai.wait_for("call", "conversation.item.create", message("system", "[System] The app already passed this to Max"), after=cur)
    await oai.wait_for("call", "response.create", after=cur)
    prog = await owner.wait_event("plan_progress")
    assert prog["data"] == {"done": [1]}
    sup = await owner.wait_event("supervisor")
    assert sup["data"]["relay_owner"] and sup["data"]["done_steps"] == [1]
    await oai.wait_for("assistant", "conversation.item.create", message("system", "The bot asks the owner: Спрашивают"))

    # Same relay again while the ask is pending: no duplicate. Nudge: system item only, no response.create.
    rid = await oai.response_created()
    await oai.response_done(rid=rid)
    await asyncio.sleep(0.1)
    rig.review_results.append({"relay_owner": "Спрашивают: тебе подходит вторник?", "nudge": "Step 2 is open: confirm the slot."})
    cur = oai.cursor("call")
    await oai.callee_says("Hallo?")
    await oai.wait_for("call", "conversation.item.create", message("system", "[System] Step 2 is open: confirm the slot."), after=cur)
    await oai.assert_none("call", "response.create", within=0.3, after=cur)
    assert len(owner.events("ask_owner")) == 1
    assert len(session.asks) == 1

    # Empty review: no supervisor event.
    n = len(owner.events("supervisor"))
    await oai.callee_says("Okay.")
    await poll(lambda: len(rig.reviews) == 3, what="third review")
    await asyncio.sleep(0.1)
    assert len(owner.events("supervisor")) == n


async def test_plan_endpoint_and_client_plan(rig: Rig):
    r = await rig.http.post("/api/plan", json={"task": "Zahnarzt"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plan"]["steps"][1]["do_owner"] == "Подтвердить время." and body["cost_usd"] > 0
    assert (await rig.http.post("/api/precheck", json={"task": "x"})).status_code in (404, 405)

    plan = {**body["plan"], "steps": [{"do": "Only step"}]}
    r = await rig.http.post("/api/calls", json={"number": "+491701234567", "task": "Zahnarzt", "plan": plan, "plan_usage": body["usage"]})
    assert r.status_code == 200, r.text
    assert rig.plans == ["Zahnarzt"]  # not planned again
    call_id = r.json()["id"]
    first = rig.store.events(call_id)[0]
    assert first["type"] == "plan" and first["data"]["plan"]["steps"] == [{"id": 1, "do": "Only step", "do_owner": "Only step"}]
    assert rig.session(call_id).costs.items["planner"] > 0


# ---------------------------------------------------------------- 8. configurable languages


@pytest.mark.parametrize("settings_overrides", [{"owner_language": "fr"}])
async def test_other_languages_en_fr(rig: Rig):
    """call_lang=en per call, owner_lang=fr from settings: every session, event and prompt follows them."""
    oai = rig.oai
    r = await rig.http.post("/api/calls", json={"number": "+441701234567", "task": "Book a table for two.", "call_lang": "en"})
    assert r.status_code == 200, r.text
    call_id = r.json()["id"]
    for role in ("call", "assistant"):
        await oai.wait_for(role, "session.update")
    await poll(lambda: sum(1 for c in oai.conns if c.role == "translator") == 2, what="two translators")
    row = rig.store.get_call(call_id)
    assert (row["call_lang"], row["owner_lang"]) == ("en", "fr")
    plan_ev = rig.store.events(call_id)[0]
    assert plan_ev["type"] == "plan" and plan_ev["data"]["call_lang"] == "en" and plan_ev["data"]["owner_lang"] == "fr"

    call_sess = oai.conn("call").events[0]["session"]
    assert call_sess["audio"]["input"]["transcription"]["language"] == "en"
    assert "Speak only English" in call_sess["instructions"] and "always speak English" in call_sess["instructions"]
    assert "KI-Assistent" not in call_sess["instructions"]
    ask_tool = next(t for t in call_sess["tools"] if t["name"] == "ask_owner")
    assert "French" in ask_tool["description"] and "question" in ask_tool["parameters"]["properties"]
    asst = oai.conn("assistant").events[0]["session"]
    assert asst["audio"]["input"]["transcription"]["language"] == "fr"
    assert "French" in asst["instructions"] and "English" in asst["instructions"]
    for role in ("tr_callee", "tr_bot"):
        assert oai.conn(role).events[0]["session"]["audio"]["output"]["language"] == "fr"

    owner = await rig.owner(call_id)
    tw = await rig.twilio(call_id)
    await owner.wait_event("stream_started")
    callee_item = await oai.callee_says("Hello, Luigi's, how can I help?")
    await owner.wait_event("utterance", lambda d: d["speaker"] == "callee" and d["lang"] == "en" and d["line_id"] == callee_item)
    await oai.send("tr_callee", {"type": "session.output_transcript.delta", "delta": "Bonjour, chez Luigi."})
    await owner.wait_live(lambda m: m.get("speaker") == "callee" and m.get("lang") == "fr")
    await owner.wait_event("utterance", lambda d: d["speaker"] == "callee" and d["lang"] == "fr")

    # A silent ask_owner: the bot is told to say the English wait phrase.
    cur = oai.cursor("call")
    await oai.tool_call("call", "ask_owner", {"question": "Pour quelle heure ?"})
    resp = await oai.wait_for("call", "response.create", lambda e: "Right now" in e["response"].get("instructions", ""), after=cur)
    assert "One moment, let me just check." in resp["response"]["instructions"]
    read_out = await oai.wait_for("assistant", "response.create")
    assert "in French" in read_out["response"]["instructions"]
    await tw.stop()
    await owner.wait_event("ended")


@pytest.mark.parametrize("settings_overrides", [{"owner_language": "en"}])
async def test_same_language_opens_no_translators(rig: Rig):
    r = await rig.http.post("/api/calls", json={"number": "+441701234567", "task": "Ask about opening hours.", "call_lang": "en"})
    assert r.status_code == 200, r.text
    for role in ("call", "assistant"):
        await rig.oai.wait_for(role, "session.update")
    await asyncio.sleep(0.2)
    assert not [c for c in rig.oai.conns if c.role == "translator"]
    bad = await rig.http.post("/api/plan", json={"task": "x", "call_lang": "xx"})
    assert bad.status_code == 400


def test_old_events_still_derive(tmp_path):
    """Calls stored before the field rename (de/ru, *_ru/*_de fields) still feed "Call back" context and the UI."""
    import sqlite3

    from caller.session import call_langs, transcript_text
    from caller.store import Store

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.executescript(
        "CREATE TABLE calls (id TEXT PRIMARY KEY, created_at REAL NOT NULL, number TEXT NOT NULL, task TEXT NOT NULL,"
        " context TEXT NOT NULL DEFAULT '', parent_id TEXT, twilio_sid TEXT, status TEXT NOT NULL DEFAULT 'created',"
        " started_at REAL, ended_at REAL, consent INTEGER, summary_ru TEXT, cost_usd REAL, cost_json TEXT);"
        "INSERT INTO calls (id, created_at, number, task, summary_ru) VALUES ('old', 1, '+49', 'Termin', 'Записал.');"
    )
    con.commit()
    con.close()
    st = Store(db)
    old = st.get_call("old")
    assert old["summary"] == "Записал." and (old["call_lang"], old["owner_lang"]) == ("de", "ru")
    for type_, data in [
        ("plan", {"plan": {"steps": [{"id": 1, "do": "Ask", "do_ru": "Спросить"}], "summary_ru": "План"}}),
        ("utterance", {"speaker": "callee", "lang": "de", "text": "Guten Tag"}),
        ("utterance", {"speaker": "callee", "lang": "ru", "text": "Добрый день"}),
        ("ask_owner", {"ask_id": "a", "question_ru": "Когда?"}),
        ("owner_hint", {"text_de": "Dienstag", "note_ru": "вторник"}),
        ("supervisor", {"relay_ru": "x", "nudge": "", "done_steps": []}),
        ("summary", {"text_ru": "Записал."}),
    ]:
        st.append_event("old", type_, data)
    evs = st.events("old")
    assert call_langs(evs) == ("de", "ru")
    assert transcript_text(evs) == "Callee: Guten Tag\n[Bot asked owner] Когда?\n[Owner hint] Dienstag"
