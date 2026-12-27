from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path
import secrets
import time
import uuid

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, RedirectResponse
import httpx

from app.config import get_settings
from app.core.organizer import SpotifyOrganizer
from app.database.cache import CacheDB
from app.models.schemas import JobStatus, OrganizeRequest
from app.services.language_service import LanguageService
from app.services.lyrics_service import LyricsService
from app.services.spotify_service import SpotifyAuthError, SpotifyService

ACTIVE_JOB_STATUSES = {"queued", "ingesting", "classifying", "cleaning", "populating"}
MAX_STORED_JOBS = 50
# An OAuth state is only useful for the few minutes the user spends on
# Spotify's consent screen. Expire it after that and cap how many can be
# outstanding, so repeated /auth/login hits cannot grow memory without
# bound or leave a stale state valid forever.
OAUTH_STATE_TTL_SECONDS = 600
MAX_OAUTH_STATES = 50
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _prune_oauth_states(now: float | None = None) -> None:
    """Drop expired OAuth states (values are monotonic expiry times)."""
    if now is None:
        now = time.monotonic()
    expired = [s for s, expires_at in app.state.oauth_states.items() if expires_at <= now]
    for state in expired:
        del app.state.oauth_states[state]


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    db = CacheDB(settings.database_path)
    spotify = SpotifyService(settings, db)
    lyrics = LyricsService(settings)
    language = LanguageService(settings)

    app.state.db = db
    app.state.spotify = spotify
    app.state.organizer = SpotifyOrganizer(settings, db, spotify, lyrics, language)
    app.state.jobs: OrderedDict[str, JobStatus] = OrderedDict()
    # state -> monotonic expiry time, oldest first
    app.state.oauth_states: OrderedDict[str, float] = OrderedDict()
    yield
    await spotify.close()
    await lyrics.close()


app = FastAPI(
    title="Spotify Language Organizer API",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health", summary="Health check")
async def health():
    return {"status": "ok"}


def _credential_rejection(exc: httpx.HTTPStatusError) -> str | None:
    """Classify an HTTP failure from a credential check.

    Returns "delete" when the stored tokens are provably dead, "keep"
    when Spotify definitively rejected the credentials but the stored
    tokens may still be good, and None when the failure says nothing
    about the credentials (transient or not an auth verdict).

    Only a 400 invalid_grant from the token endpoint proves the refresh
    token itself is dead (revoked/expired), so only that deletes. A 401
    from the token endpoint is invalid_client (wrong client secret --
    the refresh token may be fine once the config is fixed), and a /me
    that stays 401 comes after _request already refreshed successfully,
    so the refresh token just proved itself. A bare 400 without an
    invalid_grant body is ambiguous. A 400 from the API itself is not
    an auth verdict, and 429/5xx are transient.
    """
    status = exc.response.status_code
    if status == 401:
        return "keep"
    if status == 400 and exc.request.url.host == "accounts.spotify.com":
        try:
            body = exc.response.json()
        except Exception:
            body = None
        if isinstance(body, dict) and body.get("error") == "invalid_grant":
            return "delete"
        return "keep"
    return None


@app.get("/auth/status", summary="Check Spotify authentication status")
async def auth_status():
    tokens = app.state.db.get_tokens()
    if not tokens:
        return {"authenticated": False, "display_name": None}

    try:
        user = await app.state.spotify.get_current_user()
        return {
            "authenticated": True,
            "display_name": user.get("display_name") or user.get("id"),
        }
    except httpx.HTTPStatusError as exc:
        # Definitive credential rejection must not look "connected":
        # the UI enables the Run buttons from this flag, so dead
        # credentials would otherwise only surface as a failed job.
        # Provably dead tokens are deleted so presence checks stop
        # passing them; the expected-refresh-token guard keeps a
        # reconnect that landed mid-check from losing fresh tokens.
        verdict = _credential_rejection(exc)
        if verdict is None:
            return {"authenticated": True, "display_name": None}
        if verdict == "delete":
            app.state.db.clear_tokens(
                expected_refresh_token=tokens["refresh_token"]
            )
        return {"authenticated": False, "display_name": None}
    except Exception:
        # Network errors, malformed payloads etc. do not disprove the
        # stored tokens; report connected without a display name.
        return {"authenticated": True, "display_name": None}


@app.get("/auth/login", summary="Redirect to Spotify OAuth login")
async def auth_login():
    now = time.monotonic()
    _prune_oauth_states(now)
    state = secrets.token_urlsafe(32)
    app.state.oauth_states[state] = now + OAUTH_STATE_TTL_SECONDS
    while len(app.state.oauth_states) > MAX_OAUTH_STATES:
        app.state.oauth_states.popitem(last=False)
    return RedirectResponse(url=app.state.spotify.get_authorize_url(state=state))


@app.get("/auth/callback", summary="Spotify OAuth callback")
async def auth_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    if error:
        raise HTTPException(status_code=400, detail=f"Authorization denied by Spotify: {error}")
    _prune_oauth_states()
    if not state or state not in app.state.oauth_states:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth 'state' parameter.")
    # Single-use: consume the state before exchanging, so reloading the
    # callback cannot replay it even if the exchange below fails.
    del app.state.oauth_states[state]

    if not code:
        raise HTTPException(status_code=400, detail="Missing authorization code.")

    try:
        await app.state.spotify.exchange_code(code)
    except httpx.HTTPStatusError as exc:
        # Authorization codes are single-use and short-lived, so Spotify
        # rejecting one (4xx) is a user-recoverable login failure, not a
        # server error; a 5xx from the token endpoint is upstream trouble.
        if exc.response.status_code < 500:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Spotify rejected the authorization code (it may have "
                    "expired or already been used). Open /auth/login to try again."
                ),
            ) from exc
        raise HTTPException(
            status_code=502,
            detail=(
                f"Spotify token endpoint returned HTTP {exc.response.status_code}. "
                "Open /auth/login to try again."
            ),
        ) from exc
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not reach Spotify to complete login. Open /auth/login to try again.",
        ) from exc
    except SpotifyAuthError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Spotify login failed: {exc} Open /auth/login to try again.",
        ) from exc
    return RedirectResponse(url="/?auth=success")


