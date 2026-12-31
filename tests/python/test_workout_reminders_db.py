"""Workout reminder tables (#665); local-only and always rolled back.

RUN_DB_TESTS=1 uv run pytest -m db tests/python/test_workout_reminders_db.py
The fixture applies the additive migration inside the rolled-back transaction when the local
stack does not have it yet, so it never resets local data.
"""

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg import errors as pg_errors
from psycopg import sql

from tests.python.local_db import direct_session, local_db_url

pytestmark = [
    pytest.mark.db,
    pytest.mark.skipif(os.environ.get("RUN_DB_TESTS") != "1", reason="Local DB tests are opt-in"),
]
MIGRATIONS_DIR = Path(__file__).parents[2] / "supabase/migrations"
MIGRATION = MIGRATIONS_DIR / "20261222000000_workout_reminders.sql"
REGISTERED_AT_MIGRATION = MIGRATIONS_DIR / "20261222120000_push_subscription_registered_at.sql"
SNAPSHOT_MIGRATION = MIGRATIONS_DIR / "20261222173644_reminder_workout_snapshot.sql"
ACTIVE_PLAN_SNAPSHOT_MIGRATION = (
    MIGRATIONS_DIR / "20261226033000_reminder_active_plan_workout_snapshot.sql"
)
ATOMIC_OPT_IN_MIGRATION = MIGRATIONS_DIR / "20261222175334_atomic_reminder_opt_in.sql"
ATOMIC_CLAIM_MIGRATION = MIGRATIONS_DIR / "20261226034500_atomic_reminder_claim.sql"
P256DH = "B" + "A" * 86
AUTH = "A" * 22


@pytest.fixture()
def db() -> Iterator[psycopg.Cursor]:
    with direct_session() as session:
        cursor = session.cursor
        cursor.execute("select to_regclass('public.workout_reminder_deliveries')")
        if cursor.fetchone() == (None,):
            # Reviewed, checked-in SQL only; never an external or athlete-supplied string.
            cursor.execute(cast(LiteralString, MIGRATION.read_text()))
        cursor.execute(
            "select 1 from information_schema.columns"
            " where table_schema = 'public'"
            " and table_name = 'push_subscriptions'"
            " and column_name = 'registered_at'"
        )
        if cursor.fetchone() is None:
            cursor.execute(cast(LiteralString, REGISTERED_AT_MIGRATION.read_text()))
        cursor.execute(
            "select to_regprocedure('public.reminder_workout_snapshot(text[],date,date)')"
        )
        if cursor.fetchone() == (None,):
            cursor.execute(cast(LiteralString, SNAPSHOT_MIGRATION.read_text()))
        cursor.execute(
            "select to_regprocedure("
            "'public.reminder_active_plan_workout_snapshot(text[],date,date)')"
        )
        if cursor.fetchone() == (None,):
            cursor.execute(cast(LiteralString, ACTIVE_PLAN_SNAPSHOT_MIGRATION.read_text()))
        cursor.execute("select to_regprocedure('public.enable_workout_reminders(text,text,time)')")
        if cursor.fetchone() == (None,):
            cursor.execute(cast(LiteralString, ATOMIC_OPT_IN_MIGRATION.read_text()))
        cursor.execute(
            "select to_regprocedure("
            "'public.claim_workout_reminder_day"
            "(text,date,text,uuid[],integer,uuid,time,text)')"
        )
        if cursor.fetchone() == (None,):
            cursor.execute(cast(LiteralString, ATOMIC_CLAIM_MIGRATION.read_text()))
        yield cursor


def _athlete(db: psycopg.Cursor) -> str:
    user = str(uuid4())
    db.execute("insert into public.athlete_profiles (user_id) values (%s)", (user,))
    return user


def _rejects(db: psycopg.Cursor, statement: LiteralString, params: tuple[object, ...]) -> bool:
    db.execute("savepoint attempt")
    try:
        db.execute(statement, params)
    except (pg_errors.CheckViolation, pg_errors.UniqueViolation):
        db.execute("rollback to savepoint attempt")
        return True
    db.execute("release savepoint attempt")
    return False


