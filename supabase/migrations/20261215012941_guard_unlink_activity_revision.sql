-- Recheck the correction revision under the established workout → activity lock order.
create function public.unlink_plan_workout_at_activity_revision(
  p_user_id text,
  p_plan_workout_id uuid,
  p_activity_id uuid,
  p_expected_activity_updated_at timestamptz
)
returns public.activities
language plpgsql
security invoker
set search_path = ''
as $$
begin
  perform 1 from public.plan_workouts
  where user_id = p_user_id and id = p_plan_workout_id
  for update;
  if not found then
    raise exception 'Plan workout not found' using errcode = 'P0002';
  end if;

  perform 1 from public.activities
  where user_id = p_user_id and id = p_activity_id
    and updated_at = p_expected_activity_updated_at
  for update;
  if not found then
    raise exception 'Activity changed since the unlink was selected' using errcode = '40001';
  end if;

  return public.unlink_plan_workout_from_activity(p_user_id, p_plan_workout_id, p_activity_id);
end;
$$;

revoke all on function public.unlink_plan_workout_at_activity_revision(text, uuid, uuid, timestamptz)
  from public, anon, authenticated;
grant execute on function public.unlink_plan_workout_at_activity_revision(text, uuid, uuid, timestamptz)
  to service_role;
