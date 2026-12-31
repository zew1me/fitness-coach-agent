-- The scheduler needs one snapshot for each athlete chunk: keyset pagination over
-- mutable workout dates can skip or repeat rows when a plan is edited mid-read.
-- Return one JSON value so PostgREST's row cap cannot truncate the result.
create function public.reminder_workout_snapshot(
  p_user_ids text[], p_start date, p_end date
) returns jsonb
language sql stable security invoker
set search_path = ''
as $$
  select coalesce(jsonb_agg(to_jsonb(w) order by w.workout_date, w.id), '[]'::jsonb)
  from public.plan_workouts as w
  where w.user_id = any(p_user_ids)
    and w.workout_date between p_start and p_end;
$$;

revoke all on function public.reminder_workout_snapshot(text[], date, date) from public, anon, authenticated;
grant execute on function public.reminder_workout_snapshot(text[], date, date) to service_role;
