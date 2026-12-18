"""Price table (USD, Dec 2026 — from the OpenAI model pages; verify against a real bill) and cost accounting."""

from __future__ import annotations

from dataclasses import dataclass, field

# per 1M tokens: text_in, text_cached, text_out, audio_in, audio_cached, audio_out
TOKEN_PRICES = {
    "gpt-realtime-2.1": (4.0, 0.40, 24.0, 32.0, 0.40, 64.0),
    "gpt-realtime-2.1-mini": (0.60, 0.06, 2.40, 10.0, 0.30, 20.0),
}
PER_MINUTE = {"gpt-realtime-translate": 0.034, "gpt-realtime-whisper": 0.017}
# Chat models for planner/supervisor/summary: (in, out) per 1M tokens. Tiny amounts; unknown models count as 0.
CHAT_PRICES = {"gpt-5.4-mini": (0.75, 4.5), "gpt-5.6-terra": (2.0, 12.0), "gpt-5.6-luna": (0.2, 1.2)}


def realtime_usage_cost(model: str, usage: dict) -> float:
    p = TOKEN_PRICES.get(model)
    if not p or not usage:
        return 0.0
    i = usage.get("input_token_details") or {}
    o = usage.get("output_token_details") or {}
    cached = i.get("cached_tokens_details") or {}
    text_cached = cached.get("text_tokens", 0)
    audio_cached = cached.get("audio_tokens", 0)
    text_in = max(0, i.get("text_tokens", 0) - text_cached)
    audio_in = max(0, i.get("audio_tokens", 0) - audio_cached)
    total = (
        text_in * p[0]
        + text_cached * p[1]
        + o.get("text_tokens", 0) * p[2]
        + audio_in * p[3]
        + audio_cached * p[4]
        + o.get("audio_tokens", 0) * p[5]
    )
    return total / 1_000_000


def transcription_usage_cost(model: str, usage: dict | None) -> float:
    if not usage:
        return 0.0
    if usage.get("type") == "duration":
        return usage.get("seconds", 0) / 60 * PER_MINUTE.get(model, 0.0)
    return 0.0  # token-billed transcription usage: not priced here


@dataclass
class CostMeter:
    items: dict[str, float] = field(default_factory=dict)

    def add(self, key: str, usd: float) -> None:
        if usd:
            self.items[key] = self.items.get(key, 0.0) + usd

    def add_minutes(self, key: str, model: str, seconds: float) -> None:
        self.add(key, seconds / 60 * PER_MINUTE.get(model, 0.0))

    def chat(self, key: str, model: str, usage: dict) -> None:
        p = CHAT_PRICES.get(model)
        if p and usage:
            self.add(key, (usage.get("prompt_tokens", 0) * p[0] + usage.get("completion_tokens", 0) * p[1]) / 1e6)

    @property
    def total(self) -> float:
        return sum(self.items.values())

    def as_dict(self) -> dict:
        return {**{k: round(v, 4) for k, v in self.items.items()}, "total": round(self.total, 4)}