def test_preferences_default_to_opted_out_at_seven(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.notification_preferences (user_id) values (%s)"
        " returning workout_reminders_enabled, workout_reminder_time::text, time_zone",
        (user,),
    )
    assert db.fetchone() == (False, "07:00:00", None)


def test_reminder_time_is_capped_at_21_00(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    assert _rejects(
        db,
        "insert into public.notification_preferences (user_id, workout_reminder_time)"
        " values (%s, '21:01')",
        (user,),
    )


def test_enabling_requires_a_time_zone(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    assert _rejects(
        db,
        "insert into public.notification_preferences (user_id, workout_reminders_enabled)"
        " values (%s, true)",
        (user,),
    )


def test_enabling_upsert_must_carry_the_time_zone(db: psycopg.Cursor) -> None:
    """Constraints are checked on the proposed row before ON CONFLICT merges it (#665).

    This is why the API sends the stored zone with every enabling upsert.
    """
    user = _athlete(db)
    db.execute(
        "insert into public.notification_preferences (user_id, time_zone) values (%s, 'UTC')",
        (user,),
    )
    merge = (
        " on conflict (user_id) do update set"
        " workout_reminders_enabled = excluded.workout_reminders_enabled"
    )
    assert _rejects(
        db,
        "insert into public.notification_preferences (user_id, workout_reminders_enabled)"
        " values (%s, true)" + merge,
        (user,),
    )
    db.execute(
        "insert into public.notification_preferences"
        " (user_id, workout_reminders_enabled, time_zone) values (%s, true, 'UTC')" + merge,
        (user,),
    )


def test_second_claim_for_the_same_local_day_inserts_nothing(db: psycopg.Cursor) -> None:
    """PostgREST's ignore-duplicates upsert is ON CONFLICT DO NOTHING: the loser gets no row."""
    user = _athlete(db)
    claim = (
        "insert into public.workout_reminder_deliveries (user_id, local_date, outcome)"
        " values (%s, '2026-12-21', 'sending')"
        " on conflict (user_id, local_date) do nothing returning user_id"
    )
    db.execute(claim, (user,))
    assert db.fetchall() == [(user,)]
    db.execute(claim, (user,))
    assert db.fetchall() == []

    db.execute(
        "insert into public.workout_reminder_deliveries (user_id, local_date, outcome)"
        " values (%s, '2026-12-22', 'nothing_scheduled')"
        " on conflict (user_id, local_date) do nothing returning user_id",
        (user,),
    )
    assert db.fetchall() == [(user,)]


def test_unknown_outcome_is_rejected(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    assert _rejects(
        db,
        "insert into public.workout_reminder_deliveries (user_id, local_date, outcome)"
        " values (%s, '2026-12-21', 'nagged')",
        (user,),
    )


def test_push_endpoint_is_unique_and_https_only(db: psycopg.Cursor) -> None:
    user, other = _athlete(db), _athlete(db)
    insert = (
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)"
    )
    endpoint = f"https://fcm.googleapis.com/fcm/send/{uuid4()}"
    db.execute(insert, (user, endpoint, P256DH, AUTH))
    assert _rejects(db, insert, (other, endpoint, P256DH, AUTH))
    assert _rejects(db, insert, (other, "http://push.example.test/x", P256DH, AUTH))


def test_send_bookkeeping_does_not_change_registered_at(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.push_subscriptions"
        " (user_id, endpoint, p256dh, auth, registered_at)"
        " values"
        " (%s, %s, %s, %s, '2026-12-20T06:00:00Z'),"
        " (%s, %s, %s, %s, '2026-12-21T06:00:00Z')"
        " returning id, registered_at",
        (
            user,
            f"https://fcm.googleapis.com/fcm/send/{uuid4()}",
            P256DH,
            AUTH,
            user,
            f"https://fcm.googleapis.com/fcm/send/{uuid4()}",
            P256DH,
            AUTH,
        ),
    )
    (older_id, older_registered_at), (newer_id, _) = db.fetchall()

    # Send-result bookkeeping bumps updated_at via trigger, but must leave registered_at alone.
    db.execute(
        "update public.push_subscriptions"
        " set failure_count = 1, last_failure_at = timezone('utc', now())"
        " where id = %s"
        " returning registered_at",
        (older_id,),
    )
    assert db.fetchone() == (older_registered_at,)

    db.execute(
        "select id from public.push_subscriptions"
        " where user_id = %s"
        " order by registered_at desc, id desc",
        (user,),
    )
    assert [row[0] for row in db.fetchall()] == [newer_id, older_id]


def test_reregistering_rotates_id_so_stale_send_results_are_noops(db: psycopg.Cursor) -> None:
    athlete_a, athlete_b = _athlete(db), _athlete(db)
    endpoint = f"https://fcm.googleapis.com/fcm/send/{uuid4()}"
    old_id, new_id = uuid4(), uuid4()

    db.execute(
        "insert into public.push_subscriptions"
        " (id, user_id, endpoint, p256dh, auth, failure_count, last_failure_at)"
        " values (%s, %s, %s, %s, %s, 4, timezone('utc', now()))",
        (old_id, athlete_a, endpoint, P256DH, AUTH),
    )

    # Re-registering or transferring the same endpoint via PostgREST upsert rotates `id`.
    db.execute(
        "insert into public.push_subscriptions"
        " (id, user_id, endpoint, p256dh, auth, failure_count,"
        "  last_success_at, last_failure_at, registered_at)"
        " values (%s, %s, %s, %s, %s, 0, null, null, timezone('utc', now()))"
        " on conflict (endpoint) do update set"
        " id = excluded.id,"
        " user_id = excluded.user_id,"
        " p256dh = excluded.p256dh,"
        " auth = excluded.auth,"
        " failure_count = excluded.failure_count,"
        " last_success_at = excluded.last_success_at,"
        " last_failure_at = excluded.last_failure_at,"
        " registered_at = excluded.registered_at",
        (new_id, athlete_b, endpoint, P256DH, AUTH),
    )

    # An in-flight send using the stale snapshot's ID cannot mutate or delete the refreshed row.
    db.execute(
        "update public.push_subscriptions set failure_count = 5 where id = %s",
        (old_id,),
    )
    assert db.rowcount == 0
    db.execute("delete from public.push_subscriptions where id = %s", (old_id,))
    assert db.rowcount == 0

    db.execute(
        "select id, user_id, failure_count, last_failure_at"
        " from public.push_subscriptions where endpoint = %s",
        (endpoint,),
    )
    assert db.fetchone() == (new_id, athlete_b, 0, None)


def test_rows_follow_the_athlete_profile_on_delete(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.notification_preferences (user_id) values (%s)",
        (user,),
    )
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)",
        (user, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
    )
    db.execute(
        "insert into public.workout_reminder_deliveries (user_id, local_date, outcome)"
        " values (%s, '2026-12-21', 'sent')",
        (user,),
    )
    db.execute("delete from public.athlete_profiles where user_id = %s", (user,))
    for table in ("notification_preferences", "push_subscriptions", "workout_reminder_deliveries"):
        db.execute(
            sql.SQL("select count(*) from public.{} where user_id = %s").format(
                sql.Identifier(table)
            ),
            (user,),
        )
        assert db.fetchone() == (0,)


@pytest.mark.parametrize(
    "table", ["notification_preferences", "push_subscriptions", "workout_reminder_deliveries"]
)
@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_browser_roles_hold_no_privileges(db: psycopg.Cursor, table: str, role: str) -> None:
    db.execute(
        "select bool_or(has_table_privilege(%s, %s, p))"
        " from unnest(array['SELECT', 'INSERT', 'UPDATE', 'DELETE']) as p",
        (role, f"public.{table}"),
    )
    assert db.fetchone() == (False,)


def test_workout_snapshot_is_complete_scoped_and_server_only(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    other = _athlete(db)
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'Old plan', 'weekly', 'superseded', '2026-12-01', '2026-12-31',"
        " '2026-12-01T00:00:00Z') returning id",
        (user,),
    )
    old_plan_row = db.fetchone()
    assert old_plan_row is not None
    old_plan_id = old_plan_row[0]
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " values (%s, %s, '2026-12-21', 0, 1, 'cycling', 'Superseded ride', 'endurance')",
        (old_plan_id, user),
    )
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'Plan', 'weekly', 'active', '2026-12-01', '2026-12-31',"
        " '2026-12-02T00:00:00Z') returning id",
        (user,),
    )
    plan_row = db.fetchone()
    assert plan_row is not None
    plan_id = plan_row[0]
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " select %s, %s, '2026-12-21', 0, 1, 'running', 'Run', 'tempo'"
        " from generate_series(1, 1001)",
        (plan_id, user),
    )
    db.execute(
        "select"
        " (public.reminder_active_plan_workout_snapshot(%s, %s, %s)->'active_plans'->>%s),"
        " jsonb_array_length("
        "public.reminder_active_plan_workout_snapshot(%s, %s, %s)->'workouts')",
        ([user], "2026-12-20", "2026-12-22", user, [user], "2026-12-20", "2026-12-22"),
    )
    assert db.fetchone() == (str(plan_id), 1001)
    db.execute(
        "select public.reminder_active_plan_workout_snapshot(%s, %s, %s)",
        ([other], "2026-12-20", "2026-12-22"),
    )
    assert db.fetchone() == ({"active_plans": {}, "workouts": []},)
    db.execute(
        "select has_function_privilege('anon',"
        " 'public.reminder_active_plan_workout_snapshot(text[],date,date)', 'execute'),"
        " has_function_privilege('authenticated',"
        " 'public.reminder_active_plan_workout_snapshot(text[],date,date)', 'execute'),"
        " has_function_privilege('service_role',"
        " 'public.reminder_active_plan_workout_snapshot(text[],date,date)', 'execute')"
    )
    assert db.fetchone() == (False, False, True)
    # Keep the earlier snapshot RPC contract intact for migration-first rollout compatibility.
    db.execute(
        "select jsonb_array_length(public.reminder_workout_snapshot(%s, %s, %s))",
        ([user], "2026-12-20", "2026-12-22"),
    )
    assert db.fetchone() == (1002,)


