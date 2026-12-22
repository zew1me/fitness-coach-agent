"""NotificationsRepository's PostgREST contract (#665), checked at the HTTP level.

A real Supabase client talks to an ``httpx.MockTransport``, so these tests see the exact
method, URL, ``Prefer`` header and body PostgREST would receive.
"""

import json
from collections.abc import Callable
from typing import Any

import httpx

from backend.models.notifications import MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE
from backend.repos.notifications_repo import NotificationsRepository
from supabase import AsyncClient as SupabaseAsyncClient

Handler = Callable[[httpx.Request], httpx.Response]


def _repo(handler: Handler) -> NotificationsRepository:
    client = SupabaseAsyncClient("http://supabase.test", "service-role-key-" + "x" * 24)
    session = client.postgrest.session
    client.postgrest.session = httpx.AsyncClient(
        base_url=session.base_url,
        headers=session.headers,
        transport=httpx.MockTransport(handler),
    )
    return NotificationsRepository(client=client)


def _json(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


async def test_registering_drops_the_least_recently_registered_beyond_the_cap() -> None:
    requests: list[httpx.Request] = []
    ids = [f"sub-{index}" for index in range(MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE + 2)]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": value} for value in ids])
        return httpx.Response(201 if request.method == "POST" else 204)

    await _repo(handler).upsert_push_subscription(
        "athlete-1", "https://fcm.googleapis.com/fcm/send/x", "B" * 87, "a" * 22
    )

    upsert, listing, delete = requests
    assert upsert.method == "POST"
    assert upsert.url.params["on_conflict"] == "endpoint"
    assert "resolution=merge-duplicates" in upsert.headers["prefer"]
    assert _json(upsert)["user_id"] == "athlete-1"
    assert listing.url.params["user_id"] == "eq.athlete-1"
    assert listing.url.params["order"] == "updated_at.desc"
    assert delete.method == "DELETE"
    assert delete.url.params["user_id"] == "eq.athlete-1"
    assert delete.url.params["id"] == f"in.({','.join(ids[MAX_PUSH_SUBSCRIPTIONS_PER_ATHLETE:])})"


async def test_registering_within_the_cap_deletes_nothing() -> None:
    methods: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(200, json=[{"id": "sub-1"}])
        return httpx.Response(201)

    await _repo(handler).upsert_push_subscription(
        "athlete-1", "https://fcm.googleapis.com/fcm/send/x", "B" * 87, "a" * 22
    )

    assert methods == ["POST", "GET"]


async def test_ensuring_a_profile_never_overwrites_an_existing_one() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201)

    await _repo(handler).ensure_athlete_profile("athlete-1")

    (request,) = requests
    assert request.url.path == "/rest/v1/athlete_profiles"
    assert request.url.params["on_conflict"] == "user_id"
    assert "resolution=ignore-duplicates" in request.headers["prefer"]
    assert _json(request) == {"user_id": "athlete-1"}
