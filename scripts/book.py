"""Book an appointment and hand its reminder to Temporal: book.py "Ada" +14155551234 "2026-11-05 14:00"."""

import asyncio
import pathlib
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from app import db, workflows  # noqa: E402


async def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    name, phone, when = sys.argv[1], sys.argv[2], sys.argv[3]
    starts_at = datetime.fromisoformat(when).replace(tzinfo=timezone.utc)

    await db.connect()
    try:
        appointment_id = await db.create_appointment(name, phone, starts_at)
        if appointment_id is None:
            raise SystemExit(f"{starts_at.isoformat()} overlaps an existing appointment")
        workflow = await workflows.start_reminder(appointment_id)
    finally:
        await db.disconnect()

    print(f"appointment {appointment_id} booked for {starts_at.isoformat()}")
    print(f"reminder workflow {workflow} — watch it at http://localhost:8233")


if __name__ == "__main__":
    asyncio.run(main())
