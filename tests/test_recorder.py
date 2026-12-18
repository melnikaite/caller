from __future__ import annotations

import struct

from caller.recorder import voiced_segments

RATE = 8000


def tone(seconds: float, amp: int = 3000) -> bytes:
    n = int(seconds * RATE)
    return struct.pack(f"<{n}h", *((amp if i % 2 else -amp) for i in range(n)))


def silence(seconds: float) -> bytes:
    return bytes(int(seconds * RATE) * 2)


def test_voiced_segments_merges_short_gaps_and_drops_blips():
    pcm = silence(1) + tone(1) + silence(0.3) + tone(0.5) + silence(2) + tone(0.1) + silence(1) + tone(0.4, amp=100)
    assert voiced_segments(pcm, RATE) == [[1.0, 2.8]]


def test_voiced_segments_separates_long_gaps():
    pcm = tone(0.5) + silence(1) + tone(0.5)
    assert voiced_segments(pcm, RATE) == [[0.0, 0.5], [1.5, 2.0]]
    assert voiced_segments(b"", RATE) == []
