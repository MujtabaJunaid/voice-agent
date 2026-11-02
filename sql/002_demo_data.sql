-- One appointment two hours out so the reminder workflow has something to call about.

insert into appointments (customer_name, phone, starts_at, notes)
select 'Demo Customer', '+10000000000', now() + interval '2 hours', 'seeded by 002_demo_data.sql'
where not exists (select 1 from appointments);
