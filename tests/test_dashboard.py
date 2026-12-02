import json
import os
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["LEADSURE_DB"] = os.path.join(tempfile.mkdtemp(), "dash.db")
os.environ["DASHBOARD_TOKEN"] = "dash-secret"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from leadsure import dashboard, db, scheduling  # noqa: E402
from leadsure.config import load_config  # noqa: E402

CFG = load_config("demo_clinic")
TZ = ZoneInfo(CFG.timezone)
AUTH = {"Authorization": "Bearer dash-secret"}


@pytest.fixture()
def client():
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)
    db.init_db()
    import server

    return TestClient(server.app)


def seed():
    hot = db.upsert_lead(CFG.client_id, "+919811111111", name="Ravi", need="Root canal", score="hot")
    db.upsert_lead(CFG.client_id, "+919822222222", name="Meena", need="Whitening", score="warm")
    booked = db.upsert_lead(CFG.client_id, "+919833333333", name="Arun", need="Cleaning", score="hot")
    day = datetime.now(TZ).date() + timedelta(days=2)
    while not scheduling.free_slots(CFG, day):
        day += timedelta(days=1)
    db.create_booking(CFG.client_id, booked, "Teeth cleaning", scheduling.slot_iso(CFG, day, "11:00"))
    history = {"items": [
        {"type": "message", "role": "assistant", "content": ["Hello! Smile Care, this is Priya."]},
        {"type": "message", "role": "user", "content": ["Kal root canal ke liye slot hai?"]},
    ]}
    good = db.start_call(CFG.client_id, "+919811111111")
    db.finish_call(good, transcript=history, summary="Wants a root canal.", intent="booking",
                   score="hot", qa_score=9, qa_flags=[], outcome="callback")
    bad = db.start_call(CFG.client_id, "+919822222222")
    db.finish_call(bad, transcript=history, summary="Asked about whitening.", intent="enquiry",
                   score="warm", qa_score=5, qa_flags=["repeated questions"], outcome="info_only")
    db.create_callback(CFG.client_id, "+919811111111", "Confirm root canal price")
    return hot


def test_requires_token(client):
    assert client.get("/api/summary").status_code == 401
    assert client.get("/api/summary", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/dashboard").status_code == 200   # page itself is public; data is not


def test_summary_numbers(client):
    seed()
    s = client.get("/api/summary?days=7", headers=AUTH).json()
    assert s["calls"] == 2 and s["bookings"] == 1 and s["hot"] == 1 and s["warm"] == 1
    assert s["revenue_estimate"] == 1500 and s["open_callbacks"] == 1
    assert s["avg_qa"] == 7.0
    assert len(s["series"]) == 7 and sum(d["calls"] for d in s["series"]) == 2


def test_calls_transcript_and_flagged_filter(client):
    seed()
    calls = client.get("/api/calls", headers=AUTH).json()
    assert len(calls) == 2
    assert calls[0]["transcript"][1] == {"who": "Caller", "text": "Kal root canal ke liye slot hai?"}
    assert {c["name"] for c in calls} == {"Ravi", "Meena"}
    flagged = client.get("/api/calls?flagged=true", headers=AUTH).json()
    assert [c["qa_score"] for c in flagged] == [5]


def test_leads_bookings_and_callbacks(client):
    seed()
    leads = client.get("/api/leads", headers=AUTH).json()
    assert leads[0]["score"] == "hot"
    assert {l["name"] for l in leads if l["booked"]} == {"Arun"}
    bookings = client.get("/api/bookings", headers=AUTH).json()
    assert len(bookings) == 1 and bookings[0]["name"] == "Arun"
    cbs = client.get("/api/callbacks", headers=AUTH).json()
    assert len(cbs) == 1
    assert client.post(f"/api/callbacks/{cbs[0]['id']}/done", headers=AUTH).json() == {"ok": True}
    assert client.get("/api/callbacks", headers=AUTH).json() == []
    assert client.post(f"/api/callbacks/{cbs[0]['id']}/done", headers=AUTH).status_code == 404


def test_after_hours_rule():
    assert dashboard.is_after_hours(CFG, datetime(2026, 12, 7, 21, 0, tzinfo=TZ))      # Mon 9 PM
    assert not dashboard.is_after_hours(CFG, datetime(2026, 12, 7, 11, 0, tzinfo=TZ))  # Mon 11 AM
    assert dashboard.is_after_hours(CFG, datetime(2026, 12, 6, 11, 0, tzinfo=TZ))      # Sunday (closed)


def test_bad_transcript_is_ignored():
    assert dashboard._transcript_lines("not json") == []
    assert dashboard._transcript_lines(json.dumps({"items": [{"type": "message", "role": "system", "content": ["x"]}]})) == []
