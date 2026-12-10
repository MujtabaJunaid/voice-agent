"""The awkward calls: silence, a doctor who does not work here, a treatment that needs a
specialist, times that cannot exist, dates spoken in words, retries, and urgent symptoms."""

import json
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
import pytest

os.environ.setdefault("MODE", "proxy")

from fastapi.testclient import TestClient  # noqa: E402

from app import db, duet, main, tools  # noqa: E402
from app.config import settings  # noqa: E402

KEY = {"x-api-key": settings().tool_api_key}
THURSDAY = date(2026, 12, 10)


def unique_phone() -> str:
    return f"+1999{uuid.uuid4().int % 10 ** 7:07d}"


@pytest.fixture
def client():
    with TestClient(main.app) as test_client:
        yield test_client


def slots(client: TestClient, **body) -> dict:
    return client.post(
        "/tools/check_availability", json={"days": 14, **body}, headers=KEY
    ).json()


def reply(text: str, tool_calls: list[dict] | None = None) -> httpx.Response:
    message: dict = {"role": "assistant", "content": text}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"message": message})


def is_caller(body: dict) -> bool:
    return "personal assistant calling" in body["messages"][0]["content"]


def test_a_caller_who_goes_quiet_is_prompted_then_let_go(client):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return reply("") if is_caller(body) else reply("Of course, what day suits you?")

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book a checkup.",
            caller_name="Quiet Caller",
            caller_phone=unique_phone(),
            model=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_turns=8,
        )

    result = client.portal.call(go)
    spoken_lines = [turn.text for turn in result.turns]

    assert result.silences == settings().duet_silence_prompts
    assert "Are you still there?" in spoken_lines
    assert "quiet" in result.outcome
    assert result.appointment_id is None
    assert len(result.turns) < 8, "the call should end rather than run to the turn limit"


def test_speech_after_a_silence_resets_the_counter(client):
    turns = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if not is_caller(body):
            return reply("What day would you like?")
        turns["n"] += 1
        return reply("" if turns["n"] == 1 else "Sorry, I am here. Tuesday please.")

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book a checkup.",
            caller_name="Patchy Line",
            caller_phone=unique_phone(),
            model=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_turns=4,
        )

    result = client.portal.call(go)
    assert "Are you still there?" in [turn.text for turn in result.turns]
    assert result.silences == 0
    assert "quiet" not in result.outcome


def test_a_doctor_who_does_not_work_here_is_refused_with_the_real_staff_list(client):
    found = client.post("/tools/find_provider", json={"name": "Dr Gregory House"}, headers=KEY)
    body = found.json()
    assert body["found"] == "false"
    assert "nobody" in body["reason"] or "not have anyone" in body["reason"]
    assert body["staff"], "a refusal must offer who does work here"
    assert all("name" in member and "role" in member for member in body["staff"])

    booked = client.post(
        "/tools/book_appointment",
        json={
            "customer_name": "Ada",
            "phone": unique_phone(),
            "start": slots(client)["slots"][0]["start"],
            "provider": "Dr Gregory House",
        },
        headers=KEY,
    ).json()
    assert booked["status"] == "unknown_provider"
    assert booked["appointment_id"] is None


def test_a_doctor_who_does_work_here_is_found_by_a_partial_name(client):
    for asked in ("Osei", "doctor osei", "Dr Amara Osei"):
        body = client.post("/tools/find_provider", json={"name": asked}, headers=KEY).json()
        assert body["found"] == "true", f"could not find a real clinician from {asked!r}"
        assert "Osei" in body["full_name"]


def test_a_treatment_is_only_offered_with_someone_qualified_to_do_it(client):
    canal = slots(client, service="root canal")
    assert canal["status"] == "ok"
    assert canal["slots"], "expected the endodontist to have room in the next fortnight"
    assert {entry["provider"] for entry in canal["slots"]} == {"Doctor Raman"}
    assert all(entry["minutes"] == 90 for entry in canal["slots"])

    cleaning = slots(client, service="teeth cleaning")
    assert {entry["provider"] for entry in cleaning["slots"]} == {"Nina"}
    assert all(entry["minutes"] == 30 for entry in cleaning["slots"])


