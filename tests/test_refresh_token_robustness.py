"""Refresh-token robustness: a malformed token-endpoint payload must not
crash with a raw exception, overwrite the stored tokens with garbage, or
send the 401-retry path into a loop.

All Spotify interaction is mocked with httpx.MockTransport; no real
network calls.
"""

import httpx
import pytest

from app.config import Settings
from app.database.cache import CacheDB
from app.services.spotify_service import SpotifyAuthError, SpotifyService


def make_service(tmp_path, handler):
    db = CacheDB(str(tmp_path / "tok.db"))
    # Expired access token so a refresh is actually attempted.
    db.save_tokens("old_access", "old_refresh", -3600)
    settings = Settings(spotify_client_id="cid", spotify_client_secret="csec")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyService(settings, db, client=client), db, client


MALFORMED_REFRESH_PAYLOADS = [
    {"content": b"not json", "headers": {"Content-Type": "application/json"}},
    {"json": ["not", "a", "dict"]},
    {"json": {"expires_in": 3600}},  # no access_token
    {"json": {"access_token": "", "expires_in": 3600}},
    {"json": {"access_token": 123, "expires_in": 3600}},
    {"json": {"access_token": None, "expires_in": 3600}},
    {"json": {"access_token": "new"}},  # no expires_in
    {"json": {"access_token": "new", "expires_in": "3600"}},
    {"json": {"access_token": "new", "expires_in": True}},
    {"json": {"access_token": "new", "expires_in": 0}},
    {"json": {"access_token": "new", "expires_in": -60}},
    # Sub-second lifetime truncates to 0: token would be born expired.
    {"json": {"access_token": "new", "expires_in": 0.5}},
    {
        "content": b'{"access_token": "new", "expires_in": Infinity}',
        "headers": {"Content-Type": "application/json"},
    },
    {
        "content": b'{"access_token": "new", "expires_in": NaN}',
        "headers": {"Content-Type": "application/json"},
    },
    # Rotated refresh_token present but unusable: must not replace the
    # stored one (that would permanently break future refreshes).
    {"json": {"access_token": "new", "expires_in": 3600, "refresh_token": 123}},
    {"json": {"access_token": "new", "expires_in": 3600, "refresh_token": None}},
    {"json": {"access_token": "new", "expires_in": 3600, "refresh_token": ""}},
]


@pytest.mark.parametrize("response_kwargs", MALFORMED_REFRESH_PAYLOADS)
async def test_refresh_rejects_malformed_token_payload(tmp_path, response_kwargs):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, **response_kwargs)

    service, db, client = make_service(tmp_path, handler)
    before = db.get_tokens()

    with pytest.raises(SpotifyAuthError):
        await service._refresh_access_token()

    # Stored tokens untouched (no partial/corrupt save), exactly one
    # attempt at the token endpoint.
    assert db.get_tokens() == before
    assert len(calls) == 1
    await client.aclose()


async def test_refresh_without_rotation_keeps_stored_refresh_token(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"access_token": "new_access", "expires_in": 3600}
        )

    service, db, client = make_service(tmp_path, handler)

    assert await service._refresh_access_token() == "new_access"
    tokens = db.get_tokens()
    assert tokens["access_token"] == "new_access"
    assert tokens["refresh_token"] == "old_refresh"
    await client.aclose()


async def test_refresh_with_rotation_replaces_refresh_token(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "new_access",
                "expires_in": 3600.9,
                "refresh_token": "rotated_refresh",
            },
        )

    service, db, client = make_service(tmp_path, handler)

    assert await service._refresh_access_token() == "new_access"
    tokens = db.get_tokens()
    assert tokens["access_token"] == "new_access"
    assert tokens["refresh_token"] == "rotated_refresh"
    await client.aclose()


async def test_401_retry_with_malformed_refresh_fails_cleanly_once(tmp_path):
    """API says 401, token endpoint answers garbage: the caller must get a
    SpotifyAuthError after exactly one API call and one refresh attempt —
    no raw KeyError/JSONDecodeError and no retry loop."""
    api_calls = []
    token_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            token_calls.append(request)
            return httpx.Response(200, json={"access_token": 123, "expires_in": 3600})
        api_calls.append(request)
        return httpx.Response(401, json={"error": "expired"})

    service, db, client = make_service(tmp_path, handler)
    # Access token looks valid locally, so the 401 path drives the refresh.
    db.save_tokens("old_access", "old_refresh", 3600)
    before = db.get_tokens()

    with pytest.raises(SpotifyAuthError):
        await service.get_current_user()

    assert len(api_calls) == 1
    assert len(token_calls) == 1
    assert db.get_tokens() == before
    await client.aclose()


async def test_expired_token_with_malformed_refresh_never_reaches_api(tmp_path):
    api_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(
                200,
                content=b"not json",
                headers={"Content-Type": "application/json"},
            )
        api_calls.append(request)
        return httpx.Response(200, json={"id": "user"})

    service, db, client = make_service(tmp_path, handler)
    before = db.get_tokens()

    with pytest.raises(SpotifyAuthError):
        await service.get_current_user()

    assert api_calls == []
    assert db.get_tokens() == before
    await client.aclose()
