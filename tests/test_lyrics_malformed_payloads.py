"""Provedores de letras devolvendo payload malformado não podem derrubar a
classificação: um HTML 200 (challenge de CDN), JSON de tipo errado ou campo
com tipo inesperado deve cair para o próximo provedor — e, se todos
falharem assim, marcar erro transitório (não cachear como "sem letra").
Antes, resp.json() sem guarda no LRCLIB propagava JSONDecodeError por
fetch_lyrics e, via asyncio.gather no organizer, falhava o pipeline todo.
"""

import httpx
import pytest

from app.config import Settings
from app.models.schemas import TrackInfo
from app.services.lyrics_service import LyricsService

TRACK = TrackInfo(
    id="t1",
    uri="spotify:track:t1",
    name="Minha Música",
    primary_artist="Artista",
    duration_ms=200_000,
)


def _service(handler, **overrides):
    settings = Settings(
        spotify_client_id="id", spotify_client_secret="secret", **overrides
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return LyricsService(settings, client=client), client


@pytest.mark.asyncio
async def test_lrclib_html_200_falls_through_to_next_provider():
    def handler(request):
        if request.url.host == "lrclib.net":
            # Challenge de CDN / página de erro servida com 200.
            return httpx.Response(
                200, text="<html>challenge</html>", headers={"content-type": "text/html"}
            )
        return httpx.Response(200, json={"lyrics": "letra do ovh " * 10})

    service, client = _service(handler)
    result = await service.fetch_lyrics(TRACK)
    assert result.provider == "lyrics_ovh"
    assert result.lyrics.startswith("letra do ovh")
    await client.aclose()


@pytest.mark.asyncio
async def test_all_providers_malformed_is_transient_not_crash():
    def handler(request):
        if request.url.host == "lrclib.net":
            return httpx.Response(200, json=["não", "é", "dict"])
        if request.url.host == "api.vagalume.com.br":
            return httpx.Response(200, json=["também não"])
        # lyrics.ovh devolvendo JSON válido, mas lista em vez de objeto.
        return httpx.Response(200, json=[{"lyrics": "x"}])

    service, client = _service(handler, vagalume_api_key="chave")
    result = await service.fetch_lyrics(TRACK)
    assert result.lyrics is None
    # Transitório: o organizer não cacheia provider_error, então a faixa é
    # tentada de novo na próxima rodada em vez de ficar "sem letra" p/ sempre.
    assert result.transient_error is True
    await client.aclose()


@pytest.mark.asyncio
async def test_wrong_field_types_are_skipped_not_crash():
    def handler(request):
        if request.url.path.endswith("/get"):
            # plainLyrics com tipo inesperado.
            return httpx.Response(200, json={"plainLyrics": 12345})
        if request.url.host == "lrclib.net":
            return httpx.Response(
                200,
                json=[
                    {
                        "artistName": "Artista",
                        "trackName": "Minha Música",
                        "duration": 200,
                        "plainLyrics": ["não", "é", "string"],
                    },
                    {
                        "artistName": "Artista",
                        "trackName": "Minha Música",
                        "duration": 201,
                        "plainLyrics": "letra certa " * 10,
                    },
                ],
            )
        return httpx.Response(404)

    service, client = _service(handler)
    result = await service.fetch_lyrics(TRACK)
    assert result.provider == "lrclib"
    assert result.lyrics.startswith("letra certa")
    await client.aclose()


@pytest.mark.asyncio
async def test_vagalume_malformed_mus_falls_through():
    def handler(request):
        if request.url.host == "lrclib.net":
            return httpx.Response(404)
        if request.url.host == "api.vagalume.com.br":
            # mus[0] string em vez de objeto; e text não-string também quebrava.
            return httpx.Response(200, json={"type": "exact", "mus": ["ops"]})
        return httpx.Response(200, json={"lyrics": "letra do ovh " * 10})

    service, client = _service(handler, vagalume_api_key="chave")
    result = await service.fetch_lyrics(TRACK)
    assert result.provider == "lyrics_ovh"
    await client.aclose()
