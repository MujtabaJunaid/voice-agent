-- Database-enforced no double-booking, indexes for the two hot lookups, a mode for
-- agent-to-agent calls, and one ordering per transcript.

alter table appointments add column if not exists ends_at timestamptz;

create or replace function appointments_sync_ends_at() returns trigger
language plpgsql
as $$
begin
    new.ends_at := new.starts_at + make_interval(mins => new.duration_minutes);
    return new;
end;
$$;

create or replace trigger appointments_ends_at
    before insert or update of starts_at, duration_minutes on appointments
    for each row execute function appointments_sync_ends_at();

update appointments
set ends_at = starts_at + make_interval(mins => duration_minutes)
where ends_at is null;

alter table appointments alter column ends_at set not null;

alter table appointments drop constraint if exists appointments_no_overlap;
alter table appointments add constraint appointments_no_overlap
    exclude using gist (tstzrange(starts_at, ends_at) with &&)
    where (status in ('scheduled', 'confirmed', 'rescheduled'));

create index if not exists appointments_phone_idx on appointments (phone, starts_at);

alter table calls drop constraint if exists calls_mode_check;
alter table calls add constraint calls_mode_check
    check (mode in ('direct', 'proxy', 'duet'));

delete from transcript_turns victim
where exists (
    select 1
    from transcript_turns keeper
    where keeper.conversation_id = victim.conversation_id
      and keeper.seq = victim.seq
      and keeper.ctid < victim.ctid
);

alter table transcript_turns drop constraint if exists transcript_turns_pkey;
alter table transcript_turns add primary key (conversation_id, seq);

drop function if exists free_slots(timestamptz, timestamptz, int);

create or replace function free_slots(
    p_from timestamptz,
    p_to timestamptz,
    p_slot_minutes int default 30,
    p_lead_minutes int default 0,
    p_limit int default 8,
    p_per_day int default 0
)
returns table (slot timestamptz)
language sql
stable
as $$
    with opens_at as (
        select greatest(p_from, now() + make_interval(mins => p_lead_minutes)) as at
    ),
    candidates as (
        select g.slot,
               row_number() over (partition by g.slot::date order by g.slot) as offered_that_day
        from opens_at o,
             generate_series(
                 date_trunc('hour', o.at),
                 p_to,
                 make_interval(mins => p_slot_minutes)
             ) as g (slot)
        where g.slot >= o.at
          and extract(isodow from g.slot) between 1 and 5
          and g.slot::time >= time '09:00'
          and g.slot::time < time '17:00'
          and not exists (
              select 1
              from appointments a
              where a.status in ('scheduled', 'confirmed', 'rescheduled')
                and tstzrange(a.starts_at, a.ends_at)
                    && tstzrange(g.slot, g.slot + make_interval(mins => p_slot_minutes))
          )
    )
    select candidates.slot
    from candidates
    where p_per_day = 0 or candidates.offered_that_day <= p_per_day
    order by candidates.slot
    limit p_limit;
$$;

create or replace function is_free_slot(
    p_at timestamptz,
    p_slot_minutes int default 30,
    p_lead_minutes int default 0
)
returns boolean
language sql
stable
as $$
    select exists (
        select 1
        from free_slots(p_at, p_at, p_slot_minutes, p_lead_minutes, 1, 0) as candidate (slot)
        where candidate.slot = p_at
    );
$$;