def test_atomic_reminder_opt_in_requires_owned_subscription(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    other = _athlete(db)
    db.execute("select public.enable_workout_reminders(%s, 'UTC', null)", (user,))
    assert db.fetchone() == ({"status": "no_subscription"},)
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)",
        (other, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
    )
    db.execute("select public.enable_workout_reminders(%s, 'UTC', null)", (user,))
    assert db.fetchone() == ({"status": "no_subscription"},)
    db.execute(
        "update public.push_subscriptions set user_id = %s where user_id = %s", (user, other)
    )
    db.execute("select public.enable_workout_reminders(%s, 'UTC', null)->>'status'", (user,))
    assert db.fetchone() == ("enabled",)
    db.execute(
        "update public.notification_preferences set time_zone = 'Europe/Paris' where user_id = %s",
        (user,),
    )
    db.execute(
        "select public.enable_workout_reminders(%s, null, null)->'preferences'->>'time_zone'",
        (user,),
    )
    assert db.fetchone() == ("Europe/Paris",)
    db.execute(
        "select has_function_privilege('anon',"
        " 'public.enable_workout_reminders(text,text,time)', 'execute'),"
        " has_function_privilege('authenticated',"
        " 'public.enable_workout_reminders(text,text,time)', 'execute'),"
        " has_function_privilege('service_role',"
        " 'public.enable_workout_reminders(text,text,time)', 'execute')"
    )
    assert db.fetchone() == (False, False, True)


