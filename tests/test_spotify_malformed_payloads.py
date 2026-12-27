"""Malformed Spotify API payloads must fail with a typed, clear error.

A 200 response with a non-JSON body, a JSON value of the wrong type, a
paging object without a proper ``items`` list, or wrongly-typed fields
must not leak ``JSONDecodeError``/``KeyError``/``TypeError``/
``AttributeError`` (or a pydantic ``ValidationError``), must not return
partial pagination results as if they were complete, and must not loop.

All Spotify interaction is mocked with httpx.MockTransport; no real
network calls.
"""

import copy

import httpx
import pytest

from app.config import Settings
from app.database.cache import CacheDB
from app.services.spotify_service import SpotifyAPIError, SpotifyService


def make_service(tmp_path, handler):
    db = CacheDB(str(tmp_path / "api.db"))
    db.save_tokens("ok_token", "ref_token", 3600)
    settings = Settings(spotify_client_id="cid", spotify_client_secret="csec")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyService(settings, db, client=client), db, client


def valid_track():
    return {
        "id": "t1",
        "uri": "spotify:track:t1",
        "name": "Song",
        "is_local": False,
        "artists": [{"name": "Artist"}],
        "album": {"name": "Album"},
        "external_ids": {"isrc": "BR1234567890"},
        "duration_ms": 200_000,
    }


def liked_page(items, next_url=None):
    return {"items": items, "next": next_url}


# --- _request: body decoding and top-level type ---


@pytest.mark.parametrize(
    "response_kwargs",
    [
        # 200 with a non-JSON body (e.g. a CDN challenge page).
        {"content": b"<html>challenge</html>", "headers": {"Content-Type": "text/html"}},
        {"json": ["not", "an", "object"]},
        {"json": "not an object"},
        {"json": 42},
        {"json": True},
        {"json": None},
    ],
)
async def test_request_rejects_non_object_200_payload(tmp_path, response_kwargs):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, **response_kwargs)

    service, db, client = make_service(tmp_path, handler)
    before = db.get_tokens()

    with pytest.raises(SpotifyAPIError):
        await service.get_current_user()

    # Exactly one attempt (a malformed 200 is not retried) and the stored
    # tokens are untouched.
    assert len(calls) == 1
    assert db.get_tokens() == before
    await client.aclose()


async def test_mutation_with_non_json_200_is_not_retried(tmp_path):
    """A write that Spotify may already have applied must not be replayed
    just because its response body is unreadable."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(201, content=b"not json")

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.add_playlist_items("pl1", ["spotify:track:t1"])

    assert len(calls) == 1
    await client.aclose()


async def test_error_status_still_raises_http_status_error(tmp_path):
    """Non-2xx handling is unchanged: raise_for_status wins over body
    parsing, even when the error body is not JSON."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"not json")

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(httpx.HTTPStatusError):
        await service.get_current_user()
    await client.aclose()


@pytest.mark.parametrize(
    "payload",
    [{}, {"id": None}, {"id": ""}, {"id": 123}, {"display_name": "Luis"}],
)
async def test_current_user_requires_valid_id(tmp_path, payload):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_current_user()
    await client.aclose()


async def test_current_user_empty_body_is_malformed(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_current_user()
    await client.aclose()


@pytest.mark.parametrize("payload", [{}, {"id": None}, {"id": ""}, {"id": 123}])
async def test_create_playlist_requires_valid_id(tmp_path, payload):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json=payload)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.create_playlist("Songs - Portuguese")
    await client.aclose()


# --- get_liked_tracks: paging structure ---


@pytest.mark.parametrize(
    "response_kwargs",
    [
        {},  # empty 200 body: not a paging object
        {"json": {}},  # items missing
        {"json": {"items": None, "next": None}},
        {"json": {"items": {"track": {}}, "next": None}},
        {"json": {"items": "track", "next": None}},
        {"json": liked_page(["not-an-object"])},
        {"json": liked_page([["not-an-object"]])},
        {"json": liked_page([42])},
        {"json": liked_page([{"track": "not-an-object"}])},
        {"json": liked_page([{"track": ["not-an-object"]}])},
        {"json": liked_page([], next_url=42)},
        {"json": liked_page([], next_url={"href": "x"})},
        {"json": liked_page([], next_url=["https://example.invalid/next"])},
        {"json": liked_page([], next_url="   ")},
    ],
)
async def test_liked_tracks_rejects_malformed_page(tmp_path, response_kwargs):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **response_kwargs)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_liked_tracks()
    await client.aclose()


