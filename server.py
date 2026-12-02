"""Lead intake webhook. Website forms, Meta lead ads (via Zapier/Make/n8n) or a CRM POST here.

Run:  uvicorn server:app --host 0.0.0.0 --port 8080
Owner dashboard: http://<host>:8080/dashboard  (token = DASHBOARD_TOKEN)

POST /webhooks/lead
Header: X-LeadSure-Key: <LEADSURE_WEBHOOK_KEY>
Body:   {"phone": "+919812345678", "name": "Ravi", "need": "Teeth cleaning",
         "source": "website form", "consent": true}
"""

from __future__ import annotations

import hmac
import os
import re
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from leadsure import db, followups
from leadsure.dashboard import router as dashboard_router
from leadsure.config import load_config

load_dotenv()


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(title="LeadSure.ai intake", lifespan=lifespan)
app.include_router(dashboard_router)
PHONE_RE = re.compile(r"^\+[1-9]\d{9,14}$")


class LeadIn(BaseModel):
    phone: str = Field(..., description="E.164 format, e.g. +919812345678")
    name: str | None = None
    need: str | None = None
    source: str = "website form"
    consent: bool = Field(False, description="The person agreed to be called back")
    client_id: str | None = None


def normalise_phone(raw: str) -> str:
    digits = re.sub(r"[^\d+]", "", raw)
    if digits.startswith("0"):
        digits = digits[1:]
    if not digits.startswith("+"):
        digits = "+91" + digits if len(digits) == 10 else "+" + digits
    return digits


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.post("/webhooks/lead", status_code=202)
def intake(lead: LeadIn, x_leadsure_key: str = Header(default="")) -> dict:
    expected = os.getenv("LEADSURE_WEBHOOK_KEY", "")
    if not expected or not hmac.compare_digest(x_leadsure_key, expected):
        raise HTTPException(status_code=401, detail="bad key")

    phone = normalise_phone(lead.phone)
    if not PHONE_RE.match(phone):
        raise HTTPException(status_code=422, detail="invalid phone number")

    cfg = load_config(lead.client_id)
    existing = db.get_lead(cfg.client_id, phone)
    lead_id = db.upsert_lead(
        cfg.client_id, phone, name=lead.name, need=lead.need, source=lead.source,
        consent=1 if lead.consent else None,
    )

    # Only call people who asked to be contacted and haven't opted out.
    if not lead.consent:
        return {"lead_id": lead_id, "scheduled": False, "reason": "no consent to call"}
    if existing and existing.get("do_not_call"):
        return {"lead_id": lead_id, "scheduled": False, "reason": "do not call"}

    purpose = f"Callback for {lead.need or 'enquiry'} from {lead.source}"
    fid = followups.schedule_new_lead(cfg, lead_id, phone, purpose)
    due = db.get_followup(fid)["due_at"]
    return {"lead_id": lead_id, "scheduled": True, "followup_id": fid, "call_at_utc": due}
