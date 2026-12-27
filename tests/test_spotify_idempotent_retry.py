"""Retry policy must respect idempotency.

``_request`` used to retry every method on 5xx/network errors. For the
non-idempotent POSTs (create playlist, append items) that is unsafe: a
5xx or a lost connection does not prove Spotify rejected the write --
it may have applied it and only the response was lost. Replaying the
POST then creates a duplicate playlist or appends the same tracks
twice. The organizer already reconciles that ambiguity (adopt the
orphan playlist / replace items), but only if the error surfaces
instead of being retried away.

Policy under test:
- 429 (rate-limited, request rejected before applying) and the
  401-refresh replay are safe for every method and keep retrying;
  the 401 refresh still does not consume the retry budget.
- Idempotent methods (GET/PUT/DELETE) keep retrying 5xx and network
  errors within the budget.
- Non-idempotent methods (POST) fail immediately on 5xx/network
  errors, preserving the original exception so orphan/replace
  recovery can trigger -- no duplicate write, no backoff sleep.
- The token endpoint POSTs (exchange/refresh) bypass ``_request``
  entirely and keep failing fast, untouched by this policy.

All Spotify interaction is mocked with httpx.MockTransport; no real
network calls.
"""

import json

import httpx
import pytest

from app.config import Settings
from app.core.organizer import _write_may_have_been_applied
from app.database.cache import CacheDB
from app.services.spotify_service import SpotifyService


def _make_service(tmp_path, handler, monkeypatch, *, expires_in=3600):
    sleeps = []

    async def recording_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr("asyncio.sleep", recording_sleep)
    db = CacheDB(str(tmp_path / "sp.db"))
    db.save_tokens("ok_token", "ref", expires_in)
    settings = Settings(spotify_client_id="id", spotify_client_secret="secret")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyService(settings, db, client=client), client, sleeps


# --- POST: ambiguous failures surface immediately, never replayed ---