@app.post("/organize/run", response_model=JobStatus, summary="Start organization pipeline in background")
async def run_organizer(request: OrganizeRequest, background_tasks: BackgroundTasks):
    tokens = app.state.db.get_tokens()
    if not tokens:
        raise HTTPException(
            status_code=401,
            detail="Not authenticated. Open /auth/login in your browser first.",
        )

    for existing in app.state.jobs.values():
        if existing.status in ACTIVE_JOB_STATUSES:
            raise HTTPException(
                status_code=409,
                detail=f"Another job is already running ({existing.job_id}).",
            )

    # Presence is not validity: dead tokens used to pass the check above
    # and only surface as a failed job. Verify the credentials now so a
    # definitive rejection fails fast with a reconnect message and no
    # doomed job. This runs after the 409 check so a running job's
    # credentials are never deleted under it. Transient failures do not
    # block the run -- the pipeline's own retry budget may outlast them.
    try:
        await app.state.spotify.get_current_user()
    except httpx.HTTPStatusError as exc:
        verdict = _credential_rejection(exc)
        if verdict is not None:
            if verdict == "delete":
                app.state.db.clear_tokens(
                    expected_refresh_token=tokens["refresh_token"]
                )
            raise HTTPException(
                status_code=401,
                detail=(
                    "Spotify rejected the stored credentials (they may "
                    "have been revoked). Open /auth/login in your browser "
                    "to reconnect."
                ),
            ) from exc
    except Exception:
        # Network errors, malformed payloads etc. do not disprove the
        # stored tokens; let the pipeline's retries handle them.
        pass

    job_id = str(uuid.uuid4())
    job = JobStatus(job_id=job_id, status="queued", dry_run=request.dry_run)
    app.state.jobs[job_id] = job

    while len(app.state.jobs) > MAX_STORED_JOBS:
        app.state.jobs.popitem(last=False)

    background_tasks.add_task(app.state.organizer.run_pipeline, request, job)
    return job


@app.get("/organize/jobs/{job_id}", response_model=JobStatus, summary="Get job progress and statistics")
async def get_job_status(job_id: str):
    job = app.state.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job


@app.delete("/cache", summary="Clear local track language cache")
async def clear_cache():
    removed = app.state.db.clear_language_cache()
    return {"removed_entries": removed}
