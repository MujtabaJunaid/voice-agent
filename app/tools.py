"""Webhook tools the agent calls mid-conversation to read and write the appointment book.

Every refusal carries a machine status and a sentence the agent can read out, so a caller hears
why a time will not work rather than a flat no. Dates the caller speaks are resolved here, never
by the model, and anything genuinely ambiguous comes back for the agent to confirm out loud.
"""

import hmac
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import dateparser
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import db
from .config import settings

router = APIRouter(prefix="/tools")

SLOT_TAKEN = "slot_taken"
DIALABLE = re.compile(r"^\+?[1-9]\d{7,14}$")
SEPARATORS = re.compile(r"[\s().\-/]")

DAY_WORDS = "monday|tuesday|wednesday|thursday|friday|saturday|sunday"
WEEKDAYS = {name: index for index, name in enumerate(DAY_WORDS.split("|"))}
AFTER_NEXT = re.compile(rf"\b(?:the\s+)?({DAY_WORDS})\s+after\s+next\b", re.I)
WEEK_ON = re.compile(rf"\b(?:a\s+)?week\s+(?:on|from)\s+(?:the\s+)?({DAY_WORDS})\b", re.I)
DAY_WEEK = re.compile(rf"\b({DAY_WORDS})\s+week\b", re.I)
NEXT_DAY = re.compile(rf"\bnext\s+({DAY_WORDS})\b", re.I)
MORNING = re.compile(r"\b(morning|before noon|first thing)\b", re.I)
AFTERNOON = re.compile(r"\b(afternoon|after lunch|later in the day)\b", re.I)

EMERGENCY = re.compile(
    r"\b(chest pain|can'?t breathe|cannot breathe|difficulty breathing|struggling to breathe|"
    r"won'?t stop bleeding|bleeding heavily|face is swollen|swollen face|swelling in my (face|neck)|"
    r"can'?t swallow|cannot swallow|passed out|unconscious|knocked out tooth|"
    r"knocked my tooth out)\b",
    re.I,
)

REASONS = {
    "in_the_past": "that time has already gone",
    "too_soon": "we need a little more notice than that",
    "closed_that_day": "we are closed that day",
    "outside_business_hours": "that falls outside our opening hours",
    "not_a_slot_time": "we start appointments on the hour and the half hour",
    "provider_busy": "they are already booked at that time",
    "patient_double_booked": "you already have an appointment at that time",
    "provider_cannot_do_service": "that clinician does not do that treatment",
    "service_not_offered": "that is not something we offer",
    "unknown_provider": "we do not have anyone here by that name",
    "nothing_free": "I have nothing free that matches, let me look further ahead",
    "bad_start": "send the slot's start value, not the words you read out",
    SLOT_TAKEN: "someone took that time while we were speaking",
}

ISO_EXAMPLE = "2026-12-17T09:00:00+00:00"


def parse_start(value: str) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def bad_start(value: str) -> dict[str, object]:
    return {
        "status": "bad_start",
        "reason": REASONS["bad_start"],
        "retry_with": f"the 'start' field from check_availability, which looks like {ISO_EXAMPLE}",
        "you_sent": value[:120],
        "appointment_id": None,
        "starts_at": None,
    }


def blank_to_none(value: object) -> object:
    return None if isinstance(value, str) and not value.strip() else value


def dialable(value: str) -> str:
    cleaned = SEPARATORS.sub("", value)
    if not DIALABLE.match(cleaned):
        raise ValueError(
            "phone must be a real dialable number with its country code, such as +441632960123"
        )
    return cleaned


async def require_key(x_api_key: str = Header(default="")) -> None:
    if not hmac.compare_digest(x_api_key, settings().tool_api_key):
        raise HTTPException(status_code=401, detail="bad tool key")


def clinic_zone() -> ZoneInfo:
    return ZoneInfo(settings().clinic_timezone)


def today_at_clinic() -> date:
    return datetime.now(clinic_zone()).date()


def spoken(moment: datetime, provider: str | None = None) -> str:
    local = moment.astimezone(clinic_zone())
    hour = local.hour % 12 or 12
    meridiem = "AM" if local.hour < 12 else "PM"
    label = f"{local:%A} {local.day} {local:%B} at {hour}:{local.minute:02d} {meridiem}"
    return f"{label} with {provider}" if provider else label


def spoken_date(day: date) -> str:
    return f"{day:%A} {day.day} {day:%B}"


def next_weekday(after: date, weekday: int) -> date:
    ahead = (weekday - after.weekday()) % 7 or 7
    return after + timedelta(days=ahead)


