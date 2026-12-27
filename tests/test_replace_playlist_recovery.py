"""Recovery inside replace_playlist_items when a write's outcome is
ambiguous.

replace = PUT first 100 + POST appends for the rest. Since the
idempotency-aware retry change, an append that gets 5xx / a lost
connection fails immediately (replaying it blindly could duplicate
tracks), and a malformed 2xx body raises SpotifyAPIError even when
Spotify applied the write. Either way the whole job failed and the
playlist sat partial (or actually complete) until the next run.

The fix verifies instead of guessing: on an ambiguous failure
(5xx, transport error, malformed 2xx, or 429 with the retry budget
exhausted -- earlier chunks may already have landed) it reads the
playlist's current URIs back and then

- succeeds without writing if the contents already match exactly
  (the write landed, only the response was lost/malformed);
- appends only the missing suffix if the current contents are a
  prefix of the desired ones (a chunk did not land) -- never
  re-appending tracks that are already there;
- redoes the full replace if the contents diverged (e.g. the PUT
  itself never landed and old tracks remain).

Verification is bounded (2 rounds); a failed read-back surfaces the
original write error instead of appending blind, and a 4xx (write
provably rejected) is not recovered at all. The happy path performs
no read-back.

All Spotify interaction is mocked with a stateful httpx.MockTransport
fake; no real network calls.
"""

import json

import httpx
import pytest

from app.config import Settings
from app.database.cache import CacheDB
from app.services.spotify_service import SpotifyService


def _uris(n, start=0):
    return [f"spotify:track:{i}" for i in range(start, start + n)]


class FakePlaylistServer:
    """Stateful Spotify fake for one playlist.

    ``put_failures`` / ``append_failures`` are queues consumed one per
    PUT/POST: each entry is (failure, applied) where failure is an int
    HTTP status, "malformed" (2xx with a non-JSON body) or an
    exception instance to raise, and applied says whether the write
    lands server-side before the failure is reported. ``get_failure``
    makes every read-back fail the same way.
    """

    def __init__(self, items=None):
        self.items = list(items or [])
        self.calls = []  # (method, [uris in body or None])
        self.put_failures = []
        self.append_failures = []
        self.get_failure = None

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)

    def bodies(self, method):
        return [body for m, body in self.calls if m == method]

    def handler(self, request):
        method = request.method
        if method == "GET":
            self.calls.append((method, None))
            if self.get_failure is not None:
                return self._failure_response(request, self.get_failure)
            params = dict(request.url.params)
            offset = int(params.get("offset", 0))
            limit = int(params.get("limit", 100))
            page = self.items[offset : offset + limit]
            next_url = None
            if offset + limit < len(self.items):
                next_url = (
                    "https://api.spotify.com/v1/playlists/pl1/items"
                    f"?limit={limit}&offset={offset + limit}"
                )
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"track": None if uri is None else {"uri": uri}}
                        for uri in page
                    ],
                    "next": next_url,
                },
            )

        body_uris = json.loads(request.content)["uris"]
        self.calls.append((method, list(body_uris)))
        failures = self.put_failures if method == "PUT" else self.append_failures
        failure = failures.pop(0) if failures else None
        if failure is None or failure[1]:
            if method == "PUT":
                self.items = list(body_uris)
            else:
                self.items.extend(body_uris)
        if failure is not None:
            return self._failure_response(request, failure[0])
        return httpx.Response(201, json={"snapshot_id": "snap"})

    @staticmethod
    def _failure_response(request, failure):
        if isinstance(failure, BaseException):
            raise failure
        if failure == "malformed":
            # 2xx whose body is not JSON (e.g. a CDN challenge page):
            # the write may well have been applied.
            return httpx.Response(
                200, content=b"<html>challenge</html>",
                headers={"Content-Type": "text/html"},
            )
        headers = {"Retry-After": "0"} if failure == 429 else {}
        return httpx.Response(failure, json={"error": "boom"}, headers=headers)


def _make_service(tmp_path, server, monkeypatch):
    async def no_sleep(delay):
        pass

    monkeypatch.setattr("asyncio.sleep", no_sleep)
    db = CacheDB(str(tmp_path / "sp.db"))
    db.save_tokens("ok_token", "ref", 3600)
    settings = Settings(spotify_client_id="id", spotify_client_secret="secret")
    client = httpx.AsyncClient(transport=httpx.MockTransport(server.handler))
    return SpotifyService(settings, db, client=client), client


# --- Append ambiguity: verify, then complete only what is missing ---


