-- Tabela za dnevnik treninga
create table workouts (
  id bigint generated always as identity primary key,
  date date not null,
  type text not null,
  duration_minutes int not null check (duration_minutes > 0),
  notes text not null default '',
  exercises jsonb not null default '[]',
  created_at timestamptz not null default now()
);

-- Zaključaj tabelu za javni (anon) pristup: RLS uključen, bez policy-ja.
-- Naš server koristi service_role ključ koji zaobilazi RLS — jedini ulaz.
alter table workouts enable row level security;