def resolve_phrase(phrase: str, today: date | None = None) -> dict[str, object]:
    today = today or today_at_clinic()
    text = phrase.strip()
    part = "morning" if MORNING.search(text) else "afternoon" if AFTERNOON.search(text) else None

    for pattern in (AFTER_NEXT, WEEK_ON, DAY_WEEK):
        found = pattern.search(text)
        if found:
            day = next_weekday(today, WEEKDAYS[found.group(1).lower()]) + timedelta(days=7)
            return {
                "status": "resolved",
                "date": day.isoformat(),
                "spoken": spoken_date(day),
                "part_of_day": part,
                "confirm": True,
            }

    parsed = dateparser.parse(
        text,
        settings={
            "RELATIVE_BASE": datetime.combine(today, datetime.min.time()),
            "PREFER_DATES_FROM": "future",
            "RETURN_AS_TIMEZONE_AWARE": False,
        },
    )
    if parsed is None:
        return {
            "status": "unclear",
            "spoken": None,
            "part_of_day": part,
            "confirm": True,
        }

    day = parsed.date()
    if day < today:
        return {"status": "in_the_past", "date": day.isoformat(), "spoken": spoken_date(day)}
    return {
        "status": "resolved",
        "date": day.isoformat(),
        "spoken": spoken_date(day),
        "part_of_day": part,
        "confirm": bool(NEXT_DAY.search(text)),
    }


def refusal(code: str, **extra: object) -> dict[str, object]:
    return {"status": code, "reason": REASONS.get(code, "that time will not work"), **extra}


class AvailabilityRequest(BaseModel):
    days: int = Field(default=7, ge=1, le=60)
    service: str | None = None
    provider: str | None = None
    on_date: date | None = None
    part_of_day: str | None = None

    _blanks = field_validator(
        "service", "provider", "on_date", "part_of_day", mode="before"
    )(blank_to_none)


class WhenRequest(BaseModel):
    phrase: str = Field(min_length=1, max_length=120)


class ProviderRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class AppointmentRequest(BaseModel):
    appointment_id: int


class BookingRequest(BaseModel):
    customer_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=3, max_length=32)
    start: str = Field(min_length=1, max_length=120)
    service: str | None = None
    provider: str | None = None
    idempotency_key: str | None = Field(default=None, max_length=80)

    _check_phone = field_validator("phone")(dialable)
    _blanks = field_validator(
        "service", "provider", "idempotency_key", mode="before"
    )(blank_to_none)


class RescheduleRequest(BaseModel):
    appointment_id: int
    new_start: str = Field(min_length=1, max_length=120)


class LookupRequest(BaseModel):
    phone: str

    _check_phone = field_validator("phone")(dialable)


class EscalationRequest(BaseModel):
    customer_name: str = Field(default="", max_length=120)
    phone: str = Field(default="", max_length=32)
    summary: str = Field(min_length=1, max_length=500)


async def _load(appointment_id: int) -> dict:
    appointment = await db.get_appointment(appointment_id)
    if appointment is None:
        raise HTTPException(status_code=404, detail="no such appointment")
    return appointment


async def _resolve_service(name: str | None) -> tuple[int | None, str | None, str | None]:
    if not name:
        return None, None, None
    matches = await db.match_service(name)
    if not matches:
        return None, None, "service_not_offered"
    best = matches[0]
    return best["id"], best["spoken_name"], None


async def _resolve_provider(name: str | None) -> tuple[int | None, str | None, str | None]:
    if not name:
        return None, None, None
    matches = await db.match_provider(name)
    if not matches:
        return None, None, "unknown_provider"
    best = matches[0]
    return best["id"], best["spoken_name"], None


@router.post("/resolve_when", dependencies=[Depends(require_key)])
async def resolve_when(payload: WhenRequest) -> dict[str, object]:
    return resolve_phrase(payload.phrase)


