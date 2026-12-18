"""The owner's mic is recorded only around speech the assistant's VAD detected (plus a short pre-roll)."""

from caller.config import Settings
from caller.session import OWNER_PREROLL_CHUNKS, CallSession
from caller.store import Store

CHUNK = b"\x10\x00" * 2400  # 100 ms of PCM16 @ 24 kHz


async def test_owner_audio_recorded_only_while_speaking(tmp_path):
    store = Store(tmp_path / "t.db")
    session = CallSession(Settings(), store, store.create_call("+49", "task"))

    for _ in range(30):  # 3 s of room noise, nobody talking
        await session._owner_audio(CHUNK)
    assert "owner" not in session.recorder.tracks

    await session._on_assistant_event({"type": "input_audio_buffer.speech_started", "item_id": "it1"})
    track = session.recorder.tracks["owner"]
    assert len(track.buf) > 0  # pre-roll written on speech start, not the whole 3 s
    written_before = sum(1 for i in range(0, len(track.buf), 2) if track.buf[i : i + 2] != b"\0\0")
    assert written_before <= OWNER_PREROLL_CHUNKS * 2400

    await session._owner_audio(CHUNK)
    await session._on_assistant_event({"type": "input_audio_buffer.speech_stopped", "item_id": "it1"})
    size = len(track.buf)
    for _ in range(10):
        await session._owner_audio(CHUNK)
    assert len(track.buf) == size  # silence after speech is not recorded
