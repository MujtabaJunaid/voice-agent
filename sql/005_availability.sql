-- Availability in clinic local time. free_slots only offers times a named provider can actually
-- work; slot_problem names the one reason a requested time is refused, so the agent can say it.

do $$
declare
    victim text;
begin
    for victim in
        select oid::regprocedure::text
        from pg_proc
        where proname in ('free_slots', 'is_free_slot')
          and pronamespace = 'public'::regnamespace
    loop
        execute 'drop function ' || victim;
    end loop;
end;
$$;

create or replace function free_slots(
    p_from timestamptz,
    p_to timestamptz,
    p_tz text default 'UTC',
    p_service_id bigint default null,
    p_provider_id bigint default null,
    p_step_minutes int default 30,
    p_lead_minutes int default 0,
    p_limit int default 8,
    p_per_day int default 0,
    p_part_of_day text default null
)
returns table (
    slot timestamptz,
    provider_id bigint,
    provider_name text,
    duration_minutes int
)
language sql
stable
as $$
    with params as (
        select
            greatest(p_from, now() + make_interval(mins => p_lead_minutes)) as opens_at,
            coalesce(
                (select s.duration_minutes from services s where s.id = p_service_id),
                p_step_minutes
            ) as mins
    ),
    who as (
        select pr.id, pr.spoken_name
        from providers pr
        where pr.active
          and (p_provider_id is null or pr.id = p_provider_id)
          and (
              p_service_id is null
              or exists (
                  select 1
                  from provider_services ps
                  where ps.provider_id = pr.id and ps.service_id = p_service_id
              )
          )
    ),
    grid as (
        select g.slot, params.mins
        from params
        cross join lateral generate_series(
            date_trunc('hour', params.opens_at at time zone p_tz) at time zone p_tz,
            p_to,
            make_interval(mins => p_step_minutes)
        ) as g (slot)
        where g.slot >= params.opens_at
    ),
    open_grid as (
        select grid.slot, grid.mins
        from grid
        join business_hours bh
          on bh.weekday = extract(isodow from (grid.slot at time zone p_tz))::int
        where (grid.slot at time zone p_tz)::time >= bh.opens
          and ((grid.slot at time zone p_tz) + make_interval(mins => grid.mins))::time <= bh.closes
          and ((grid.slot at time zone p_tz) + make_interval(mins => grid.mins))::date
              = (grid.slot at time zone p_tz)::date
          and not exists (
              select 1 from closures c where c.on_date = (grid.slot at time zone p_tz)::date
          )
          and (
              p_part_of_day is null
              or (p_part_of_day = 'morning'
                  and extract(hour from (grid.slot at time zone p_tz)) < 12)
              or (p_part_of_day = 'afternoon'
                  and extract(hour from (grid.slot at time zone p_tz)) >= 12)
          )
    ),
    offers as (
        select
            og.slot,
            w.id as provider_id,
            w.spoken_name as provider_name,
            og.mins as duration_minutes,
            row_number() over (partition by og.slot order by w.id) as provider_rank
        from open_grid og
        cross join who w
        where not exists (
            select 1
            from appointments a
            where a.provider_id = w.id
              and a.status in ('scheduled', 'confirmed', 'rescheduled')
              and tstzrange(a.starts_at, a.ends_at)
                  && tstzrange(og.slot, og.slot + make_interval(mins => og.mins))
        )
    ),
    ranked as (
        select
            offers.slot,
            offers.provider_id,
            offers.provider_name,
            offers.duration_minutes,
            row_number() over (
                partition by (offers.slot at time zone p_tz)::date
                order by offers.slot
            ) as nth_that_day
        from offers
        where offers.provider_rank = 1
    )
    select ranked.slot, ranked.provider_id, ranked.provider_name, ranked.duration_minutes
    from ranked
    where p_per_day = 0 or ranked.nth_that_day <= p_per_day
    order by ranked.slot
    limit p_limit;
