"""Recovery when a playlist write may have been applied by Spotify but
its response was lost/malformed.

Before this, a malformed create-playlist response (playlist created
server-side, no valid id returned) failed the whole job and left an
empty orphan playlist behind; duplicates from retried creates were only
cleaned up on the *next* run by the cleaner. The pipeline now tries to
adopt the orphaned playlist in the same run (owned by the user, same
normalized name, not already in use) and populates it with
replace_playlist_items, so its contents are exact even if the orphan
somehow already held tracks.
"""

import httpx
import pytest

from app.config import Settings
from app.core.cleaner import PlaylistCleaner
from app.core.organizer import SpotifyOrganizer
from app.database.cache import CacheDB
from app.models.schemas import CleanupMode, JobStatus, LanguageResult, OrganizeRequest, TrackInfo
from app.services.lyrics_service import LyricsLookupResult
from app.services.spotify_service import SpotifyAPIError

PT_URIS = ["spotify:track:1"]


def _pl(pid, name="Songs - Portuguese", owner="me"):
    return {
        "id": pid,
        "uri": f"spotify:playlist:{pid}",
        "name": name,
        "owner": {"id": owner},
    }


def _http_error(status):
    request = httpx.Request("POST", "https://api.spotify.com/v1/me/playlists")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError(f"HTTP {status}", request=request, response=response)


class FakeSpotify:
    """Stateful fake: create_playlist can append orphan(s) to the
    playlist list and then raise, simulating a write Spotify applied
    but whose response never yielded a usable id."""

    def __init__(self, playlists=None):
        self.playlists = list(playlists or [])
        self.create_calls = 0
        self.list_calls = 0
        self.deleted_uris = []
        self.replaced = []
        self.added = []
        # Scenario knobs
        self.orphans_on_create = []  # playlists appended before raising
        self.create_error = None
        self.add_error = None
        self.fail_listing_after_first = False

    async def get_current_user(self):
        return {"id": "me"}

    async def get_liked_tracks(self):
        return [
            TrackInfo(
                id="1",
                uri="spotify:track:1",
                name="Song PT",
                primary_artist="Djavan",
                isrc="BR001",
            )
        ]

    async def get_user_playlists(self):
        self.list_calls += 1
        if self.fail_listing_after_first and self.list_calls > 1:
            raise SpotifyAPIError("playlists response was malformed")
        return list(self.playlists)

    async def delete_playlists(self, uris):
        self.deleted_uris.extend(uris)
        self.playlists = [p for p in self.playlists if p["uri"] not in uris]

    async def replace_playlist_items(self, playlist_id, uris):
        self.replaced.append((playlist_id, list(uris)))

    async def create_playlist(self, name, description="", public=False):
        self.create_calls += 1
        self.playlists.extend(self.orphans_on_create)
        if self.create_error is not None:
            raise self.create_error
        created = _pl("created_1", name=name)
        self.playlists.append(created)
        return created

    async def add_playlist_items(self, playlist_id, uris):
        self.added.append((playlist_id, list(uris)))
        if self.add_error is not None:
            raise self.add_error


class FakeLyrics:
    async def fetch_lyrics(self, track):
        return LyricsLookupResult(lyrics="letra em portugues")


class FakeLanguage:
    def classify(self, lookup, isrc=None):
        return LanguageResult(language="pt", confidence=0.95, source="lyrics_nlp")

    def classify_from_metadata(self, track):
        return None

    def title_conflicts_with_language(self, title, expected_lang):
        return False


async def _run(tmp_path, spotify):
    settings = Settings(spotify_client_id="id", spotify_client_secret="sec")
    db = CacheDB(str(tmp_path / "org.db"))
    organizer = SpotifyOrganizer(settings, db, spotify, FakeLyrics(), FakeLanguage())
    job = JobStatus(job_id="j1", status="queued", dry_run=False)
    await organizer.run_pipeline(
        OrganizeRequest(cleanup_mode=CleanupMode.REPLACE_TRACKS, min_tracks_per_playlist=1),
        job,
    )
    return job


