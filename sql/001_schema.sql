-- Appointments, call records, transcripts, and slot availability.

create table if not exists appointments (
    id bigserial primary key,
    customer_name text not null,
    phone text not null,
    starts_at timestamptz not null,
    duration_minutes int not null default 30,
    status text not null default 'scheduled'
        check (status in ('scheduled', 'confirmed', 'rescheduled', 'cancelled', 'no_response')),
    notes text,
    created_at timestamptz not null default now()
);

create index if not exists appointments_starts_at_idx on appointments (starts_at);

create table if not exists calls (
    conversation_id text primary key,
    call_sid text,
    appointment_id bigint references appointments (id) on delete set null,
    direction text not null check (direction in ('inbound', 'outbound')),
    mode text not null check (mode in ('direct', 'proxy')),
    attempt int not null default 1,
    started_at timestamptz not null default now(),
    ended_at timestamptz,
    duration_secs int,
    cost_credits numeric,
    cost_usd numeric,
    termination_reason text,
    successful text,
    summary_title text,
    sentiment text
);

create index if not exists calls_appointment_idx on calls (appointment_id);

create table if not exists transcript_turns (
    conversation_id text not null,
    seq int not null,
    role text not null check (role in ('user', 'agent')),
    text text not null,
    at timestamptz not null default now(),
    primary key (conversation_id, role, seq)
);

create or replace function free_slots(
    p_from timestamptz,
    p_to timestamptz,
    p_slot_minutes int default 30
)
returns table (slot timestamptz)
language sql
stable
as $$
    select g.slot
    from generate_series(
        date_trunc('hour', p_from),
        p_to,
        make_interval(mins => p_slot_minutes)
    ) as g (slot)
    where extract(isodow from g.slot) between 1 and 5
      and g.slot::time >= time '09:00'
      and g.slot::time < time '17:00'
      and g.slot > now()
      and not exists (
          select 1
          from appointments a
          where a.status in ('scheduled', 'confirmed', 'rescheduled')
            and tstzrange(a.starts_at, a.starts_at + make_interval(mins => a.duration_minutes))
                && tstzrange(g.slot, g.slot + make_interval(mins => p_slot_minutes))
      )
    order by g.slot;
$$;
