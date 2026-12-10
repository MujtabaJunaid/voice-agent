"""Runs the reminder workflow against a real Temporal server with compressed timings."""

import asyncio
import os
import uuid
from datetime import datetime, timezone

import pytest
from temporalio import activity
from temporalio.client import Client
from temporalio.worker import Worker

os.environ.setdefault("MODE", "proxy")

from app import workflows  # noqa: E402
from app.config import settings  # noqa: E402

FAST = {"answer_window_seconds": 1, "retry_gap_seconds": 1, "max_attempts": 3}


def due_now(status: str) -> workflows.AppointmentView:
    return workflows.AppointmentView(
        found=True,
        customer_name="Ada",
        phone="+10000000000",
        starts_at=datetime.now(timezone.utc).isoformat(),
        status=status,
    )


@pytest.fixture
async def client():
    config = settings()
    try:
        return await Client.connect(config.temporal_address, namespace=config.temporal_namespace)
    except Exception as error:
        pytest.skip(f"no Temporal at {config.temporal_address}: {error}")


def worker_for(client: Client, queue: str, *activities) -> Worker:
    return Worker(
        client,
        task_queue=queue,
        workflows=[workflows.ReminderWorkflow],
        activities=list(activities),
    )


async def test_stops_calling_once_the_appointment_is_confirmed(client):
    queue = f"test-{uuid.uuid4()}"
    placed: list[int] = []
    statuses = iter(["scheduled", "scheduled", "confirmed"])

    @activity.defn(name="load_appointment")
    async def load_appointment(appointment_id: int) -> workflows.AppointmentView:
        return due_now(next(statuses))

    @activity.defn(name="place_call")
    async def place_call(request: workflows.CallRequest) -> str:
        placed.append(request.attempt)
        return "conv_test"

    @activity.defn(name="mark_no_response")
    async def mark_no_response(appointment_id: int) -> None:
        raise AssertionError("must not give up on a confirmed appointment")

    async with worker_for(client, queue, load_appointment, place_call, mark_no_response):
        result = await client.execute_workflow(
            workflows.ReminderWorkflow.run,
            workflows.ReminderInput(appointment_id=1, lead_minutes=0, **FAST),
            id=f"reminder-confirm-{uuid.uuid4()}",
            task_queue=queue,
        )

    assert result == "confirmed"
    assert placed == [1]


async def test_gives_up_after_the_configured_attempts(client):
    queue = f"test-{uuid.uuid4()}"
    placed: list[int] = []
    gave_up: list[int] = []

    @activity.defn(name="load_appointment")
    async def load_appointment(appointment_id: int) -> workflows.AppointmentView:
        return due_now("scheduled")

    @activity.defn(name="place_call")
    async def place_call(request: workflows.CallRequest) -> str:
        placed.append(request.attempt)
        return "conv_test"

    @activity.defn(name="mark_no_response")
    async def mark_no_response(appointment_id: int) -> None:
        gave_up.append(appointment_id)

    async with worker_for(client, queue, load_appointment, place_call, mark_no_response):
        result = await client.execute_workflow(
            workflows.ReminderWorkflow.run,
            workflows.ReminderInput(appointment_id=7, lead_minutes=0, **FAST),
            id=f"reminder-giveup-{uuid.uuid4()}",
            task_queue=queue,
        )

    assert result == "no_response"
    assert placed == [1, 2, 3]
    assert gave_up == [7]


async def test_a_failed_dial_is_never_redialled_and_does_not_kill_the_reminder(client):
    queue = f"test-{uuid.uuid4()}"
    placed: list[int] = []
    gave_up: list[int] = []

    @activity.defn(name="load_appointment")
    async def load_appointment(appointment_id: int) -> workflows.AppointmentView:
        return due_now("scheduled")

    @activity.defn(name="place_call")
    async def place_call(request: workflows.CallRequest) -> str:
        placed.append(request.attempt)
        raise RuntimeError("the carrier refused the call")

    @activity.defn(name="mark_no_response")
    async def mark_no_response(appointment_id: int) -> None:
        gave_up.append(appointment_id)

    async with worker_for(client, queue, load_appointment, place_call, mark_no_response):
        result = await client.execute_workflow(
            workflows.ReminderWorkflow.run,
            workflows.ReminderInput(appointment_id=11, lead_minutes=0, **FAST),
            id=f"reminder-dial-fails-{uuid.uuid4()}",
            task_queue=queue,
        )

    assert result == "no_response"
    assert placed == [1, 2, 3]
    assert gave_up == [11]


async def test_post_call_signal_ends_the_answer_wait(client):
    queue = f"test-{uuid.uuid4()}"
    placed = asyncio.Event()
    statuses = iter(["scheduled", "scheduled", "confirmed"])

    @activity.defn(name="load_appointment")
    async def load_appointment(appointment_id: int) -> workflows.AppointmentView:
        return due_now(next(statuses))

    @activity.defn(name="place_call")
    async def place_call(request: workflows.CallRequest) -> str:
        placed.set()
        return "conv_signalled"

    @activity.defn(name="mark_no_response")
    async def mark_no_response(appointment_id: int) -> None:
        raise AssertionError("must not give up after a signalled call")

    async with worker_for(client, queue, load_appointment, place_call, mark_no_response):
        handle = await client.start_workflow(
            workflows.ReminderWorkflow.run,
            workflows.ReminderInput(
                appointment_id=3, lead_minutes=0, answer_window_seconds=120,
                retry_gap_seconds=1, max_attempts=3,
            ),
            id=f"reminder-signal-{uuid.uuid4()}",
            task_queue=queue,
        )
        await asyncio.wait_for(placed.wait(), timeout=30)
        await handle.signal(workflows.ReminderWorkflow.call_finished, "conv_signalled")
        result = await asyncio.wait_for(handle.result(), timeout=30)

    assert result == "confirmed"
