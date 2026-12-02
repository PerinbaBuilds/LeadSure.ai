"""Google Calendar sync via a service account.

Client setup: share the clinic's Google Calendar with the service account's email
("Make changes to events"), then put the calendar ID in the client config as
`google_calendar_id`. Without it, LeadSure uses its own bookings only.

- busy_intervals(): the client's existing events, so the agent never double-books them.
- push_booking(): mirrors a LeadSure booking into the calendar. Idempotent (fixed event ID),
  and queued in the outbox for retry if Google is unreachable.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta

import httpx

from . import db
from .config import ClientConfig

log = logging.getLogger("leadsure.gcal")
API = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/calendar"]
_token: dict = {"value": None, "expires": 0.0}


def enabled(cfg: ClientConfig) -> bool:
    return bool(cfg.google_calendar_id and os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE"))


def _refresh_token() -> tuple[str, float]:
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account

    creds = service_account.Credentials.from_service_account_file(
        os.environ["GOOGLE_SERVICE_ACCOUNT_FILE"], scopes=SCOPES
    )
    creds.refresh(Request())
    return creds.token, time.time() + 3000


async def _auth_header() -> dict:
    if not _token["value"] or time.time() > _token["expires"]:
        _token["value"], _token["expires"] = await asyncio.to_thread(_refresh_token)
    return {"Authorization": f"Bearer {_token['value']}"}


async def _request(method: str, url: str, json: dict) -> httpx.Response:
    async with httpx.AsyncClient(timeout=5) as client:
        return await client.request(method, url, json=json, headers=await _auth_header())


async def busy_intervals(cfg: ClientConfig, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Busy blocks on the client's calendar. Raises on failure so callers can decide what to do."""
    if not enabled(cfg):
        return []
    body = {
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "timeZone": cfg.timezone,
        "items": [{"id": cfg.google_calendar_id}],
    }
    r = await _request("POST", f"{API}/freeBusy", body)
    r.raise_for_status()
    cal = r.json()["calendars"][cfg.google_calendar_id]
    if cal.get("errors"):
        raise RuntimeError(f"calendar error: {cal['errors']}")
    return [(datetime.fromisoformat(b["start"]), datetime.fromisoformat(b["end"])) for b in cal["busy"]]


def event_id(booking_id: str) -> str:
    """Google event IDs allow a-v and 0-9; booking IDs are hex, so this is valid and stable."""
    return "ls" + booking_id.lower()


def event_body(cfg: ClientConfig, booking: dict) -> dict:
    start = datetime.fromisoformat(booking["starts_at"])
    svc = cfg.service(booking["service"])
    end = start + timedelta(minutes=svc.duration_min if svc else cfg.slot_minutes)
    return {
        "id": event_id(booking["id"]),
        "summary": f"{booking['service']} — {booking.get('name') or 'Patient'}",
        "description": (
            f"Booked by LeadSure AI receptionist\n"
            f"Phone: {booking.get('phone') or 'unknown'}\n"
            f"Reference: {booking['id']}"
        ),
        "start": {"dateTime": start.isoformat(), "timeZone": cfg.timezone},
        "end": {"dateTime": end.isoformat(), "timeZone": cfg.timezone},
    }


async def _insert(cfg_calendar_id: str, body: dict) -> None:
    r = await _request("POST", f"{API}/calendars/{cfg_calendar_id}/events", body)
    if r.status_code == 409:  # already created on an earlier try
        return
    r.raise_for_status()


async def push_booking(cfg: ClientConfig, booking: dict) -> bool:
    """Mirror a booking into Google Calendar. Never raises; queues for retry on failure."""
    if not enabled(cfg):
        return False
    payload = {"calendar_id": cfg.google_calendar_id, "event": event_body(cfg, booking)}
    try:
        await _insert(payload["calendar_id"], payload["event"])
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("calendar push failed, queued: %s", e)
        db.enqueue("gcal_event", payload)
        return False


async def flush_outbox() -> int:
    import json

    sent = 0
    for item in db.pending_outbox(kind="gcal_event"):
        payload = json.loads(item["payload"])
        try:
            await _insert(payload["calendar_id"], payload["event"])
            db.mark_outbox(item["id"], ok=True)
            sent += 1
        except Exception as e:  # noqa: BLE001
            db.mark_outbox(item["id"], ok=False, error=str(e)[:300])
    return sent