def test_atomic_claim_enforces_consent_ownership_and_plan_freshness(db: psycopg.Cursor) -> None:
    user, other = _athlete(db), _athlete(db)
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'Plan A', 'weekly', 'active', '2026-12-01', '2026-12-31',"
        " '2026-12-01T00:00:00Z') returning id",
        (user,),
    )
    plan_row = db.fetchone()
    assert plan_row is not None
    plan_id = plan_row[0]
    endpoint = f"https://fcm.googleapis.com/fcm/send/{uuid4()}"
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s) returning id",
        (user, endpoint, P256DH, AUTH),
    )
    sub_row = db.fetchone()
    assert sub_row is not None
    sub_id = sub_row[0]

    # 1. Opted out (no enabled preference row): refuses without claiming.
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "opted_out"},)

    db.execute(
        "insert into public.notification_preferences"
        " (user_id, workout_reminders_enabled, workout_reminder_time, time_zone)"
        " values (%s, true, '07:00'::time, 'UTC')",
        (user,),
    )

    # 1b. Schedule edited (time or time zone changed since selection): refuses without claiming.
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " '{}'::uuid[], 10, %s, '09:00'::time, 'UTC')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "schedule_changed"},)
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'America/New_York')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "schedule_changed"},)

    # 2. Plan changed since snapshot: refuses without claiming.
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'nothing_scheduled',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, uuid4()),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)

    # 3. nothing_scheduled sees a non-rest workout inserted on the expected active plan: refuses.
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " values (%s, %s, '2026-12-21', 0, 1, 'running', 'Tempo', 'tempo') returning id",
        (plan_id, user),
    )
    workout_row = db.fetchone()
    assert workout_row is not None
    workout_id = workout_row[0]
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'nothing_scheduled',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)

    # 4. Shared-browser takeover: endpoint moves to `other`, so `user` gets no_subscription
    #    for both sending and non-sending claims (never claims a day without a live device).
    db.execute(
        "update public.push_subscriptions set id = %s, user_id = %s where id = %s",
        (uuid4(), other, sub_id),
    )
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    assert db.fetchone() == ({"status": "no_subscription"},)
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'already_done',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "no_subscription"},)
    db.execute(
        "select count(*) from public.workout_reminder_deliveries where user_id = %s",
        (user,),
    )
    assert db.fetchone() == (0,)

    # 5. Re-register a live browser for `user`: claim succeeds with ONLY that live browser,
    #    and a second claim returns already_claimed.
    live_endpoint = f"https://fcm.googleapis.com/fcm/send/{uuid4()}"
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s) returning id",
        (user, live_endpoint, P256DH, AUTH),
    )
    live_sub_row = db.fetchone()
    assert live_sub_row is not None
    live_sub_id = live_sub_row[0]

    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    claim_row = db.fetchone()
    assert claim_row is not None
    claimed = claim_row[0]
    assert claimed["status"] == "claimed"
    assert [s["id"] for s in claimed["subscriptions"]] == [str(live_sub_id)]

    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    assert db.fetchone() == ({"status": "already_claimed"},)

    # 6. Server-only permissions.
    db.execute(
        "select has_function_privilege('anon',"
        " 'public.claim_workout_reminder_day"
        "(text,date,text,uuid[],integer,uuid,time,text)', 'execute'),"
        " has_function_privilege('authenticated',"
        " 'public.claim_workout_reminder_day"
        "(text,date,text,uuid[],integer,uuid,time,text)', 'execute'),"
        " has_function_privilege('service_role',"
        " 'public.claim_workout_reminder_day"
        "(text,date,text,uuid[],integer,uuid,time,text)', 'execute')"
    )
    assert db.fetchone() == (False, False, True)


