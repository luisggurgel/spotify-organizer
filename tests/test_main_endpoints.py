"""Endpoint behavior of app/main.py beyond the OAuth flow.

Focus: /auth/status must not report "authenticated" when Spotify has
definitively rejected the stored credentials (revoked refresh token,
still-401 after a refresh) -- the UI enables the Run buttons from this
flag, so a dead token otherwise looks connected until the job fails.
Transient failures (5xx, network, rate limit, malformed payload) must
keep reporting authenticated, since they do not disprove the tokens.

Also covers the job lifecycle endpoints (409/404/eviction), request
validation and cache clearing. All Spotify interaction is stubbed; no
real network calls.
"""

from contextlib import contextmanager

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import get_settings
from app.main import app
from app.models.schemas import JobStatus, LanguageResult
from app.services.spotify_service import SpotifyAPIError


@contextmanager
def make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "test_id")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "test_secret")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "main.db"))
    get_settings.cache_clear()
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client
    finally:
        get_settings.cache_clear()


def save_tokens():
    app.state.db.save_tokens(
        access_token="access", refresh_token="refresh", expires_in=3600
    )


def stub_current_user(monkeypatch, result=None, exc=None):
    async def fake_get_current_user():
        if exc is not None:
            raise exc
        return result

    monkeypatch.setattr(app.state.spotify, "get_current_user", fake_get_current_user)


def _status_error(status: int, url: str) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", url)
    response = httpx.Response(status, request=request, json={"error": "x"})
    return httpx.HTTPStatusError("boom", request=request, response=response)


TOKEN_URL = "https://accounts.spotify.com/api/token"
ME_URL = "https://api.spotify.com/v1/me"


@pytest.mark.parametrize(
    "exc",
    [
        # Refresh token revoked/expired: token endpoint answers
        # 400 invalid_grant when _get_valid_access_token refreshes.
        _status_error(400, TOKEN_URL),
        # Wrong client secret: token endpoint answers 401.
        _status_error(401, TOKEN_URL),
        # /me still 401 after _request already refreshed once and
        # retried: the refreshed token itself is rejected.
        _status_error(401, ME_URL),
    ],
)
def test_auth_status_reports_dead_credentials_as_not_authenticated(
    monkeypatch, tmp_path, exc
):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_current_user(monkeypatch, exc=exc)

        resp = client.get("/auth/status")
        assert resp.status_code == 200
        assert resp.json() == {"authenticated": False, "display_name": None}
        # None of these prove the refresh token itself is dead (401 from
        # the token endpoint is invalid_client -- wrong secret; 401 from
        # /me comes after a successful refresh; a bare 400 without an
        # invalid_grant body is ambiguous), so the tokens must survive.
        assert app.state.db.get_tokens() is not None


@pytest.mark.parametrize(
    "exc",
    [
        _status_error(500, TOKEN_URL),  # Spotify-side token outage
        _status_error(503, ME_URL),
        _status_error(429, ME_URL),  # rate limited, tokens may be fine
        _status_error(400, ME_URL),  # bad request, not an auth verdict
        httpx.ConnectError("no route", request=httpx.Request("GET", ME_URL)),
        SpotifyAPIError("Spotify current-user response did not include a valid id."),
    ],
)
def test_auth_status_keeps_authenticated_on_transient_failure(
    monkeypatch, tmp_path, exc
):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_current_user(monkeypatch, exc=exc)

        resp = client.get("/auth/status")
        assert resp.status_code == 200
        assert resp.json() == {"authenticated": True, "display_name": None}
        # Transient failure must never delete possibly-good tokens.
        assert app.state.db.get_tokens() is not None


