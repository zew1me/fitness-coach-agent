"""An image import reads every duplicate candidate through the real query serializer (#700)."""

from datetime import date
from uuid import UUID

import httpx
import pytest

from backend.repos.supabase_repo import SupabaseRepository
from supabase import AsyncClient, AsyncClientOptions

START, END = date(2026, 12, 1), date(2026, 12, 14)


def _row(number: int) -> dict:
    return {
        "id": str(UUID(int=number)),
        "user_id": "athlete-1",
        "sport": "cycling",
        "activity_date": "2026-12-05",
    }


def _repo(handler) -> SupabaseRepository:
    client = AsyncClient(
        "https://local.test",
        "test-key",
        options=AsyncClientOptions(
            httpx_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        ),
    )
    return SupabaseRepository(client=client)


@pytest.mark.parametrize("server_cap", [37, 500])
async def test_reads_every_dated_activity_past_a_server_row_cap(server_cap) -> None:
    rows = [_row(i) for i in range(1, 1203)]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = request.url.params
        assert request.url.path == "/rest/v1/activities"
        assert params["select"] == "*"
        assert params["user_id"] == "eq.athlete-1"
        assert params.get_list("activity_date") == ["gte.2026-12-01", "lte.2026-12-14"]
        assert (params["order"], params["limit"]) == ("id.asc", "500")
        cursor = params.get("id", "gt." + str(UUID(int=0))).removeprefix("gt.")
        return httpx.Response(200, json=[row for row in rows if row["id"] > cursor][:server_cap])

    activities = await _repo(respond).list_every_activity_between("athlete-1", start=START, end=END)

    assert [activity.id for activity in activities] == [row["id"] for row in rows]
    # An empty page, not a short one, ends the scan.
    assert len(requests) == (len(rows) + server_cap - 1) // server_cap + 1


async def test_finds_imports_by_the_date_their_image_row_shows() -> None:
    imported = {**_row(7), "activity_date": "2026-11-20", "source": "screenshot_extract"}
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        params = request.url.params
        assert params["user_id"] == "eq.athlete-1"
        assert params["source"] == "eq.screenshot_extract"
        assert params.get_list("raw_extraction->image_row->>activity_date") == [
            "gte.2026-12-01",
            "lte.2026-12-14",
        ]
        assert "activity_date" not in params
        return httpx.Response(200, json=[] if "id" in params else [imported])

    activities = await _repo(respond).list_activities_by_image_row_date(
        "athlete-1", source="screenshot_extract", start=START, end=END
    )

    assert [activity.id for activity in activities] == [imported["id"]]
    assert requests[-1].url.params["id"] == "gt." + imported["id"]


async def test_a_nonadvancing_cursor_fails_instead_of_looping() -> None:
    repo = _repo(lambda _: httpx.Response(200, json=[_row(1)]))
    with pytest.raises(ValueError, match="cursor did not advance"):
        await repo.list_every_activity_between("athlete-1", start=START, end=END)
