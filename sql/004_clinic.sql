-- Providers, services, opening hours and closures: the facts a receptionist needs to refuse a
-- booking for a real reason rather than a vague one. Overlap is now per provider and per patient.

create extension if not exists btree_gist;
create extension if not exists pg_trgm;

create table if not exists providers (
    id bigserial primary key,
    full_name text not null,
    spoken_name text not null,
    role text not null default 'dentist',
    active boolean not null default true
);

create unique index if not exists providers_full_name_idx on providers (lower(full_name));
create index if not exists providers_trgm_idx on providers using gin (full_name gin_trgm_ops);

create table if not exists services (
    id bigserial primary key,
    name text not null,
    spoken_name text not null,
    duration_minutes int not null check (duration_minutes between 5 and 480),
    aliases text[] not null default '{}',
    active boolean not null default true
);

create unique index if not exists services_name_idx on services (lower(name));

create table if not exists provider_services (
    provider_id bigint not null references providers (id) on delete cascade,
    service_id bigint not null references services (id) on delete cascade,
    primary key (provider_id, service_id)
);

create table if not exists business_hours (
    weekday int primary key check (weekday between 1 and 7),
    opens time not null,
    closes time not null,
    check (closes > opens)
);

create table if not exists closures (
    on_date date primary key,
    reason text not null
);

insert into providers (full_name, spoken_name, role) values
    ('Dr Amara Osei', 'Doctor Osei', 'dentist'),
    ('Dr Luis Moreno', 'Doctor Moreno', 'dentist'),
    ('Dr Priya Raman', 'Doctor Raman', 'endodontist'),
    ('Nina Kovač', 'Nina', 'hygienist')
on conflict do nothing;

insert into services (name, spoken_name, duration_minutes, aliases) values
    ('Checkup', 'a checkup', 30, array['check up', 'exam', 'examination', 'look at my teeth']),
    ('Cleaning', 'a cleaning', 30, array['clean', 'teeth cleaning', 'scale and polish', 'hygienist']),
    ('Filling', 'a filling', 60, array['cavity', 'fill a tooth']),
    ('Root canal', 'a root canal', 90, array['endodontics', 'root treatment']),
    ('Whitening', 'whitening', 60, array['bleaching', 'teeth whitening']),
    ('Emergency', 'an emergency appointment', 30, array['urgent', 'toothache', 'pain'])
on conflict do nothing;

insert into provider_services (provider_id, service_id)
select p.id, s.id
from providers p
cross join services s
where (p.role = 'dentist' and s.name in ('Checkup', 'Filling', 'Whitening', 'Emergency'))
   or (p.role = 'endodontist' and s.name in ('Root canal', 'Checkup', 'Emergency'))
   or (p.role = 'hygienist' and s.name in ('Cleaning'))
on conflict do nothing;

insert into business_hours (weekday, opens, closes) values
    (1, '09:00', '17:00'),
    (2, '09:00', '17:00'),
    (3, '09:00', '17:00'),
    (4, '09:00', '17:00'),
    (5, '09:00', '16:00'),
    (6, '09:00', '13:00')
on conflict (weekday) do update set opens = excluded.opens, closes = excluded.closes;

insert into closures (on_date, reason) values
    ('2026-12-25', 'Christmas Day'),
    ('2026-12-26', 'Boxing Day'),
    ('2027-01-01', 'New Year''s Day')
on conflict do nothing;

alter table appointments add column if not exists provider_id bigint references providers (id);
alter table appointments add column if not exists service_id bigint references services (id);
alter table appointments add column if not exists idempotency_key text;

update appointments
set provider_id = (select min(id) from providers)
where provider_id is null;

update appointments
set service_id = (select id from services where name = 'Checkup')
where service_id is null;

alter table appointments alter column provider_id set not null;

create unique index if not exists appointments_idempotency_idx
    on appointments (idempotency_key) where idempotency_key is not null;

alter table appointments drop constraint if exists appointments_no_overlap;
alter table appointments drop constraint if exists appointments_provider_free;
alter table appointments drop constraint if exists appointments_patient_free;

alter table appointments add constraint appointments_provider_free
    exclude using gist (provider_id with =, tstzrange(starts_at, ends_at) with &&)
    where (status in ('scheduled', 'confirmed', 'rescheduled'));

alter table appointments add constraint appointments_patient_free
    exclude using gist (phone with =, tstzrange(starts_at, ends_at) with &&)
    where (status in ('scheduled', 'confirmed', 'rescheduled'));

create index if not exists appointments_provider_starts_idx
    on appointments (provider_id, starts_at);