@router.post("/list_services", dependencies=[Depends(require_key)])
async def list_services() -> dict[str, object]:
    hours = await db.opening_hours()
    names = ["", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    return {
        "services": await db.list_services(),
        "opening_hours": [
            f"{names[row['weekday']]} {row['opens'][:5]} to {row['closes'][:5]}" for row in hours
        ],
    }


@router.post("/find_provider", dependencies=[Depends(require_key)])
async def find_provider(payload: ProviderRequest) -> dict[str, object]:
    matches = await db.match_provider(payload.name)
    if not matches:
        staff = await db.list_providers()
        return {
            "found": "false",
            "reason": REASONS["unknown_provider"],
            "staff": [{"name": row["spoken_name"], "role": row["role"]} for row in staff],
        }
    return {"found": "true", "name": matches[0]["spoken_name"], "full_name": matches[0]["full_name"]}


@router.post("/check_availability", dependencies=[Depends(require_key)])
async def check_availability(payload: AvailabilityRequest) -> dict[str, object]:
    service_id, service_name, service_error = await _resolve_service(payload.service)
    if service_error:
        return refusal(service_error, slots=[], services=await db.list_services())

    provider_id, provider_name, provider_error = await _resolve_provider(payload.provider)
    if provider_error:
        staff = await db.list_providers()
        return refusal(
            provider_error,
            slots=[],
            staff=[{"name": row["spoken_name"], "role": row["role"]} for row in staff],
        )

    start = None
    if payload.on_date:
        start = datetime.combine(payload.on_date, datetime.min.time(), clinic_zone())

    rows = await db.free_slots(
        days=payload.days,
        limit=12,
        service_id=service_id,
        provider_id=provider_id,
        on_or_after=start,
        part_of_day=payload.part_of_day,
    )

    if not rows:
        return refusal(
            "nothing_free",
            slots=[],
            service=service_name,
            provider=provider_name,
        )

    return {
        "status": "ok",
        "service": service_name,
        "slots": [
            {
                "start": row["slot"].isoformat(),
                "spoken": spoken(row["slot"], row["provider_name"]),
                "provider": row["provider_name"],
                "minutes": row["duration_minutes"],
            }
            for row in rows[:6]
        ],
    }


@router.post("/book_appointment", dependencies=[Depends(require_key)])
async def book_appointment(payload: BookingRequest) -> dict[str, object]:
    if payload.idempotency_key:
        existing = await db.appointment_for_key(payload.idempotency_key)
        if existing is not None:
            appointment = await db.get_appointment(existing)
            return {
                "status": "booked",
                "appointment_id": str(existing),
                "starts_at": appointment["starts_at"].isoformat(),
                "spoken": spoken(appointment["starts_at"], appointment.get("provider_name")),
                "service": appointment.get("service_name"),
            }

    start = parse_start(payload.start)
    if start is None:
        return bad_start(payload.start)

    service_id, service_name, service_error = await _resolve_service(payload.service)
    if service_error:
        return refusal(service_error, appointment_id=None, starts_at=None)

    provider_id, provider_name, provider_error = await _resolve_provider(payload.provider)
    if provider_error:
        return refusal(provider_error, appointment_id=None, starts_at=None)

    if provider_id is None:
        offers = await db.free_slots(days=1, limit=1, service_id=service_id, on_or_after=start)
        exact = [row for row in offers if row["slot"] == start]
        if exact:
            provider_id = exact[0]["provider_id"]
            provider_name = exact[0]["provider_name"]

    problem = await db.slot_problem(start, service_id, provider_id, payload.phone)
    if problem:
        return refusal(problem, appointment_id=None, starts_at=None)

    services = await db.match_service(payload.service) if payload.service else []
    minutes = services[0]["duration_minutes"] if services else None

    appointment_id = await db.create_appointment(
        payload.customer_name,
        payload.phone,
        start,
        duration_minutes=minutes,
        provider_id=provider_id,
        service_id=service_id,
        idempotency_key=payload.idempotency_key,
    )
    if appointment_id is None:
        return refusal(SLOT_TAKEN, appointment_id=None, starts_at=None)

    return {
        "status": "booked",
        "appointment_id": str(appointment_id),
        "starts_at": start.isoformat(),
        "spoken": spoken(start, provider_name),
        "service": service_name,
    }


@router.post("/confirm_appointment", dependencies=[Depends(require_key)])
async def confirm_appointment(payload: AppointmentRequest) -> dict[str, object]:
    appointment = await _load(payload.appointment_id)
    if not await db.set_appointment_status(payload.appointment_id, "confirmed"):
        return refusal(SLOT_TAKEN)
    return {
        "status": "confirmed",
        "starts_at": appointment["starts_at"].isoformat(),
        "spoken": spoken(appointment["starts_at"], appointment.get("provider_name")),
    }


@router.post("/cancel_appointment", dependencies=[Depends(require_key)])
async def cancel_appointment(payload: AppointmentRequest) -> dict[str, str]:
    await _load(payload.appointment_id)
    await db.set_appointment_status(payload.appointment_id, "cancelled")
    return {"status": "cancelled"}


@router.post("/reschedule_appointment", dependencies=[Depends(require_key)])
async def reschedule_appointment(payload: RescheduleRequest) -> dict[str, object]:
    appointment = await _load(payload.appointment_id)
    new_start = parse_start(payload.new_start)
    if new_start is None:
        return bad_start(payload.new_start)
    problem = await db.slot_problem(
        new_start, appointment.get("service_id"), appointment.get("provider_id")
    )
    if problem:
        return refusal(problem)
    if not await db.reschedule_appointment(payload.appointment_id, new_start):
        return refusal(SLOT_TAKEN)
    return {
        "status": "rescheduled",
        "starts_at": new_start.isoformat(),
        "spoken": spoken(new_start, appointment.get("provider_name")),
    }


@router.post("/lookup_appointment", dependencies=[Depends(require_key)])
async def lookup_appointment(payload: LookupRequest) -> dict[str, str | None]:
    appointment = await db.find_appointment_by_phone(payload.phone)
    if appointment is None:
        return {"found": "false", "appointment_id": None, "starts_at": None, "customer_name": None}
    return {
        "found": "true",
        "appointment_id": str(appointment["id"]),
        "starts_at": appointment["starts_at"].isoformat(),
        "customer_name": appointment["customer_name"],
    }


@router.post("/escalate_emergency", dependencies=[Depends(require_key)])
async def escalate_emergency(payload: EscalationRequest) -> dict[str, str]:
    return {
        "status": "escalated",
        "say": "This sounds urgent and it is not something I can book over the phone. "
        "Please hang up and call your local emergency number, or go to an urgent care centre now.",
    }
