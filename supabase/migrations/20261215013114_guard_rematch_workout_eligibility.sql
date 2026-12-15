-- Reject a candidate claimed or resolved since it was scored.
-- Guard best-effort matches after activity corrections: the API may have scored a
-- candidate from an older category or date. Lock in the existing workout → activity
-- order and reuse the one-to-one link RPC while holding both locks.
create or replace function public.match_plan_workout_at_activity_revision(
  p_user_id text,
  p_plan_workout_id uuid,
  p_activity_id uuid,
  p_completion_source text,
  p_expected_activity_updated_at timestamptz
)
returns public.plan_workouts
language plpgsql
security invoker
set search_path = ''
as $$
begin
  perform 1 from public.plan_workouts
  where user_id = p_user_id and id = p_plan_workout_id
    and status = 'scheduled' and actual_activity_id is null
  for update;
  if not found then
    raise exception 'Plan workout is no longer eligible for automatic matching'
      using errcode = '40001';
  end if;

  perform 1 from public.activities
  where user_id = p_user_id and id = p_activity_id
    and updated_at = p_expected_activity_updated_at
    and planned_workout_id is null
  for update;
  if not found then
    raise exception 'Activity changed since the candidate was matched' using errcode = '40001';
  end if;

  return public.match_plan_workout_to_activity(
    p_user_id, p_plan_workout_id, p_activity_id, p_completion_source
  );
end;
$$;

revoke all on function public.match_plan_workout_at_activity_revision(text, uuid, uuid, text, timestamptz)
  from public, anon, authenticated;
grant execute on function public.match_plan_workout_at_activity_revision(text, uuid, uuid, text, timestamptz)
  to service_role;
