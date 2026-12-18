"""Plain (non-realtime) text calls: post-call summary; shared by planner/supervisor."""

from __future__ import annotations

import httpx

from .config import Settings
from .prompts import owner_lang_of, summary_system

async def _chat(
    s: Settings,
    system: str,
    user: str,
    json_mode: bool = False,
    model: str | None = None,
    reasoning_effort: str | None = None,
    timeout: float = 60,
) -> tuple[str, dict]:
    body: dict = {
        "model": model or s.summary_model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    if reasoning_effort:
        body["reasoning_effort"] = reasoning_effort
    async with httpx.AsyncClient(timeout=timeout) as http:
        r = await http.post(
            f"{s.openai_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {s.openai_api_key}"},
            json=body,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code} from {body['model']}: {r.text[:300]}")
        data = r.json()
    return data["choices"][0]["message"]["content"] or "", data.get("usage", {})


async def summarize(s: Settings, task: str, transcript: str, owner_lang: str | None = None) -> tuple[str, dict]:
    return await _chat(s, summary_system(owner_lang or owner_lang_of(s)), f"Task:\n{task}\n\nTranscript:\n{transcript}")