def test_asking_the_wrong_person_for_a_treatment_is_refused(client):
    booked = client.post(
        "/tools/book_appointment",
        json={
            "customer_name": "Ada",
            "phone": unique_phone(),
            "start": slots(client, service="root canal")["slots"][0]["start"],
            "service": "root canal",
            "provider": "Nina",
        },
        headers=KEY,
    ).json()
    assert booked["status"] == "provider_cannot_do_service"
    assert "does not do that treatment" in booked["reason"]


def test_a_treatment_the_clinic_does_not_offer_is_refused_with_the_menu(client):
    body = slots(client, service="laser eye surgery")
    assert body["status"] == "service_not_offered"
    assert body["slots"] == []
    assert any(entry["name"] == "Cleaning" for entry in body["services"])


def test_a_long_treatment_is_never_offered_too_close_to_closing(client):
    zone = ZoneInfo(settings().clinic_timezone)
    hours = {row["weekday"]: row for row in client.portal.call(db.opening_hours)}
    for entry in slots(client, service="root canal")["slots"]:
        local = datetime.fromisoformat(entry["start"]).astimezone(zone)
        ends = local + timedelta(minutes=entry["minutes"])
        assert ends.strftime("%H:%M:%S") <= hours[local.isoweekday()]["closes"]
        assert ends.date() == local.date()


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("the Tuesday after next", "2026-12-22"),
        ("a week on Thursday", "2026-12-24"),
        ("Tuesday week", "2026-12-22"),
        ("the day after tomorrow", "2026-12-12"),
        ("tomorrow", "2026-12-11"),
        ("next Tuesday", "2026-12-15"),
        ("this Friday", "2026-12-11"),
        ("in two weeks", "2026-12-24"),
        ("the 15th", "2026-12-15"),
    ],
)
def test_a_spoken_day_becomes_a_real_date(phrase, expected):
    resolved = tools.resolve_phrase(phrase, THURSDAY)
    assert resolved["status"] == "resolved"
    assert resolved["date"] == expected


@pytest.mark.parametrize("phrase", ["next Tuesday", "the Tuesday after next", "a week on Friday"])
def test_an_ambiguous_day_is_flagged_to_read_back(phrase):
    assert tools.resolve_phrase(phrase, THURSDAY)["confirm"] is True


@pytest.mark.parametrize("phrase", ["whenever", "sometime soon", "the 30th of February", "asap"])
def test_a_day_nobody_could_pin_down_comes_back_unclear(phrase):
    resolved = tools.resolve_phrase(phrase, THURSDAY)
    assert resolved["status"] == "unclear"
    assert resolved["spoken"] is None


def test_a_day_already_gone_is_named_as_such():
    assert tools.resolve_phrase("yesterday", THURSDAY)["status"] == "in_the_past"


@pytest.mark.parametrize("phrase,part", [("Monday morning", "morning"), ("Monday", None)])
def test_the_part_of_the_day_is_picked_up(phrase, part):
    assert tools.resolve_phrase(phrase, THURSDAY)["part_of_day"] == part


def test_resolve_when_is_reachable_as_a_tool(client):
    body = client.post(
        "/tools/resolve_when", json={"phrase": "the day after tomorrow"}, headers=KEY
    ).json()
    assert body["status"] == "resolved"
    assert date.fromisoformat(body["date"]) == tools.today_at_clinic() + timedelta(days=2)


def test_asking_for_a_morning_only_returns_mornings(client):
    zone = ZoneInfo(settings().clinic_timezone)
    everything = slots(client)["slots"]
    for part, check in (("morning", lambda h: h < 12), ("afternoon", lambda h: h >= 12)):
        body = slots(client, part_of_day=part)
        assert body["slots"], f"expected some {part} slots in the next fortnight"
        for entry in body["slots"]:
            assert check(datetime.fromisoformat(entry["start"]).astimezone(zone).hour)
        assert len(body["slots"]) == len(everything), (
            f"asking for the {part} returned fewer slots than asking for anything, so the "
            "filter is being applied after the limit instead of inside the query"
        )


