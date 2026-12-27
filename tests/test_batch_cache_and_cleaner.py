"""Round 2026-12-17: batch cache writes + cleaner coverage.

- CacheDB.save_track_languages must write many rows in one connection
  (executemany) instead of one connection per track.
- _apply_artist_consensus must persist its updates through the batch
  path, not save_track_language per track.
- PlaylistCleaner modes: HARD_DELETE deletes every owned collision;
  other modes keep the first and delete extra duplicates; playlists
  owned by other users and malformed entries are ignored.
"""

import pytest

from app.config import Settings
from app.core.cleaner import PlaylistCleaner
from app.core.organizer import SpotifyOrganizer
from app.database.cache import CacheDB
from app.models.schemas import (
    CleanupMode,
    LanguageResult,
    TrackInfo,
)
from app.services.lyrics_service import LyricsLookupResult


def _res(lang="pt", conf=0.9, source="lyrics_nlp"):
    return LanguageResult(language=lang, confidence=conf, source=source)


# --- batch cache -------------------------------------------------------


def test_save_track_languages_inserts_and_overwrites(tmp_path):
    db = CacheDB(str(tmp_path / "c.db"))
    db.save_track_languages(
        [
            ("t1", _res("pt"), "BR1"),
            ("t2", _res("en", 0.8, "lyrics_nlp+isrc"), None),
        ]
    )
    assert db.get_track_language("t1").language == "pt"
    assert db.get_track_language("t2").source == "lyrics_nlp+isrc"

    # Overwrite in a second batch.
    db.save_track_languages([("t1", _res("es", 0.7, "artist_consensus"), "BR1")])
    got = db.get_track_language("t1")
    assert (got.language, got.source) == ("es", "artist_consensus")


def test_save_track_languages_empty_and_duplicates(tmp_path):
    db = CacheDB(str(tmp_path / "c.db"))
    db.save_track_languages([])  # no-op, must not raise
    db.save_track_languages(
        [
            ("t1", _res("pt"), None),
            ("t1", _res("fr", 0.6), None),  # last write wins
        ]
    )
    got = db.get_track_language("t1")
    assert got.language == "fr"


def test_batch_uses_single_connection(tmp_path, monkeypatch):
    db = CacheDB(str(tmp_path / "c.db"))
    real_conn = db._conn
    calls = {"n": 0}

    def counting_conn():
        calls["n"] += 1
        return real_conn()

    monkeypatch.setattr(db, "_conn", counting_conn)
    db.save_track_languages(
        [(f"t{i}", _res(), None) for i in range(50)]
    )
    assert calls["n"] == 1


# --- consensus uses the batch path -------------------------------------


class _FakeLanguage:
    def title_conflicts_with_language(self, title, expected_lang):
        return False


def test_artist_consensus_saves_in_batch(tmp_path, monkeypatch):
    db = CacheDB(str(tmp_path / "c.db"))
    organizer = SpotifyOrganizer(
        Settings(spotify_client_id="id", spotify_client_secret="sec"),
        db,
        spotify=None,
        lyrics=None,
        language=_FakeLanguage(),
    )

    def boom(*a, **k):
        raise AssertionError("consensus must not use per-track save")

    monkeypatch.setattr(db, "save_track_language", boom)

    pairs = [
        (TrackInfo(id="a", uri="u:a", name="S1", primary_artist="Djavan"), _res("pt")),
        (TrackInfo(id="b", uri="u:b", name="S2", primary_artist="Djavan"), _res("pt")),
        (
            TrackInfo(id="c", uri="u:c", name="S3", primary_artist="Djavan"),
            _res("unclassified", 0.0, "no_lyrics"),
        ),
    ]
    updated = organizer._apply_artist_consensus(pairs)
    by_id = {t.id: r for t, r in updated}
    assert by_id["c"].source == "artist_consensus"
    assert by_id["c"].language == "pt"
    # Persisted via the batch path.
    assert db.get_track_language("c").source == "artist_consensus"


# --- cleaner -----------------------------------------------------------


class _FakeSpotify:
    def __init__(self, playlists):
        self._playlists = playlists
        self.deleted = []

    async def get_user_playlists(self):
        return self._playlists

    async def delete_playlists(self, uris):
        self.deleted.extend(uris)


def _pl(pid, name, owner="me"):
    return {
        "id": pid,
        "uri": f"spotify:playlist:{pid}",
        "name": name,
        "owner": {"id": owner},
    }


@pytest.mark.asyncio
async def test_cleaner_hard_delete_removes_all_owned_collisions():
    spotify = _FakeSpotify(
        [
            _pl("p1", "Songs - Portuguese"),
            _pl("p2", "songs - portuguese "),  # case/space-insensitive
            _pl("p3", "Songs - Portuguese", owner="someone-else"),
            _pl("p4", "Unrelated"),
            None,
            {},
        ]
    )
    reusable, deleted = await PlaylistCleaner(spotify).prepare_target_playlists(
        user_id="me",
        target_names=["Songs - Portuguese"],
        mode=CleanupMode.HARD_DELETE,
    )
    assert reusable == {}
    assert deleted == 2
    assert spotify.deleted == [
        "spotify:playlist:p1",
        "spotify:playlist:p2",
    ]


@pytest.mark.asyncio
async def test_cleaner_replace_mode_keeps_first_deletes_duplicates():
    spotify = _FakeSpotify(
        [
            _pl("p1", "Songs - Portuguese"),
            _pl("p2", "Songs - Portuguese"),
            _pl("p3", "Songs - Spanish"),
        ]
    )
    reusable, deleted = await PlaylistCleaner(spotify).prepare_target_playlists(
        user_id="me",
        target_names=["Songs - Portuguese", "Songs - Spanish"],
        mode=CleanupMode.REPLACE_TRACKS,
    )
    assert set(reusable) == {"songs - portuguese", "songs - spanish"}
    assert reusable["songs - portuguese"]["id"] == "p1"
    assert deleted == 1
    assert spotify.deleted == ["spotify:playlist:p2"]
