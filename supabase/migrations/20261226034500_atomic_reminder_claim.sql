-- Atomically lock and re-verify current consent, selected schedule (reminder time and
-- time zone), and currently owned push subscriptions, and recheck that the active plan and
-- current day's workout eligibility still match the snapshot, when claiming an athlete-local
-- reminder day. Serializes with opt-out, schedule edits, and shared-browser subscription
-- transfers at claim time via FOR SHARE so changes committed before validation reject the
-- claim instead of dispatching stale targets (changes committed after the claim returns
-- cannot cancel an already-authorized dispatch). The athlete profile and active plan rows
-- serialize plan replacement through the ledger claim. Workout edits remain unlocked;
-- edits committed after the eligibility snapshot cannot cancel the claim.
create function public.claim_workout_reminder_day(
  p_user_id text,
  p_local_date date,
  p_outcome text,
  p_plan_workout_ids uuid[],
  p_max_subscriptions integer default 10,
  p_expected_active_plan_id uuid default null,
  p_expected_reminder_time time default null,
  p_expected_time_zone text default null
) returns jsonb
language plpgsql volatile security invoker
set search_path = ''
as $$
declare
  v_subscriptions jsonb := '[]'::jsonb;
  v_enabled boolean;
  v_reminder_time time;
  v_time_zone text;
  v_current_plan_id uuid;
  v_has_non_rest boolean;
  v_open_workout_ids uuid[];
  v_expected_workout_ids uuid[];
  v_claimed text;
begin
  -- Parent first: plan replacement and profile deletion lock this row before child rows.
  perform 1 from public.athlete_profiles where user_id = p_user_id for share;

  -- Lock currently owned browsers in id order first, matching enable_workout_reminders
  -- so concurrent opt-in/transfer/delete transactions never deadlock with claims.
  with locked_subs as (
    select id, user_id, endpoint, p256dh, auth, failure_count, registered_at
    from public.push_subscriptions
    where user_id = p_user_id
    order by id
    for share
  ),
  selected_subs as (
    select id, user_id, endpoint, p256dh, auth, failure_count, registered_at
    from locked_subs
    order by registered_at desc, id desc
    limit greatest(p_max_subscriptions, 0)
  )
  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', id,
        'user_id', user_id,
        'endpoint', endpoint,
        'p256dh', p256dh,
        'auth', auth,
        'failure_count', failure_count
      )
      order by registered_at desc, id desc
    ),
    '[]'::jsonb
  )
  into v_subscriptions
  from selected_subs;

  -- Re-verify current consent and selected schedule (serializes with preference updates).
  select workout_reminders_enabled, workout_reminder_time, time_zone
  into v_enabled, v_reminder_time, v_time_zone
  from public.notification_preferences
  where user_id = p_user_id
  for share;
  if not found or not v_enabled then
    return jsonb_build_object('status', 'opted_out');
  end if;
  if v_reminder_time is distinct from p_expected_reminder_time
    or v_time_zone is distinct from p_expected_time_zone
  then
    return jsonb_build_object('status', 'schedule_changed');
  end if;

  if jsonb_array_length(v_subscriptions) = 0 then
    return jsonb_build_object('status', 'no_subscription');
  end if;

  -- Plan creation takes FOR UPDATE on the profile before replacing the active plan.
  -- Lock active rows too: direct status changes do not use the creation RPC.
  perform 1 from public.training_plans
  where user_id = p_user_id and status = 'active'
  order by id for share;

  -- Evaluate plan identity and workout eligibility in one statement snapshot. Separate
  -- READ COMMITTED statements could mix a superseded plan with its old workout rows.
  select
    (select tp.id from public.training_plans as tp
     where tp.user_id = p_user_id and tp.status = 'active'
     order by tp.created_at desc, tp.id desc limit 1),
    exists (select 1 from public.plan_workouts as w
            where w.user_id = p_user_id and w.plan_id = p_expected_active_plan_id
              and w.workout_date = p_local_date and w.workout_type <> 'rest'),
    coalesce((select array_agg(w.id order by w.id) from public.plan_workouts as w
              where w.user_id = p_user_id and w.plan_id = p_expected_active_plan_id
                and w.workout_date = p_local_date and w.workout_type <> 'rest'
                and w.status = 'scheduled' and w.actual_activity_id is null), '{}'::uuid[])
  into v_current_plan_id, v_has_non_rest, v_open_workout_ids;

  if v_current_plan_id is distinct from p_expected_active_plan_id then
    return jsonb_build_object('status', 'plan_changed');
  end if;
  if p_outcome = 'nothing_scheduled' then
    if v_has_non_rest then
      return jsonb_build_object('status', 'plan_changed');
    end if;
  elsif p_outcome = 'already_done' then
    if p_expected_active_plan_id is null or not v_has_non_rest
      or cardinality(v_open_workout_ids) > 0
    then
      return jsonb_build_object('status', 'plan_changed');
    end if;
  elsif p_outcome = 'sending' then
    select coalesce(array_agg(expected_id order by expected_id), '{}'::uuid[])
    into v_expected_workout_ids
    from unnest(coalesce(p_plan_workout_ids, '{}'::uuid[])) as expected_id;

    if p_expected_active_plan_id is null
      or cardinality(v_open_workout_ids) = 0
      or v_open_workout_ids is distinct from v_expected_workout_ids
    then
      return jsonb_build_object('status', 'plan_changed');
    end if;
  end if;

  insert into public.workout_reminder_deliveries
    (user_id, local_date, outcome, plan_workout_ids)
  values (p_user_id, p_local_date, p_outcome, (coalesce(p_plan_workout_ids, '{}'::uuid[]))[1:20])
  on conflict (user_id, local_date) do nothing
  returning user_id into v_claimed;

  if v_claimed is null then
    return jsonb_build_object('status', 'already_claimed');
  end if;

  return jsonb_build_object('status', 'claimed', 'subscriptions', v_subscriptions);
end;
$$;

revoke all on function public.claim_workout_reminder_day(text, date, text, uuid[], integer, uuid, time, text)
  from public, anon, authenticated;
grant execute on function public.claim_workout_reminder_day(text, date, text, uuid[], integer, uuid, time, text)
  to service_role;
