-- #713: only an active plan can acquire an automatic activity match. Both the
-- ordinary match RPC and the revision-guarded wrapper use this link writer.
create or replace function public.match_plan_workout_to_activity(
  p_user_id text,
  p_plan_workout_id uuid,
  p_activity_id uuid,
  p_completion_source text default 'auto_matched'
)
returns public.plan_workouts
language plpgsql
security definer
set search_path = ''
as $$
declare
  updated_workout public.plan_workouts%rowtype;
  workout_plan_id uuid;
  prior_activity_id uuid;
  target_planned_workout_id uuid;
  claiming_workout_id uuid;
begin
  if p_completion_source not in ('auto_matched', 'athlete_confirmed', 'coach_confirmed') then
    raise exception 'Invalid completion_source: %', p_completion_source
      using errcode = '22023';
  end if;

  select plan_id, actual_activity_id
  into workout_plan_id, prior_activity_id
  from public.plan_workouts
  where id = p_plan_workout_id
    and user_id = p_user_id
  for update;
  if not found then
    raise exception 'Plan workout % not found for user %', p_plan_workout_id, p_user_id
      using errcode = 'P0002';
  end if;

  if p_completion_source = 'auto_matched' then
    -- Hold the plan active through commit: FOR SHARE conflicts with the status
    -- update in plan replacement. Don't wait for a parent lock while holding
    -- its workout lock (e.g. a concurrent plan delete can wait on its workouts).
    perform 1 from public.training_plans
    where id = workout_plan_id and user_id = p_user_id and status = 'active'
    for share skip locked;
    if not found then
      raise exception 'Training plan is no longer available for automatic matching'
        using errcode = '40001';
    end if;
  end if;

  select planned_workout_id
  into target_planned_workout_id
  from public.activities
  where id = p_activity_id
    and user_id = p_user_id
  for update;
  if not found then
    raise exception 'Activity % not found for user %', p_activity_id, p_user_id
      using errcode = 'P0002';
  end if;

  -- Never take an activity away from the workout that already claims it: that
  -- would credit two workouts for one session and strand the first one.
  select id
  into claiming_workout_id
  from public.plan_workouts
  where actual_activity_id = p_activity_id
    and user_id = p_user_id
    and id <> p_plan_workout_id
  limit 1;
  if claiming_workout_id is null
    and target_planned_workout_id is not null
    and target_planned_workout_id <> p_plan_workout_id
  then
    claiming_workout_id := target_planned_workout_id;
  end if;
  if claiming_workout_id is not null then
    raise exception 'Activity % is already linked to plan workout %; unlink it first',
      p_activity_id, claiming_workout_id
      using errcode = '22023';
  end if;

  -- Reassigning this workout to a different activity: clear the old activity's
  -- reverse link first, and only while it still points at this workout.
  if prior_activity_id is not null and prior_activity_id <> p_activity_id then
    update public.activities
    set planned_workout_id = null
    where id = prior_activity_id
      and user_id = p_user_id
      and planned_workout_id = p_plan_workout_id;
  end if;

  update public.plan_workouts
  set
    status = 'completed',
    actual_activity_id = p_activity_id,
    completion_source = p_completion_source
  where id = p_plan_workout_id
    and user_id = p_user_id
  returning * into updated_workout;

  update public.activities
  set planned_workout_id = p_plan_workout_id
  where id = p_activity_id
    and user_id = p_user_id;

  return updated_workout;
end;
$$;

revoke all on function public.match_plan_workout_to_activity(text, uuid, uuid, text)
  from public, anon, authenticated;
grant execute on function public.match_plan_workout_to_activity(text, uuid, uuid, text)
  to service_role;
