-- Create a dated, athlete-reported FTP version without losing historical thresholds.
create function public.record_cycling_ftp(p_user_id text, p_ftp_watts integer, p_effective_from date)
returns jsonb
language plpgsql
set search_path = ''
as $$
declare
  prior public.sport_thresholds%rowtype;
  saved public.sport_thresholds%rowtype;
begin
  if p_ftp_watts is null or p_ftp_watts not between 1 and 1500 or p_effective_from is null then
    raise exception 'Invalid reported FTP or effective date' using errcode = '22023';
  end if;

  insert into public.athlete_profiles (user_id) values (p_user_id) on conflict do nothing;
  perform 1 from public.athlete_profiles where user_id = p_user_id for key share;

  -- Threshold writes are rare. Serialize this version selection/replacement with the
  -- existing recalibration writer, without blocking ordinary threshold reads.
  lock table public.sport_thresholds in share row exclusive mode;
  select * into prior from public.sport_thresholds
  where user_id = p_user_id and sport = 'cycling' and superseded_at is null
  order by effective_from desc, created_at desc, id desc
  limit 1;

  if p_effective_from < prior.effective_from then
    return null;
  end if;
  if prior.lt2_power_watts = p_ftp_watts and prior.source = 'user' then
    return to_jsonb(prior);
  end if;

  update public.sport_thresholds
  set superseded_at = statement_timestamp()
  where user_id = p_user_id and sport = 'cycling' and superseded_at is null;

  insert into public.sport_thresholds (
    user_id, sport, lt1_power_watts, lt1_pace_sec_per_km, lt1_hr_bpm,
    lt2_power_watts, lt2_pace_sec_per_km, lt2_hr_bpm, css_sec_per_100, zones,
    estimation_method, estimation_source, confidence, source, effective_from
  ) values (
    p_user_id, 'cycling', prior.lt1_power_watts, prior.lt1_pace_sec_per_km, prior.lt1_hr_bpm,
    p_ftp_watts, prior.lt2_pace_sec_per_km, prior.lt2_hr_bpm, prior.css_sec_per_100,
    -- Prior zones may have been calculated against the replaced FTP.
    case when prior.lt2_power_watts = p_ftp_watts then prior.zones else '[]'::jsonb end,
    'manual', 'athlete_reported_ftp', 'high', 'user', p_effective_from
  )
  returning * into saved;
  return to_jsonb(saved);
end;
$$;

revoke all on function public.record_cycling_ftp(text, integer, date)
  from public, anon, authenticated;
grant execute on function public.record_cycling_ftp(text, integer, date) to service_role;
