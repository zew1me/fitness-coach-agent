-- Allow Strava-sourced canonical activities and keep their imports idempotent.

alter table public.activities
  drop constraint if exists activities_source_check;

alter table public.activities
  add constraint activities_source_check
  check (source in (
    'manual',
    'text_extract',
    'gpx_upload',
    'fit_upload',
    'tcx_upload',
    'screenshot_extract',
    'intervals_sync',
    'strava_sync'
  )) not valid;

alter table public.activities
  validate constraint activities_source_check;

-- Strava-only generated key, independent from intervals_source_file_key, so a
-- Strava re-sync upserts the same canonical row. Other import sources (e.g. a ZIP
-- yielding several activities with a shared source_file_key) stay unconstrained.
alter table public.activities
  add column strava_source_file_key text generated always as (
    case when source = 'strava_sync' then source_file_key end
  ) stored;

alter table public.activities
  add constraint activities_strava_source_file_key_unique
  unique (user_id, strava_source_file_key);

insert into public.activity_ingest_formats (ingest_format, fidelity_rank)
-- Keep this summary source below the existing fidelity choices without renumbering them.
values ('strava_api', 8);

create or replace function public.activity_legacy_source_mapping(p_source text)
returns table (provider text, ingest_format text)
language plpgsql
immutable
set search_path = ''
as $$
begin
  case p_source
    when 'manual' then
      provider := 'athlete'; ingest_format := 'manual';
    when 'text_extract' then
      provider := 'athlete'; ingest_format := 'text';
    when 'gpx_upload' then
      provider := 'unknown'; ingest_format := 'gpx';
    when 'fit_upload' then
      provider := 'unknown'; ingest_format := 'fit';
    when 'tcx_upload' then
      provider := 'unknown'; ingest_format := 'tcx';
    when 'screenshot_extract' then
      provider := 'unknown'; ingest_format := 'screenshot';
    when 'intervals_sync' then
      provider := 'intervals'; ingest_format := 'intervals_api';
    when 'strava_sync' then
      provider := 'strava'; ingest_format := 'strava_api';
    else
      raise exception 'No activity source mapping for activities.source %', p_source
        using errcode = '22023';
  end case;
  return next;
end;
$$;

create or replace function public.activity_bootstrap_source(p_activity public.activities)
returns public.activity_sources
language plpgsql
stable
set search_path = ''
as $$
declare
  v_mapping record;
  v_source public.activity_sources;
begin
  select * into v_mapping from public.activity_legacy_source_mapping(p_activity.source);

  v_source.id := p_activity.id;
  v_source.user_id := p_activity.user_id;
  v_source.activity_id := p_activity.id;
  v_source.origin_activity_id := p_activity.id;
  v_source.provider := v_mapping.provider;
  v_source.ingest_format := v_mapping.ingest_format;
  v_source.external_id := case
    when p_activity.source = 'intervals_sync'
      then public.activity_intervals_external_id(p_activity.source_file_key)
    when p_activity.source = 'strava_sync'
      then substring(p_activity.source_file_key from '^strava:([0-9]+:[0-9]+)$')
  end;
  if p_activity.source = 'strava_sync' and v_source.external_id is null then
    raise exception 'Invalid Strava activity key' using errcode = '22023';
  end if;
  v_source.object_key := p_activity.source_file_key;
  v_source.content_hash := null;
  v_source.payload_fingerprint := public.activity_payload_fingerprint(
    p_activity.sport,
    p_activity.started_at,
    p_activity.duration_seconds,
    p_activity.distance_meters
  );
  v_source.fields := public.activity_projection_fields(p_activity);
  v_source.raw_extraction := p_activity.raw_extraction;
  v_source.recorded_at := p_activity.started_at;
  v_source.retired_at := null;
  v_source.created_at := timezone('utc', now());
  v_source.updated_at := v_source.created_at;
  return v_source;
end;
$$;

-- Serialize a write with connection revocation. Disconnect revokes the active row
-- before purging imports, so an in-flight sync either commits before the purge or
-- sees that its connection no longer exists and cannot repopulate the account.
create or replace function public.create_strava_activity_with_source(
  p_user_id text,
  p_connection_id uuid,
  p_activity jsonb,
  p_source jsonb
)
returns public.activities
language plpgsql
set search_path = ''
as $$
declare
  v_athlete_id bigint;
begin
  select strava_athlete_id into v_athlete_id
  from public.strava_connections
  where id = p_connection_id and user_id = p_user_id and revoked_at is null
    and not disconnect_pending
  for update;
  if not found then
    raise exception 'Strava connection is no longer active' using errcode = 'PT409';
  end if;
  if p_activity ->> 'source' is distinct from 'strava_sync'
     or split_part(p_activity ->> 'source_file_key', ':', 2) is distinct from v_athlete_id::text then
    raise exception 'Activity does not belong to the connected Strava athlete' using errcode = '22023';
  end if;
  return public.create_activity_with_source(p_user_id, p_activity, p_source);
end;
$$;

revoke all on function public.create_strava_activity_with_source(text, uuid, jsonb, jsonb)
  from public, anon, authenticated;
grant execute on function public.create_strava_activity_with_source(text, uuid, jsonb, jsonb)
  to service_role;


-- Order the purge against replacement using the same per-athlete lock. Only
-- the generation that was remotely revoked can authorize a purge. Marking it
-- revoked and deleting its user's imports commit (or roll back) together.
create function public.finish_strava_disconnect(p_user_id text, p_connection_id uuid)
returns integer
language plpgsql
set search_path = ''
as $$
declare
  deleted integer;
begin
  perform pg_advisory_xact_lock(hashtextextended('strava_connections:' || p_user_id, 0));

  update public.strava_connections
  set revoked_at = now(), disconnect_pending = false
  where user_id = p_user_id and id = p_connection_id and revoked_at is null
    and disconnect_pending and remote_revoked_at is not null;
  if not found then
    return null;
  end if;

  delete from public.activities where user_id = p_user_id and source = 'strava_sync';
  get diagnostics deleted = row_count;
  return deleted;
end;
$$;

revoke all on function public.finish_strava_disconnect(text, uuid)
  from public, anon, authenticated;
grant execute on function public.finish_strava_disconnect(text, uuid) to service_role;

-- The existing activity trigger normalizes unknown sources to 'other', so
-- exclude Strava before even payload-free dates/counts can reach coach context.
drop trigger activities_coach_data_change on public.activities;
create trigger activities_coach_data_change after insert or update on public.activities
  for each row when (new.source <> 'strava_sync')
  execute function public.capture_coach_data_change();