async def test_liked_tracks_malformed_second_page_returns_no_partial(tmp_path):
    """Page 1 is fine, page 2 is garbage: the caller must get an error,
    not page 1 alone masquerading as the complete library (the pipeline
    would rebuild playlists from the truncated list)."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json=liked_page(
                    [{"track": valid_track()}],
                    next_url="https://api.spotify.com/v1/me/tracks?offset=50",
                ),
            )
        return httpx.Response(200, json={"items": None, "next": None})

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_liked_tracks()
    assert len(calls) == 2
    await client.aclose()


async def test_liked_tracks_empty_second_page_returns_no_partial(tmp_path):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json=liked_page(
                    [{"track": valid_track()}],
                    next_url="https://api.spotify.com/v1/me/tracks?offset=50",
                ),
            )
        return httpx.Response(200)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_liked_tracks()
    assert len(calls) == 2
    await client.aclose()


# --- get_liked_tracks: wrongly-typed track fields ---


def _mutate(**changes):
    def apply(track):
        track.update(changes)

    return apply


def _drop(field):
    def apply(track):
        track.pop(field, None)

    return apply


MALFORMED_TRACK_MUTATIONS = [
    _mutate(id=123),
    _mutate(id=["t1"]),
    _mutate(uri=123),
    _mutate(uri=["spotify:track:t1"]),
    _drop("name"),
    _mutate(name=None),
    _mutate(name=123),
    _mutate(is_local="false"),
    _mutate(artists="Artist"),
    _mutate(artists={"name": "Artist"}),
    _mutate(artists=["Artist"]),
    _mutate(artists=[None]),
    _mutate(artists=[{"name": 123}]),
    _mutate(album="Album"),
    _mutate(album=[{"name": "Album"}]),
    _mutate(album={"name": 123}),
    _mutate(external_ids="BR1234567890"),
    _mutate(external_ids={"isrc": 123}),
    _mutate(duration_ms="200000"),
    _mutate(duration_ms=True),
    _mutate(duration_ms=-1),
    _mutate(duration_ms=200_000.5),
    _mutate(duration_ms=[200_000]),
]


@pytest.mark.parametrize("mutate", MALFORMED_TRACK_MUTATIONS)
async def test_liked_tracks_rejects_wrongly_typed_track_field(tmp_path, mutate):
    track = valid_track()
    mutate(track)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=liked_page([{"track": track}]))

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_liked_tracks()
    await client.aclose()


async def test_liked_tracks_keeps_tolerating_unavailable_entries(tmp_path):
    """Already-handled shapes stay handled: removed/local/non-track
    entries are skipped and missing optional metadata gets defaults."""
    local = valid_track()
    local.update(id="local", uri="spotify:local:x", is_local=True)
    episode = valid_track()
    episode.update(id="ep", uri="spotify:episode:ep")
    no_id = valid_track()
    no_id.pop("id")
    bare = valid_track()
    bare.update(id="t2", uri="spotify:track:t2")
    for field in ("artists", "album", "external_ids", "duration_ms", "is_local"):
        bare.pop(field)

    items = [
        None,
        {},
        {"track": None},
        {"track": local},
        {"track": episode},
        {"track": no_id},
        {"track": valid_track()},
        {"track": bare},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=liked_page(items))

    service, _db, client = make_service(tmp_path, handler)

    tracks = await service.get_liked_tracks()
    assert [t.id for t in tracks] == ["t1", "t2"]
    assert tracks[0].primary_artist == "Artist"
    assert tracks[0].isrc == "BR1234567890"
    assert tracks[1].primary_artist == "Unknown"
    assert tracks[1].album_name == ""
    assert tracks[1].isrc is None
    assert tracks[1].duration_ms == 0
    await client.aclose()


async def test_liked_tracks_accepts_integral_float_duration(tmp_path):
    track = valid_track()
    track["duration_ms"] = 200_000.0

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=liked_page([{"track": track}]))

    service, _db, client = make_service(tmp_path, handler)

    tracks = await service.get_liked_tracks()
    assert tracks[0].duration_ms == 200_000
    await client.aclose()


# --- get_user_playlists ---


def valid_playlist():
    return {
        "id": "pl1",
        "uri": "spotify:playlist:pl1",
        "name": "Songs - Portuguese",
        "owner": {"id": "me"},
    }


@pytest.mark.parametrize(
    "response_kwargs",
    [
        {},  # empty 200 body
        {"json": {}},  # items missing
        {"json": {"items": None, "next": None}},
        {"json": {"items": {"id": "pl1"}, "next": None}},
        {"json": {"items": "pl1", "next": None}},
        {"json": liked_page(["not-an-object"])},
        {"json": liked_page([["not-an-object"]])},
        {"json": liked_page([42])},
        {"json": liked_page([], next_url=42)},
    ],
)
async def test_user_playlists_rejects_malformed_page(tmp_path, response_kwargs):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, **response_kwargs)

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_user_playlists()
    await client.aclose()


MALFORMED_PLAYLIST_MUTATIONS = [
    _mutate(id=123),
    _mutate(uri=123),
    _mutate(name=123),
    _mutate(owner="me"),
    _mutate(owner=[{"id": "me"}]),
    _mutate(owner={"id": 123}),
]


@pytest.mark.parametrize("mutate", MALFORMED_PLAYLIST_MUTATIONS)
async def test_user_playlists_rejects_wrongly_typed_field(tmp_path, mutate):
    playlist = valid_playlist()
    mutate(playlist)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=liked_page([playlist]))

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_user_playlists()
    await client.aclose()


async def test_user_playlists_malformed_second_page_returns_no_partial(tmp_path):
    """Same partial-result guard as liked tracks: the cleaner deletes /
    replaces playlists based on this list, so a truncated list must
    never look complete."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json=liked_page(
                    [valid_playlist()],
                    next_url="https://api.spotify.com/v1/me/playlists?offset=50",
                ),
            )
        return httpx.Response(200, content=b"not json")

    service, _db, client = make_service(tmp_path, handler)

    with pytest.raises(SpotifyAPIError):
        await service.get_user_playlists()
    assert len(calls) == 2
    await client.aclose()


