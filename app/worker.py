"""Temporal worker hosting the reminder workflow and its activities."""

import asyncio
import logging

from temporalio.worker import Worker

from . import db, workflows
from .config import settings


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    await db.connect()
    client = await workflows.client()
    worker = Worker(
        client,
        task_queue=settings().temporal_task_queue,
        workflows=[workflows.ReminderWorkflow],
        activities=[workflows.load_appointment, workflows.place_call, workflows.mark_no_response],
    )
    try:
        await worker.run()
    finally:
        await db.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
