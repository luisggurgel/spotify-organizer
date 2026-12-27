import asyncio
import base64
import math
import time
from urllib.parse import urlencode

import httpx

from app.config import Settings
from app.database.cache import CacheDB
from app.models.schemas import TrackInfo
from app.utils.text import chunked, parse_retry_after


class SpotifyAuthError(Exception):
    pass


class SpotifyAPIError(RuntimeError):
    """Spotify API returned a payload that does not match the expected
    shape (non-JSON body, wrong JSON type, malformed paging object or
    wrongly-typed fields). Raised instead of leaking a raw
    JSONDecodeError/KeyError/TypeError or returning partial results.
    Subclasses RuntimeError so the pre-existing pagination-cycle error
    keeps its type for callers."""


class SpotifyService:
    AUTH_URL = "https://accounts.spotify.com/authorize"
    TOKEN_URL = "https://accounts.spotify.com/api/token"
    API_BASE = "https://api.spotify.com/v1"

    def __init__(self, settings: Settings, db: CacheDB, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self.db = db
        self.client = client or httpx.AsyncClient(timeout=30.0)
        self._owns_client = client is None
        self._refresh_lock = asyncio.Lock()

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    def get_authorize_url(self, state: str) -> str:
        params = {
            "client_id": self.settings.spotify_client_id,
            "response_type": "code",
            "redirect_uri": self.settings.spotify_redirect_uri,
            "scope": self.settings.spotify_scopes,
            "state": state,
            "show_dialog": "true",
        }
        return f"{self.AUTH_URL}?{urlencode(params)}"

    def _basic_auth_header(self) -> str:
        raw = f"{self.settings.spotify_client_id}:{self.settings.spotify_client_secret}"
        return "Basic " + base64.b64encode(raw.encode()).decode()

    @staticmethod
    def _parse_token_response(
        resp: httpx.Response, *, fallback_refresh_token: str | None = None
    ) -> tuple[str, str, int]:
        """Validate a token-endpoint payload before anything is saved.

        Returns (access_token, refresh_token, expires_in_seconds). A
        malformed 200 (non-JSON body, wrong types, non-finite or
        non-positive expiry, unusable rotated refresh_token) raises
        SpotifyAuthError instead of leaking a raw KeyError/JSONDecodeError
        or overwriting the stored tokens with garbage. When
        ``fallback_refresh_token`` is given (refresh flow), a payload
        without a refresh_token keeps the stored one; without a fallback
        (authorization-code exchange) the refresh_token is required.
        """
        try:
            data = resp.json()
        except ValueError as exc:
            raise SpotifyAuthError("Spotify token response was not valid JSON.") from exc
        if not isinstance(data, dict):
            raise SpotifyAuthError("Spotify token response was not a JSON object.")
        # .get with default: a refresh_token key that is present but
        # null/empty/non-string is malformed, not "keep the old one".
        refresh_token = data.get("refresh_token", fallback_refresh_token)
        if fallback_refresh_token is None and not refresh_token:
            raise SpotifyAuthError("Spotify response did not include a refresh_token.")
        access_token = data.get("access_token")
        expires_in = data.get("expires_in")
        if (
            not isinstance(access_token, str)
            or not access_token
            or not isinstance(refresh_token, str)
            or not refresh_token
            or isinstance(expires_in, bool)
            or not isinstance(expires_in, (int, float))
            or not math.isfinite(expires_in)
            or int(expires_in) <= 0
        ):
            raise SpotifyAuthError("Spotify token response was malformed.")
        return access_token, refresh_token, int(expires_in)

    async def exchange_code(self, code: str) -> None:
        resp = await self.client.post(
            self.TOKEN_URL,
            headers={"Authorization": self._basic_auth_header()},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.settings.spotify_redirect_uri,
            },
        )
        resp.raise_for_status()
        access_token, refresh_token, expires_in = self._parse_token_response(resp)
        self.db.save_tokens(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
        )

    async def _refresh_access_token(self, expected_old_token: str | None = None) -> str:
        async with self._refresh_lock:
            tokens = self.db.get_tokens()
            if not tokens:
                raise SpotifyAuthError("User not authenticated. Visit /auth/login first.")

            if expected_old_token is not None and tokens["access_token"] != expected_old_token:
                return tokens["access_token"]
            if expected_old_token is None and tokens["expires_at"] - 60 > int(time.time()):
                return tokens["access_token"]

            resp = await self.client.post(
                self.TOKEN_URL,
                headers={"Authorization": self._basic_auth_header()},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                },
            )
            resp.raise_for_status()
            # Same validation as exchange_code: a malformed payload must
            # raise SpotifyAuthError here (the 401-retry caller then fails
            # cleanly, once) instead of saving corrupt tokens or crashing
            # with a raw KeyError/JSONDecodeError.
            access_token, refresh_token, expires_in = self._parse_token_response(
                resp, fallback_refresh_token=tokens["refresh_token"]
            )
            self.db.save_tokens(
                access_token=access_token,
                refresh_token=refresh_token,
                expires_in=expires_in,
            )
            return access_token

    async def _get_valid_access_token(self) -> str:
        tokens = self.db.get_tokens()
        if not tokens:
            raise SpotifyAuthError("User not authenticated. Visit /auth/login first.")
        if tokens["expires_at"] - 60 > int(time.time()):
            return tokens["access_token"]
        return await self._refresh_access_token()

    async def _request(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        max_retries: int = 5,
    ) -> dict | None:
        # Replay safety depends on the method. GET/PUT/DELETE are
        # idempotent: replaying them converges to the same state.
        # POST (create playlist, append items) is not: a 5xx or a
        # lost connection does not prove Spotify rejected the write,
        # so replaying it could duplicate a playlist or its tracks.
        # Ambiguous POST failures therefore surface immediately for
        # the organizer's orphan/replace recovery to reconcile. 429
        # and 401 are different -- Spotify rejected the request
        # before applying it -- so those replays stay safe for every
        # method. (Token-endpoint POSTs bypass _request entirely.)
        method = method.upper()
        idempotent = method in {"GET", "PUT", "DELETE"}
        url = endpoint if endpoint.startswith("http") else f"{self.API_BASE}{endpoint}"
        refreshed_after_401 = False
        attempt = 0

        while True:
            token = await self._get_valid_access_token()
            try:
                resp = await self.client.request(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                    params=params,
                    json=json_body,
                )
            except httpx.HTTPError:
                # Network errors are transient too; retry idempotent
                # methods within the budget and re-raise the original
                # error when it runs out. For non-idempotent methods
                # the write may already have been applied, so the
                # original error surfaces at once (no replay, no
                # backoff) for recovery upstream to reconcile.
                attempt += 1
                if not idempotent or attempt >= max_retries:
                    raise
                await asyncio.sleep(2 ** (attempt - 1))
                continue

            if resp.status_code == 401 and not refreshed_after_401:
                # A token refresh is not a failed attempt: it must not
                # consume the retry budget.
                await self._refresh_access_token(expected_old_token=token)
                refreshed_after_401 = True
                continue

            if resp.status_code == 429 or (
                idempotent and resp.status_code >= 500
            ):
                attempt += 1
                if attempt < max_retries:
                    if resp.status_code == 429:
                        wait = parse_retry_after(
                            resp.headers.get("Retry-After"), default=2.0
                        )
                        await asyncio.sleep(wait + 0.5)
                    else:
                        await asyncio.sleep(2 ** (attempt - 1))
                    continue
                # Budget exhausted: fall through to raise_for_status() so the
                # caller sees the real status and Retry-After header instead
                # of a generic RuntimeError. A non-idempotent 5xx reaches
                # raise_for_status() immediately, preserving the status
                # that marks the write as possibly applied.

            resp.raise_for_status()
            if resp.status_code == 204 or not resp.content:
                return None
            # A 2xx body that is not a JSON object (CDN challenge page,
            # truncated payload, wrong shape) is a malformed response,
            # not a result. Raise a typed error instead of leaking
            # JSONDecodeError or handing callers a list/str they will
            # crash on later. Not retried: for writes, Spotify may
            # already have applied the change.
            try:
                data = resp.json()
            except ValueError as exc:
                raise SpotifyAPIError(
                    f"Spotify API response for {method} {endpoint} was not valid JSON."
                ) from exc
            if not isinstance(data, dict):
                raise SpotifyAPIError(
                    f"Spotify API response for {method} {endpoint} was not a JSON object."
                )
            return data

    async def get_current_user(self) -> dict:
        data = await self._request("GET", "/me")
        if not data or not isinstance(data.get("id"), str) or not data["id"]:
            raise SpotifyAPIError(
                "Spotify current-user response did not include a valid id."
            )
        return data

    async def _get_paginated_items(self, first_url: str, *, resource: str) -> list:
        """Fetch every page of a Spotify paging object, validating shape.

        A malformed page (empty body, missing/non-list ``items``,
        wrongly-typed ``next``) raises SpotifyAPIError instead of
        silently ending pagination: returning the pages fetched so far
        would make a truncated library/playlist list look complete, and
        the pipeline rebuilds playlists from exactly these lists.

        Termination is bounded two ways: an exact repeat of a ``next``
        URL is a cycle, and following more than
        ``settings.spotify_max_pagination_pages`` pages (default 2000
        pages x 50 items = 100,000 items, far beyond a legitimate
        library) raises instead of chasing an endless chain of ever-new
        ``next`` links forever while accumulating items in memory.
        """
        max_pages = self.settings.spotify_max_pagination_pages
        items: list = []
        next_url: str | None = first_url
        seen_urls: set[str] = set()
        pages_fetched = 0

        while next_url:
            if pages_fetched >= max_pages:
                raise SpotifyAPIError(
                    f"Spotify {resource} pagination exceeded the limit of "
                    f"{max_pages} pages (spotify_max_pagination_pages); "
                    "refusing to follow an endless 'next' chain or return "
                    "partial results. Raise the setting if this library "
                    "is legitimately larger."
                )
            if next_url in seen_urls:
                raise SpotifyAPIError(
                    f"Spotify pagination cycle detected at {next_url}"
                )
            seen_urls.add(next_url)
            pages_fetched += 1
            data = await self._request("GET", next_url)
            if data is None:
                raise SpotifyAPIError(
                    f"Spotify {resource} response was empty; expected a paging object."
                )
            page_items = data.get("items")
            if not isinstance(page_items, list):
                raise SpotifyAPIError(
                    f"Spotify {resource} response did not include an items list."
                )
            items.extend(page_items)
            next_url = data.get("next")
            if next_url is not None and (
                not isinstance(next_url, str) or not next_url.strip()
            ):
                raise SpotifyAPIError(
                    f"Spotify {resource} response had a malformed next page link."
                )

        return items

    @staticmethod
    def _parse_liked_track(entry) -> TrackInfo | None:
        """Parse one liked-tracks entry; None means legitimately skipped.

        Removed tracks (``track: null``), local files and non-track URIs
        are skipped as before, and missing optional metadata keeps its
        defaults. Anything present but wrongly-typed raises
        SpotifyAPIError instead of crashing with AttributeError/KeyError
        or a pydantic ValidationError deep in the pipeline.
        """
        if entry is None:
            return None
        if not isinstance(entry, dict):
            raise SpotifyAPIError("Spotify liked-tracks item was not a JSON object.")
        track = entry.get("track")
        if track is None:
            return None
        if not isinstance(track, dict):
            raise SpotifyAPIError("Spotify liked track was not a JSON object.")

        is_local = track.get("is_local", False)
        if is_local is None:
            is_local = False
        if not isinstance(is_local, bool):
            raise SpotifyAPIError("Spotify track is_local field was malformed.")
        if is_local:
            return None

        track_id = track.get("id")
        uri = track.get("uri")
        if track_id is not None and not isinstance(track_id, str):
            raise SpotifyAPIError("Spotify track id field was malformed.")
        if uri is not None and not isinstance(uri, str):
            raise SpotifyAPIError("Spotify track uri field was malformed.")
        if not track_id or not uri or not uri.startswith("spotify:track:"):
            return None

        name = track.get("name")
        if not isinstance(name, str):
            raise SpotifyAPIError("Spotify track name field was malformed.")

        primary_artist = "Unknown"
        artists = track.get("artists")
        if artists is not None:
            if not isinstance(artists, list):
                raise SpotifyAPIError("Spotify track artists field was malformed.")
            if artists:
                first_artist = artists[0]
                if not isinstance(first_artist, dict):
                    raise SpotifyAPIError(
                        "Spotify track artist entry was not a JSON object."
                    )
                artist_name = first_artist.get("name")
                if artist_name is not None and not isinstance(artist_name, str):
                    raise SpotifyAPIError(
                        "Spotify track artist name field was malformed."
                    )
                primary_artist = artist_name or "Unknown"

        album_name = ""
        album = track.get("album")
        if album is not None:
            if not isinstance(album, dict):
                raise SpotifyAPIError("Spotify track album field was malformed.")
            raw_album_name = album.get("name")
            if raw_album_name is not None and not isinstance(raw_album_name, str):
                raise SpotifyAPIError("Spotify track album name field was malformed.")
            album_name = raw_album_name or ""

        isrc = None
        external_ids = track.get("external_ids")
        if external_ids is not None:
            if not isinstance(external_ids, dict):
                raise SpotifyAPIError(
                    "Spotify track external_ids field was malformed."
                )
            isrc = external_ids.get("isrc")
            if isrc is not None and not isinstance(isrc, str):
                raise SpotifyAPIError("Spotify track isrc field was malformed.")
            isrc = isrc or None

        duration_ms = track.get("duration_ms", 0)
        if duration_ms is None:
            duration_ms = 0
        if (
            isinstance(duration_ms, bool)
            or not isinstance(duration_ms, (int, float))
            or not math.isfinite(duration_ms)
            or duration_ms < 0
            or int(duration_ms) != duration_ms
        ):
            raise SpotifyAPIError("Spotify track duration_ms field was malformed.")

        return TrackInfo(
            id=track_id,
            uri=uri,
            name=name,
            primary_artist=primary_artist,
            album_name=album_name,
            duration_ms=int(duration_ms),
            isrc=isrc,
        )

    async def get_liked_tracks(self) -> list[TrackInfo]:
        entries = await self._get_paginated_items(
            f"{self.API_BASE}/me/tracks?limit=50", resource="liked-tracks"
        )
        tracks: list[TrackInfo] = []
        for entry in entries:
            parsed = self._parse_liked_track(entry)
            if parsed is not None:
                tracks.append(parsed)
        return tracks

    @staticmethod
    def _validate_playlist(item) -> dict | None:
        """Validate the playlist fields downstream code actually reads
        (id/uri/name/owner.id in the cleaner and organizer). Empty
        entries are skipped as before; missing optional fields are
        tolerated by the cleaner, but present-and-wrongly-typed fields
        raise SpotifyAPIError instead of crashing there."""
        if item is None:
            return None
        if not isinstance(item, dict):
            raise SpotifyAPIError("Spotify playlist item was not a JSON object.")
        if not item:
            return None
        for field in ("id", "uri", "name"):
            value = item.get(field)
            if value is not None and not isinstance(value, str):
                raise SpotifyAPIError(f"Spotify playlist {field} field was malformed.")
        owner = item.get("owner")
        if owner is not None:
            if not isinstance(owner, dict):
                raise SpotifyAPIError("Spotify playlist owner field was malformed.")
            owner_id = owner.get("id")
            if owner_id is not None and not isinstance(owner_id, str):
                raise SpotifyAPIError(
                    "Spotify playlist owner id field was malformed."
                )
        return item

    async def get_user_playlists(self) -> list[dict]:
        items = await self._get_paginated_items(
            f"{self.API_BASE}/me/playlists?limit=50", resource="playlists"
        )
        playlists: list[dict] = []
        for item in items:
            validated = self._validate_playlist(item)
            if validated is not None:
                playlists.append(validated)
        return playlists

    async def create_playlist(
        self, name: str, description: str = "", public: bool = False
    ) -> dict:
        data = await self._request(
            "POST",
            "/me/playlists",
            json_body={"name": name, "description": description, "public": public},
        )
        if not data or not isinstance(data.get("id"), str) or not data["id"]:
            raise SpotifyAPIError(
                "Spotify create-playlist response did not include a valid id."
            )
        return data

    async def delete_playlists(self, playlist_uris: list[str]) -> None:
        for batch in chunked(playlist_uris, 40):
            await self._request(
                "DELETE",
                "/me/library",
                params={"uris": ",".join(batch)},
            )

    # Verification rounds after an ambiguous replace failure. Two
    # rounds cover a recovery write whose own response is also lost;
    # beyond that the error surfaces and the next run reconciles.
    _REPLACE_RECOVERY_ROUNDS = 2

    @staticmethod
    def _replace_failure_is_recoverable(exc: Exception) -> bool:
        """True when a failed replace write may have been applied, or
        earlier chunks of it may have landed, so verifying the real
        contents is worthwhile: malformed 2xx body, lost connection,
        5xx, or 429 with the retry budget exhausted (that chunk was
        rejected, but the PUT/earlier appends before it landed). A
        4xx proves the write was rejected -- nothing to verify."""
        if isinstance(exc, (SpotifyAPIError, httpx.TransportError)):
            return True
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
            return status >= 500 or status == 429
        return False

    async def _get_playlist_item_uris(
        self, playlist_id: str
    ) -> list[str | None]:
        """Current item URIs of a playlist, in order, for verifying a
        replace whose outcome was ambiguous. Removed/local entries
        (``track: null``) come back as None: they can never match a
        desired URI, so they force a full redo instead of being
        silently treated as a match. Present-but-wrongly-typed fields
        raise SpotifyAPIError, like the other paginated reads."""
        entries = await self._get_paginated_items(
            f"{self.API_BASE}/playlists/{playlist_id}/items?limit=100",
            resource="playlist-items",
        )
        uris: list[str | None] = []
        for entry in entries:
            if entry is None:
                uris.append(None)
                continue
            if not isinstance(entry, dict):
                raise SpotifyAPIError(
                    "Spotify playlist item was not a JSON object."
                )
            track = entry.get("track") if "track" in entry else entry.get("item")
            if track is None:
                uris.append(None)
                continue
            if not isinstance(track, dict):
                raise SpotifyAPIError(
                    "Spotify playlist item track was not a JSON object."
                )
            uri = track.get("uri")
            if not isinstance(uri, str) or not uri:
                raise SpotifyAPIError(
                    "Spotify playlist item uri field was malformed."
                )
            uris.append(uri)
        return uris

    async def _replace_playlist_items_once(
        self, playlist_id: str, track_uris: list[str]
    ) -> None:
        # PUT is idempotent and retried inside _request; the appends
        # for tracks beyond the first 100 are not, so their ambiguous
        # failures surface here for replace_playlist_items to verify.
        await self._request(
            "PUT",
            f"/playlists/{playlist_id}/items",
            json_body={"uris": track_uris[:100]},
        )
        remaining = track_uris[100:]
        if remaining:
            await self.add_playlist_items(playlist_id, remaining)

    async def replace_playlist_items(self, playlist_id: str, track_uris: list[str]) -> None:
        """Make the playlist contain exactly ``track_uris``, in order.

        An ambiguous write failure (append 5xx/lost connection,
        malformed 2xx on the PUT or an append, 429 budget exhausted
        mid-replace) used to fail the whole job with the playlist
        partial -- or actually complete -- until the next run. Now the
        real contents are read back and only what is missing is
        written: exact match means the write landed and only its
        response was lost; a prefix of the desired list gets just the
        missing suffix appended (never a blind replay, which would
        duplicate tracks); anything else redoes the full replace.
        Bounded to _REPLACE_RECOVERY_ROUNDS verifications; a failed
        read-back surfaces the original write error rather than
        writing blind. The happy path does no read-back."""
        try:
            await self._replace_playlist_items_once(playlist_id, track_uris)
            return
        except Exception as exc:
            if not self._replace_failure_is_recoverable(exc):
                raise
            last_error = exc

        for _ in range(self._REPLACE_RECOVERY_ROUNDS):
            try:
                current = await self._get_playlist_item_uris(playlist_id)
            except Exception:
                # Cannot verify: surface the original write error,
                # which is the actionable one, and write nothing.
                raise last_error
            if current == track_uris:
                return
            try:
                if current == track_uris[: len(current)]:
                    # Prefix (possibly empty): append only the suffix
                    # that never landed.
                    await self.add_playlist_items(
                        playlist_id, track_uris[len(current) :]
                    )
                else:
                    await self._replace_playlist_items_once(
                        playlist_id, track_uris
                    )
                return
            except Exception as exc:
                if not self._replace_failure_is_recoverable(exc):
                    raise
                last_error = exc

        raise last_error

    async def add_playlist_items(self, playlist_id: str, track_uris: list[str]) -> None:
        for batch in chunked(track_uris, 100):
            await self._request(
                "POST",
                f"/playlists/{playlist_id}/items",
                json_body={"uris": batch},
            )
