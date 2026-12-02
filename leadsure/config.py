"""Load a client's business facts. The agent may only state facts found here."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


@dataclass
class Service:
    name: str
    price: str
    duration_min: int = 30


@dataclass
class ClientConfig:
    client_id: str
    business_name: str
    agent_name: str
    city: str
    timezone: str
    languages: list[str]
    greeting: str
    address: str
    hours: dict[str, list[str] | None]
    slot_minutes: int
    booking_window_days: int
    services: list[Service]
    faqs: list[dict[str, str]] = field(default_factory=list)
    never_say: list[str] = field(default_factory=list)
    human_transfer_number: str = ""
    owner_whatsapp: str = ""
    # Outbound calls only happen inside this window (local time) on these days.
    outbound_hours: list[str] = field(default_factory=lambda: ["10:00", "19:00"])
    outbound_days: list[str] = field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri", "sat"])
    max_followup_attempts: int = 4
    # Optional: the clinic's Google Calendar, shared with the service account.
    google_calendar_id: str = ""
    # Average value of one booking (₹), used for the dashboard's revenue estimate.
    avg_booking_value: int = 0

    def service(self, name: str) -> Service | None:
        name = name.strip().lower()
        for s in self.services:
            if s.name.lower() == name or name in s.name.lower():
                return s
        return None


def load_config(client_id: str | None = None) -> ClientConfig:
    client_id = client_id or os.getenv("LEADSURE_CLIENT", "demo_clinic")
    path = CONFIG_DIR / f"{client_id}.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["services"] = [Service(**s) for s in raw["services"]]
    return ClientConfig(**raw)
