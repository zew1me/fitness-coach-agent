-- The engine plans the batch from a snapshot. Accept its decisions only if the same
-- candidates are still visible under the per-athlete lock, and hold it until the writes
-- commit. This covers different image keys and keyless imports, which share the log.
-- No measurement (or combination of measurements) is a uniqueness key.
create function public.save_image_activity_batch(
  p_user_id text,
  p_start date,
  p_end date,
  p_image_key text,
  p_expected_snapshot text default null,
  p_activities jsonb default null
)
returns jsonb
language plpgsql
volatile
security invoker
set search_path = ''
as $$
declare
  v_candidates jsonb;
  v_snapshot text;
  v_payload jsonb;
  v_created public.activities;
  v_results jsonb := '[]'::jsonb;
begin
  if p_user_id is null or p_start is null or p_end is null
     or p_end - p_start not between 0 and 92
     or (p_expected_snapshot is null) <> (p_activities is null)
     or (p_activities is not null and jsonb_typeof(p_activities) <> 'array') then
    raise exception 'Invalid image activity batch' using errcode = '22023';
  end if;

  if p_activities is not null then
    if jsonb_array_length(p_activities) not between 1 and 60 then
      raise exception 'Invalid image activity count' using errcode = '22023';
    end if;
    -- Under READ COMMITTED, the separate SELECT below observes commits from callers
    -- that released the lock while we were waiting. Do not accept an older snapshot.
    if current_setting('transaction_isolation') <> 'read committed' then
      raise exception 'Image activity writes require READ COMMITTED' using errcode = '0A000';
    end if;
    perform pg_advisory_xact_lock(hashtextextended('save_image_activity_batch:' || p_user_id, 0));
  end if;

  -- Only the fields used by duplicate matching and its result. No FIT/TCX arrays, and
  -- one aggregate (not a set of rows) so the PostgREST row limit cannot hide a match.
  select coalesce(jsonb_agg(to_jsonb(candidate) order by candidate.id), '[]'::jsonb)
  into v_candidates
  from (
    select a.id, a.user_id, a.activity_date, a.sport, a.source, a.source_file_key,
      a.duration_seconds, a.distance_meters, a.tss,
      case when a.source = 'screenshot_extract' then jsonb_build_object(
        'image_row', a.raw_extraction -> 'image_row',
        'athlete_confirmed_distinct', a.raw_extraction -> 'athlete_confirmed_distinct'
      ) end as raw_extraction
    from public.activities a
    where a.user_id = p_user_id and a.presentation_state = 'active'
      and (a.activity_date between p_start and p_end or (
        a.source = 'screenshot_extract'
        and (a.source_file_key is not distinct from p_image_key or (
          -- A missing key can leave a confirmed or date-corrected save ambiguous.
          (a.source_file_key is null) <> (p_image_key is null)
          and (a.raw_extraction -> 'athlete_confirmed_distinct' = 'true'::jsonb
            or a.raw_extraction -> 'image_row' ->> 'activity_date' <> a.activity_date::text)
        ))
        and a.raw_extraction -> 'image_row' ->> 'activity_date'
          between to_char(p_start, 'YYYY-MM-DD') and to_char(p_end, 'YYYY-MM-DD')
      ))
  ) candidate;
  v_snapshot := encode(sha256(convert_to(v_candidates::text, 'UTF8')), 'hex');
  if p_expected_snapshot is distinct from v_snapshot then
    -- Initial read, or a stale decision: return fresh candidates without inserting.
    return jsonb_build_object('snapshot', v_snapshot, 'candidates', v_candidates);
  end if;

  for v_payload in select value from jsonb_array_elements(p_activities) loop
    if v_payload ->> 'source' is distinct from 'screenshot_extract'
       or v_payload ->> 'source_file_key' is distinct from p_image_key
       or not coalesce((v_payload ->> 'activity_date')::date between p_start and p_end, false) then
      raise exception 'Activity does not belong to the image batch' using errcode = '22023';
    end if;
    begin
      v_created := public.create_activity_with_source(p_user_id, v_payload);
      v_results := v_results || jsonb_build_array(to_jsonb(v_created));
    exception when data_exception or integrity_constraint_violation then
      -- The row, its source and its notices roll back together. Unexpected database
      -- failures abort the entire batch rather than being reported as partial success.
      raise log 'Image activity row rejected (SQLSTATE %)', sqlstate;
      v_results := v_results || '[null]'::jsonb;
    end;
  end loop;
  return jsonb_build_object('saved', v_results);
end;
$$;

revoke all on function public.save_image_activity_batch(text, date, date, text, text, jsonb)
  from public, anon, authenticated;
grant execute on function public.save_image_activity_batch(text, date, date, text, text, jsonb)
  to service_role;
