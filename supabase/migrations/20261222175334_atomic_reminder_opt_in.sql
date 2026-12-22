-- Lock a currently owned browser until the preference write commits. A concurrent
-- transfer or deletion must wait; if it won first, READ COMMITTED rechecks ownership.
create function public.enable_workout_reminders(
  p_user_id text, p_time_zone text, p_reminder_time time
) returns jsonb
language plpgsql volatile security invoker
set search_path = ''
as $$
declare
  saved public.notification_preferences%rowtype;
begin
  perform 1 from public.push_subscriptions
    where user_id = p_user_id
    order by id
    limit 1
    for update;
  if not found then
    return jsonb_build_object('status', 'no_subscription');
  end if;

  if p_time_zone is null then
    -- Do not copy a previously read zone over a concurrent registration refresh.
    update public.notification_preferences
       set workout_reminders_enabled = true,
           workout_reminder_time = coalesce(p_reminder_time, workout_reminder_time)
     where user_id = p_user_id and time_zone is not null
     returning * into saved;
    if not found then
      return jsonb_build_object('status', 'missing_zone');
    end if;
  else
    insert into public.notification_preferences as prefs
      (user_id, workout_reminders_enabled, time_zone, workout_reminder_time)
    values (p_user_id, true, p_time_zone, coalesce(p_reminder_time, '07:00'::time))
    on conflict (user_id) do update
      set workout_reminders_enabled = true,
          time_zone = excluded.time_zone,
          workout_reminder_time = coalesce(p_reminder_time, prefs.workout_reminder_time)
    returning * into saved;
  end if;
  return jsonb_build_object('status', 'enabled', 'preferences', to_jsonb(saved));
end;
$$;

revoke all on function public.enable_workout_reminders(text, text, time) from public, anon, authenticated;
grant execute on function public.enable_workout_reminders(text, text, time) to service_role;
