-- #665: opt-in morning reminders on days with a planned workout, delivered by Web Push.
-- All three tables are server-only state. The browser reads and writes them through the
-- FastAPI backend (service_role), so they have RLS enabled and no client policies.

-- One row per athlete. Absent means the defaults: reminders off, 07:00, no time zone yet.
create table public.notification_preferences (
  user_id text primary key references public.athlete_profiles(user_id) on delete cascade,
  workout_reminders_enabled boolean not null default false,
  -- Athlete-local wall-clock time; the scheduler compares it against `time_zone`. The send
  -- window is three hours, so 21:00 is the latest time whose window ends the same local day.
  workout_reminder_time time not null default '07:00'
    check (workout_reminder_time <= '21:00'),
  -- IANA name reported by the athlete's browser, validated by the backend.
  time_zone text check (time_zone is null or char_length(time_zone) between 1 and 64),
  created_at timestamptz not null default timezone('utc', now()),
  updated_at timestamptz not null default timezone('utc', now()),
  -- A reminder can only be scheduled in a known local morning.
  constraint notification_preferences_enabled_needs_time_zone
    check (not workout_reminders_enabled or time_zone is not null)
);

-- The scheduler only ever reads opted-in athletes.
create index notification_preferences_enabled_idx
  on public.notification_preferences (user_id)
  where workout_reminders_enabled;

create trigger notification_preferences_set_updated_at
before update on public.notification_preferences
for each row execute function public.set_updated_at();

-- One row per browser push subscription. The endpoint is a capability URL issued by the
-- browser's push service, so it is unique: a browser that signs in as another athlete and
-- subscribes again moves the subscription to that athlete instead of duplicating it.
create table public.push_subscriptions (
  id uuid primary key default gen_random_uuid(),
  user_id text not null references public.athlete_profiles(user_id) on delete cascade,
  endpoint text not null unique
    check (char_length(endpoint) between 9 and 2048 and endpoint like 'https://%'),
  -- RFC 8291 receiver keys, base64url: a 65-byte P-256 point and a 16-byte auth secret.
  p256dh text not null check (char_length(p256dh) between 80 and 100),
  auth text not null check (char_length(auth) between 16 and 32),
  failure_count integer not null default 0 check (failure_count >= 0),
  last_success_at timestamptz,
  last_failure_at timestamptz,
  created_at timestamptz not null default timezone('utc', now()),
  updated_at timestamptz not null default timezone('utc', now())
);

create index push_subscriptions_user_idx on public.push_subscriptions (user_id);

create trigger push_subscriptions_set_updated_at
before update on public.push_subscriptions
for each row execute function public.set_updated_at();

-- The once-per-day ledger. The scheduler claims (user_id, local_date) by inserting this row
-- before it sends anything, so overlapping or repeated runs cannot send a second reminder:
-- the losing insert conflicts on the primary key and that run skips the athlete. Days with
-- nothing to remind about are recorded too, so the decision is made once per local day.
create table public.workout_reminder_deliveries (
  user_id text not null references public.athlete_profiles(user_id) on delete cascade,
  local_date date not null,
  outcome text not null check (outcome in (
    'sending', 'sent', 'failed', 'nothing_scheduled', 'already_done'
  )),
  plan_workout_ids uuid[] not null default '{}'::uuid[],
  delivered_count integer not null default 0 check (delivered_count >= 0),
  created_at timestamptz not null default timezone('utc', now()),
  updated_at timestamptz not null default timezone('utc', now()),
  primary key (user_id, local_date)
);

-- Supports pruning old ledger rows.
create index workout_reminder_deliveries_local_date_idx
  on public.workout_reminder_deliveries (local_date);

create trigger workout_reminder_deliveries_set_updated_at
before update on public.workout_reminder_deliveries
for each row execute function public.set_updated_at();

alter table public.notification_preferences enable row level security;
alter table public.push_subscriptions enable row level security;
alter table public.workout_reminder_deliveries enable row level security;

revoke all on table public.notification_preferences from public, anon, authenticated;
revoke all on table public.push_subscriptions from public, anon, authenticated;
revoke all on table public.workout_reminder_deliveries from public, anon, authenticated;
grant select, insert, update, delete on table public.notification_preferences to service_role;
grant select, insert, update, delete on table public.push_subscriptions to service_role;
grant select, insert, update, delete on table public.workout_reminder_deliveries to service_role;
