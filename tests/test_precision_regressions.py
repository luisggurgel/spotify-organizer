import asyncio

import httpx
import pytest

from app.config import Settings
from app.core.organizer import SpotifyOrganizer
from app.database.cache import CacheDB
from app.models.schemas import JobStatus, LanguageResult, OrganizeRequest, TrackInfo
from app.services.language_service import LanguageService
from app.services.lyrics_service import LyricsLookupResult, LyricsService
from app.services.spotify_service import SpotifyService
from app.utils.text import detect_script_language


def _settings(**overrides):
    return Settings(
        spotify_client_id="id", spotify_client_secret="secret", **overrides
    )


def _spotify(tmp_path, handler):
    db = CacheDB(str(tmp_path / "sp.db"))
    db.save_tokens("ok_token", "ref", 3600)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return SpotifyService(_settings(), db, client=client), client


# --- 1. Script Unicode precisa de presença real, não 1 caractere ---

def test_script_detection_requires_real_presence():
    # Um ideograma solto num título/letra em inglês não decide o idioma.
    assert detect_script_language("I Love You 愛") is None
    assert detect_script_language("Dancing in the moonlight tonight 愛") is None
    english_with_cyrillic_hook = (
        "we were dancing all night long under the city lights together "
        "singing every word out loud until the morning came я"
    )
    assert detect_script_language(english_with_cyrillic_hook) is None

    # Script dominante continua detectado (inclusive título curto só no script).
    assert detect_script_language("夜に駆ける") == "ja"
    assert detect_script_language("사랑해요 그대를") == "ko"
    assert detect_script_language("Я люблю тебя очень сильно") == "ru"
    assert detect_script_language("أحبك كثيرا يا حبيبي") == "ar"
    assert detect_script_language("我愛你我的寶貝") == "zh"


def test_metadata_fallback_ignores_single_cjk_char_in_english_title():
    service = LanguageService(_settings())
    track = TrackInfo(
        id="e1", uri="spotify:track:e1", name="I Love You 愛", primary_artist="Someone"
    )
    result = service.classify_from_metadata(track)
    assert result is None or result.language != "zh"


# --- 2. Cache preserva a origem; consenso não se auto-amplifica ---

def test_cache_preserves_original_source(tmp_path):
    db = CacheDB(str(tmp_path / "c.db"))
    db.save_track_language(
        "weak", LanguageResult(language="pt", confidence=0.85, source="artist_consensus")
    )
    db.save_track_language(
        "strong", LanguageResult(language="pt", confidence=0.97, source="lyrics_nlp")
    )
    assert db.get_track_language("weak").source == "artist_consensus"
    assert db.get_track_language("strong").source == "lyrics_nlp"

    batch = db.get_track_languages(["weak", "strong", "missing"])
    assert set(batch) == {"weak", "strong"}
    assert batch["weak"].source == "artist_consensus"


class _NoLyrics:
    async def fetch_lyrics(self, track):
        return LyricsLookupResult(lyrics=None)


class _FakeSpotify:
    def __init__(self, tracks):
        self._tracks = tracks

    async def get_current_user(self):
        return {"id": "me"}

    async def get_liked_tracks(self):
        return self._tracks


class _FakeLanguage:
    def classify(self, lookup, isrc=None):
        return LanguageResult(language="unclassified", confidence=0.0, source="no_lyrics")

    def classify_from_metadata(self, track):
        return None

    def title_conflicts_with_language(self, title, expected_lang):
        return False


@pytest.mark.asyncio
async def test_cached_consensus_does_not_amplify_itself(tmp_path):
    db = CacheDB(str(tmp_path / "org.db"))
    # Duas faixas só "verificadas" por consenso anterior, vindas do cache.
    for tid in ("1", "2"):
        db.save_track_language(
            tid, LanguageResult(language="pt", confidence=0.85, source="artist_consensus")
        )
    tracks = [
        TrackInfo(id="1", uri="spotify:track:1", name="A", primary_artist="Djavan"),
        TrackInfo(id="2", uri="spotify:track:2", name="B", primary_artist="Djavan"),
        TrackInfo(id="3", uri="spotify:track:3", name="C", primary_artist="Djavan"),
    ]
    organizer = SpotifyOrganizer(
        _settings(), db, _FakeSpotify(tracks), _NoLyrics(), _FakeLanguage()
    )
    job = JobStatus(job_id="j", status="queued", dry_run=True)
    await organizer.run_pipeline(OrganizeRequest(dry_run=True), job)

    assert job.status == "completed"
    # A terceira faixa NÃO herda pt de um consenso que nasceu de consenso.
    assert job.stats.counts_by_language == {"pt": 2, "unclassified": 1}


# --- 3. ISRC: árabe no mapa; país multilíngue não corrobora ---

def test_isrc_arabic_countries_and_ambiguous_countries():
    service = LanguageService(_settings())
    for isrc in ("EG1234567890", "SA1234567890", "MA1234567890", "AE1234567890"):
        assert service.isrc_matches_language(isrc, "ar"), isrc
    # CA/CH/BE são multilíngues: não corroboram nenhum idioma sozinhos.
    assert not service.isrc_matches_language("CA1234567890", "en")
    assert not service.isrc_matches_language("CA1234567890", "fr")
    assert not service.isrc_matches_language("CH1234567890", "de")
    assert not service.isrc_matches_language("CH1234567890", "fr")
    assert not service.isrc_matches_language("BE1234567890", "nl")
    assert not service.isrc_matches_language("BE1234567890", "fr")
    # Países inequívocos continuam corroborando.
    assert service.isrc_matches_language("BR1234567890", "pt")
    assert service.isrc_matches_language("FR1234567890", "fr")