def test_atomic_claim_revalidates_workout_eligibility_for_sending_and_already_done(
    db: psycopg.Cursor,
) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'Plan A', 'weekly', 'active', '2026-12-01', '2026-12-31',"
        " '2026-12-01T00:00:00Z') returning id",
        (user,),
    )
    plan_row = db.fetchone()
    assert plan_row is not None
    plan_id = plan_row[0]
    db.execute(
        "insert into public.notification_preferences"
        " (user_id, workout_reminders_enabled, workout_reminder_time, time_zone)"
        " values (%s, true, '07:00'::time, 'UTC')",
        (user,),
    )
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)",
        (user, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
    )
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " values (%s, %s, '2026-12-21', 0, 1, 'running', 'Tempo', 'tempo') returning id",
        (plan_id, user),
    )
    workout_row = db.fetchone()
    assert workout_row is not None
    workout_id = workout_row[0]

    # 1. already_done is rejected while an open workout still exists.
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'already_done',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, plan_id),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)

    # 2. sending is rejected if another open workout was added after the snapshot.
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " values (%s, %s, '2026-12-21', 0, 1, 'strength', 'Core', 'strength') returning id",
        (plan_id, user),
    )
    extra_row = db.fetchone()
    assert extra_row is not None
    extra_id = extra_row[0]
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)
    db.execute("delete from public.plan_workouts where id = %s", (extra_id,))

    # 3. sending is rejected if the workout is matched to an activity before claim.
    db.execute(
        "insert into public.activities (user_id, sport, activity_date)"
        " values (%s, 'running', '2026-12-21') returning id",
        (user,),
    )
    activity_row = db.fetchone()
    assert activity_row is not None
    activity_id = activity_row[0]
    db.execute(
        "update public.plan_workouts set actual_activity_id = %s where id = %s",
        (activity_id, workout_id),
    )
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)

    # 4. sending is also rejected if the workout is marked completed before claim.
    db.execute(
        "update public.plan_workouts set actual_activity_id = null, status = 'completed'"
        " where id = %s",
        (workout_id,),
    )
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout_id], plan_id),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)
    db.execute(
        "select count(*) from public.workout_reminder_deliveries where user_id = %s",
        (user,),
    )
    assert db.fetchone() == (0,)

    # 5. Once resolved, already_done claims the day cleanly.
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'already_done',"
        " '{}'::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, plan_id),
    )
    done_row = db.fetchone()
    assert done_row is not None
    assert done_row[0]["status"] == "claimed"


