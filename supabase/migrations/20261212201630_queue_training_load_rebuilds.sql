-- A same-day edit must invalidate an in-flight rebuild even when pending_from doesn't change.
alter table public.load_rebuild_pending
  add column generation uuid not null default gen_random_uuid();

create function public.request_load_rebuild(p_user_id text, p_sport text, p_since date)
returns jsonb
language sql
set search_path = ''
as $$
  insert into public.load_rebuild_pending as pending (user_id, sport, pending_from)
  values (p_user_id, p_sport, p_since)
  on conflict (user_id, sport) do update set
    pending_from = least(pending.pending_from, excluded.pending_from),
    updated_at = statement_timestamp(),
    generation = excluded.generation
  returning to_jsonb(pending);
$$;

create function public.queue_activity_load_rebuild()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if tg_op = 'UPDATE' and (old.user_id, old.sport, old.activity_date, old.tss)
      is not distinct from (new.user_id, new.sport, new.activity_date, new.tss) then
    return null;
  end if;

  if tg_op <> 'INSERT' and old.tss is not null and exists (
    -- Don't recreate a pending row for an athlete being deleted by a profile cascade.
    select 1 from public.athlete_profiles where user_id = old.user_id
  ) then
    perform public.request_load_rebuild(old.user_id, null, old.activity_date);
    perform public.request_load_rebuild(old.user_id, old.sport, old.activity_date);
  end if;
  if tg_op <> 'DELETE' and new.tss is not null then
    perform public.request_load_rebuild(new.user_id, null, new.activity_date);
    perform public.request_load_rebuild(new.user_id, new.sport, new.activity_date);
  end if;
  return null;
end;
$$;

create trigger activities_queue_load_rebuild
after insert or update of user_id, sport, activity_date, tss or delete on public.activities
for each row execute function public.queue_activity_load_rebuild();

create function public.finish_load_rebuild(
  p_user_id text, p_sport text, p_generation uuid, p_snapshots jsonb, p_through date, p_today date
)
returns boolean
language plpgsql
set search_path = ''
as $$
declare
  current_generation uuid;
  next_from date;
begin
  -- Match the profile → marker lock order used by profile deletion and its cascades.
  perform 1 from public.athlete_profiles where user_id = p_user_id for key share;
  if not found then
    return false;
  end if;

  select generation into current_generation
  from public.load_rebuild_pending
  where user_id = p_user_id and sport is not distinct from p_sport
  for update;

  if not found or current_generation is distinct from p_generation then
    return false;
  end if;

  -- Only this series can be written. Upsert and marker retirement share a transaction.
  insert into public.daily_load_snapshots
    (user_id, sport, snapshot_date, daily_tss, ctl, atl, tsb)
  select p_user_id, p_sport, snapshot_date, daily_tss, ctl, atl, tsb
  from jsonb_to_recordset(p_snapshots) as snapshots(
    snapshot_date date, daily_tss double precision, ctl double precision,
    atl double precision, tsb double precision
  )
  on conflict (user_id, snapshot_date, sport) do update set
    daily_tss = excluded.daily_tss, ctl = excluded.ctl, atl = excluded.atl, tsb = excluded.tsb;

  if p_through < p_today then
    next_from := p_through + 1;
  else
    -- An earlier event may have coalesced with a future-dated activity. Carry that work forward.
    select min(activity_date) into next_from
    from public.activities
    where user_id = p_user_id and (p_sport is null or sport = p_sport)
      and tss is not null and activity_date > p_through;
  end if;

  if next_from is null then
    delete from public.load_rebuild_pending
    where user_id = p_user_id and sport is not distinct from p_sport;
  else
    update public.load_rebuild_pending
    set pending_from = next_from, generation = gen_random_uuid(), updated_at = statement_timestamp()
    where user_id = p_user_id and sport is not distinct from p_sport;
  end if;
  return true;
end;
$$;

revoke all on function public.request_load_rebuild(text, text, date)
  from public, anon, authenticated;
revoke all on function public.queue_activity_load_rebuild()
  from public, anon, authenticated;
revoke all on function public.finish_load_rebuild(text, text, uuid, jsonb, date, date)
  from public, anon, authenticated;
grant execute on function public.request_load_rebuild(text, text, date) to service_role;
grant execute on function public.queue_activity_load_rebuild() to service_role;
grant execute on function public.finish_load_rebuild(text, text, uuid, jsonb, date, date)
  to service_role;