# --- 4. Retry/paginação do Spotify ---

@pytest.mark.asyncio
async def test_spotify_429_on_last_attempt_preserves_status_and_retry_after(
    tmp_path, monkeypatch
):
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("asyncio.sleep", fast_sleep)

    def handler(request):
        return httpx.Response(429, headers={"Retry-After": "7"})

    service, client = _spotify(tmp_path, handler)
    with pytest.raises(httpx.HTTPStatusError) as excinfo:
        await service._request("GET", "/me", max_retries=2)
    assert excinfo.value.response.status_code == 429
    assert excinfo.value.response.headers["Retry-After"] == "7"
    await client.aclose()


@pytest.mark.asyncio
async def test_spotify_network_error_is_retried(tmp_path, monkeypatch):
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("asyncio.sleep", fast_sleep)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"id": "user123"})

    service, client = _spotify(tmp_path, handler)
    assert (await service.get_current_user())["id"] == "user123"
    assert calls["n"] == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_spotify_401_refresh_does_not_consume_retry_budget(
    tmp_path, monkeypatch
):
    async def fast_sleep(_):
        return None

    monkeypatch.setattr("asyncio.sleep", fast_sleep)
    calls = {"api": 0}

    def handler(request):
        if request.url.path == "/api/token":
            return httpx.Response(
                200, json={"access_token": "fresh", "expires_in": 3600}
            )
        calls["api"] += 1
        if calls["api"] == 1:
            return httpx.Response(401)
        if calls["api"] == 2:
            return httpx.Response(429, headers={"Retry-After": "0.1"})
        return httpx.Response(200, json={"id": "user123"})

    service, client = _spotify(tmp_path, handler)
    # Orçamento de 2 tentativas: o refresh 401 não pode consumir uma delas.
    assert (await service._request("GET", "/me", max_retries=2))["id"] == "user123"
    await client.aclose()


@pytest.mark.asyncio
async def test_spotify_pagination_cycle_is_detected(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [],
                "next": "https://api.spotify.com/v1/me/tracks?limit=50",
            },
        )

    service, client = _spotify(tmp_path, handler)
    with pytest.raises(RuntimeError, match="pagination"):
        await service.get_liked_tracks()
    await client.aclose()


@pytest.mark.asyncio
async def test_spotify_track_without_artist_name_does_not_crash(tmp_path):
    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "track": {
                            "id": "t1",
                            "uri": "spotify:track:t1",
                            "name": "Song",
                            "artists": [{}],
                            "album": {"name": "Album"},
                            "duration_ms": 1000,
                        }
                    }
                ],
                "next": None,
            },
        )

    service, client = _spotify(tmp_path, handler)
    tracks = await service.get_liked_tracks()
    assert tracks[0].primary_artist == "Unknown"
    await client.aclose()


# --- 5. LRCLIB: candidato precisa conferir título e duração ---

def test_lrclib_candidate_must_match_title_and_duration():
    service = LyricsService.__new__(LyricsService)
    track = TrackInfo(
        id="t1",
        uri="spotify:track:t1",
        name="Minha Música",
        primary_artist="Artista",
        duration_ms=200_000,
    )
    candidates = [
        {  # mesmo artista, outra música
            "artistName": "Artista",
            "trackName": "Outra Coisa",
            "duration": 200,
            "plainLyrics": "letra errada " * 10,
        },
        {  # mesmo título, duração incompatível (outra gravação)
            "artistName": "Artista",
            "trackName": "Minha Música",
            "duration": 60,
            "plainLyrics": "versão errada " * 10,
        },
        {
            "artistName": "Artista",
            "trackName": "Minha Música",
            "duration": 202,
            "plainLyrics": "letra certa " * 10,
        },
    ]
    result = service._pick_lrclib_candidate(candidates, track)
    assert result is not None
    assert result.lyrics.startswith("letra certa")


@pytest.mark.asyncio
async def test_lyrics_retry_sleep_does_not_hold_semaphore(monkeypatch):
    service = LyricsService.__new__(LyricsService)
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={})

    service.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    sem = asyncio.Semaphore(1)
    locked_during_sleep = []

    async def recording_sleep(_):
        locked_during_sleep.append(sem.locked())

    monkeypatch.setattr("asyncio.sleep", recording_sleep)
    resp, err = await service._get_with_retry("https://example.invalid/x", sem)
    assert resp is not None and not err
    assert locked_during_sleep == [False]
    await service.client.aclose()


# --- 6. Eficiência: concorrência de classificação limitada ---

@pytest.mark.asyncio
async def test_classification_concurrency_is_bounded(tmp_path):
    class SlowLyrics:
        def __init__(self):
            self.current = 0
            self.peak = 0

        async def fetch_lyrics(self, track):
            self.current += 1
            self.peak = max(self.peak, self.current)
            await asyncio.sleep(0.01)
            self.current -= 1
            return LyricsLookupResult(lyrics=None)

    lyrics = SlowLyrics()
    db = CacheDB(str(tmp_path / "org.db"))
    tracks = [
        TrackInfo(
            id=str(i), uri=f"spotify:track:{i}", name=f"S{i}", primary_artist="A"
        )
        for i in range(10)
    ]
    organizer = SpotifyOrganizer(
        _settings(classify_max_concurrency=2),
        db,
        _FakeSpotify(tracks),
        lyrics,
        _FakeLanguage(),
    )
    job = JobStatus(job_id="j", status="queued", dry_run=True)
    await organizer.run_pipeline(OrganizeRequest(dry_run=True), job)
    assert job.status == "completed"
    assert lyrics.peak <= 2
