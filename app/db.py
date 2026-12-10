"""Postgres access layer: appointments, call records, and transcript turns."""

from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from .config import settings

_pool: asyncpg.Pool | None = None

ACTIVE_STATUSES = ("scheduled", "confirmed", "rescheduled")


async def connect() -> None:
    global _pool
    _pool = await asyncpg.create_pool(settings().database_url, min_size=1, max_size=10)


async def disconnect() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("database pool is not initialised")
    return _pool


async def get_appointment(appointment_id: int) -> dict[str, Any] | None:
    row = await pool().fetchrow(
        """
        select id, customer_name, phone, starts_at, ends_at, duration_minutes, status, notes
        from appointments
        where id = $1
        """,
        appointment_id,
    )
    return dict(row) if row else None


async def create_appointment(
    customer_name: str, phone: str, starts_at: datetime, duration_minutes: int | None = None
) -> int | None:
    try:
        return await pool().fetchval(
            """
            insert into appointments (customer_name, phone, starts_at, duration_minutes)
            values ($1, $2, $3, $4)
            returning id
            """,
            customer_name,
            phone,
            starts_at,
            duration_minutes or settings().slot_minutes,
        )
    except asyncpg.ExclusionViolationError:
        return None


async def set_appointment_status(appointment_id: int, status: str) -> bool:
    try:
        await pool().execute(
            "update appointments set status = $2 where id = $1", appointment_id, status
        )
    except asyncpg.ExclusionViolationError:
        return False
    return True


async def reschedule_appointment(appointment_id: int, starts_at: datetime) -> bool:
    try:
        await pool().execute(
            "update appointments set starts_at = $2, status = 'rescheduled' where id = $1",
            appointment_id,
            starts_at,
        )
    except asyncpg.ExclusionViolationError:
        return False
    return True


async def find_appointment_by_phone(phone: str) -> dict[str, Any] | None:
    row = await pool().fetchrow(
        """
        select id, customer_name, phone, starts_at, duration_minutes, status
        from appointments
        where phone = $1 and status = any($2::text[]) and starts_at > now()
        order by starts_at
        limit 1
        """,
        phone,
        list(ACTIVE_STATUSES),
    )
    return dict(row) if row else None


async def free_slots(days: int, limit: int = 6) -> list[datetime]:
    config = settings()
    start = datetime.now(timezone.utc)
    rows = await pool().fetch(
        "select slot from free_slots($1, $2, $3, $4, $5, $6)",
        start,
        start + timedelta(days=days),
        config.slot_minutes,
        config.booking_lead_minutes,
        limit,
        config.slots_per_day,
    )
    return [row["slot"] for row in rows]


async def slot_is_free(at: datetime) -> bool:
    config = settings()
    return await pool().fetchval(
        "select is_free_slot($1, $2, $3)",
        at,
        config.slot_minutes,
        config.booking_lead_minutes,
    )


async def record_call(
    conversation_id: str,
    direction: str,
    appointment_id: int | None = None,
    call_sid: str | None = None,
    attempt: int = 1,
    mode: str | None = None,
) -> None:
    await pool().execute(
        """
        insert into calls (conversation_id, call_sid, appointment_id, direction, mode, attempt)
        values ($1, $2, $3, $4, $5, $6)
        on conflict (conversation_id) do update
        set call_sid = coalesce(excluded.call_sid, calls.call_sid),
            appointment_id = coalesce(excluded.appointment_id, calls.appointment_id)
        """,
        conversation_id,
        call_sid,
        appointment_id,
        direction,
        mode or settings().mode,
        attempt,
    )


async def appointment_for_conversation(conversation_id: str) -> int | None:
    return await pool().fetchval(
        "select appointment_id from calls where conversation_id = $1", conversation_id
    )


async def add_turn(conversation_id: str, role: str, seq: int, text: str) -> None:
    await pool().execute(
        """
        insert into transcript_turns (conversation_id, seq, role, text)
        values ($1, $2, $3, $4)
        on conflict (conversation_id, seq) do update
        set role = excluded.role, text = excluded.text
        """,
        conversation_id,
        seq,
        role,
        text,
    )


async def replace_transcript(conversation_id: str, turns: list[tuple[str, str]]) -> None:
    async with pool().acquire() as connection:
        async with connection.transaction():
            await connection.execute(
                "delete from transcript_turns where conversation_id = $1", conversation_id
            )
            await connection.executemany(
                """
                insert into transcript_turns (conversation_id, seq, role, text)
                values ($1, $2, $3, $4)
                """,
                [
                    (conversation_id, seq, role, text)
                    for seq, (role, text) in enumerate(turns)
                ],
            )


async def transcript(conversation_id: str) -> list[dict[str, Any]]:
    rows = await pool().fetch(
        """
        select role, text
        from transcript_turns
        where conversation_id = $1
        order by seq
        """,
        conversation_id,
    )
    return [dict(row) for row in rows]


async def finish_call(conversation_id: str, metadata: dict[str, Any], analysis: dict[str, Any]) -> None:
    sentiment = (analysis.get("sentiment_analysis") or {}).get("overall_label")
    await pool().execute(
        """
        update calls
        set ended_at = now(),
            duration_secs = $2,
            cost_credits = $3,
            cost_usd = $4,
            termination_reason = $5,
            successful = $6,
            summary_title = $7,
            sentiment = $8
        where conversation_id = $1
        """,
        conversation_id,
        metadata.get("call_duration_secs"),
        metadata.get("cost"),
        metadata.get("cost_fiat"),
        metadata.get("termination_reason"),
        analysis.get("call_successful"),
        analysis.get("call_summary_title"),
        sentiment,
    )
