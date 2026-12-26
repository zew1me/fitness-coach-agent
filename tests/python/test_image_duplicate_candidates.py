"""The repository preserves the snapshot used to plan a transactional image import."""

import json
from datetime import date
from functools import partial

import httpx

from backend.models.training import Activity
from backend.repos.supabase_repo import ImageActivitySnapshot, SupabaseRepository
from supabase import AsyncClient, AsyncClientOptions


async def test_image_batch_rpc_reads_or_commits_a_snapshot() -> None:
    day = date(2026, 12, 5)
    row = Activity(user_id="athlete-1", sport="cycling", activity_date=day)
    stored = row.model_copy(update={"id": "saved"}).model_dump(mode="json")
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/rest/v1/rpc/save_image_activity_batch"
        body = json.loads(request.content)
        requests.append(body)
        assert body["p_user_id"] == "athlete-1"
        assert body["p_start"] == body["p_end"] == "2026-12-05"
        assert body["p_image_key"] is None
        if body["p_expected_snapshot"] is None:
            assert body["p_activities"] is None
            return httpx.Response(200, json={"snapshot": "old", "candidates": []})
        assert body["p_activities"][0]["activity_date"] == "2026-12-05"
        if body["p_expected_snapshot"] == "old":
            return httpx.Response(200, json={"snapshot": "new", "candidates": [stored]})
        assert body["p_expected_snapshot"] == "new"
        return httpx.Response(200, json={"saved": [stored, None]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client = AsyncClient(
            "https://local.test", "test-key", options=AsyncClientOptions(httpx_client=http)
        )
        write = partial(
            SupabaseRepository(client=client).save_image_activity_batch,
            "athlete-1",
            window=(day, day),
            image_key=None,
        )
        old = await write()
        assert old == ImageActivitySnapshot("old", [])
        fresh = await write(expected_snapshot="old", activities=[row])
        assert fresh == ImageActivitySnapshot("new", [Activity.model_validate(stored)])
        committed = await write(expected_snapshot="new", activities=[row, row])
        assert committed == [Activity.model_validate(stored), None]
    assert len(requests) == 3