@pytest.mark.asyncio
async def test_create_playlist_5xx_fails_fast_without_replay(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json={"error": "boom"})
        # A replay would succeed here -- and duplicate the playlist if
        # Spotify had actually applied the first create.
        return httpx.Response(201, json={"id": "duplicate"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.create_playlist("Songs - Portuguese")

    assert excinfo.value.response.status_code == 500
    assert calls["n"] == 1
    assert sleeps == []  # no backoff wasted before recovery kicks in
    # The surfaced error must still trigger orphan adoption upstream.
    assert _write_may_have_been_applied(excinfo.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_add_playlist_items_network_error_fails_fast(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            # Response lost after Spotify may have appended the tracks;
            # replaying the append would duplicate them.
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(201, json={"snapshot_id": "snap"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.ReadTimeout) as excinfo:
        await service.add_playlist_items("pl1", ["spotify:track:1"])

    assert calls["n"] == 1
    assert sleeps == []
    # Original transport error preserved for replace-based recovery.
    assert _write_may_have_been_applied(excinfo.value)
    await client.aclose()


@pytest.mark.asyncio
async def test_replace_over_100_items_append_failure_recovers_after_verification(
    tmp_path, monkeypatch
):
    """replace_playlist_items = PUT first 100 + POST append for the
    rest. The append is not idempotent, so its 5xx is never replayed
    blindly: the recovery first reads the playlist back (here: only
    the PUT's 100 tracks landed) and then appends exactly the missing
    suffix. No repeated PUT, no backoff sleep."""
    calls = {"PUT": 0, "POST": 0, "GET": 0}
    post_bodies = []

    def handler(request):
        calls[request.method] += 1
        if request.method == "POST":
            post_bodies.append(json.loads(request.content)["uris"])
            if calls["POST"] == 1:
                return httpx.Response(502, json={"error": "bad gateway"})
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"track": {"uri": f"spotify:track:{i}"}}
                        for i in range(100)
                    ],
                    "next": None,
                },
            )
        return httpx.Response(201, json={"snapshot_id": "snap"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    uris = [f"spotify:track:{i}" for i in range(101)]
    await service.replace_playlist_items("pl1", uris)

    assert calls == {"PUT": 1, "POST": 2, "GET": 1}
    assert post_bodies == [["spotify:track:100"], ["spotify:track:100"]]
    assert sleeps == []
    await client.aclose()


@pytest.mark.asyncio
async def test_lowercase_post_is_still_non_idempotent(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(503, json={"error": "unavailable"})

    service, client, _ = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.HTTPStatusError):
        await service._request("post", "/me/playlists", json_body={"name": "x"})

    assert calls["n"] == 1
    await client.aclose()


# --- POST: provably-rejected requests still retry ---


@pytest.mark.asyncio
async def test_create_playlist_429_is_retried(tmp_path, monkeypatch):
    """429 means Spotify rejected the request before applying it, so
    replaying a POST after Retry-After cannot duplicate anything."""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(201, json={"id": "created_1"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    created = await service.create_playlist("Songs - Portuguese")

    assert created["id"] == "created_1"
    assert calls["n"] == 2
    assert sleeps == [pytest.approx(2.5)]  # Retry-After + 0.5 margin
    await client.aclose()


@pytest.mark.asyncio
async def test_post_429_budget_exhaustion_preserves_status(tmp_path, monkeypatch):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "7"})

    service, client, _ = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service._request(
            "POST", "/me/playlists", json_body={"name": "x"}, max_retries=2
        )

    assert excinfo.value.response.status_code == 429
    assert excinfo.value.response.headers["Retry-After"] == "7"
    assert calls["n"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_post_401_refresh_then_429_within_budget(tmp_path, monkeypatch):
    """401 = rejected, not applied: refresh + replay stays safe for
    POST and still does not consume the retry budget, so a following
    429 can still be retried with max_retries=2."""
    calls = {"api": 0, "token": 0}

    def handler(request):
        if request.url.path == "/api/token":
            calls["token"] += 1
            return httpx.Response(
                200, json={"access_token": "fresh", "expires_in": 3600}
            )
        calls["api"] += 1
        if calls["api"] == 1:
            return httpx.Response(401, json={"error": "expired"})
        if calls["api"] == 2:
            return httpx.Response(429, headers={"Retry-After": "0.1"})
        return httpx.Response(201, json={"id": "created_1"})

    service, client, _ = _make_service(tmp_path, handler, monkeypatch)
    created = await service._request(
        "POST", "/me/playlists", json_body={"name": "x"}, max_retries=2
    )

    assert created["id"] == "created_1"
    assert calls == {"api": 3, "token": 1}
    await client.aclose()


@pytest.mark.asyncio
async def test_post_401_refresh_then_5xx_fails_fast(tmp_path, monkeypatch):
    """After a successful refresh replay, a 5xx on the POST is still
    ambiguous and must not be retried further."""
    calls = {"api": 0, "token": 0}

    def handler(request):
        if request.url.path == "/api/token":
            calls["token"] += 1
            return httpx.Response(
                200, json={"access_token": "fresh", "expires_in": 3600}
            )
        calls["api"] += 1
        if calls["api"] == 1:
            return httpx.Response(401, json={"error": "expired"})
        if calls["api"] == 2:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(201, json={"id": "duplicate"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.create_playlist("Songs - Portuguese")

    assert excinfo.value.response.status_code == 500
    assert calls == {"api": 2, "token": 1}
    assert sleeps == []
    await client.aclose()


# --- Idempotent methods keep the full retry policy ---


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
@pytest.mark.asyncio
async def test_idempotent_methods_retry_5xx(tmp_path, monkeypatch, method):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"id": "ok"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    assert (await service._request(method, "/me"))["id"] == "ok"
    assert calls["n"] == 2
    assert sleeps == [1]  # first backoff step, unchanged
    await client.aclose()


@pytest.mark.asyncio
async def test_replace_playlist_items_put_retries_network_error(
    tmp_path, monkeypatch
):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"snapshot_id": "snap"})

    service, client, _ = _make_service(tmp_path, handler, monkeypatch)
    await service.replace_playlist_items("pl1", ["spotify:track:1"])

    assert calls["n"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_idempotent_5xx_budget_exhaustion_raises_status(
    tmp_path, monkeypatch
):
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        return httpx.Response(503, json={"error": "unavailable"})

    service, client, sleeps = _make_service(tmp_path, handler, monkeypatch)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service._request("GET", "/me", max_retries=3)

    assert excinfo.value.response.status_code == 503
    assert calls["n"] == 3
    assert sleeps == [1, 2]  # exponential backoff, no sleep after last
    await client.aclose()


# --- Token endpoint POSTs bypass _request and are untouched ---


@pytest.mark.asyncio
async def test_token_refresh_post_failure_is_not_retried(tmp_path, monkeypatch):
    calls = {"api": 0, "token": 0}

    def handler(request):
        if request.url.path == "/api/token":
            calls["token"] += 1
            return httpx.Response(500, json={"error": "boom"})
        calls["api"] += 1
        return httpx.Response(200, json={"id": "user123"})

    # Expired stored token forces the refresh POST before any API call.
    service, client, sleeps = _make_service(
        tmp_path, handler, monkeypatch, expires_in=-3600
    )
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.get_current_user()

    assert excinfo.value.response.status_code == 500
    assert calls == {"api": 0, "token": 1}
    assert sleeps == []
    await client.aclose()
