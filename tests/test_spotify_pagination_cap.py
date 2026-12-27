"""Pagination must terminate even when every ``next`` URL is new.

The cycle guard only catches an exact repeat of a ``next`` URL. A buggy
provider/proxy that keeps minting fresh ``next`` links (e.g. an offset
that increments forever) would loop forever, accumulating items in
memory and burning API quota, and never reach the pipeline. A page cap
bounds that worst case: exceeding it raises SpotifyAPIError instead of
returning partial results as if they were complete (the pipeline
rebuilds playlists from exactly these lists).

The default cap must stay far above any legitimate library: both
endpoints page 50 items at a time, so 2000 pages cover 100,000 liked
tracks/playlists. It is configurable via
``Settings.spotify_max_pagination_pages`` for anyone beyond that.

All Spotify interaction is mocked with httpx.MockTransport; no real
network calls. Handlers that simulate an endless ``next`` chain stop on
their own after a bounded number of calls so that, against code without
the cap, these tests fail cleanly instead of hanging the suite.
"""

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.database.cache import CacheDB
from app.services.spotify_service import SpotifyAPIError, SpotifyService

# Safety valve for the endless-next handlers: far above every cap used
# below, so capped code never reaches it, but uncapped code terminates
# (returning results) instead of looping forever.
_HANDLER_SAFETY_LIMIT = 50


def make_service(tmp_path, handler, **settings_overrides):
    db = CacheDB(str(tmp_path / "api.db"))
    db.save_tokens("ok_token", "ref_token", 3600)
    settings = Settings(
        spotify_client_id="cid",
        spotify_client_secret="csec",
        **settings_overrides,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyService(settings, db, client=client), client


def endless_next_handler(calls, *, path):
    """Every page points at a brand-new ``next`` URL (offset grows), so
    the exact-cycle guard never fires."""

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        offset = len(calls) * 50
        next_url = (
            None
            if len(calls) >= _HANDLER_SAFETY_LIMIT
            else f"https://api.spotify.com/v1{path}?limit=50&offset={offset}"
        )
        return httpx.Response(200, json={"items": [], "next": next_url})

    return handler


@pytest.mark.parametrize(
    ("method_name", "path"),
    [
        ("get_liked_tracks", "/me/tracks"),
        ("get_user_playlists", "/me/playlists"),
    ],
)
async def test_always_new_next_hits_page_cap(tmp_path, method_name, path):
    calls = []
    service, client = make_service(
        tmp_path,
        endless_next_handler(calls, path=path),
        spotify_max_pagination_pages=5,
    )

    with pytest.raises(SpotifyAPIError, match="exceeded the limit of 5 pages"):
        await getattr(service, method_name)()

    # Stops at the cap: no page beyond it is fetched, and the partial
    # accumulation is discarded via the exception, never returned.
    assert len(calls) == 5
    await client.aclose()


async def test_exactly_at_cap_with_final_page_succeeds(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        page = len(calls)
        next_url = (
            None
            if page == 3
            else f"https://api.spotify.com/v1/me/playlists?limit=50&offset={page * 50}"
        )
        return httpx.Response(
            200,
            json={"items": [{"id": f"pl{page}"}], "next": next_url},
        )

    service, client = make_service(
        tmp_path, handler, spotify_max_pagination_pages=3
    )

    playlists = await service.get_user_playlists()
    assert [pl["id"] for pl in playlists] == ["pl1", "pl2", "pl3"]
    assert len(calls) == 3
    await client.aclose()


async def test_one_page_beyond_cap_raises_without_fetching_it(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        page = len(calls)
        # Four pages total: only the fourth ends the chain, one beyond
        # the cap of three.
        next_url = (
            None
            if page == 4
            else f"https://api.spotify.com/v1/me/playlists?limit=50&offset={page * 50}"
        )
        return httpx.Response(
            200,
            json={"items": [{"id": f"pl{page}"}], "next": next_url},
        )

    service, client = make_service(
        tmp_path, handler, spotify_max_pagination_pages=3
    )

    with pytest.raises(SpotifyAPIError, match="exceeded the limit of 3 pages"):
        await service.get_user_playlists()

    # The fourth page is never requested.
    assert len(calls) == 3
    await client.aclose()


async def test_large_legitimate_library_under_default_cap(tmp_path):
    # 250 pages x 50 = 12,500 liked tracks: a big real library must be
    # nowhere near the default cap.
    total_pages = 250
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        page = len(calls)
        next_url = (
            None
            if page == total_pages
            else f"https://api.spotify.com/v1/me/tracks?limit=50&offset={page * 50}"
        )
        return httpx.Response(200, json={"items": [], "next": next_url})

    service, client = make_service(tmp_path, handler)

    assert await service.get_liked_tracks() == []
    assert len(calls) == total_pages
    await client.aclose()


def test_default_cap_covers_a_huge_library():
    # Pin the documented default: 2000 pages at the page size both
    # endpoints request (50) = 100,000 items. Lowering this silently
    # would break large legitimate libraries; raising it weakens the
    # bound on an endless-next loop. Either change should be deliberate.
    settings = Settings(spotify_client_id="cid", spotify_client_secret="csec")
    assert settings.spotify_max_pagination_pages == 2000
    assert settings.spotify_max_pagination_pages * 50 == 100_000


@pytest.mark.parametrize("bad_cap", [0, -1])
def test_non_positive_cap_is_rejected_at_settings(bad_cap):
    # A cap of zero/negative would make every pagination fail (or, if
    # treated as "no cap", silently disable the guard). Reject it where
    # it is configured instead of at first API call.
    with pytest.raises(ValidationError) as excinfo:
        Settings(
            spotify_client_id="cid",
            spotify_client_secret="csec",
            spotify_max_pagination_pages=bad_cap,
        )
    # Rejected by the field's own constraint, not as an unknown setting.
    (error,) = excinfo.value.errors()
    assert error["loc"] == ("spotify_max_pagination_pages",)
    assert error["type"] == "greater_than"
