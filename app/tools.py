"""Webhook tools the agent calls mid-conversation to read and write the appointment book."""

from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from . import db
from .config import settings

router = APIRouter(prefix="/tools")


async def require_key(x_api_key: str = Header(default="")) -> None:
    if x_api_key != settings().tool_api_key:
        raise HTTPException(status_code=401, detail="bad tool key")


class AvailabilityRequest(BaseModel):
    days: int = Field(default=7, ge=1, le=60)


class AppointmentRequest(BaseModel):
    appointment_id: int


class RescheduleRequest(BaseModel):
    appointment_id: int
    new_start: datetime


class LookupRequest(BaseModel):
    phone: str


@router.post("/check_availability", dependencies=[Depends(require_key)])
async def check_availability(payload: AvailabilityRequest) -> dict[str, list[str]]:
    slots = await db.free_slots(days=payload.days)
    return {"slots": [slot.isoformat() for slot in slots]}


@router.post("/confirm_appointment", dependencies=[Depends(require_key)])
async def confirm_appointment(payload: AppointmentRequest) -> dict[str, str]:
    appointment = await db.get_appointment(payload.appointment_id)
    if appointment is None:
        raise HTTPException(status_code=404, detail="no such appointment")
    await db.set_appointment_status(payload.appointment_id, "confirmed")
    return {"status": "confirmed", "starts_at": appointment["starts_at"].isoformat()}


@router.post("/cancel_appointment", dependencies=[Depends(require_key)])
async def cancel_appointment(payload: AppointmentRequest) -> dict[str, str]:
    appointment = await db.get_appointment(payload.appointment_id)
    if appointment is None:
        raise HTTPException(status_code=404, detail="no such appointment")
    await db.set_appointment_status(payload.appointment_id, "cancelled")
    return {"status": "cancelled"}


@router.post("/reschedule_appointment", dependencies=[Depends(require_key)])
async def reschedule_appointment(payload: RescheduleRequest) -> dict[str, str]:
    appointment = await db.get_appointment(payload.appointment_id)
    if appointment is None:
        raise HTTPException(status_code=404, detail="no such appointment")
    await db.reschedule_appointment(payload.appointment_id, payload.new_start)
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
