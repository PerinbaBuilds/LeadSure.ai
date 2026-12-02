"""After every call: summary, lead score, QA grade, owner alert for hot leads."""

from __future__ import annotations

import json
import logging
import os

from openai import AsyncOpenAI

from . import db, providers, whatsapp
from .config import ClientConfig

log = logging.getLogger("leadsure.postcall")

ANALYSIS_PROMPT = """You analyse a phone call between a business's AI receptionist and a caller.
Return JSON with exactly these keys:
- summary: 2-3 plain sentences for the business owner
- intent: one of booking, enquiry, complaint, emergency, spam, other
- lead_score: hot (ready to buy/book now), warm (interested, needs follow-up), cold (no real intent)
- caller_name: string or null
- need: short phrase of what they wanted, or null
- next_action: one short instruction for the team
- outcome: booked, callback, transferred, info_only, dropped
- qa_score: integer 1-10 for the AI receptionist's performance
- qa_flags: list of short strings for problems (wrong facts, repeated questions, interrupted caller,
  robotic tone, missed booking chance, slow to help). Empty list if none.
"""


def _transcript_text(history: dict) -> str:
    lines = []
    for item in history.get("items", []):
        if item.get("type") != "message":
            continue
        role = item.get("role")
        text = " ".join(c for c in item.get("content", []) if isinstance(c, str)).strip()
        if text and role in ("user", "assistant"):
            lines.append(f"{'Caller' if role == 'user' else 'Agent'}: {text}")
    return "\n".join(lines)


async def analyse_call(cfg: ClientConfig, call_id: str, phone: str | None, history: dict) -> dict:
    transcript = _transcript_text(history)
    if not transcript:
        db.finish_call(call_id, outcome="dropped", transcript=history)
        return {}
    try:
        backend = providers.analysis_backend()
        client = AsyncOpenAI(api_key=backend.get("api_key"), base_url=backend.get("base_url"))
        resp = await client.chat.completions.create(
            model=backend["model"],
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": ANALYSIS_PROMPT},
                {"role": "user", "content": f"Business: {cfg.business_name}\n\n{transcript}"},
            ],
        )
        result = json.loads(resp.choices[0].message.content)
    except Exception as e:  # noqa: BLE001
        log.exception("analysis failed: %s", e)
        db.finish_call(call_id, transcript=history, outcome="analysis_failed")
        return {}

    db.finish_call(
        call_id,
        transcript=history,
        summary=result.get("summary"),
        intent=result.get("intent"),
        score=result.get("lead_score"),
        qa_score=result.get("qa_score"),
        qa_flags=result.get("qa_flags", []),
        outcome=result.get("outcome"),
    )
    if phone:
        db.upsert_lead(
            cfg.client_id, phone,
            name=result.get("caller_name"), need=result.get("need"), score=result.get("lead_score"),
        )

    if result.get("lead_score") == "hot" and cfg.owner_whatsapp:
        await whatsapp.send_template(
            cfg.owner_whatsapp,
            os.getenv("WA_TEMPLATE_OWNER_ALERT", "owner_alert"),
            [result.get("caller_name") or "Caller", phone or "unknown", result.get("summary", "")[:500]],
        )
    return result