_REMINDER_OBJECTS = (
    "notification_preferences",
    "push_subscriptions",
    "workout_reminder_deliveries",
    "claim_workout_reminder_day",
)


def _rewrite_for_schema(migration_sql: str, schema: str) -> LiteralString:
    rewritten = migration_sql
    for name in _REMINDER_OBJECTS:
        rewritten = rewritten.replace(f"public.{name}", f"{schema}.{name}")
    # Reviewed, checked-in migration SQL with a strictly alphanumeric uuid-hex schema prefix.
    return cast(LiteralString, rewritten)


@contextmanager
def _committed_claim_fixture() -> Iterator[tuple[str, str, str, object, object, object]]:
    """Seed committed rows for two-session concurrency tests and clean up unconditionally.

    Uses ``public`` directly once ``claim_workout_reminder_day`` is migrated there; otherwise
    installs the three reminder migrations in an ephemeral schema so the running local DB's
    ``public`` schema is never mutated.
    """
    user, other = str(uuid4()), str(uuid4())
    ephemeral_schema: str | None = None
    with psycopg.connect(local_db_url(), autocommit=False) as setup:
        cur = setup.cursor()
        cur.execute(
            "select to_regprocedure("
            "'public.claim_workout_reminder_day"
            "(text,date,text,uuid[],integer,uuid,time,text)')"
        )
        if cur.fetchone() == (None,):
            schema = f"claim_lock_test_{uuid4().hex[:12]}"
            ephemeral_schema = schema
            cur.execute(sql.SQL("create schema {}").format(sql.Identifier(schema)))
            for path in (MIGRATION, REGISTERED_AT_MIGRATION, ATOMIC_CLAIM_MIGRATION):
                cur.execute(_rewrite_for_schema(path.read_text(), schema))
        else:
            schema = "public"

        cur.execute(
            "insert into public.athlete_profiles (user_id) values (%s), (%s)",
            (user, other),
        )
        cur.execute(
            "insert into public.training_plans"
            " (user_id, title, plan_type, status, start_date, end_date, created_at)"
            " values (%s, 'Plan A', 'weekly', 'active', '2026-12-01', '2026-12-31',"
            " '2026-12-01T00:00:00Z') returning id",
            (user,),
        )
        plan_row = cur.fetchone()
        assert plan_row is not None
        plan_id = plan_row[0]
        cur.execute(
            "insert into public.plan_workouts"
            " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title,"
            " workout_type) values (%s, %s, '2026-12-21', 0, 1, 'running', 'Tempo', 'tempo')"
            " returning id",
            (plan_id, user),
        )
        workout_row = cur.fetchone()
        assert workout_row is not None
        workout_id = workout_row[0]
        cur.execute(
            sql.SQL(
                "insert into {}.notification_preferences"
                " (user_id, workout_reminders_enabled, workout_reminder_time, time_zone)"
                " values (%s, true, '07:00'::time, 'UTC')"
            ).format(sql.Identifier(schema)),
            (user,),
        )
        cur.execute(
            sql.SQL(
                "insert into {}.push_subscriptions (user_id, endpoint, p256dh, auth)"
                " values (%s, %s, %s, %s) returning id"
            ).format(sql.Identifier(schema)),
            (user, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
        )
        sub_row = cur.fetchone()
        assert sub_row is not None
        sub_id = sub_row[0]
        setup.commit()

    try:
        yield schema, user, other, plan_id, workout_id, sub_id
    finally:
        with psycopg.connect(local_db_url(), autocommit=False) as cleanup:
            cur = cleanup.cursor()
            if ephemeral_schema is not None:
                cur.execute(
                    sql.SQL("drop schema if exists {} cascade").format(
                        sql.Identifier(ephemeral_schema)
                    )
                )
            cur.execute(
                "delete from public.athlete_profiles where user_id in (%s, %s)",
                (user, other),
            )
            cleanup.commit()


def _wait_until_lock_blocked(observer: psycopg.Connection, pid: int) -> None:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        row = observer.execute(
            "select wait_event_type from pg_stat_activity where pid = %s", (pid,)
        ).fetchone()
        if row == ("Lock",):
            return
        time.sleep(0.02)
    raise AssertionError(f"Session {pid} did not block on a Postgres row lock within 5s")


@pytest.mark.parametrize(
    ("scenario", "expected_status"),
    [
        ("opt_out", "opted_out"),
        ("schedule_edit", "schedule_changed"),
        ("browser_takeover", "no_subscription"),
        ("plan_replacement", "plan_changed"),
    ],
)
def test_atomic_claim_blocks_on_uncommitted_writes_and_rejects_after_commit(
    scenario: str, expected_status: str
) -> None:
    """Two-session proof that claim_workout_reminder_day's FOR SHARE locks serialize cleanly."""
    with _committed_claim_fixture() as (schema, user, other, plan_id, workout_id, sub_id):
        result: dict[str, object] = {}
        claim_pid_ready = threading.Event()
        claim_pid: list[int] = []

        def run_claim() -> None:
            try:
                with psycopg.connect(local_db_url(), autocommit=False) as claim_conn:
                    claim_conn.execute("set local lock_timeout = '5s'")
                    pid_row = claim_conn.execute("select pg_backend_pid()").fetchone()
                    assert pid_row is not None
                    claim_pid.append(int(pid_row[0]))
                    claim_pid_ready.set()
                    row = claim_conn.execute(
                        sql.SQL(
                            "select {}.claim_workout_reminder_day("
                            "%s, '2026-12-21', 'sending', %s::uuid[], 10, %s,"
                            " '07:00'::time, 'UTC')"
                        ).format(sql.Identifier(schema)),
                        (user, [workout_id], plan_id),
                    ).fetchone()
                    claim_conn.commit()
                    result["payload"] = row[0] if row is not None else None
            except BaseException as exc:  # pragma: no cover - surfaced in main thread
                result["error"] = exc
                claim_pid_ready.set()

        with psycopg.connect(local_db_url(), autocommit=False) as writer:
            if scenario == "opt_out":
                writer.execute(
                    sql.SQL(
                        "update {}.notification_preferences"
                        " set workout_reminders_enabled = false where user_id = %s"
                    ).format(sql.Identifier(schema)),
                    (user,),
                )
            elif scenario == "schedule_edit":
                writer.execute(
                    sql.SQL(
                        "update {}.notification_preferences"
                        " set workout_reminder_time = '09:00'::time where user_id = %s"
                    ).format(sql.Identifier(schema)),
                    (user,),
                )
            elif scenario == "plan_replacement":
                # create_training_plan_atomic takes this lock before replacing the plan.
                writer.execute(
                    "select 1 from public.athlete_profiles where user_id = %s for update", (user,)
                )
                writer.execute(
                    "update public.training_plans set status = 'superseded' where id = %s",
                    (plan_id,),
                )
                writer.execute(
                    "insert into public.training_plans"
                    " (user_id, title, plan_type, status, start_date, end_date, created_at)"
                    " values (%s, 'New', 'weekly', 'active', '2026-12-01', '2026-12-31',"
                    " '2026-12-02')",
                    (user,),
                )
            else:
                writer.execute(
                    sql.SQL(
                        "update {}.push_subscriptions set id = %s, user_id = %s where id = %s"
                    ).format(sql.Identifier(schema)),
                    (uuid4(), other, sub_id),
                )

            thread = threading.Thread(target=run_claim, daemon=True)
            thread.start()
            assert claim_pid_ready.wait(timeout=5.0)
            assert "error" not in result, result.get("error")
            _wait_until_lock_blocked(writer, claim_pid[0])
            assert thread.is_alive()

            writer.commit()
            thread.join(timeout=5.0)
            assert not thread.is_alive()
            assert "error" not in result, result.get("error")
            assert result["payload"] == {"status": expected_status}

            ledger_row = writer.execute(
                sql.SQL(
                    "select count(*) from {}.workout_reminder_deliveries where user_id = %s"
                ).format(sql.Identifier(schema)),
                (user,),
            ).fetchone()
            assert ledger_row == (0,)


def test_atomic_claim_validates_workouts_beyond_ledger_cap(db: psycopg.Cursor) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date)"
        " values (%s, 'Plan', 'weekly', 'active', '2026-12-01', '2026-12-31') returning id",
        (user,),
    )
    plan_row = db.fetchone()
    assert plan_row is not None
    plan_id = plan_row[0]
    db.execute(
        "insert into public.notification_preferences"
        " (user_id, workout_reminders_enabled, workout_reminder_time, time_zone)"
        " values (%s, true, '07:00', 'UTC')",
        (user,),
    )
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)",
        (user, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
    )
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " select %s, %s, '2026-12-21', 0, 1, 'running', 'Run', 'tempo'"
        " from generate_series(1, 21) returning id",
        (plan_id, user),
    )
    ids = sorted(row[0] for row in db.fetchall())
    db.execute("update public.plan_workouts set status = 'completed' where id = %s", (ids[-1],))
    call = (
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')"
    )
    db.execute(cast(LiteralString, call), (user, ids, plan_id))
    assert db.fetchone() == ({"status": "plan_changed"},)
    db.execute("update public.plan_workouts set status = 'scheduled' where id = %s", (ids[-1],))
    db.execute(cast(LiteralString, call), (user, ids, plan_id))
    claim_row = db.fetchone()
    assert claim_row is not None
    assert claim_row[0]["status"] == "claimed"
    db.execute(
        "select plan_workout_ids from public.workout_reminder_deliveries where user_id = %s",
        (user,),
    )
    assert db.fetchone() == (ids[:20],)


