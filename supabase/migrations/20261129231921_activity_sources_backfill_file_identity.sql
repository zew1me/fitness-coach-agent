-- Phase 2a file identity is compatible with legacy backfill capture. The writer
-- derives the same bootstrap row before adding its optional hash. We can check the
-- stored source type and digest format, not which write path ran or the original bytes.
-- CREATE OR REPLACE preserves the existing RPC signatures and service-role-only ACLs.
-- Bootstrap inserts still have NULL content_hash; neither function rewrites sources.

create or replace function public.activity_sources_backfill_batch(p_batch_size integer default 500)
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_progress public.activity_sources_backfill_progress;
  v_activity public.activities;
  v_expected public.activity_sources;
  v_existing public.activity_sources;
  v_processed integer := 0;
begin
  if p_batch_size is null or p_batch_size < 1 or p_batch_size > 10000 then
    raise exception 'batch size must be between 1 and 10000' using errcode = '22023';
  end if;
  select * into strict v_progress from public.activity_sources_backfill_progress
    where singleton for update;
  if v_progress.preflight_at is null then
    raise exception 'Run activity_sources_backfill_preflight first' using errcode = '22023';
  end if;
  for v_activity in
    select a.* from public.activities a
    where v_progress.last_created_at is null
      or (a.created_at, a.id) > (v_progress.last_created_at, v_progress.last_id)
    order by a.created_at, a.id limit p_batch_size for update
  loop
    -- Never derive evidence from an unlocked snapshot: a preceding UPDATE must be captured.
    v_expected := public.activity_bootstrap_source(v_activity);
    insert into public.activity_sources select (v_expected).* on conflict (id) do nothing;
    if not found then
      select * into strict v_existing from public.activity_sources
        where id = v_expected.id for update;
      -- Timestamps describe the earlier capture. The Phase 2a hash may be the only
      -- other difference; every remaining column must still match the locked activity.
      if (v_existing.content_hash is not null
          and (v_activity.source in ('fit_upload', 'gpx_upload', 'tcx_upload')
               and v_existing.content_hash ~ '^[0-9a-f]{64}$') is not true)
         or (to_jsonb(v_existing) - 'created_at' - 'updated_at' - 'content_hash') is distinct from
            (to_jsonb(v_expected) - 'created_at' - 'updated_at' - 'content_hash') then
        raise exception 'Backfill source conflict for activity %', v_activity.id
          using errcode = '22023';
      end if;
    end if;
    v_progress.last_created_at := v_activity.created_at;
    v_progress.last_id := v_activity.id;
    v_processed := v_processed + 1;
  end loop;
  -- Inserts and checkpoint are one transaction. Even failure here rolls back every source.
  update public.activity_sources_backfill_progress set
    last_created_at = v_progress.last_created_at,
    last_id = v_progress.last_id,
    processed_rows = processed_rows + v_processed,
    drained_at = case when v_processed = 0 then clock_timestamp() else null end,
    clean_passes = case when v_processed = 0 then clean_passes else 0 end,
    completed_at = case when v_processed = 0 then completed_at else null end
  where singleton;
  return jsonb_build_object('processed', v_processed, 'drained', v_processed = 0,
    'last_created_at', v_progress.last_created_at, 'last_id', v_progress.last_id);
end;
$$;

create or replace function public.activity_sources_backfill_verify()
returns jsonb
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_progress public.activity_sources_backfill_progress;
  v_hole public.activities;
  v_holes bigint;
  v_live_errors bigint;
  v_capture_errors bigint;
begin
  select * into strict v_progress from public.activity_sources_backfill_progress
    where singleton for update;
  perform public.activity_sources_backfill_preflight();
  -- No cursor predicate or LIMIT: an old/backdated insert cannot hide behind the checkpoint.
  select count(*) into v_holes from public.activities a
    left join public.activity_sources s on s.id = a.id where s.id is null;
  select count(*) into v_live_errors from (
    select a.id from public.activities a
    left join public.activity_sources s on s.activity_id = a.id and s.retired_at is null
    group by a.id having count(s.id) <> 1
  ) invalid;
  -- Round-trip the captured fields, not today's mutable projection. A legacy UPDATE after
  -- the batch lock is later projection drift; Phase 3 will give that drift provenance.
  select count(*) into v_capture_errors
  from public.activities a join public.activity_sources s on s.id = a.id
  cross join lateral public.activity_legacy_source_mapping(a.source) m
  cross join lateral jsonb_populate_record(null::public.activities, s.fields) captured
  where s.user_id is distinct from a.user_id
    or s.activity_id is distinct from a.id or s.origin_activity_id is distinct from a.id
    or s.retired_at is not null
    or (s.content_hash is not null
        and (a.source in ('fit_upload', 'gpx_upload', 'tcx_upload')
             and s.content_hash ~ '^[0-9a-f]{64}$') is not true)
    or s.provider is distinct from m.provider or s.ingest_format is distinct from m.ingest_format
    or s.object_key is distinct from a.source_file_key
    or s.external_id is distinct from case when a.source = 'intervals_sync'
         then public.activity_intervals_external_id(a.source_file_key) end
    or s.fields is distinct from public.activity_projection_fields(captured)
    or s.recorded_at is distinct from captured.started_at
    or s.payload_fingerprint is distinct from public.activity_payload_fingerprint(
         captured.sport, captured.started_at, captured.duration_seconds, captured.distance_meters);

  if v_holes > 0 then
    select a.* into v_hole from public.activities a
      left join public.activity_sources s on s.id = a.id where s.id is null
      order by a.created_at, a.id limit 1;
    -- Store the predecessor, so the next strictly-greater batch includes the earliest hole.
    select a.created_at, a.id into v_progress.last_created_at, v_progress.last_id
      from public.activities a where (a.created_at, a.id) < (v_hole.created_at, v_hole.id)
      order by a.created_at desc, a.id desc limit 1;
    update public.activity_sources_backfill_progress set
      last_created_at = v_progress.last_created_at, last_id = v_progress.last_id,
      drained_at = null, clean_passes = 0, completed_at = null where singleton;
  elsif v_live_errors > 0 or v_capture_errors > 0 or v_progress.drained_at is null then
    update public.activity_sources_backfill_progress set clean_passes = 0, completed_at = null
      where singleton;
  else
    update public.activity_sources_backfill_progress set
      clean_passes = least(clean_passes + 1, 2),
      completed_at = case when clean_passes >= 1 then clock_timestamp() else null end
      where singleton;
  end if;
  select * into strict v_progress from public.activity_sources_backfill_progress where singleton;
  return jsonb_build_object('holes', v_holes, 'live_source_errors', v_live_errors,
    'capture_errors', v_capture_errors, 'drained', v_progress.drained_at is not null,
    'clean_passes', v_progress.clean_passes, 'complete', v_progress.completed_at is not null);
end;
$$;
