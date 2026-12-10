"""End-to-end tool behaviour against a real Postgres: availability, booking, and state changes."""

import os
import uuid
from datetime import datetime, timezone

import pytest

os.environ.setdefault("MODE", "proxy")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main  # noqa: E402
from app.config import settings  # noqa: E402

KEY = {"x-api-key": settings().tool_api_key}


def unique_phone() -> str:
    return f"+1999{uuid.uuid4().int % 10 ** 7:07d}"


def offered_slots(client: TestClient, days: int = 14) -> list[dict[str, str]]:
    slots = client.post("/tools/check_availability", json={"days": days}, headers=KEY).json()
    return slots["slots"]


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


def test_availability_returns_business_hours_slots(client):
    response = client.post("/tools/check_availability", json={"days": 7}, headers=KEY)
    assert response.status_code == 200
    offered = response.json()["slots"]
    assert offered, "expected at least one free slot in the next 7 days"
    for entry in offered:
        slot = datetime.fromisoformat(entry["start"])
        assert slot > datetime.now(timezone.utc)
        assert slot.isoweekday() <= 5
        assert 9 <= slot.hour < 17
        assert slot.strftime("%A") in entry["spoken"]


def test_booking_a_slot_removes_it_from_availability(client):
    first = offered_slots(client, days=7)[0]
    target = datetime.fromisoformat(first["start"])

    async def book() -> int | None:
        return await db.create_appointment("Slot Taker", unique_phone(), target)

    appointment_id = client.portal.call(book)
    assert appointment_id is not None
    try:
        after = offered_slots(client, days=7)
        assert first["start"] not in [entry["start"] for entry in after]
    finally:
        client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_book_confirm_reschedule_cancel_and_lookup(client):
    phone = unique_phone()
    offered = offered_slots(client)
    assert len(offered) >= 2, "expected at least two free slots to move between"
    first, second = offered[0]["start"], offered[1]["start"]

    booked = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada Lovelace", "phone": phone, "start": first},
        headers=KEY,
    ).json()
    assert booked["status"] == "booked"
    appointment_id = int(booked["appointment_id"])

    try:
        found = client.post("/tools/lookup_appointment", json={"phone": phone}, headers=KEY).json()
        assert found["found"] == "true"
        assert found["appointment_id"] == str(appointment_id)
        assert found["customer_name"] == "Ada Lovelace"

        confirmed = client.post(
            "/tools/confirm_appointment", json={"appointment_id": appointment_id}, headers=KEY
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["status"] == "confirmed"

        moved = client.post(
            "/tools/reschedule_appointment",
            json={"appointment_id": appointment_id, "new_start": second},
            headers=KEY,
        )
        assert moved.status_code == 200
        assert moved.json()["status"] == "rescheduled"
        assert datetime.fromisoformat(moved.json()["starts_at"]) == datetime.fromisoformat(second)

        cancelled = client.post(
            "/tools/cancel_appointment", json={"appointment_id": appointment_id}, headers=KEY
        )
        assert cancelled.json()["status"] == "cancelled"

        gone = client.post("/tools/lookup_appointment", json={"phone": phone}, headers=KEY).json()
        assert gone["found"] == "false"
    finally:
        client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_tools_404_on_unknown_appointment(client):
    response = client.post(
        "/tools/confirm_appointment", json={"appointment_id": 999999}, headers=KEY
    )
    assert response.status_code == 404


def test_inbound_twiml_attaches_a_known_caller(client):
    phone = unique_phone()
    start = datetime.fromisoformat(offered_slots(client)[0]["start"])

    async def book() -> int | None:
        return await db.create_appointment("Known Caller", phone, start)

    appointment_id = client.portal.call(book)
    assert appointment_id is not None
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