$$;

create or replace function slot_problem(
    p_at timestamptz,
    p_tz text default 'UTC',
    p_service_id bigint default null,
    p_provider_id bigint default null,
    p_phone text default null,
    p_step_minutes int default 30,
    p_lead_minutes int default 0
)
returns text
language plpgsql
stable
as $$
declare
    v_mins int;
    v_local timestamp;
    v_hours business_hours%rowtype;
begin
    select coalesce(
        (select s.duration_minutes from services s where s.id = p_service_id),
        p_step_minutes
    ) into v_mins;

    v_local := p_at at time zone p_tz;

    if p_at < now() then
        return 'in_the_past';
    end if;

    if p_at < now() + make_interval(mins => p_lead_minutes) then
        return 'too_soon';
    end if;

    if p_provider_id is not null
       and not exists (select 1 from providers pr where pr.id = p_provider_id and pr.active) then
        return 'unknown_provider';
    end if;

    if p_provider_id is not null and p_service_id is not null
       and not exists (
           select 1 from provider_services ps
           where ps.provider_id = p_provider_id and ps.service_id = p_service_id
       ) then
        return 'provider_cannot_do_service';
    end if;

    if p_provider_id is null and p_service_id is not null
       and not exists (
           select 1
           from provider_services ps
           join providers pr on pr.id = ps.provider_id and pr.active
           where ps.service_id = p_service_id
       ) then
        return 'service_not_offered';
    end if;

    if exists (select 1 from closures c where c.on_date = v_local::date) then
        return 'closed_that_day';
    end if;

    select * into v_hours from business_hours bh
    where bh.weekday = extract(isodow from v_local)::int;

    if not found then
        return 'closed_that_day';
    end if;

    if v_local::time < v_hours.opens
       or (v_local + make_interval(mins => v_mins))::time > v_hours.closes
       or (v_local + make_interval(mins => v_mins))::date <> v_local::date then
        return 'outside_business_hours';
    end if;

    if extract(epoch from (v_local::time - v_hours.opens))::bigint
       % (p_step_minutes * 60) <> 0 then
        return 'not_a_slot_time';
    end if;

    if p_phone is not null and exists (
        select 1
        from appointments a
        where a.phone = p_phone
          and a.status in ('scheduled', 'confirmed', 'rescheduled')
          and tstzrange(a.starts_at, a.ends_at)
              && tstzrange(p_at, p_at + make_interval(mins => v_mins))
    ) then
        return 'patient_double_booked';
    end if;

    if not exists (
        select 1
        from free_slots(p_at, p_at, p_tz, p_service_id, p_provider_id, p_step_minutes, 0, 1, 0) f
        where f.slot = p_at
    ) then
        return 'provider_busy';
    end if;

    return null;
end;
$$;

create or replace function match_provider(p_name text)
returns table (id bigint, full_name text, spoken_name text, score real)
language sql
stable
as $$
    select pr.id, pr.full_name, pr.spoken_name,
           similarity(pr.full_name, p_name) as score
    from providers pr
    where pr.active
      and (pr.full_name ilike '%' || p_name || '%' or similarity(pr.full_name, p_name) > 0.3)
    order by score desc, pr.full_name
    limit 3;
$$;

create or replace function match_service(p_name text)
returns table (id bigint, name text, spoken_name text, duration_minutes int, score real)
language sql
stable
as $$
    select s.id, s.name, s.spoken_name, s.duration_minutes,
           greatest(
               similarity(s.name, p_name),
               coalesce((select max(similarity(a, p_name)) from unnest(s.aliases) as a), 0)
           ) as score
    from services s
    where s.active
      and (
          s.name ilike '%' || p_name || '%'
          or exists (select 1 from unnest(s.aliases) as a where p_name ilike '%' || a || '%')
          or similarity(s.name, p_name) > 0.3
      )
    order by score desc, s.name
    limit 3;
$$;
