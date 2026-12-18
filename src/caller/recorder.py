"""Per-track recordings placed on one wall-clock timeline, written as MP3 when the call ends.

Inbound audio is placed at its own timestamp. Generated audio (bot, interpreters) arrives faster than
real time, so it is appended at a playback cursor that never runs behind the wall clock; a barge-in
(`clear`) cuts everything after "now", because Twilio drops what it has not played yet.
"""

from __future__ import annotations

import audioop
import time
from dataclasses import dataclass, field
from pathlib import Path

import lameenc

from .audio import Resampler


@dataclass
class Track:
    rate: int
    buf: bytearray = field(default_factory=bytearray)
    cursor: float = 0.0  # seconds from call start where the next generated chunk starts

    def _offset(self, t: float) -> int:
        return max(0, int(t * self.rate)) * 2

    def write_at(self, t: float, pcm: bytes) -> None:
        start = self._offset(t)
        end = start + len(pcm)
        if len(self.buf) < end:
            self.buf.extend(b"\0" * (end - len(self.buf)))
        self.buf[start:end] = pcm

    def cut_after(self, t: float) -> None:
        del self.buf[self._offset(t) :]
        self.cursor = min(self.cursor, t)


class Recorder:
    def __init__(self, started_at: float | None = None):
        self.t0 = started_at or time.time()
        self.tracks: dict[str, Track] = {}

    def now(self) -> float:
        return time.time() - self.t0

    def track(self, name: str, rate: int) -> Track:
        if name not in self.tracks:
            self.tracks[name] = Track(rate)
        return self.tracks[name]

    def write_at(self, name: str, rate: int, t: float, pcm: bytes) -> None:
        self.track(name, rate).write_at(t, pcm)

    def write_live(self, name: str, rate: int, pcm: bytes) -> None:
        """Audio that is happening right now (e.g. the owner's mic)."""
        self.write_at(name, rate, self.now() - len(pcm) / 2 / rate, pcm)

    def append_playback(self, name: str, rate: int, pcm: bytes) -> tuple[float, float]:
        """Places generated audio at the playback cursor; returns where it landed (start, end) in seconds."""
        tr = self.track(name, rate)
        start = max(tr.cursor, self.now())
        tr.write_at(start, pcm)
        tr.cursor = start + len(pcm) / 2 / rate
        return start, tr.cursor

    def clear_playback(self, name: str) -> None:
        if name in self.tracks:
            self.tracks[name].cut_after(self.now())

    def drop(self, name: str) -> None:
        self.tracks.pop(name, None)

    def save(self, directory: Path, stereo: tuple[str, str] = ("callee", "bot")) -> dict[str, str]:
        """Writes `<track>.mp3` per track and `call.mp3` (left/right = `stereo`). Returns name → filename."""
        directory.mkdir(parents=True, exist_ok=True)
        files = {}
        for name, tr in self.tracks.items():
            if tr.buf:
                (directory / f"{name}.mp3").write_bytes(_mp3(bytes(tr.buf), tr.rate, 1))
                files[name] = f"{name}.mp3"
        left, right = (self.tracks.get(n) for n in stereo)
        if left or right:
            rate = 8000
            lpcm = _at_rate(left, rate)
            rpcm = _at_rate(right, rate)
            n = max(len(lpcm), len(rpcm))
            lpcm, rpcm = lpcm.ljust(n, b"\0"), rpcm.ljust(n, b"\0")
            inter = audioop.add(audioop.tostereo(lpcm, 2, 1, 0), audioop.tostereo(rpcm, 2, 0, 1), 2)
            (directory / "call.mp3").write_bytes(_mp3(inter, rate, 2))
            files["call"] = "call.mp3"
        return files


def voiced_segments(
    pcm: bytes, rate: int, window_s: float = 0.1, threshold: float = 300, merge_gap_s: float = 0.6, min_len_s: float = 0.25
) -> list[list[float]]:
    """[[start, end], ...] in seconds where PCM16 mono has voice: RMS per window above `threshold`,
    gaps shorter than `merge_gap_s` merged, segments shorter than `min_len_s` dropped."""
    step = max(2, int(rate * window_s) * 2)
    segs: list[list[float]] = []
    for off in range(0, len(pcm) - 1, step):
        chunk = bytes(pcm[off : off + step])
        if len(chunk) % 2:
            chunk = chunk[:-1]
        if not chunk or audioop.rms(chunk, 2) < threshold:
            continue
        a, b = off / 2 / rate, (off + len(chunk)) / 2 / rate
        if segs and a - segs[-1][1] < merge_gap_s:
            segs[-1][1] = b
        else:
            segs.append([a, b])
    return [[round(a, 2), round(b, 2)] for a, b in segs if b - a >= min_len_s]


def _at_rate(tr: Track | None, rate: int) -> bytes:
    if tr is None:
        return b""
    return Resampler(tr.rate, rate)(bytes(tr.buf))


def _mp3(pcm: bytes, rate: int, channels: int) -> bytes:
    enc = lameenc.Encoder()
    enc.set_bit_rate(32 if rate <= 8000 else 64)
    enc.set_in_sample_rate(rate)
    enc.set_channels(channels)
    enc.set_quality(5)
    return bytes(enc.encode(pcm) + enc.flush())
