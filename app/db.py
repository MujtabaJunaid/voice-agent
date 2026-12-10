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
        select a.id, a.customer_name, a.phone, a.starts_at, a.ends_at, a.duration_minutes,
               a.status, a.notes, a.provider_id, a.service_id,
               pr.spoken_name as provider_name, s.spoken_name as service_name
        from appointments a
        left join providers pr on pr.id = a.provider_id
        left join services s on s.id = a.service_id
        where a.id = $1
        """,
        appointment_id,
    )
    return dict(row) if row else None


async def create_appointment(
    customer_name: str,
    phone: str,
    starts_at: datetime,
    duration_minutes: int | None = None,
    provider_id: int | None = None,
    service_id: int | None = None,
    idempotency_key: str | None = None,
) -> int | None:
    try:
        return await pool().fetchval(
            """
            insert into appointments
                (customer_name, phone, starts_at, duration_minutes, provider_id, service_id,
                 idempotency_key)
            values ($1, $2, $3, $4, coalesce($5, (select min(id) from providers)), $6, $7)
            returning id
            """,
            customer_name,
            phone,
            starts_at,
            duration_minutes or settings().slot_minutes,
            provider_id,
            service_id,
            idempotency_key,
        )
    except asyncpg.ExclusionViolationError:
        return None
    except asyncpg.UniqueViolationError:
        return await appointment_for_key(idempotency_key) if idempotency_key else None


async def appointment_for_key(idempotency_key: str) -> int | None:
    return await pool().fetchval(
        "select id from appointments where idempotency_key = $1", idempotency_key
    )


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


async def free_slots(
    days: int,
    limit: int = 6,
    service_id: int | None = None,
    provider_id: int | None = None,
    on_or_after: datetime | None = None,
    part_of_day: str | None = None,
) -> list[dict[str, Any]]:
    config = settings()
    start = on_or_after or datetime.now(timezone.utc)
    rows = await pool().fetch(
        """
        select slot, provider_id, provider_name, duration_minutes
        from free_slots($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        """,
        start,
        start + timedelta(days=days),
        config.clinic_timezone,
        service_id,
        provider_id,
        config.slot_minutes,
        config.booking_lead_minutes,
        limit,
        config.slots_per_day,
        part_of_day if part_of_day in ("morning", "afternoon") else None,
    )
    return [dict(row) for row in rows]


async def slot_problem(
    at: datetime,
    service_id: int | None = None,
    provider_id: int | None = None,
    phone: str | None = None,
) -> str | None:
    config = settings()
    return await pool().fetchval(
        "select slot_problem($1, $2, $3, $4, $5, $6, $7)",
        at,
        config.clinic_timezone,
        service_id,
        provider_id,
        phone,
        config.slot_minutes,
        config.booking_lead_minutes,
    )


async def match_provider(name: str) -> list[dict[str, Any]]:
    rows = await pool().fetch(
        "select id, full_name, spoken_name from match_provider($1)", name
    )
    return [dict(row) for row in rows]


async def match_service(name: str) -> list[dict[str, Any]]:
    rows = await pool().fetch(
        "select id, name, spoken_name, duration_minutes from match_service($1)", name
    )
    return [dict(row) for row in rows]


async def list_providers() -> list[dict[str, Any]]:
    rows = await pool().fetch(
        """
        select pr.id, pr.full_name, pr.spoken_name, pr.role,
               coalesce(array_agg(s.name order by s.name) filter (where s.id is not null), '{}')
                   as services
        from providers pr
        left join provider_services ps on ps.provider_id = pr.id
        left join services s on s.id = ps.service_id and s.active
        where pr.active
        group by pr.id
        order by pr.id
        """
    )
    return [dict(row) for row in rows]


async def list_services() -> list[dict[str, Any]]:
    rows = await pool().fetch(
        """
        select s.id, s.name, s.spoken_name, s.duration_minutes,
               coalesce(array_agg(pr.spoken_name order by pr.id)
                   filter (where pr.id is not null), '{}') as providers
        from services s
        left join provider_services ps on ps.service_id = s.id
        left join providers pr on pr.id = ps.provider_id and pr.active
        where s.active
        group by s.id
        order by s.name
        """
    )
    return [dict(row) for row in rows]


async def opening_hours() -> list[dict[str, Any]]:
    rows = await pool().fetch(
        "select weekday, opens::text, closes::text from business_hours order by weekday"
    )
    return [dict(row) for row in rows]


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
