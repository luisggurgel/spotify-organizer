from app.database.cache import CacheDB
from app.models.schemas import LanguageResult


def test_cache_tokens_and_languages(tmp_path):
    db = CacheDB(str(tmp_path / "test.db"))
    assert db.get_tokens() is None

    db.save_tokens("tok1", "ref1", 3600)
    assert db.get_tokens()["access_token"] == "tok1"

    db.save_track_language("t1", LanguageResult(language="pt", confidence=0.97, source="lyrics_nlp"), "BR001")
    got = db.get_track_language("t1")
    assert got is not None
    assert got.language == "pt"
    # Original source is preserved (not relabeled "cache"), so weak results
    # cannot masquerade as verified on later runs.
    assert got.source == "lyrics_nlp"

    assert db.clear_language_cache() == 1
    assert db.get_track_language("t1") is None


def test_clear_tokens(tmp_path):
    db = CacheDB(str(tmp_path / "test.db"))
    assert db.clear_tokens() == 0  # nothing stored

    db.save_tokens("tok1", "ref1", 3600)
    # A reconnect may have replaced the tokens since they were checked;
    # clearing must not wipe the newer credentials.
    assert db.clear_tokens(expected_refresh_token="someone-elses") == 0
    assert db.get_tokens()["refresh_token"] == "ref1"

    assert db.clear_tokens(expected_refresh_token="ref1") == 1
    assert db.get_tokens() is None
    assert db.clear_tokens() == 0

    db.save_tokens("tok2", "ref2", 3600)
    assert db.clear_tokens() == 1
    assert db.get_tokens() is None