def test_auth_status_display_name_falls_back_to_id(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_current_user(monkeypatch, result={"id": "user-1", "display_name": None})
        assert client.get("/auth/status").json() == {
            "authenticated": True,
            "display_name": "user-1",
        }

        stub_current_user(
            monkeypatch, result={"id": "user-1", "display_name": "Luis"}
        )
        assert client.get("/auth/status").json() == {
            "authenticated": True,
            "display_name": "Luis",
        }


def stub_pipeline(monkeypatch):
    """Stub the pipeline and the /organize/run credential pre-check.

    The pre-check calls get_current_user(); without this stub the run
    tests would attempt real network calls to Spotify.
    """
    calls = []

    async def fake_run_pipeline(request, job):
        calls.append((request, job))
        job.status = "completed"

    monkeypatch.setattr(app.state.organizer, "run_pipeline", fake_run_pipeline)
    stub_current_user(monkeypatch, result={"id": "user-1"})
    return calls


def test_run_starts_job_and_status_is_pollable(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)

        resp = client.post("/organize/run", json={"dry_run": True})
        assert resp.status_code == 200
        job_id = resp.json()["job_id"]
        assert resp.json()["dry_run"] is True
        # TestClient runs background tasks before returning.
        assert len(calls) == 1
        assert calls[0][0].dry_run is True

        status = client.get(f"/organize/jobs/{job_id}")
        assert status.status_code == 200
        assert status.json()["status"] == "completed"


def test_run_conflicts_with_active_job(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)
        app.state.jobs["running-1"] = JobStatus(
            job_id="running-1", status="classifying", dry_run=False
        )

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 409
        assert "running-1" in resp.json()["detail"]
        assert calls == []  # no second pipeline started
        assert list(app.state.jobs) == ["running-1"]


def test_run_allowed_after_previous_job_finished(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_pipeline(monkeypatch)
        for status in ("completed", "failed"):
            app.state.jobs[f"old-{status}"] = JobStatus(
                job_id=f"old-{status}", status=status, dry_run=False
            )

        assert client.post("/organize/run", json={}).status_code == 200


def test_stored_jobs_are_capped_evicting_oldest(monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.MAX_STORED_JOBS", 2)
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_pipeline(monkeypatch)
        for i in range(2):
            app.state.jobs[f"old-{i}"] = JobStatus(
                job_id=f"old-{i}", status="completed", dry_run=False
            )

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 200
        assert list(app.state.jobs) == ["old-1", resp.json()["job_id"]]
        assert client.get("/organize/jobs/old-0").status_code == 404


def test_unknown_job_is_404(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        resp = client.get("/organize/jobs/does-not-exist")
        assert resp.status_code == 404


@pytest.mark.parametrize(
    "payload",
    [
        {"min_tracks_per_playlist": 0},
        {"min_tracks_per_playlist": 51},
        {"cleanup_mode": "bogus"},
        {"dry_run": "not-a-bool"},
    ],
)
def test_run_rejects_invalid_request_body(monkeypatch, tmp_path, payload):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)

        resp = client.post("/organize/run", json=payload)
        assert resp.status_code == 422
        assert calls == []
        assert len(app.state.jobs) == 0


def test_clear_cache_reports_removed_entries(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        result = LanguageResult(language="pt", confidence=0.9, source="test")
        app.state.db.save_track_language("track-1", result)
        app.state.db.save_track_language("track-2", result)

        resp = client.delete("/cache")
        assert resp.status_code == 200
        assert resp.json() == {"removed_entries": 2}
        assert client.delete("/cache").json() == {"removed_entries": 0}


def _invalid_grant() -> httpx.HTTPStatusError:
    """Refresh token revoked/expired: Spotify's definitive verdict."""
    request = httpx.Request("POST", TOKEN_URL)
    response = httpx.Response(
        400,
        request=request,
        json={
            "error": "invalid_grant",
            "error_description": "Refresh token revoked",
        },
    )
    return httpx.HTTPStatusError("boom", request=request, response=response)


def test_auth_status_invalid_grant_deletes_dead_tokens(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_current_user(monkeypatch, exc=_invalid_grant())

        resp = client.get("/auth/status")
        assert resp.json() == {"authenticated": False, "display_name": None}
        # The dead tokens are gone, so later presence checks (and a
        # direct POST /organize/run) see "not authenticated" instead of
        # passing and failing as a cryptic job.
        assert app.state.db.get_tokens() is None

        calls = stub_pipeline(monkeypatch)
        resp = client.post("/organize/run", json={})
        assert resp.status_code == 401
        assert calls == []
        assert len(app.state.jobs) == 0


@pytest.mark.parametrize(
    "exc",
    [
        # 400 from the token endpoint without an invalid_grant verdict
        # (e.g. invalid_request) does not prove the refresh token died.
        _status_error(400, TOKEN_URL),
        # Non-JSON 400 body: no verdict to act on destructively.
        httpx.HTTPStatusError(
            "boom",
            request=httpx.Request("POST", TOKEN_URL),
            response=httpx.Response(
                400,
                request=httpx.Request("POST", TOKEN_URL),
                text="Bad Request",
            ),
        ),
    ],
)
def test_auth_status_ambiguous_400_keeps_tokens(monkeypatch, tmp_path, exc):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        stub_current_user(monkeypatch, exc=exc)

        assert client.get("/auth/status").json() == {
            "authenticated": False,
            "display_name": None,
        }
        assert app.state.db.get_tokens() is not None


def test_auth_status_invalid_grant_keeps_tokens_replaced_by_reconnect(
    monkeypatch, tmp_path
):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()

        async def reconnect_then_fail():
            # User reconnected while the status check was in flight:
            # the invalid_grant verdict is about the OLD refresh token.
            app.state.db.save_tokens(
                access_token="new-access",
                refresh_token="new-refresh",
                expires_in=3600,
            )
            raise _invalid_grant()

        monkeypatch.setattr(
            app.state.spotify, "get_current_user", reconnect_then_fail
        )

        assert client.get("/auth/status").json()["authenticated"] is False
        tokens = app.state.db.get_tokens()
        assert tokens is not None
        assert tokens["refresh_token"] == "new-refresh"


def test_run_with_dead_tokens_fails_fast_without_creating_job(
    monkeypatch, tmp_path
):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)
        stub_current_user(monkeypatch, exc=_invalid_grant())

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 401
        assert "/auth/login" in resp.json()["detail"]
        assert calls == []  # pipeline never started
        assert len(app.state.jobs) == 0  # no doomed job left behind
        assert app.state.db.get_tokens() is None  # dead tokens cleared


def test_run_still_401_after_refresh_fails_fast_but_keeps_tokens(
    monkeypatch, tmp_path
):
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)
        stub_current_user(monkeypatch, exc=_status_error(401, ME_URL))

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 401
        assert "/auth/login" in resp.json()["detail"]
        assert calls == []
        assert len(app.state.jobs) == 0
        # The refresh token just worked to produce the rejected access
        # token; deleting it would destroy good credentials.
        assert app.state.db.get_tokens() is not None


@pytest.mark.parametrize(
    "exc",
    [
        _status_error(503, ME_URL),
        _status_error(429, ME_URL),
        httpx.ConnectError("no route", request=httpx.Request("GET", ME_URL)),
    ],
)
def test_run_transient_precheck_failure_still_starts_job(
    monkeypatch, tmp_path, exc
):
    """A transient pre-check failure must not block the run: the
    pipeline's own retry budget may well outlast it, and blocking here
    would regress runs that previously succeeded."""
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)
        stub_current_user(monkeypatch, exc=exc)

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 200
        assert len(calls) == 1
        assert app.state.db.get_tokens() is not None


def test_run_without_tokens_is_401_without_precheck(monkeypatch, tmp_path):
    with make_client(monkeypatch, tmp_path) as client:
        calls = stub_pipeline(monkeypatch)
        prechecks = []

        async def counting_current_user():
            prechecks.append(1)
            return {"id": "user-1"}

        monkeypatch.setattr(
            app.state.spotify, "get_current_user", counting_current_user
        )

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 401
        assert "/auth/login" in resp.json()["detail"]
        assert prechecks == []  # presence check already settled it
        assert calls == []
        assert len(app.state.jobs) == 0


def test_run_conflict_is_reported_before_credential_precheck(
    monkeypatch, tmp_path
):
    """409 wins over the pre-check: no network call and no token
    deletion while another job is running on those credentials."""
    with make_client(monkeypatch, tmp_path) as client:
        save_tokens()
        calls = stub_pipeline(monkeypatch)
        stub_current_user(monkeypatch, exc=_invalid_grant())
        app.state.jobs["running-1"] = JobStatus(
            job_id="running-1", status="classifying", dry_run=False
        )

        resp = client.post("/organize/run", json={})
        assert resp.status_code == 409
        assert calls == []
        assert app.state.db.get_tokens() is not None
