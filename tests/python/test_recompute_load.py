from copy import deepcopy
from datetime import date, timedelta
from typing import cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx
import pytest
from httpx import ASGITransport, AsyncClient, Response
from postgrest.exceptions import APIError as PostgRESTAPIError

import api.index as api_index
from backend.engine.training_load import compute_next_load
from backend.models.auth import UserContext
from backend.repos.supabase_repo import SupabaseRepository
from tests.python.test_supabase_repo import FakeRpcQuery, FakeSupabaseClient, FakeTableQuery

USER_ID = "athlete-1"


class LoadClient(FakeSupabaseClient):
    def rpc(self, function_name: str, params: dict[str, object]) -> FakeRpcQuery:
        if function_name == "request_load_rebuild":
            return FakeRpcQuery(self._mark_work(params))
        if function_name == "finish_load_rebuild":
            return FakeRpcQuery(self._finish_work(params))
        return super().rpc(function_name, params)

    def _mark_work(self, params: dict[str, object]) -> dict[str, object]:
        rows = self._tables["load_rebuild_pending"]._rows
        prior = self._work(params)
        since = _text(params["p_since"])
        if prior is not None:
            since = min(since, _text(prior["pending_from"]))
            rows.remove(prior)
        result = {
            "user_id": params["p_user_id"],
            "sport": params["p_sport"],
            "pending_from": since,
            "generation": str(uuid4()),
        }
        rows.append(result)
        return result

    def _work(self, params: dict[str, object]) -> dict[str, object] | None:
        return next(
            (
                row
                for row in self._tables["load_rebuild_pending"]._rows
                if (row["user_id"], row["sport"]) == (params["p_user_id"], params["p_sport"])
            ),
            None,
        )

    def _finish_work(self, params: dict[str, object]) -> bool:
        work = self._work(params)
        if work is None or work["generation"] != params["p_generation"]:
            return False
        snapshots = params["p_snapshots"]
        assert isinstance(snapshots, list)
        rows = _load_rows(self)
        for item in snapshots:
            assert isinstance(item, dict)
            value = dict(
                cast(dict[str, object], item), user_id=work["user_id"], sport=work["sport"]
            )
            key = ("user_id", "sport", "snapshot_date")
            prior = next((row for row in rows if all(row[k] == value[k] for k in key)), None)
            if prior is None:
                rows.append(value)
            else:
                prior.update(value)
        next_from = self._next_pending_date(params)
        if next_from is None:
            self._tables["load_rebuild_pending"]._rows.remove(work)
        else:
            work.update(pending_from=next_from, generation=str(uuid4()))
        return True

    def _next_pending_date(self, params: dict[str, object]) -> str | None:
        through = _text(params["p_through"])
        if through < _text(params["p_today"]):
            return (date.fromisoformat(through) + timedelta(days=1)).isoformat()
        sport = params["p_sport"]
        return min(
            (
                _text(row["activity_date"])
                for row in self._tables["activities"]._rows
                if row["user_id"] == params["p_user_id"]
                and (sport is None or row["sport"] == sport)
                and row.get("tss") is not None
                and _text(row["activity_date"]) > through
            ),
            default=None,
        )


def _user_context() -> UserContext:
    return UserContext(
        user_id=USER_ID,
        scopes=["plans:write"],
        client_id="test-client",
        grant_id="grant-1",
    )


@pytest.fixture
def as_athlete():
    api_index.app.dependency_overrides[api_index.require_user_context] = _user_context
    yield
    api_index.app.dependency_overrides.clear()


