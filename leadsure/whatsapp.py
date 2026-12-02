"""WhatsApp Business Cloud API. Failed sends go to the outbox and are retried by the worker.

Note: messages a business starts (outside the customer's 24h reply window) must use
a Meta-approved template. Create templates like `booking_confirmation` and
`owner_alert` in WhatsApp Manager, then set their names in .env.
"""

from __future__ import annotations

import logging
import os

import httpx

from . import db

log = logging.getLogger("leadsure.whatsapp")
GRAPH = "https://graph.facebook.com/v21.0"


def _to(phone: str) -> str:
    return phone.replace("+", "").replace(" ", "")


async def _post(payload: dict) -> None:
    token = os.environ["WHATSAPP_TOKEN"]
    phone_id = os.environ["WHATSAPP_PHONE_NUMBER_ID"]
    async with httpx.AsyncClient(timeout=8) as client:
        r = await client.post(
            f"{GRAPH}/{phone_id}/messages",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
        r.raise_for_status()


def template_payload(phone: str, template: str, params: list[str], lang: str = "en") -> dict:
    return {
        "messaging_product": "whatsapp",
        "to": _to(phone),
        "type": "template",
        "template": {
            "name": template,
            "language": {"code": lang},
            "components": [
                {"type": "body", "parameters": [{"type": "text", "text": p} for p in params]}
            ],
        },
    }


async def send_template(phone: str, template: str, params: list[str], lang: str = "en") -> bool:
    """Try now; on any failure, queue for retry. Never raises — a call must not break on WhatsApp."""
    payload = template_payload(phone, template, params, lang)
    if not os.getenv("WHATSAPP_TOKEN"):
        log.info("WhatsApp not configured; queued %s for %s", template, phone)
        db.enqueue("whatsapp", payload)
        return False
    try:
        await _post(payload)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("WhatsApp send failed, queued: %s", e)
        db.enqueue("whatsapp", payload)
        return False


async def flush_outbox() -> int:
    sent = 0
    for item in db.pending_outbox(kind="whatsapp"):
        try:
            import json

            await _post(json.loads(item["payload"]))
            db.mark_outbox(item["id"], ok=True)
            sent += 1
        except Exception as e:  # noqa: BLE001
            db.mark_outbox(item["id"], ok=False, error=str(e)[:300])
    return sent
