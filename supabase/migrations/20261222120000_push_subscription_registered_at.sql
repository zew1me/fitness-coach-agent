-- #665: track browser registration time separately from updated_at, which is also bumped by
-- send-result bookkeeping (last_success_at / last_failure_at / failure_count).
alter table public.push_subscriptions
  add column registered_at timestamptz not null default timezone('utc', now());

update public.push_subscriptions
  set registered_at = created_at;
