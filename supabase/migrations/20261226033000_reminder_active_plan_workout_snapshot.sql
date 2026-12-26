-- Read each athlete's newest active plan and its workouts in one SQL statement (one MVCC
-- snapshot) so a concurrent plan replacement cannot pair an older active-plan ID with
-- replacement workouts and falsely record nothing_scheduled for the day.
-- Exposed under a new name so an earlier deployment calling reminder_workout_snapshot
-- stays compatible during migration-first rollout.
create function public.reminder_active_plan_workout_snapshot(
  p_user_ids text[], p_start date, p_end date
) returns jsonb
language sql stable security invoker
set search_path = ''
as $$
  with active_plans as (
    select distinct on (tp.user_id) tp.user_id, tp.id as plan_id
    from public.training_plans as tp
    where tp.user_id = any(p_user_ids)
      and tp.status = 'active'
    order by tp.user_id, tp.created_at desc, tp.id desc
  )
  select jsonb_build_object(
    'active_plans',
    coalesce(
      (select jsonb_object_agg(ap.user_id, ap.plan_id) from active_plans as ap),
      '{}'::jsonb
    ),
    'workouts',
    coalesce(
      (
        select jsonb_agg(to_jsonb(w) order by w.workout_date, w.id)
        from public.plan_workouts as w
        join active_plans as ap
          on ap.user_id = w.user_id and ap.plan_id = w.plan_id
        where w.workout_date between p_start and p_end
      ),
      '[]'::jsonb
    )
  );
$$;

revoke all on function public.reminder_active_plan_workout_snapshot(text[], date, date)
  from public, anon, authenticated;
grant execute on function public.reminder_active_plan_workout_snapshot(text[], date, date)
  to service_role;
