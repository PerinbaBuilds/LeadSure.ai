import os
import tempfile
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["LEADSURE_DB"] = os.path.join(tempfile.mkdtemp(), "test.db")

import pytest  # noqa: E402

from leadsure import db, scheduling  # noqa: E402
from leadsure.config import load_config  # noqa: E402
from leadsure.prompts import build_instructions  # noqa: E402
from scripts.daily_report import build_report, format_report  # noqa: E402

CFG = load_config("demo_clinic")
TZ = ZoneInfo(CFG.timezone)


def next_weekday(wd: int) -> datetime:
    d = datetime.now(TZ) + timedelta(days=1)
    while d.weekday() != wd:
        d += timedelta(days=1)
    return d


@pytest.fixture(autouse=True)
def fresh_db():
    if os.path.exists(db.DB_PATH):
        os.remove(db.DB_PATH)
    db.init_db()


def test_slots_respect_hours():
    mon = next_weekday(0).date()
    slots = scheduling.free_slots(CFG, mon)
    assert slots[0] == "10:00" and slots[-1] == "18:30"
    sat = next_weekday(5).date()
    assert scheduling.free_slots(CFG, sat)[-1] == "13:30"
    sun = next_weekday(6).date()
    assert scheduling.free_slots(CFG, sun) == []


def test_no_past_or_far_future():
    today = datetime.now(TZ).date()
    assert scheduling.free_slots(CFG, today - timedelta(days=1)) == []
    assert scheduling.free_slots(CFG, today + timedelta(days=60)) == []


def test_booking_idempotent_and_no_double_booking():
    day = next_weekday(1).date()
    iso = scheduling.slot_iso(CFG, day, "11:00")
    lead_a = db.upsert_lead(CFG.client_id, "+919000000001", name="Ravi")
    lead_b = db.upsert_lead(CFG.client_id, "+919000000002", name="Meena")
    b1, created1 = db.create_booking(CFG.client_id, lead_a, "Consultation", iso)
    b2, created2 = db.create_booking(CFG.client_id, lead_a, "Consultation", iso)
    assert created1 and not created2 and b1 == b2
    with pytest.raises(ValueError):
        db.create_booking(CFG.client_id, lead_b, "Consultation", iso)
    assert "11:00" not in scheduling.free_slots(CFG, day)


def test_lead_upsert_single_record_per_phone():
    a = db.upsert_lead(CFG.client_id, "+919000000003", name="Arun")
    b = db.upsert_lead(CFG.client_id, "+919000000003", need="Cleaning")
    assert a == b
    lead = db.get_lead(CFG.client_id, "+919000000003")
    assert lead["name"] == "Arun" and lead["need"] == "Cleaning"


def test_prompt_has_facts_and_returning_caller():
    text = build_instructions(CFG, {"name": "Ravi", "need": "Root canal"})
    assert "Teeth whitening: ₹8,000" in text
    assert "this is Ravi" in text
    assert "AI assistant" in text


def test_service_lookup_and_spoken_time():
    assert CFG.service("cleaning").name == "Teeth cleaning"
    assert CFG.service("haircut") is None
    assert scheduling.spoken_time("16:30") == "4:30 PM"
    assert scheduling.spoken_time("10:00") == "10 AM"


def test_daily_report():
    call = db.start_call(CFG.client_id, "+919000000004")
    db.finish_call(call, score="hot", intent="booking", qa_score=9, outcome="booked")
    r = build_report(CFG.client_id, CFG.timezone)
    assert r["calls"] == 1 and r["hot"] == 1 and r["top_intent"] == "booking"
    assert "1 calls answered" in format_report(r)