def test_atomic_claim_rejects_superseded_plan_with_old_workout_still_present(
    db: psycopg.Cursor,
) -> None:
    user = _athlete(db)
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'Old', 'weekly', 'superseded', '2026-12-01', '2026-12-31',"
        " '2026-12-01') returning id",
        (user,),
    )
    old_row = db.fetchone()
    assert old_row is not None
    old = old_row[0]
    db.execute(
        "insert into public.training_plans"
        " (user_id, title, plan_type, status, start_date, end_date, created_at)"
        " values (%s, 'New', 'weekly', 'active', '2026-12-01', '2026-12-31', '2026-12-02')",
        (user,),
    )
    db.execute(
        "insert into public.plan_workouts"
        " (plan_id, user_id, workout_date, day_of_week, week_number, sport, title, workout_type)"
        " values (%s, %s, '2026-12-21', 0, 1, 'running', 'Old run', 'tempo') returning id",
        (old, user),
    )
    workout_row = db.fetchone()
    assert workout_row is not None
    workout = workout_row[0]
    db.execute(
        "insert into public.notification_preferences"
        " (user_id, workout_reminders_enabled, workout_reminder_time, time_zone)"
        " values (%s, true, '07:00', 'UTC')",
        (user,),
    )
    db.execute(
        "insert into public.push_subscriptions (user_id, endpoint, p256dh, auth)"
        " values (%s, %s, %s, %s)",
        (user, f"https://fcm.googleapis.com/fcm/send/{uuid4()}", P256DH, AUTH),
    )
    db.execute(
        "select public.claim_workout_reminder_day(%s, '2026-12-21', 'sending',"
        " %s::uuid[], 10, %s, '07:00'::time, 'UTC')",
        (user, [workout], old),
    )
    assert db.fetchone() == ({"status": "plan_changed"},)
    db.execute(
        "select count(*) from public.workout_reminder_deliveries where user_id = %s", (user,)
    )
    assert db.fetchone() == (0,)