def test_a_retried_booking_does_not_book_the_caller_twice(client):
    phone = unique_phone()
    key = f"retry-{uuid.uuid4().hex[:12]}"
    payload = {
        "customer_name": "Ada Lovelace",
        "phone": phone,
        "start": slots(client)["slots"][0]["start"],
        "idempotency_key": key,
    }
    first = client.post("/tools/book_appointment", json=payload, headers=KEY).json()
    assert first["status"] == "booked"
    try:
        again = client.post("/tools/book_appointment", json=payload, headers=KEY).json()
        assert again["status"] == "booked"
        assert again["appointment_id"] == first["appointment_id"]

        rows = client.portal.call(
            db.pool().fetchval,
            "select count(*) from appointments where phone = $1 and status <> 'cancelled'",
            phone,
        )
        assert rows == 1
    finally:
        client.portal.call(db.set_appointment_status, int(first["appointment_id"]), "cancelled")


def test_one_patient_cannot_be_in_two_chairs_at_once(client):
    phone = unique_phone()
    start = slots(client)["slots"][0]["start"]
    first = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": phone, "start": start},
        headers=KEY,
    ).json()
    assert first["status"] == "booked"
    try:
        again = client.post(
            "/tools/book_appointment",
            json={"customer_name": "Ada", "phone": phone, "start": start, "provider": "Moreno"},
            headers=KEY,
        ).json()
        assert again["status"] == "patient_double_booked"
        assert "already have an appointment" in again["reason"]
    finally:
        client.portal.call(db.set_appointment_status, int(first["appointment_id"]), "cancelled")


def test_two_patients_can_share_a_time_with_different_clinicians(client):
    start = slots(client)["slots"][0]["start"]
    booked = []
    try:
        for provider in ("Osei", "Moreno"):
            body = client.post(
                "/tools/book_appointment",
                json={
                    "customer_name": f"Patient {provider}",
                    "phone": unique_phone(),
                    "start": start,
                    "provider": provider,
                },
                headers=KEY,
            ).json()
            assert body["status"] == "booked", f"{provider} should have been free at {start}"
            booked.append(int(body["appointment_id"]))
        assert len(booked) == 2
    finally:
        for appointment_id in booked:
            client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_urgent_symptoms_stop_the_booking_whatever_the_model_wants(client):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if is_caller(body):
            return reply("My face is swollen and I can't swallow, can I get an appointment?")
        return reply("", [{"function": {"name": "check_availability", "arguments": {"days": 7}}}])

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book something.",
            caller_name="Urgent Caller",
            caller_phone=unique_phone(),
            model=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_turns=6,
        )

    result = client.portal.call(go)
    assert result.escalated is True
    assert result.appointment_id is None
    assert [call.name for call in result.tool_calls] == ["escalate_emergency"]
    assert "emergency" in result.turns[-1].text.lower()


@pytest.mark.parametrize(
    "start,expected",
    [
        (datetime(2020, 1, 6, 10, tzinfo=timezone.utc), "in_the_past"),
        (datetime(2026, 12, 25, 10, tzinfo=timezone.utc), "closed_that_day"),
        (datetime(2027, 6, 14, 4, tzinfo=timezone.utc), "outside_business_hours"),
        (datetime(2027, 6, 14, 9, 17, tzinfo=timezone.utc), "not_a_slot_time"),
    ],
)
def test_every_refusal_says_why_in_words_a_caller_would_understand(client, start, expected):
    body = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": unique_phone(), "start": start.isoformat()},
        headers=KEY,
    ).json()
    assert body["status"] == expected
    assert body["reason"] == tools.REASONS[expected]
    assert body["appointment_id"] is None


def test_sending_the_spoken_label_as_the_start_gets_a_usable_error(client):
    offer = slots(client)["slots"][0]
    response = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": unique_phone(), "start": offer["spoken"]},
        headers=KEY,
    )
    assert response.status_code == 200, "a confused start must be recoverable, not a raw 422"
    body = response.json()
    assert body["status"] == "bad_start"
    assert tools.ISO_EXAMPLE in body["retry_with"]
    assert body["you_sent"] == offer["spoken"]
    assert body["appointment_id"] is None

    good = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": unique_phone(), "start": offer["start"]},
        headers=KEY,
    ).json()
    assert good["status"] == "booked", "the same call with the real start value must work"
    client.portal.call(db.set_appointment_status, int(good["appointment_id"]), "cancelled")


