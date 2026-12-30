# Training-load scoring and rebuilds

New single-session FIT recordings use the same scoring path for a standalone file and a ZIP
member. Cycling uses device-reported normalized power when present, or 30-second rolling
power from sufficiently dense one-second records. Missing samples are not zero, and rolling
windows never span a gap. Actual runs use average pace (not grade-adjusted pace) when a
running threshold is available. Skating and skiing share the running load bucket but do not
use running pace thresholds. Without a sport-specific input pair, the upload can use average
HR and the athlete's resting and max HR. The session's HR average is preferred; if it is
absent, one-second HR intervals within the session window can supply the average if they cover
at least 90% of the workout duration and the session reports equal elapsed and timer durations. Missing duration
evidence or a pause makes record-derived HR ineligible: timestamp gaps alone cannot identify
active time. Missing samples are not interpolated. The FIT source records
whether average HR and normalized power came from the session or from the records, without
storing the streams.

`activity_summary.load` records the method and the exact duration and sensor value used;
`activity_summary.thresholds_used` records only the thresholds used for that score. The
cycling intensity factor is normalized power divided by FTP. Multisport FITs, unusable dates,
and missing inputs leave TSS null rather than claiming zero load. In that case
`activity_summary.load.unscored_reason` distinguishes absent sensor data, missing sport
thresholds, unusable athlete HR bounds, and context lookup failures.

A FIT file without a device start time has no usable date of its own, so upload leaves it
unscored. A date correction from the athlete (not later than today) makes the stored session
measurements eligible for scoring. Record-derived HR still requires the device start time.

Sport thresholds are looked up as of the activity's recorded date. A replacement takes
precedence from its effective date, even if it was backdated; earlier dates can still use
superseded versions. The coach can save explicitly reported cycling FTP through `record_cycling_ftp`.
If the athlete does not give an effective date, the coach uses today in the browser's timezone
(UTC if unavailable). An older upload does not use it retroactively. Profile HR bounds are not versioned; the HR estimate records
the bounds it actually used and skips a max HR known to have been measured after the ride.
Changing FTP does not rewrite existing activity TSS.

## Automatic refresh and retry

An activity write that changes stored load, its date, or its sport transactionally queues
the affected sport series and the aggregate series. An upload with scored activity tries to
rebuild outstanding series after persistence (once for the whole ZIP). A response with
`load_rebuild: "pending"` still means the activity was saved. An athlete-local date one day
ahead of UTC can be scored, but its snapshots stay pending until that date is due in UTC.
A later scored upload, a read
of the affected series by the coach, or the manual endpoint below retries outstanding work.
There is no background worker. A coach read does not offer an older snapshot as current when
a due rebuild fails or remains incomplete. Generated plans return a retryable 503 in that
case instead of starting from zero CTL. The zero fallback still applies when no history
exists, and explicitly scheduled plans do not require a current load snapshot.

Automatic rebuilds process up to 90 days of snapshots per series per attempt, with a
four-second request budget and a maximum of four series per upload. If more days are needed,
the remaining window stays queued. The first automatic rebuild includes previously scored
activities when it has no seed. At batch boundaries the next batch seeds from the rounded
persisted snapshot, which can differ slightly from a continuous full-precision rebuild.

## Manual retry and historical rebuild

`POST /api/engine/recompute-load` rebuilds one series for the authenticated athlete:

```json
{ "since": "2026-07-01", "sport": "cycling" }
```

Omit `sport` (or pass `null`) for the aggregate series. Omit `since` to start today unless
there is earlier pending work. To rebuild all already-scored history, use the first recorded
date as `since`, for the aggregate and each relevant sport. Future starts return 422. Large
manual rebuilds still run synchronously and are subject to the request budget.

1. Request a rebuild from the earlier of the supplied date and the pending window.
2. Seed with the latest snapshot strictly before that start, scoped to the same series.
   Replay any gap from the seed through the rebuild window, including rest days. If there is
   no seed, a manual rebuild starts at the requested window with zero CTL/ATL.
3. Read all input pages before writing any snapshots. The reader pages by immutable activity
   ID and stops only on an empty page, so PostgREST row caps don't silently truncate history.
   Null TSS contributes zero; this endpoint does **not** derive missing scores.
4. Publish snapshots and advance or clear the pending marker in one transaction only if
   the captured generation still matches. Every relevant activity edit changes the
   generation even if the earliest pending date stays the same. A rejected publish returns
   409 (retry); it cannot overwrite a newer calculation or drop the pending work.

Response fields include `snapshots_written`, `rebuild_start`, `seed_date`, `seed_ctl`,
`seed_atl`, `latest_ctl`, `latest_atl` and `latest_tsb`. A null seed date indicates the
zero-seed fallback.

This does not backfill TSS on old FIT rows (#473), synthesize missing historical planned-workout
targets, or deduplicate recordings from different sources (#397). Apply the pending-load and
FTP migrations before deploying the application; no historical records are rewritten at migration time.
