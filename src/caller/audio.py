"""Audio format helpers. Twilio speaks μ-law 8 kHz; browser playback and some models use PCM16 24 kHz."""

from __future__ import annotations

import audioop
import base64


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(data: str) -> bytes:
    return base64.b64decode(data)


def ulaw_to_pcm16(data: bytes) -> bytes:
    return audioop.ulaw2lin(data, 2)


def pcm16_to_ulaw(data: bytes) -> bytes:
    return audioop.lin2ulaw(data, 2)


class Resampler:
    """Stateful PCM16 mono resampler (keeps filter state across chunks, so no clicks at chunk borders)."""

    def __init__(self, src_rate: int, dst_rate: int):
        self.src_rate, self.dst_rate = src_rate, dst_rate
        self._state = None

    def __call__(self, pcm: bytes) -> bytes:
        if self.src_rate == self.dst_rate or not pcm:
            return pcm
        out, self._state = audioop.ratecv(pcm, 2, 1, self.src_rate, self.dst_rate, self._state)
        return out


def ulaw8k_to_pcm24k(resampler: Resampler, data: bytes) -> bytes:
    return resampler(ulaw_to_pcm16(data))
