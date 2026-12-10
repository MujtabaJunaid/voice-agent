"""Webhook tools the agent calls mid-conversation to read and write the appointment book."""

import hmac
import re
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import db
from .config import settings

router = APIRouter(prefix="/tools")

SLOT_TAKEN = "slot_taken"
NOT_BOOKABLE = "not_bookable"
DIALABLE = re.compile(r"^\+?[1-9]\d{7,14}$")
SEPARATORS = re.compile(r"[\s().\-/]")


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


class AvailabilityRequest(BaseModel):
    days: int = Field(default=7, ge=1, le=60)


class AppointmentRequest(BaseModel):
    appointment_id: int


class BookingRequest(BaseModel):
    customer_name: str = Field(min_length=1, max_length=120)
    phone: str = Field(min_length=3, max_length=32)
    start: datetime

    _check_phone = field_validator("phone")(dialable)


class RescheduleRequest(BaseModel):
    appointment_id: int
    new_start: datetime


class LookupRequest(BaseModel):
    phone: str

    _check_phone = field_validator("phone")(dialable)


async def _load(appointment_id: int) -> dict:
    appointment = await db.get_appointment(appointment_id)
    if appointment is None:
        raise HTTPException(status_code=404, detail="no such appointment")
    return appointment


def spoken(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    meridiem = "AM" if moment.hour < 12 else "PM"
    return f"{moment:%A} {moment.day} {moment:%B} at {hour}:{moment.minute:02d} {meridiem}"


@router.post("/check_availability", dependencies=[Depends(require_key)])
async def check_availability(payload: AvailabilityRequest) -> dict[str, list[dict[str, str]]]:
    slots = await db.free_slots(days=payload.days)
    return {
        "slots": [{"start": slot.isoformat(), "spoken": spoken(slot)} for slot in slots]
    }


@router.post("/book_appointment", dependencies=[Depends(require_key)])
async def book_appointment(payload: BookingRequest) -> dict[str, str | None]:
    if not await db.slot_is_free(payload.start):
        return {"status": NOT_BOOKABLE, "appointment_id": None, "starts_at": None}
    appointment_id = await db.create_appointment(
        payload.customer_name, payload.phone, payload.start
    )
    if appointment_id is None:
        return {"status": SLOT_TAKEN, "appointment_id": None, "starts_at": None}
    return {
        "status": "booked",
        "appointment_id": str(appointment_id),
        "starts_at": payload.start.isoformat(),
    }


@router.post("/confirm_appointment", dependencies=[Depends(require_key)])
async def confirm_appointment(payload: AppointmentRequest) -> dict[str, str]:
    appointment = await _load(payload.appointment_id)
    if not await db.set_appointment_status(payload.appointment_id, "confirmed"):
        return {"status": SLOT_TAKEN}
    return {"status": "confirmed", "starts_at": appointment["starts_at"].isoformat()}


@router.post("/cancel_appointment", dependencies=[Depends(require_key)])
async def cancel_appointment(payload: AppointmentRequest) -> dict[str, str]:
    await _load(payload.appointment_id)
    await db.set_appointment_status(payload.appointment_id, "cancelled")
    return {"status": "cancelled"}


@router.post("/reschedule_appointment", dependencies=[Depends(require_key)])
async def reschedule_appointment(payload: RescheduleRequest) -> dict[str, str]:
    await _load(payload.appointment_id)
    if not await db.slot_is_free(payload.new_start):
        return {"status": NOT_BOOKABLE}
    if not await db.reschedule_appointment(payload.appointment_id, payload.new_start):
        return {"status": SLOT_TAKEN}
    return {"status": "rescheduled", "starts_at": payload.new_start.isoformat()}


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
