"""Supervisor: a cheap text model checks each callee turn against the plan (side path, never delays [1])."""

from __future__ import annotations

import json
import re

from . import llm
from .config import Settings
from .prompts import call_lang_of, owner_lang_of, render_plan, supervisor_system


def build_input(plan: dict, done: set[int], transcript_lines: list[str], pending_asks: list[str], latest: str, call_lang: str = "de") -> str:
    steps = "\n".join(f"  [{'x' if st['id'] in done else ' '}] {st['id']}. {st['do']}" for st in plan.get("steps") or [])
    plan_text = render_plan({k: v for k, v in plan.items() if k not in ("steps", "opening", "opening_de")}, call_lang)
    asks = "\n".join(f"- {q}" for q in pending_asks) or "(none)"
    return (
        f"# Plan\n{plan_text}\nSteps ([x] = done):\n{steps or '  (none)'}\n\n"
        "# Transcript so far (last lines)\n" + ("\n".join(transcript_lines) or "(empty)") + "\n\n"
        f"# Questions already sent to the owner, unanswered\n{asks}\n\n"
        f"# Callee's latest turn\n{latest}"
    )


def parse(text: str) -> dict:
    try:
        data = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip()))
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    done = []
    for x in data.get("done_steps") or []:
        try:
            done.append(int(x))
        except (TypeError, ValueError):
            pass
    return {"relay_owner": str(data.get("relay_owner") or data.get("relay_ru") or "").strip(), "done_steps": done, "nudge": str(data.get("nudge") or "").strip()}


async def review(
    s: Settings, plan: dict, transcript_lines: list[str], pending_asks: list[str], latest: str, done: set[int] | None = None,
    call_lang: str | None = None,
) -> tuple[dict, dict]:
    """({relay_owner, done_steps, nudge}, usage)."""
    cl = call_lang_of(s, call_lang)
    user = build_input(plan or {}, done or set(), transcript_lines, pending_asks, latest, cl)
    text, usage = await llm._chat(s, supervisor_system(cl, owner_lang_of(s)), user, json_mode=True, model=s.supervisor_model, reasoning_effort="low", timeout=30)
    return parse(text), usage
