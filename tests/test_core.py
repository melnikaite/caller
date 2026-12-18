import audioop

from caller.audio import Resampler, pcm16_to_ulaw, ulaw_to_pcm16
from caller.recorder import Recorder
from caller.store import Store


def test_store_roundtrip(tmp_path):
    st = Store(tmp_path / "t.db")
    cid = st.create_call("+4930123", "Termin buchen")
    st.append_event(cid, "utterance", {"speaker": "callee", "text": "Guten Tag"})
    st.append_event(cid, "status", {"status": "in-progress"})
    st.update_call(cid, status="completed", consent=1, cost_json='{"total": 0.4}')
    call = st.get_call(cid)
    assert call["consent"] is True and call["cost"] == {"total": 0.4}
    evs = st.events(cid)
    assert [e["type"] for e in evs] == ["utterance", "status"]
    assert st.events(cid, after_id=evs[0]["id"])[0]["type"] == "status"
    assert st.list_calls()[0]["id"] == cid


def test_ulaw_roundtrip_and_resample():
    pcm = audioop.mul(b"\x00\x10" * 160, 2, 1)
    back = ulaw_to_pcm16(pcm16_to_ulaw(pcm))
    assert len(back) == len(pcm)
    up = Resampler(8000, 24000)
    out = up(pcm) + up(pcm)
    assert abs(len(out) - 2 * 3 * len(pcm)) <= 8


def test_recorder_playback_cursor_and_clear(tmp_path):
    rec = Recorder(started_at=0)
    rec.now = lambda: 1.0  # type: ignore[method-assign]
    second = b"\x01\x00" * 8000
    rec.append_playback("bot", 8000, second)
    rec.append_playback("bot", 8000, second)  # queued after the first, not overlapping
    assert rec.tracks["bot"].cursor == 3.0
    rec.now = lambda: 2.5  # type: ignore[method-assign]
    rec.clear_playback("bot")  # barge-in: unplayed tail is dropped
    assert len(rec.tracks["bot"].buf) == int(2.5 * 8000) * 2
    rec.write_at("callee", 8000, 0.0, second)
    files = rec.save(tmp_path)
    assert set(files) == {"bot", "callee", "call"}
    assert (tmp_path / "call.mp3").stat().st_size > 1000


def test_planner_normalize_and_errors():
    import pytest

    from caller import planner, supervisor

    p = planner.parse('```json\n{"callee": {"address": "du"}, "steps": ["Say hi", {"id": "x", "do": "Ask", "do_ru": "Спросить"}, {}]}\n```')
    assert p["callee"]["address"] == "informal" and p["missing_owner"] == [] and p["summary_owner"] == ""
    assert p["steps"] == [{"id": 1, "do": "Say hi", "do_owner": "Say hi"}, {"id": 2, "do": "Ask", "do_owner": "Спросить"}]
    new = planner.parse('{"callee": {"address": "formal"}, "steps": [{"do": "Ask", "do_owner": "Demander"}], "opening": "Bonjour", "wait_phrase": "Un instant."}')
    assert new["callee"]["address"] == "formal" and new["opening"] == "Bonjour" and new["wait_phrase"] == "Un instant."
    with pytest.raises(planner.PlanError):
        planner.parse("not json")
    assert supervisor.parse('{"relay_ru": " x ", "done_steps": ["2", "a"]}') == {"relay_owner": "x", "done_steps": [2], "nudge": ""}
    assert supervisor.parse('{"relay_owner": "y"}')["relay_owner"] == "y"
    assert supervisor.parse("garbage") == {"relay_owner": "", "done_steps": [], "nudge": ""}


def test_prompts_are_task_and_person_neutral():
    """Examples from early test calls must not leak into unrelated calls; the owner name comes from settings."""
    from caller import prompts
    from caller.config import Settings

    s = Settings(owner_name="Alex Example")
    call = prompts.call_instructions(s, "task")
    texts = [call, prompts.PLANNER_SYSTEM, prompts.SUPERVISOR_SYSTEM, prompts.SUMMARY_SYSTEM,
             prompts.assistant_instructions(s, "task")]
    for cl, ol in (("en", "fr"), ("fr", "en"), ("ja", "es")):
        s2 = Settings(owner_name="Alex Example", owner_language=ol)
        texts += [prompts.call_instructions(s2, "task", call_lang=cl), prompts.planner_system(cl, ol), prompts.supervisor_system(cl, ol),
                  prompts.summary_system(ol), prompts.assistant_instructions(s2, "task", cl)]
    banned = ["Katarina", "Катарин", "Eugene", "Евген", "Brot", "хлеб", "Zähne", "wife", "страхов", "Versicher"]
    for text in texts:
        for word in banned:
            assert word.lower() not in text.lower(), word
    assert "Alex" in call and "KI-Assistent von Alex" in call


def test_doctor_languages():
    from caller.config import Settings
    from caller.doctor import check_languages

    assert check_languages(Settings()).ok
    assert check_languages(Settings(call_language="en", owner_language="fr", timezone="Europe/Paris")).ok
    bad = check_languages(Settings(owner_language="uk"))
    assert not bad.ok and "gpt-realtime-translate" in bad.detail
    assert not check_languages(Settings(call_language="xx")).ok
    assert not check_languages(Settings(timezone="Mars/Base")).ok


def test_twilio_geo_permissions(monkeypatch):
    """Doctor checks the CALLER_ID's country; a blocked destination becomes a clear error (Twilio stubbed)."""
    import asyncio
    from types import SimpleNamespace as NS

    import pytest

    from caller import doctor, telephony
    from caller.config import Settings

    allowed = {"DE": True, "FR": False}

    class Blocked(Exception):
        code = 21215

    def calls_create(**kw):
        raise Blocked("Account not authorized to call")

    fake = NS(
        lookups=NS(v2=NS(phone_numbers=lambda n: NS(fetch=lambda: NS(country_code="FR" if n.startswith("+33") else "DE")))),
        voice=NS(v1=NS(dialing_permissions=NS(countries=lambda iso: NS(fetch=lambda: NS(low_risk_numbers_enabled=allowed[iso]))))),
        calls=NS(create=calls_create),
    )
    monkeypatch.setattr(telephony, "client", lambda s: fake)
    monkeypatch.setattr(telephony, "caller_id_verified", lambda s: True)
    fake.api = NS(v2010=NS(account=NS(balance=NS(fetch=lambda: NS(balance="5", currency="USD")))))
    s = Settings(twilio_account_sid="AC", twilio_api_key_sid="SK", twilio_api_key_secret="x", caller_id="+4917000")
    geo = next(c for c in doctor.check_twilio(s) if c.name == "geo permissions")
    assert geo.ok and "calls to DE allowed" in geo.detail
    s2 = Settings(twilio_account_sid="AC", twilio_api_key_sid="SK", twilio_api_key_secret="x", caller_id="+3361234")
    assert not next(c for c in doctor.check_twilio(s2) if c.name == "geo permissions").ok
    with pytest.raises(telephony.GeoPermissionError, match="calls to FR"):
        asyncio.run(telephony.place_call(s, "+33612345678", "id", "tok", "h.test"))


def test_calling_code():
    from caller.telephony import calling_code

    assert [calling_code(n) for n in ("+4915112345", "+12125550100", "+74951234567", "+380441234567", "+33612345678", "")] == ["49", "1", "7", "380", "33", ""]
