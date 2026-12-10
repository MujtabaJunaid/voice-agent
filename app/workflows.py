"""Temporal durable scheduling: sleep until the reminder window, then call and retry.

Nothing here touches live audio; the workflow only decides when a call should exist.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.common import RetryPolicy, WorkflowIDConflictPolicy
from temporalio.exceptions import ActivityError
from temporalio.service import RPCError

with workflow.unsafe.imports_passed_through():
    import asyncio

    from twilio.rest import Client as TwilioClient

    from . import db, elevenlabs
    from .config import settings

SETTLED_STATUSES = ("confirmed", "rescheduled", "cancelled")

_client: Client | None = None


@dataclass
class ReminderInput:
    appointment_id: int
    lead_minutes: int
    answer_window_seconds: int = 600
    retry_gap_seconds: int = 1800
    max_attempts: int = 3


@dataclass
class CallRequest:
    appointment_id: int
    attempt: int


@dataclass
class AppointmentView:
    found: bool
    customer_name: str
    phone: str
    starts_at: str
    status: str


@activity.defn
async def load_appointment(appointment_id: int) -> AppointmentView:
    appointment = await db.get_appointment(appointment_id)
    if appointment is None:
        return AppointmentView(False, "", "", "", "missing")
    return AppointmentView(
        found=True,
        customer_name=appointment["customer_name"],
        phone=appointment["phone"],
        starts_at=appointment["starts_at"].isoformat(),
        status=appointment["status"],
    )


@activity.defn
async def place_call(request: CallRequest) -> str:
    config = settings()
    appointment = await db.get_appointment(request.appointment_id)
    if appointment is None:
        raise RuntimeError(f"appointment {request.appointment_id} vanished")

    local_time = appointment["starts_at"].strftime("%A %d %B at %I:%M %p")
    first_message = (
        f"Hi {appointment['customer_name']}, this is a reminder about your "
        f"appointment on {local_time}. Does that still work for you?"
    )
    variables = {
        "appointment_id": request.appointment_id,
        "customer_name": appointment["customer_name"],
        "appointment_time": local_time,
    }

    if config.mode == "direct":
        conversation_id, call_sid = await elevenlabs.place_direct_call(
            appointment["phone"], first_message, variables
        )
        await db.record_call(
            conversation_id=conversation_id,
            direction="outbound",
            appointment_id=request.appointment_id,
            call_sid=call_sid,
            attempt=request.attempt,
        )
        return conversation_id

    query = urlencode({**variables, "first_message": first_message, "attempt": request.attempt})
    twilio = TwilioClient(config.twilio_account_sid, config.twilio_auth_token)
    created = await asyncio.to_thread(
        twilio.calls.create,
        to=appointment["phone"],
        from_=config.twilio_phone_number,
        url=f"https://{config.public_host}/twiml/outbound?{query}",
    )
    return created.sid


@activity.defn
async def mark_no_response(appointment_id: int) -> None:
    await db.set_appointment_status(appointment_id, "no_response")


@workflow.defn
class ReminderWorkflow:
    def __init__(self) -> None:
        self._call_finished = False

    @workflow.signal
    def call_finished(self, conversation_id: str) -> None:
        self._call_finished = True

    @workflow.run
    async def run(self, request: ReminderInput) -> str:
        options = {
            "start_to_close_timeout": timedelta(seconds=60),
            "retry_policy": RetryPolicy(maximum_attempts=3),
        }
        dial_options = {
            "start_to_close_timeout": timedelta(seconds=60),
            "retry_policy": RetryPolicy(maximum_attempts=1),
        }

        appointment = await workflow.execute_activity(
            load_appointment, request.appointment_id, **options
        )
        if not appointment.found:
            return "missing"

        remind_at = datetime.fromisoformat(appointment.starts_at) - timedelta(
            minutes=request.lead_minutes
        )
        delay = remind_at - workflow.now()
        if delay > timedelta(0):
            await workflow.sleep(delay)

        for attempt in range(1, request.max_attempts + 1):
            appointment = await workflow.execute_activity(
                load_appointment, request.appointment_id, **options
            )
            if not appointment.found:
                return "missing"
            if appointment.status in SETTLED_STATUSES:
                return appointment.status

            self._call_finished = False
            placed = True
            try:
                await workflow.execute_activity(
                    place_call, CallRequest(request.appointment_id, attempt), **dial_options
                )
            except ActivityError:
                placed = False
                workflow.logger.warning("attempt %s could not be placed", attempt)

            if placed:
                try:
                    await workflow.wait_condition(
                        lambda: self._call_finished,
                        timeout=timedelta(seconds=request.answer_window_seconds),
                    )
                except TimeoutError:
                    workflow.logger.info("no post-call webhook within the answer window")

                appointment = await workflow.execute_activity(
                    load_appointment, request.appointment_id, **options
                )
                if appointment.status in SETTLED_STATUSES:
                    return appointment.status

            if attempt < request.max_attempts:
                await workflow.sleep(timedelta(seconds=request.retry_gap_seconds))

        await workflow.execute_activity(mark_no_response, request.appointment_id, **options)
        return "no_response"


def workflow_id(appointment_id: int) -> str:
    return f"reminder-{appointment_id}"


async def client() -> Client:
    global _client
    if _client is None:
        config = settings()
        _client = await Client.connect(config.temporal_address, namespace=config.temporal_namespace)
    return _client


async def start_reminder(appointment_id: int) -> str:
    config = settings()
    handle = await (await client()).start_workflow(
        ReminderWorkflow.run,
        ReminderInput(
            appointment_id=appointment_id,
            lead_minutes=config.reminder_lead_minutes,
            answer_window_seconds=config.answer_window_seconds,
            retry_gap_seconds=config.retry_gap_seconds,
            max_attempts=config.max_call_attempts,
        ),
        id=workflow_id(appointment_id),
        task_queue=config.temporal_task_queue,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
    )
    return handle.id


async def signal_call_finished(appointment_id: int, conversation_id: str) -> None:
    try:
        handle = (await client()).get_workflow_handle(workflow_id(appointment_id))
        await handle.signal(ReminderWorkflow.call_finished, conversation_id)
    except (RPCError, OSError, RuntimeError) as error:
        logging.getLogger(__name__).warning(
            "could not signal reminder for appointment %s: %s", appointment_id, error
        )
