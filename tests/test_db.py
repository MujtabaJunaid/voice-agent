"""End-to-end tool behaviour against a real Postgres: availability, booking, and state changes."""

import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("MODE", "proxy")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main  # noqa: E402
from app.config import settings  # noqa: E402

KEY = {"x-api-key": settings().tool_api_key}


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


def test_availability_returns_business_hours_slots(client):
    response = client.post("/tools/check_availability", json={"days": 7}, headers=KEY)
    assert response.status_code == 200
    slots = [datetime.fromisoformat(s) for s in response.json()["slots"]]
    assert slots, "expected at least one free slot in the next 7 days"
    for slot in slots:
        assert slot > datetime.now(timezone.utc)
        assert slot.isoweekday() <= 5
        assert 9 <= slot.hour < 17


def test_booking_a_slot_removes_it_from_availability(client):
    first = client.post("/tools/check_availability", json={"days": 7}, headers=KEY).json()["slots"][0]
    target = datetime.fromisoformat(first)

    async def book() -> int:
        return await db.create_appointment("Slot Taker", "+19998887777", target)

    appointment_id = client.portal.call(book)
    try:
        after = client.post("/tools/check_availability", json={"days": 7}, headers=KEY).json()["slots"]
        assert first not in after
    finally:
        client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_confirm_reschedule_cancel_and_lookup(client):
    phone = "+19998886666"
    start = datetime.now(timezone.utc) + timedelta(days=3)

    async def book() -> int:
        return await db.create_appointment("Ada Lovelace", phone, start)

    appointment_id = client.portal.call(book)

    found = client.post("/tools/lookup_appointment", json={"phone": phone}, headers=KEY).json()
    assert found["found"] == "true"
    assert found["appointment_id"] == str(appointment_id)

    confirmed = client.post(
        "/tools/confirm_appointment", json={"appointment_id": appointment_id}, headers=KEY
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "confirmed"

    moved_to = (start + timedelta(days=1)).isoformat()
    moved = client.post(
        "/tools/reschedule_appointment",
        json={"appointment_id": appointment_id, "new_start": moved_to},
        headers=KEY,
    )
    assert moved.status_code == 200
    assert moved.json()["status"] == "rescheduled"

    cancelled = client.post(
        "/tools/cancel_appointment", json={"appointment_id": appointment_id}, headers=KEY
    )
    assert cancelled.json()["status"] == "cancelled"

    gone = client.post("/tools/lookup_appointment", json={"phone": phone}, headers=KEY).json()
    assert gone["found"] == "false"


def test_tools_404_on_unknown_appointment(client):
    response = client.post(
        "/tools/confirm_appointment", json={"appointment_id": 999999}, headers=KEY
    )
    assert response.status_code == 404


def test_inbound_twiml_attaches_a_known_caller(client):
    phone = "+15550009999"
    start = datetime.now(timezone.utc) + timedelta(days=2)

    async def book() -> int:
        return await db.create_appointment("Known Caller", phone, start)

    appointment_id = client.portal.call(book)
    try:
        known = client.post("/twiml/inbound", data={"From": phone})
        assert known.status_code == 200
        assert f'wss://{settings().public_host}/media' in known.text
        assert f'<Parameter name="appointment_id" value="{appointment_id}"' in known.text
        assert '<Parameter name="customer_name" value="Known Caller"' in known.text

        unknown = client.post("/twiml/inbound", data={"From": "+15550000000"})
        assert unknown.status_code == 200
        assert '<Parameter name="direction" value="inbound"' in unknown.text
        assert "appointment_id" not in unknown.text
    finally:
        client.portal.call(db.set_appointment_status, appointment_id, "cancelled")