@pytest.mark.asyncio
async def test_append_5xx_applied_completes_without_duplicating(
    tmp_path, monkeypatch
):
    """Append landed but returned 502: read-back shows the exact
    desired contents, so the replace succeeds with no second append."""
    server = FakePlaylistServer()
    server.append_failures = [(502, True)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(150)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("POST") == 1
    assert server.count("GET") == 2  # 150 items read back in 2 pages
    await client.aclose()


@pytest.mark.asyncio
async def test_append_5xx_not_applied_appends_only_missing_suffix(
    tmp_path, monkeypatch
):
    server = FakePlaylistServer()
    server.append_failures = [(502, False)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(150)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    # The recovery append carries exactly the missing suffix, and the
    # PUT is not redone.
    assert server.bodies("POST") == [_uris(50, 100), _uris(50, 100)]
    assert server.count("PUT") == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_second_chunk_failure_appends_only_last_chunk(
    tmp_path, monkeypatch
):
    """250 tracks: first append lands, second gets 502 without
    landing. Recovery appends only the final 50, not the 100 already
    present."""
    server = FakePlaylistServer()
    # None = this append succeeds; the next one 502s without landing.
    server.append_failures = [None, (502, False)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(250)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.bodies("POST") == [
        _uris(100, 100),
        _uris(50, 200),
        _uris(50, 200),
    ]
    await client.aclose()


@pytest.mark.asyncio
async def test_malformed_append_response_applied_is_verified(
    tmp_path, monkeypatch
):
    server = FakePlaylistServer()
    server.append_failures = [("malformed", True)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(120)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("POST") == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_append_timeout_not_applied_recovers_suffix(
    tmp_path, monkeypatch
):
    server = FakePlaylistServer()
    request = httpx.Request(
        "POST", "https://api.spotify.com/v1/playlists/pl1/items"
    )
    server.append_failures = [
        (httpx.ReadTimeout("response lost", request=request), False)
    ]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(130)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.bodies("POST") == [_uris(30, 100), _uris(30, 100)]
    await client.aclose()


@pytest.mark.asyncio
async def test_recovery_append_failing_again_is_reverified(
    tmp_path, monkeypatch
):
    """First append 502s without landing; the recovery append lands
    but also 502s. A second verification sees the exact contents and
    succeeds instead of appending a third time."""
    server = FakePlaylistServer()
    server.append_failures = [(502, False), (502, True)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(150)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("POST") == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_append_429_budget_exhausted_recovers_suffix(
    tmp_path, monkeypatch
):
    """429 is retried inside _request (rejected before applying), but
    once the budget is exhausted earlier chunks have landed and the
    playlist is partial. Verification + suffix append completes it."""
    server = FakePlaylistServer()
    server.append_failures = [(429, False)] * 5
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(150)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("POST") == 6  # 5 rate-limited + 1 recovery
    assert server.bodies("POST")[-1] == _uris(50, 100)
    await client.aclose()


# --- PUT ambiguity (<=100 tracks, emptying, old contents) ---


@pytest.mark.asyncio
async def test_malformed_put_applied_is_verified_success(
    tmp_path, monkeypatch
):
    server = FakePlaylistServer(items=["spotify:track:old"])
    server.put_failures = [("malformed", True)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(50)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("PUT") == 1  # verified, not rewritten
    await client.aclose()


@pytest.mark.asyncio
async def test_malformed_put_not_applied_redoes_replace(
    tmp_path, monkeypatch
):
    """PUT never landed and old tracks remain: contents are not a
    prefix of the desired ones, so recovery redoes the full replace
    instead of appending on top of the old contents."""
    server = FakePlaylistServer(items=["spotify:track:old"])
    server.put_failures = [("malformed", False)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(50)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("PUT") == 2
    assert server.count("POST") == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_emptying_playlist_malformed_put_applied_is_verified(
    tmp_path, monkeypatch
):
    server = FakePlaylistServer(items=_uris(10))
    server.put_failures = [("malformed", True)]
    service, client = _make_service(tmp_path, server, monkeypatch)

    await service.replace_playlist_items("pl1", [])

    assert server.items == []
    assert server.count("PUT") == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_removed_track_in_readback_triggers_full_replace(
    tmp_path, monkeypatch
):
    """A null track in the read-back (removed/local entry) can never
    match the desired URIs; recovery redoes the replace rather than
    crashing on the null or treating it as a match."""
    server = FakePlaylistServer(items=[None, "spotify:track:old"])
    server.put_failures = [("malformed", False)]
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(3)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("PUT") == 2
    await client.aclose()


# --- Limits: no blind writes, bounded rounds, happy path untouched ---


@pytest.mark.asyncio
async def test_readback_failure_surfaces_original_without_blind_append(
    tmp_path, monkeypatch
):
    """If the verification read itself is malformed, the original
    append error propagates and nothing else is written."""
    server = FakePlaylistServer()
    server.append_failures = [(502, False)]
    server.get_failure = "malformed"
    service, client = _make_service(tmp_path, server, monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.replace_playlist_items("pl1", _uris(150))

    assert excinfo.value.response.status_code == 502
    assert server.count("POST") == 1
    assert server.items == _uris(100)
    await client.aclose()


@pytest.mark.asyncio
async def test_client_error_append_is_not_recovered(tmp_path, monkeypatch):
    """403 proves the append was rejected; there is nothing ambiguous
    to verify, so no read-back happens."""
    server = FakePlaylistServer()
    server.append_failures = [(403, False)]
    service, client = _make_service(tmp_path, server, monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.replace_playlist_items("pl1", _uris(150))

    assert excinfo.value.response.status_code == 403
    assert server.count("GET") == 0
    assert server.count("POST") == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_recovery_is_bounded_when_append_keeps_failing(
    tmp_path, monkeypatch
):
    """Append never lands: initial attempt + 2 verification rounds,
    then the last error surfaces instead of looping forever."""
    server = FakePlaylistServer()
    server.append_failures = [(502, False)] * 10
    service, client = _make_service(tmp_path, server, monkeypatch)

    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service.replace_playlist_items("pl1", _uris(150))

    assert excinfo.value.response.status_code == 502
    assert server.count("POST") == 3
    assert server.count("GET") == 2
    assert server.items == _uris(100)
    await client.aclose()


@pytest.mark.asyncio
async def test_happy_path_replace_does_no_readback(tmp_path, monkeypatch):
    server = FakePlaylistServer()
    service, client = _make_service(tmp_path, server, monkeypatch)
    desired = _uris(150)

    await service.replace_playlist_items("pl1", desired)

    assert server.items == desired
    assert server.count("GET") == 0
    await client.aclose()