@pytest.mark.asyncio
async def test_malformed_create_response_adopts_orphan_same_run(tmp_path):
    spotify = FakeSpotify()
    spotify.orphans_on_create = [_pl("orphan_1")]
    spotify.create_error = SpotifyAPIError(
        "Spotify create-playlist response did not include a valid id."
    )

    job = await _run(tmp_path, spotify)

    assert job.status == "completed", job.error
    # Exactly one create attempt: recovery must not create a duplicate.
    assert spotify.create_calls == 1
    # Adopted orphan gets exact contents via replace (not append).
    assert spotify.replaced == [("orphan_1", PT_URIS)]
    assert spotify.added == []
    assert [p["id"] for p in spotify.playlists] == ["orphan_1"]


@pytest.mark.asyncio
async def test_duplicate_orphans_adopt_first_and_delete_extras(tmp_path):
    """Retried creates can leave several orphans; adopt one, delete the
    rest now instead of leaving duplicates visible until the next run."""
    spotify = FakeSpotify()
    spotify.orphans_on_create = [_pl("orphan_1"), _pl("orphan_2")]
    spotify.create_error = SpotifyAPIError("malformed create response")

    job = await _run(tmp_path, spotify)

    assert job.status == "completed", job.error
    assert spotify.replaced == [("orphan_1", PT_URIS)]
    assert spotify.deleted_uris == ["spotify:playlist:orphan_2"]
    assert job.stats.playlists_deleted == 1
    assert [p["id"] for p in spotify.playlists] == ["orphan_1"]


@pytest.mark.asyncio
async def test_create_failure_without_orphan_still_fails_job(tmp_path):
    spotify = FakeSpotify()
    spotify.create_error = SpotifyAPIError(
        "Spotify create-playlist response did not include a valid id."
    )

    job = await _run(tmp_path, spotify)

    assert job.status == "failed"
    assert "did not include a valid id" in job.error
    assert spotify.replaced == []
    assert spotify.added == []


@pytest.mark.asyncio
async def test_other_owners_playlist_is_never_adopted(tmp_path):
    spotify = FakeSpotify(playlists=[_pl("theirs", owner="someone-else")])
    spotify.create_error = SpotifyAPIError("malformed create response")

    job = await _run(tmp_path, spotify)

    assert job.status == "failed"
    assert spotify.replaced == []
    assert spotify.deleted_uris == []


@pytest.mark.asyncio
async def test_recovery_listing_failure_does_not_mask_create_error(tmp_path):
    spotify = FakeSpotify()
    spotify.orphans_on_create = [_pl("orphan_1")]
    spotify.create_error = SpotifyAPIError("original create failure")
    spotify.fail_listing_after_first = True

    job = await _run(tmp_path, spotify)

    assert job.status == "failed"
    assert "original create failure" in job.error


@pytest.mark.asyncio
async def test_client_error_create_is_not_recovered(tmp_path):
    """A 4xx means Spotify rejected the create; it was not applied, so
    there is no orphan to look for and no extra listing call."""
    spotify = FakeSpotify()
    spotify.create_error = _http_error(403)

    job = await _run(tmp_path, spotify)

    assert job.status == "failed"
    # Only the cleaner's initial listing happened.
    assert spotify.list_calls == 1
    assert spotify.replaced == []


@pytest.mark.asyncio
async def test_add_items_malformed_response_recovers_with_replace(tmp_path):
    """Create succeeded but add-items response was malformed: the tracks
    may already be in (appending again would duplicate them). A replace
    makes the contents exact and lets the job complete."""
    spotify = FakeSpotify()
    spotify.add_error = SpotifyAPIError("add-items response was not valid JSON")

    job = await _run(tmp_path, spotify)

    assert job.status == "completed", job.error
    assert spotify.added == [("created_1", PT_URIS)]
    assert spotify.replaced == [("created_1", PT_URIS)]


@pytest.mark.asyncio
async def test_add_items_client_error_is_not_recovered(tmp_path):
    spotify = FakeSpotify()
    spotify.add_error = _http_error(403)

    job = await _run(tmp_path, spotify)

    assert job.status == "failed"
    assert spotify.replaced == []


@pytest.mark.asyncio
async def test_recover_created_playlist_excludes_ids_in_use():
    spotify = FakeSpotify(playlists=[_pl("in_use"), _pl("orphan_1")])

    adopted, deleted = await PlaylistCleaner(spotify).recover_created_playlist(
        user_id="me",
        name=" songs - portuguese ",
        exclude_ids={"in_use"},
    )

    assert adopted["id"] == "orphan_1"
    assert deleted == 0
    assert spotify.deleted_uris == []