async def test_user_playlists_keeps_tolerating_empty_entries(tmp_path):
    sparse = {"id": "pl2"}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=liked_page([None, {}, valid_playlist(), sparse])
        )

    service, _db, client = make_service(tmp_path, handler)

    playlists = await service.get_user_playlists()
    assert [pl["id"] for pl in playlists] == ["pl1", "pl2"]
    await client.aclose()


async def test_pagination_cycle_is_typed_api_error(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=liked_page(
                [], next_url="https://api.spotify.com/v1/me/playlists?limit=50"
            ),
        )

    service, _db, client = make_service(tmp_path, handler)

    # SpotifyAPIError subclasses RuntimeError, so existing callers/tests
    # expecting RuntimeError for the cycle keep working.
    with pytest.raises(SpotifyAPIError):
        await service.get_user_playlists()
    await client.aclose()


async def test_valid_multipage_results_are_aggregated(tmp_path):
    track2 = copy.deepcopy(valid_track())
    track2.update(id="t2", uri="spotify:track:t2")
    pages = {
        "/v1/me/tracks": [
            liked_page(
                [{"track": valid_track()}],
                next_url="https://api.spotify.com/v1/me/tracks?offset=50",
            ),
            liked_page([{"track": track2}]),
        ],
        "/v1/me/playlists": [
            liked_page(
                [valid_playlist()],
                next_url="https://api.spotify.com/v1/me/playlists?offset=50",
            ),
            liked_page([{"id": "pl2", "name": "Other", "owner": {"id": "me"}}]),
        ],
    }
    seen = {path: 0 for path in pages}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page = pages[path][seen[path]]
        seen[path] += 1
        return httpx.Response(200, json=page)

    service, _db, client = make_service(tmp_path, handler)

    assert [t.id for t in await service.get_liked_tracks()] == ["t1", "t2"]
    assert [pl["id"] for pl in await service.get_user_playlists()] == ["pl1", "pl2"]
    await client.aclose()