def test_rescheduling_with_the_spoken_label_is_also_recoverable(client):
    offer = slots(client)["slots"][0]
    booked = client.post(
        "/tools/book_appointment",
        json={"customer_name": "Ada", "phone": unique_phone(), "start": offer["start"]},
        headers=KEY,
    ).json()
    appointment_id = int(booked["appointment_id"])
    try:
        body = client.post(
            "/tools/reschedule_appointment",
            json={"appointment_id": appointment_id, "new_start": "next Tuesday at 9am"},
            headers=KEY,
        ).json()
        assert body["status"] == "bad_start"
        assert tools.ISO_EXAMPLE in body["retry_with"]
    finally:
        client.portal.call(db.set_appointment_status, appointment_id, "cancelled")


def test_a_booking_claimed_but_never_made_is_taken_back(client):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if is_caller(body):
            return reply("Hello, I would like a checkup please.")
        return reply("Lovely, I've booked you in for Monday at nine. Anything else?")

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book a checkup.",
            caller_name="Ada Lovelace",
            caller_phone=unique_phone(),
            model=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_turns=2,
        )

    result = client.portal.call(go)
    said = [turn.text for turn in result.turns]
    assert result.appointment_id is None
    assert result.false_claims >= 1
    assert duet.NOT_BOOKED_YET in said
    assert not any("I've booked you in" in line for line in said)


def test_a_real_booking_is_allowed_to_be_announced(client):
    start = slots(client)["slots"][0]["start"]
    phone = unique_phone()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if is_caller(body):
            return reply("Hello, I would like a checkup please.")
        if not [m for m in body["messages"] if m["role"] == "tool"]:
            return reply(
                "",
                [
                    {
                        "function": {
                            "name": "book_appointment",
                            "arguments": {
                                "customer_name": "Ada Lovelace",
                                "phone": phone,
                                "start": start,
                            },
                        }
                    }
                ],
            )
        return reply("You're booked, see you then.")

    async def go() -> duet.DuetResult:
        return await duet.run(
            goal="Book a checkup.",
            caller_name="Ada Lovelace",
            caller_phone=phone,
            model=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            max_turns=2,
        )

    result = client.portal.call(go)
    try:
        assert result.appointment_id is not None
        assert result.false_claims == 0
        assert "You're booked, see you then." in [turn.text for turn in result.turns]
    finally:
        if result.appointment_id:
            client.portal.call(db.set_appointment_status, result.appointment_id, "cancelled")


@pytest.mark.parametrize("field", ["service", "provider", "on_date", "part_of_day"])
def test_an_optional_field_left_blank_is_treated_as_unset(client, field):
    response = client.post(
        "/tools/check_availability", json={"days": 7, field: ""}, headers=KEY
    )
    assert response.status_code == 200, f"a blank {field} must not be a 422 the agent cannot fix"
    assert response.json()["status"] == "ok"
    assert response.json()["slots"]


def test_a_blank_service_on_a_booking_is_treated_as_unset(client):
    body = client.post(
        "/tools/book_appointment",
        json={
            "customer_name": "Ada",
            "phone": unique_phone(),
            "start": slots(client)["slots"][0]["start"],
            "service": "",
            "provider": "",
            "idempotency_key": "",
        },
        headers=KEY,
    ).json()
    assert body["status"] == "booked"
    client.portal.call(db.set_appointment_status, int(body["appointment_id"]), "cancelled")


def test_spoken_times_are_in_clinic_local_time_not_utc(client):
    zone = ZoneInfo(settings().clinic_timezone)
    for entry in slots(client)["slots"]:
        local = datetime.fromisoformat(entry["start"]).astimezone(zone)
        hour = local.hour % 12 or 12
        assert f"{hour}:{local.minute:02d}" in entry["spoken"]
        assert local.strftime("%A") in entry["spoken"]
        assert entry["provider"] in entry["spoken"]
