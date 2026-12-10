"""The agent-to-agent path: booking guardrails, and a whole duet driven by a scripted model."""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

os.environ.setdefault("MODE", "proxy")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, duet, main  # noqa: E402
from app.config import settings  # noqa: E402

KEY = {"x-api-key": settings().tool_api_key}
PHONE = "+441632960123"
RACE_PHONE = "+441632960125"


def unique_phone() -> str:
    return f"+1999{uuid.uuid4().int % 10 ** 7:07d}"


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


def offered(client: TestClient) -> list[dict[str, str]]:
    return client.post("/tools/check_availability", json={"days": 14}, headers=KEY).json()["slots"]


def first_free(client: TestClient) -> str:
    slots = offered(client)
    assert slots, "expected a free slot to test against"
    return slots[0]["start"]


def reply(text: str, tool_calls: list[dict] | None = None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"message": message})


def tool_call(name: str, arguments: dict) -> dict:
    return {"function": {"name": name, "arguments": arguments}}


def test_every_duet_tool_maps_to_a_real_route(client):
    tools, routes = duet.webhook_tools()
    assert {tool["function"]["name"] for tool in tools} == set(routes)
    for name, route in routes.items():
        assert route["path"] == f"/tools/{name}"
        assert client.post(route["path"], json={}).status_code == 401


def test_booking_refuses_a_day_the_clinic_is_shut(client):
    now = datetime.now(timezone.utc)
    sunday = now + timedelta(days=(6 - now.weekday()) % 7 + 7)
    for start in (
        sunday.replace(hour=9, minute=0, second=0, microsecond=0),
        sunday.replace(hour=3, minute=0, second=0, microsecond=0),
    ):
        response = client.post(
            "/tools/book_appointment",
            json={"customer_name": "Ada", "phone": unique_phone(), "start": start.isoformat()},
            headers=KEY,
        )
        assert response.status_code == 200
        assert response.json()["status"] == "closed_that_day"
        assert "closed" in response.json()["reason"]


def test_booking_refuses_a_slot_outside_business_hours(client):
    start = datetime.fromisoformat(first_free(client)) + timedelta(days=7)
    response = client.post(
        "/tools/book_appointment",
        json={
            "customer_name": "Ada",
            "phone": unique_phone(),
            "start": start.replace(hour=4, minute=0).isoformat(),
        },
        headers=KEY,
    ).json()
    assert response["status"] in ("outside_business_hours", "closed_that_day")
    assert response["appointment_id"] is None


@pytest.mark.parametrize("phone", ["phone number", "Your Name", "123", "+0123456", "n/a"])
def test_booking_refuses_a_phone_number_that_cannot_be_dialled(client, phone):
    response = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": phone, "start": first_free(client)},
        headers=KEY,
    )
    assert response.status_code == 422


def test_one_provider_cannot_be_booked_twice_over(client):
    start = first_free(client)
    booked = []
    try:
        for _ in range(len(client.portal.call(db.list_providers)) + 1):
            attempt = client.post(
                "/tools/book_appointment",
                json={"customer_name": "Ada Lovelace", "phone": unique_phone(), "start": start},
                headers=KEY,
            ).json()
            if attempt["status"] != "booked":
                assert attempt["status"] in ("slot_taken", "provider_busy")
                assert attempt["appointment_id"] is None
                break
            booked.append(int(attempt["appointment_id"]))
        else:
            raise AssertionError("the clinic kept booking past the number of providers it has")

        providers = {
            client.portal.call(db.get_appointment, appointment_id)["provider_id"]
            for appointment_id in booked
        }
        assert len(providers) == len(booked), "two bookings landed on the same provider"
        assert start not in [entry["start"] for entry in offered(client)]
    finally:
        for appointment_id in booked:
            client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_the_database_refuses_an_overlap_even_without_the_tool_check(client):
    start = datetime.fromisoformat(first_free(client))

    async def book(minutes: int) -> int | None:
        return await db.create_appointment(
            "Race Condition", RACE_PHONE, start + timedelta(minutes=minutes)
        )

    appointment_id = client.portal.call(book, 0)
    assert appointment_id is not None
    try:
        assert client.portal.call(book, 0) is None
        assert client.portal.call(book, settings().slot_minutes // 2) is None
        assert client.portal.call(book, settings().slot_minutes) is not None
    finally:
        client.portal.call(
            db.pool().execute,
            "update appointments set status = 'cancelled' where customer_name = 'Race Condition'",
        )


def test_a_scripted_duet_books_and_stores_the_whole_call(client):
    start = first_free(client)
    booked: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        system = body["messages"][0]["content"]
        offered = [tool["function"]["name"] for tool in body.get("tools") or []]

        if "personal assistant calling" in system:
            if duet.HANG_UP in offered:
                return reply("", [tool_call(duet.HANG_UP, {"outcome": "appointment booked"})])
            return reply(f"Hello, I would like to book a cleaning for Ada Lovelace on {PHONE}.")

        results = [message for message in body["messages"] if message["role"] == "tool"]
        if not results:
            return reply("", [tool_call("check_availability", {"days": 7})])
        if len(results) == 1:
            return reply(
                "",
                [
                    tool_call(
                        "book_appointment",
                        {"customer_name": "Ada Lovelace", "phone": PHONE, "start": start},
                    )
                ],
            )
        booked.update(json.loads(results[-1]["content"]))
        return reply("That is booked for you. See you then.")

    model = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book a cleaning.",
            caller_name="Ada Lovelace",
            caller_phone=PHONE,
            model=model,
            max_turns=4,
        )

    result = client.portal.call(go)
    try:
        assert booked["status"] == "booked"
        assert result.appointment_id == int(booked["appointment_id"])
        assert result.outcome == "appointment booked"

        names = [call.name for call in result.tool_calls]
        assert names == ["check_availability", "book_appointment"]

        roles = [turn.role for turn in result.turns]
        assert roles[0] == duet.RECEPTIONIST
        assert duet.CALLER in roles
        assert len(roles) >= 3

        stored = client.portal.call(db.transcript, result.conversation_id)
        assert [turn["text"] for turn in stored] == [turn.text for turn in result.turns]

        appointment = client.portal.call(db.get_appointment, result.appointment_id)
        assert appointment["customer_name"] == "Ada Lovelace"
        assert appointment["phone"] == PHONE
        assert appointment["starts_at"] == datetime.fromisoformat(start)
    finally:
        client.portal.call(db.set_appointment_status, result.appointment_id, "cancelled")
