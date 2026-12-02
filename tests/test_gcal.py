import asyncio
import os
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["LEADSURE_DB"] = os.path.join(tempfile.mkdtemp(), "gcal.db")

import pytest  # noqa: E402

from leadsure import db, gcal, scheduling, whatsapp  # noqa: E402
from leadsure.config import load_config  # noqa: E402

CFG = load_config("demo_clinic")
TZ = ZoneInfo(CFG.timezone)


class FakeResponse:
    def __init__(self, status_code, data=None):
        self.status_code = status_code
        self._data = data or {}

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)
    db.init_db()
    CFG.google_calendar_id = "clinic@example.com"
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", "/tmp/fake.json")
    yield
    CFG.google_calendar_id = ""


def next_monday():
    d = datetime.now(TZ).date() + timedelta(days=1)
    while d.weekday() != 0:
        d += timedelta(days=1)
    return d


def test_busy_blocks_remove_overlapping_slots():
    day = next_monday()
    busy = [(datetime.combine(day, datetime.strptime("11:15", "%H:%M").time(), TZ),
             datetime.combine(day, datetime.strptime("12:00", "%H:%M").time(), TZ))]
    slots = scheduling.free_slots(CFG, day, busy=busy)
    assert "11:00" not in slots and "11:30" not in slots   # both overlap 11:15–12:00
    assert "10:30" in slots and "12:00" in slots           # touching edges are fine


def test_busy_intervals_parses_freebusy(monkeypatch):
    day = next_monday()
    start, end = scheduling.day_bounds(CFG, day)

    async def fake_request(method, url, json):
        assert url.endswith("/freeBusy") and json["items"] == [{"id": "clinic@example.com"}]
        return FakeResponse(200, {"calendars": {"clinic@example.com": {"busy": [
            {"start": f"{day}T05:30:00Z", "end": f"{day}T06:30:00Z"}]}}})

    monkeypatch.setattr(gcal, "_request", fake_request)
    busy = asyncio.run(gcal.busy_intervals(CFG, start, end))
    assert len(busy) == 1 and busy[0][0].astimezone(TZ).strftime("%H:%M") == "11:00"


def test_busy_intervals_raises_on_calendar_error(monkeypatch):
    async def fake_request(method, url, json):
        return FakeResponse(200, {"calendars": {"clinic@example.com": {"errors": [{"reason": "notFound"}], "busy": []}}})

    monkeypatch.setattr(gcal, "_request", fake_request)
    with pytest.raises(RuntimeError):
        asyncio.run(gcal.busy_intervals(CFG, *scheduling.day_bounds(CFG, next_monday())))


def make_booking():
    lead = db.upsert_lead(CFG.client_id, "+919811111111", name="Ravi")
    bid, _ = db.create_booking(CFG.client_id, lead, "Teeth cleaning",
                               scheduling.slot_iso(CFG, next_monday(), "11:00"))
    return db.get_booking(bid)


def test_event_body_and_id():
    b = make_booking()
    body = gcal.event_body(CFG, b)
    assert body["id"] == "ls" + b["id"].lower()
    assert set(body["id"]) <= set("abcdefghijklmnopqrstuv0123456789")
    assert body["summary"] == "Teeth cleaning — Ravi"
    start = datetime.fromisoformat(body["start"]["dateTime"])
    end = datetime.fromisoformat(body["end"]["dateTime"])
    assert end - start == timedelta(minutes=30)
    assert "+919811111111" in body["description"]


def test_push_is_idempotent_and_queues_on_failure(monkeypatch):
    b = make_booking()
    calls = []

    async def ok_then_conflict(method, url, json):
        calls.append(json["id"])
        return FakeResponse(200 if len(calls) == 1 else 409)

    monkeypatch.setattr(gcal, "_request", ok_then_conflict)
    assert asyncio.run(gcal.push_booking(CFG, b)) is True
    assert asyncio.run(gcal.push_booking(CFG, b)) is True       # 409 = already there
    assert calls[0] == calls[1]

    async def down(method, url, json):
        raise RuntimeError("network")

    monkeypatch.setattr(gcal, "_request", down)
    assert asyncio.run(gcal.push_booking(CFG, b)) is False
    assert len(db.pending_outbox(kind="gcal_event")) == 1
    assert db.pending_outbox(kind="whatsapp") == []             # kinds stay separate

    async def back_up(method, url, json):
        return FakeResponse(200)

    monkeypatch.setattr(gcal, "_request", back_up)
    assert asyncio.run(gcal.flush_outbox()) == 1
    assert db.pending_outbox(kind="gcal_event") == []


def test_whatsapp_flush_ignores_calendar_items():
    db.enqueue("gcal_event", {"calendar_id": "x", "event": {}})
    assert asyncio.run(whatsapp.flush_outbox()) == 0


def test_disabled_without_calendar_id():
    CFG.google_calendar_id = ""
    assert gcal.enabled(CFG) is False
    assert asyncio.run(gcal.busy_intervals(CFG, *scheduling.day_bounds(CFG, next_monday()))) == []
