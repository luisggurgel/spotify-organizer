"""OAuth flow robustness: state expiry/cap and exchange_code failures.

All Spotify interaction is mocked (monkeypatched exchange_code or
httpx.MockTransport); no real network calls.
"""

from contextlib import contextmanager
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, get_settings
from app.database.cache import CacheDB
from app.main import app
from app.services.spotify_service import SpotifyAuthError, SpotifyService


@contextmanager
def make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "test_id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "test_secret")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "oauth.db"))
    get_settings.cache_clear()
    try:
        # raise_server_exceptions=False so a raw 500 is observable as a
        # status code instead of re-raising inside the test.
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        get_settings.cache_clear()


def login_state(client) -> str:
    resp = client.get("/auth/login", follow_redirects=False)
    assert resp.status_code == 307
    return parse_qs(urlparse(resp.headers["location"]).query)["state"][0]


def stub_exchange(monkeypatch, exc=None):
    calls = []

    async def fake_exchange_code(code):
        calls.append(code)
        if exc is not None:
            raise exc

    monkeypatch.setattr(app.state.spotify, "exchange_code", fake_exchange_code)
    return calls


def test_expired_oauth_state_is_rejected_and_pruned(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        calls = stub_exchange(monkeypatch)
        state = login_state(client)
        # Simulate the TTL having elapsed for this state.
        app.state.oauth_states[state] = 0.0

        resp = client.get(
            "/auth/callback", params={"code": "abc", "state": state},
            follow_redirects=False,
        )
        assert resp.status_code == 400
        assert "state" in resp.json()["detail"]
        assert calls == []  # never reached the token exchange
        assert state not in app.state.oauth_states


def test_expired_states_are_pruned_when_issuing_a_new_one(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        old = login_state(client)
        app.state.oauth_states[old] = 0.0

        new = login_state(client)
        assert old not in app.state.oauth_states
        assert list(app.state.oauth_states) == [new]


def test_oauth_states_are_capped_evicting_oldest(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.MAX_OAUTH_STATES", 3)
    with make_client(monkeypatch, tmp_path) as client:
        calls = stub_exchange(monkeypatch)
        states = [login_state(client) for _ in range(5)]

        assert len(app.state.oauth_states) == 3
        # The two oldest were evicted; the newest still completes login.
        for evicted in states[:2]:
            resp = client.get(
                "/auth/callback", params={"code": "abc", "state": evicted},
                follow_redirects=False,
            )
            assert resp.status_code == 400
        resp = client.get(
            "/auth/callback", params={"code": "abc", "state": states[-1]},
            follow_redirects=False,
        )
        assert resp.status_code == 307
        assert resp.headers["location"] == "/?auth=success"
        assert calls == ["abc"]


def test_successful_callback_consumes_state_exactly_once(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        calls = stub_exchange(monkeypatch)
        state = login_state(client)

        resp = client.get(
            "/auth/callback", params={"code": "abc", "state": state},
            follow_redirects=False,
        )
        assert resp.status_code == 307
        assert resp.headers["location"] == "/?auth=success"

        replay = client.get(
            "/auth/callback", params={"code": "abc", "state": state},
            follow_redirects=False,
        )
        assert replay.status_code == 400
        assert calls == ["abc"]


def _status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://accounts.spotify.com/api/token")
    response = httpx.Response(status, request=request, json={"error": "x"})
    return httpx.HTTPStatusError("boom", request=request, response=response)


@pytest.mark.parametrize(
    "exc,expected_status",
    [
        # Expired/reused authorization code: Spotify answers 400.
        (_status_error(400), 400),
        (_status_error(401), 400),
        # Spotify-side failure or unreachable token endpoint.
        (_status_error(503), 502),
        (httpx.ConnectError("no route", request=httpx.Request("POST", "https://x")), 502),
        (SpotifyAuthError("Spotify response did not include a refresh_token."), 502),
    ],
)
def test_exchange_failure_is_not_a_raw_500(monkeypatch, tmp_path, exc, expected_status):
    with make_client(monkeypatch, tmp_path) as client:
        calls = stub_exchange(monkeypatch, exc=exc)
        state = login_state(client)

        resp = client.get(
            "/auth/callback", params={"code": "stale-code", "state": state},
            follow_redirects=False,
        )
        assert resp.status_code == expected_status
        # The user is told how to recover instead of seeing a bare 500.
        assert "/auth/login" in resp.json()["detail"]
        # State is single-use even when the exchange fails: a browser
        # reload of the callback must not retry the exchange.
        replay = client.get(
            "/auth/callback", params={"code": "stale-code", "state": state},
            follow_redirects=False,
        )
        assert replay.status_code == 400
        assert calls == ["stale-code"]


@pytest.mark.parametrize(
    "response_kwargs",
    [
        {"json": ["not", "a", "dict"]},
        {"json": {"refresh_token": "r", "expires_in": 3600}},  # no access_token
        {"json": {"access_token": "", "refresh_token": "r", "expires_in": 3600}},
        {"json": {"access_token": "a", "refresh_token": "r"}},  # no expires_in
        {"json": {"access_token": "a", "refresh_token": "r", "expires_in": "3600"}},
        {"json": {"access_token": "a", "refresh_token": "r", "expires_in": 0}},
        # Literal Infinity: httpx's JSON parser accepts it even though
        # strict JSON does not allow it.
        {
            "content": b'{"access_token": "a", "refresh_token": "r", "expires_in": Infinity}',
            "headers": {"Content-Type": "application/json"},
        },
        {"content": b"not json", "headers": {"Content-Type": "application/json"}},
    ],
)
async def test_exchange_code_rejects_malformed_token_payload(tmp_path, response_kwargs):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **response_kwargs)

    db = CacheDB(str(tmp_path / "tok.db"))
    settings = Settings(spotify_client_id="cid", spotify_client_secret="csec")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = SpotifyService(settings, db, client=client)

    with pytest.raises(SpotifyAuthError):
        await service.exchange_code("some-code")
    assert db.get_tokens() is None  # nothing half-saved
    await client.aclose()
