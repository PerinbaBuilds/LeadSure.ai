import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ["LEADSURE_DB"] = os.path.join(tempfile.mkdtemp(), "followups.db")
os.environ["LEADSURE_WEBHOOK_KEY"] = "test-key"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from leadsure import db, followups  # noqa: E402
from leadsure.config import load_config  # noqa: E402

CFG = load_config("demo_clinic")
TZ = ZoneInfo(CFG.timezone)


def at(y, m, d, hh, mm=0):
    return datetime(y, m, d, hh, mm, tzinfo=TZ)


@pytest.fixture(autouse=True)
def fresh_db():
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)
    db.init_db()


def new_lead(phone="+919811111111"):
    return db.upsert_lead(CFG.client_id, phone, name="Ravi", consent=1)


def test_calling_window():
    assert followups.in_window(CFG, at(2026, 12, 7, 11))          # Monday 11:00
    assert not followups.in_window(CFG, at(2026, 12, 7, 21))      # Monday night
    assert not followups.in_window(CFG, at(2026, 12, 6, 11))      # Sunday
    # Saturday 20:00 -> next opening is Monday 10:00 (Sunday is off)
    assert followups.next_window_time(CFG, at(2026, 12, 5, 20)) == at(2026, 12, 7, 10)
    # Early morning -> same day 10:00
    assert followups.next_window_time(CFG, at(2026, 12, 8, 7)) == at(2026, 12, 8, 10)


def test_new_lead_called_now_inside_window():
    lead = new_lead()
    now = at(2026, 12, 7, 11, 5)
    fid = followups.schedule_new_lead(CFG, lead, "+919811111111", "callback", now=now)
    due = datetime.fromisoformat(db.get_followup(fid)["due_at"])
    assert due == now


def test_retry_cadence_and_max_attempts():
    lead = new_lead()
    now = at(2026, 12, 7, 11, 0)
    fid = followups.schedule_new_lead(CFG, lead, "+919811111111", "callback", now=now)
    f2 = followups.record_result(CFG, fid, "no_answer", now=now)
    assert datetime.fromisoformat(db.get_followup(f2)["due_at"]) == at(2026, 12, 7, 11, 15)
    f3 = followups.record_result(CFG, f2, "busy", now=at(2026, 12, 7, 11, 15))
    assert datetime.fromisoformat(db.get_followup(f3)["due_at"]) == at(2026, 12, 7, 13, 15)
    f4 = followups.record_result(CFG, f3, "voicemail", now=at(2026, 12, 7, 13, 15))
    assert datetime.fromisoformat(db.get_followup(f4)["due_at"]) == at(2026, 12, 8, 11, 0)
    assert followups.record_result(CFG, f4, "no_answer") is None  # 4 attempts max


def test_stop_results_and_booking_stop():
    lead = new_lead()
    fid = followups.schedule_new_lead(CFG, lead, "+919811111111", "callback", now=at(2026, 12, 7, 11))
    assert followups.record_result(CFG, fid, "not_interested") is None
    lead2 = new_lead("+919822222222")
    fid2 = followups.schedule_new_lead(CFG, lead2, "+919822222222", "callback", now=at(2026, 12, 7, 11))
    db.create_booking(CFG.client_id, lead2, "Consultation", "2026-12-09T11:00+05:30")
    assert followups.record_result(CFG, fid2, "no_answer") is None


def test_one_open_followup_per_lead_and_claim_once():
    lead = new_lead()
    a = followups.schedule_new_lead(CFG, lead, "+919811111111", "x", now=at(2026, 12, 7, 11))
    b = followups.schedule_new_lead(CFG, lead, "+919811111111", "y", now=at(2026, 12, 7, 11))
    assert db.get_followup(a)["status"] == "superseded"
    claimed = db.claim_due_followups("2030-01-01T00:00:00+00:00")
    assert [c["id"] for c in claimed] == [b]
    assert db.claim_due_followups("2030-01-01T00:00:00+00:00") == []


def test_webhook():
    import server

    client = TestClient(server.app)
    body = {"phone": "98765 43210", "name": "Meena", "need": "Whitening", "consent": True}
    assert client.post("/webhooks/lead", json=body).status_code == 401
    r = client.post("/webhooks/lead", json=body, headers={"X-LeadSure-Key": "test-key"})
    assert r.status_code == 202 and r.json()["scheduled"] is True
    assert db.get_lead(CFG.client_id, "+919876543210")["source"] == "website form"
    r = client.post("/webhooks/lead", json={**body, "phone": "+919800000001", "consent": False},
                    headers={"X-LeadSure-Key": "test-key"})
    assert r.json()["scheduled"] is False
    r = client.post("/webhooks/lead", json={**body, "phone": "12"}, headers={"X-LeadSure-Key": "test-key"})
    assert r.status_code == 422