async def _post_recompute_load(body: dict[str, object]) -> Response:
    transport = ASGITransport(app=api_index.app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.post("/api/engine/recompute-load", json=body)


def _load_rows(client: FakeSupabaseClient) -> list[dict[str, object]]:
    return client._tables["daily_load_snapshots"]._rows


def _text(value: object) -> str:
    assert isinstance(value, str)
    return value


def _number(value: object) -> float:
    assert isinstance(value, int | float)
    return float(value)


def _load_values(rows: list[dict[str, object]]) -> list[dict[str, object]]:
    keys = ("snapshot_date", "sport", "daily_tss", "ctl", "atl", "tsb")
    return [{key: row.get(key) for key in keys} for row in rows]


def _activity_row(activity_date: date, tss: float) -> dict[str, object]:
    return {
        "id": str(uuid5(NAMESPACE_URL, activity_date.isoformat())),
        "user_id": USER_ID,
        "sport": "cycling",
        "activity_date": activity_date.isoformat(),
        "tss": tss,
    }


def _snapshot_row(
    snapshot_date: date,
    *,
    ctl: float,
    atl: float,
    daily_tss: float = 0.0,
) -> dict[str, object]:
    return {
        "id": f"load-{snapshot_date.isoformat()}",
        "user_id": USER_ID,
        "snapshot_date": snapshot_date.isoformat(),
        "sport": None,
        "daily_tss": daily_tss,
        "ctl": ctl,
        "atl": atl,
        "tsb": ctl - atl,
    }


@pytest.mark.usefixtures("as_athlete")
async def test_recompute_load_with_default_since_is_idempotent(monkeypatch) -> None:
    today = date.today()
    client = LoadClient(
        activity_rows=[_activity_row(today, 84.0)],
        daily_load_snapshot_rows=[_snapshot_row(today, ctl=60.0, atl=70.0, daily_tss=84.0)],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    first_response = await _post_recompute_load({})
    assert first_response.status_code == 200, first_response.text
    first_rows = deepcopy(_load_values(client._tables["daily_load_snapshots"]._rows))

    second_response = await _post_recompute_load({})
    assert second_response.status_code == 200, second_response.text
    second_rows = _load_values(client._tables["daily_load_snapshots"]._rows)

    assert second_rows == first_rows


@pytest.mark.usefixtures("as_athlete")
async def test_backward_recompute_seeds_from_day_before_window(monkeypatch) -> None:
    today = date.today()
    since = today - timedelta(days=2)
    seed_date = since - timedelta(days=1)
    seed_ctl = 12.0
    seed_atl = 18.0
    first_day_tss = 84.0
    client = LoadClient(
        activity_rows=[
            _activity_row(since, first_day_tss),
            _activity_row(today, 45.0),
        ],
        daily_load_snapshot_rows=[
            _snapshot_row(seed_date, ctl=seed_ctl, atl=seed_atl),
            _snapshot_row(today, ctl=70.0, atl=80.0, daily_tss=45.0),
        ],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    response = await _post_recompute_load({"since": since.isoformat()})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["seed_date"] == seed_date.isoformat()
    assert payload["seed_ctl"] == seed_ctl
    assert payload["seed_atl"] == seed_atl

    first_snapshot = next(
        row
        for row in client._tables["daily_load_snapshots"]._rows
        if row["snapshot_date"] == since.isoformat()
    )
    expected_ctl, expected_atl, expected_tsb = compute_next_load(seed_ctl, seed_atl, first_day_tss)
    assert first_snapshot["ctl"] == round(expected_ctl, 1)
    assert first_snapshot["atl"] == round(expected_atl, 1)
    assert first_snapshot["tsb"] == round(expected_tsb, 1)


@pytest.mark.usefixtures("as_athlete")
async def test_recompute_load_without_seed_reports_degraded_fallback(monkeypatch) -> None:
    today = date.today()
    client = LoadClient(activity_rows=[_activity_row(today, 42.0)])
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    response = await _post_recompute_load({})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["seed_date"] is None
    assert payload["seed_ctl"] == 0.0
    assert payload["seed_atl"] == 0.0

    snapshot = client._tables["daily_load_snapshots"]._rows[0]
    expected_ctl, expected_atl, expected_tsb = compute_next_load(0.0, 0.0, 42.0)
    assert snapshot["ctl"] == round(expected_ctl, 1)
    assert snapshot["atl"] == round(expected_atl, 1)
    assert snapshot["tsb"] == round(expected_tsb, 1)


@pytest.mark.usefixtures("as_athlete")
async def test_stale_seed_rebuilds_the_gap_before_the_window(monkeypatch) -> None:
    today = date.today()
    since = today - timedelta(days=1)
    seed_date = since - timedelta(days=4)
    gap_activity_date = seed_date + timedelta(days=2)
    seed_ctl = 30.0
    seed_atl = 40.0
    gap_tss = 90.0
    since_tss = 60.0
    client = LoadClient(
        activity_rows=[
            _activity_row(gap_activity_date, gap_tss),
            _activity_row(since, since_tss),
        ],
        daily_load_snapshot_rows=[_snapshot_row(seed_date, ctl=seed_ctl, atl=seed_atl)],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    response = await _post_recompute_load({"since": since.isoformat()})

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["seed_date"] == seed_date.isoformat()
    assert payload["rebuild_start"] == (seed_date + timedelta(days=1)).isoformat()

    # Walking the gap day by day is what a stale seed applied verbatim at `since` would skip.
    ctl, atl = seed_ctl, seed_atl
    expected: dict[date, tuple[float, float, float]] = {}
    day = seed_date + timedelta(days=1)
    while day <= today:
        tss = {gap_activity_date: gap_tss, since: since_tss}.get(day, 0.0)
        ctl, atl, tsb = compute_next_load(ctl, atl, tss)
        expected[day] = (round(ctl, 1), round(atl, 1), round(tsb, 1))
        day += timedelta(days=1)

    written = {
        date.fromisoformat(_text(row["snapshot_date"])): (
            _number(row["ctl"]),
            _number(row["atl"]),
            _number(row["tsb"]),
        )
        for row in client._tables["daily_load_snapshots"]._rows
        if row["snapshot_date"] != seed_date.isoformat()
    }
    assert written == expected


@pytest.mark.usefixtures("as_athlete")
async def test_stale_seed_rebuild_is_stable_across_runs(monkeypatch) -> None:
    today = date.today()
    since = today - timedelta(days=1)
    seed_date = since - timedelta(days=3)
    client = LoadClient(
        activity_rows=[_activity_row(seed_date + timedelta(days=1), 75.0)],
        daily_load_snapshot_rows=[_snapshot_row(seed_date, ctl=25.0, atl=35.0)],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    assert (await _post_recompute_load({"since": since.isoformat()})).status_code == 200
    first_rows = {row["snapshot_date"]: deepcopy(row) for row in _load_rows(client)}

    assert (await _post_recompute_load({"since": since.isoformat()})).status_code == 200
    second_rows = {row["snapshot_date"]: row for row in _load_rows(client)}

    assert second_rows.keys() == first_rows.keys()
    for snapshot_date, second in second_rows.items():
        first = first_rows[snapshot_date]
        for field in ("daily_tss", "ctl", "atl", "tsb"):
            # Snapshots are persisted rounded to 0.1, so the second run reseeds from a rounded
            # row rather than the first run's full-precision state. Values must stay put within
            # that rounding, but they are not bit-identical.
            drift = round(abs(_number(second[field]) - _number(first[field])), 6)
            assert drift <= 0.1, (snapshot_date, field, drift)


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize("activity_count", [500, 501, 1102])
async def test_large_history_rebuild_includes_every_day(monkeypatch, activity_count) -> None:
    today = date.today()
    since = today - timedelta(days=activity_count - 1)
    client = LoadClient(
        activity_rows=[
            _activity_row(today - timedelta(days=offset), 50.0) for offset in range(activity_count)
        ],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))

    response = await _post_recompute_load({"since": since.isoformat()})

    assert response.status_code == 200, response.text
    assert response.json()["snapshots_written"] == activity_count
    rows = sorted(_load_rows(client), key=lambda row: _text(row["snapshot_date"]))
    assert len(rows) == activity_count
    assert rows[0]["snapshot_date"] == since.isoformat()
    ctl, atl = 0.0, 0.0
    for row in rows:
        ctl, atl, tsb = compute_next_load(ctl, atl, 50.0)
        assert row["daily_tss"] == 50.0
        assert (row["ctl"], row["atl"], row["tsb"]) == (round(ctl, 1), round(atl, 1), round(tsb, 1))


async def test_rebuild_retains_future_dated_work_until_it_is_due() -> None:
    today = date(2026, 12, 12)
    tomorrow = today + timedelta(days=1)
    client = LoadClient(activity_rows=[_activity_row(today, 40), _activity_row(tomorrow, 999)])
    repo = SupabaseRepository(client=client)
    initial = await repo.request_load_rebuild(USER_ID, None, today)

    assert await repo.refresh_training_load(USER_ID, today)
    assert [row["daily_tss"] for row in _load_rows(client)] == [40]
    pending = client._tables["load_rebuild_pending"]._rows
    assert len(pending) == 1
    assert pending[0]["pending_from"] == tomorrow.isoformat()
    assert pending[0]["generation"] != str(initial.generation)

    assert await repo.refresh_training_load(USER_ID, tomorrow)
    assert [row["daily_tss"] for row in _load_rows(client)] == [40, 999]
    assert pending == []


async def test_automatic_rebuild_excludes_strava_from_history_and_daily_load() -> None:
    today = date(2026, 12, 12)
    client = LoadClient(
        activity_rows=[
            _activity_row(today, 40),
            {**_activity_row(today, 90), "id": str(uuid4()), "source": "strava_sync"},
            {**_activity_row(today - timedelta(days=5), 90), "source": "strava_sync"},
        ]
    )
    repo = SupabaseRepository(client=client)
    await repo.request_load_rebuild(USER_ID, None, today)

    assert await repo.refresh_training_load(USER_ID, today)
    assert [(row["snapshot_date"], row["daily_tss"]) for row in _load_rows(client)] == [
        (today.isoformat(), 40)
    ]


async def test_partial_automatic_rebuild_advances_pending_work() -> None:
    today = date(2026, 12, 12)
    since = today - timedelta(days=90)
    client = LoadClient(activity_rows=[_activity_row(since, 40), _activity_row(today, 70)])
    repo = SupabaseRepository(client=client)
    initial = await repo.request_load_rebuild(USER_ID, None, since)

    assert not await repo.refresh_training_load(USER_ID, today)
    assert len(_load_rows(client)) == 90
    pending = client._tables["load_rebuild_pending"]._rows
    assert len(pending) == 1
    assert pending[0]["pending_from"] == today.isoformat()
    assert pending[0]["generation"] != str(initial.generation)

    assert await repo.refresh_training_load(USER_ID, today)
    assert len(_load_rows(client)) == 91
    assert _load_rows(client)[-1]["daily_tss"] == 70
    assert pending == []


@pytest.mark.usefixtures("as_athlete")
async def test_dense_same_day_rebuild_is_repeatable_and_excludes_future(monkeypatch) -> None:
    today = date.today()
    client = LoadClient(
        activity_rows=[
            {**_activity_row(today, 1.0), "id": str(UUID(int=number))} for number in range(1, 1103)
        ]
        + [_activity_row(today + timedelta(days=1), 999.0)],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))
    first = await _post_recompute_load({})
    second = await _post_recompute_load({})
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(_load_rows(client)) == 1
    assert _load_rows(client)[0]["daily_tss"] == 1102.0


@pytest.mark.usefixtures("as_athlete")
async def test_multi_day_rebuild_aggregates_across_pages_and_is_repeatable(monkeypatch) -> None:
    """Keep distinct daily totals when UUID-ordered pages interleave activity dates."""
    today = date.today()
    since = today - timedelta(days=2)
    # Both days appear in all three nonempty pages, with a rest day between them.
    client = LoadClient(
        activity_rows=[
            {
                **_activity_row(since if number % 2 else today, 1.0 if number % 2 else 2.0),
                "id": str(UUID(int=number)),
            }
            for number in range(1, 1103)
        ]
        + [_activity_row(today + timedelta(days=1), 999.0)],
    )
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))
    body: dict[str, object] = {"since": since.isoformat()}

    first = await _post_recompute_load(body)
    assert first.status_code == 200, first.text
    assert first.json()["snapshots_written"] == 3
    first_rows = deepcopy(_load_values(_load_rows(client)))

    second = await _post_recompute_load(body)
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    assert _load_values(_load_rows(client)) == first_rows

    rows = sorted(_load_rows(client), key=lambda row: _text(row["snapshot_date"]))
    assert len(rows) == 3
    ctl, atl = 0.0, 0.0
    for offset, (row, daily_tss) in enumerate(zip(rows, (551.0, 0.0, 1102.0), strict=True)):
        assert row["snapshot_date"] == (since + timedelta(days=offset)).isoformat()
        assert row["daily_tss"] == daily_tss
        ctl, atl, tsb = compute_next_load(ctl, atl, daily_tss)
        assert (row["ctl"], row["atl"], row["tsb"]) == (round(ctl, 1), round(atl, 1), round(tsb, 1))


@pytest.mark.usefixtures("as_athlete")
@pytest.mark.parametrize(
    "failure",
    [
        PostgRESTAPIError({"code": "PGRST000", "message": "unavailable"}),
        httpx.ReadTimeout("timed out"),
    ],
)
async def test_late_page_failure_preserves_all_existing_snapshots(monkeypatch, failure) -> None:
    today = date.today()
    client = LoadClient(
        activity_rows=[
            {**_activity_row(today, 1.0), "id": str(UUID(int=number))} for number in range(1, 502)
        ],
        daily_load_snapshot_rows=[_snapshot_row(today, ctl=30.0, atl=40.0, daily_tss=99.0)],
    )
    original = FakeTableQuery.execute
    input_reads = 0

    async def execute(query):
        nonlocal input_reads
        if "activity_date" in query._gte_filters:
            input_reads += 1
            if query._gt_filters:
                raise failure
        return await original(query)

    monkeypatch.setattr(FakeTableQuery, "execute", execute)
    monkeypatch.setattr(api_index, "repo", SupabaseRepository(client=client))
    before = deepcopy(_load_rows(client))

    response = await _post_recompute_load({})

    assert response.status_code == 503, response.text
    assert input_reads == 2
    assert _load_rows(client) == before


@pytest.mark.usefixtures("as_athlete")
async def test_future_window_is_rejected_without_reading_or_writing(monkeypatch) -> None:
    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("Future windows must be rejected before touching the database")

    monkeypatch.setattr(api_index.repo, "get_load_snapshot_on_or_before", unexpected_read)
    response = await _post_recompute_load({"since": (date.today() + timedelta(days=1)).isoformat()})
    assert response.status_code == 422
