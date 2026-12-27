import asyncio
from collections import Counter

import httpx

from app.config import Settings
from app.core.cleaner import PlaylistCleaner
from app.database.cache import CacheDB
from app.models.schemas import JobStatus, LanguageResult, OrganizeRequest, TrackInfo
from app.services.language_service import LanguageService
from app.services.lyrics_service import LyricsService
from app.services.spotify_service import SpotifyAPIError, SpotifyService
from app.utils.text import clean_title, normalize_key

# Only results actually derived from lyrics count as verified evidence for
# artist consensus. Cached rows keep their original source, so a cached
# artist_consensus/title result can no longer masquerade as verified.
_VERIFIED_SOURCES = {"lyrics_nlp", "lyrics_nlp+isrc"}
_NOT_PREFETCHED = object()


def _write_may_have_been_applied(exc: Exception) -> bool:
    """True when a failed playlist write may still have been applied
    server-side, so recovering/reconciling is worthwhile instead of
    failing the job: a 2xx response whose body was malformed
    (SpotifyAPIError), a lost connection (TransportError), or a 5xx
    after the retry budget. A 4xx means Spotify rejected the write,
    so there is nothing to recover."""
    if isinstance(exc, (SpotifyAPIError, httpx.TransportError)):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


class SpotifyOrganizer:
    def __init__(
        self,
        settings: Settings,
        db: CacheDB,
        spotify: SpotifyService,
        lyrics: LyricsService,
        language: LanguageService,
    ):
        self.settings = settings
        self.db = db
        self.spotify = spotify
        self.lyrics = lyrics
        self.language = language
        self.cleaner = PlaylistCleaner(spotify)

    def deduplicate_tracks(self, tracks: list[TrackInfo]) -> list[TrackInfo]:
        seen_isrc: set[str] = set()
        seen_composite: set[str] = set()
        unique: list[TrackInfo] = []

        for track in tracks:
            if track.isrc:
                isrc_upper = track.isrc.upper()
                if isrc_upper in seen_isrc:
                    continue
                seen_isrc.add(isrc_upper)

            comp_key = (
                f"{normalize_key(track.primary_artist)}::{normalize_key(clean_title(track.name))}"
            )
            if comp_key != "::":
                if comp_key in seen_composite:
                    continue
                seen_composite.add(comp_key)

            unique.append(track)

        return unique

    async def _classify_track(
        self,
        track: TrackInfo,
        request: OrganizeRequest,
        job: JobStatus,
        cached: LanguageResult | None | object = _NOT_PREFETCHED,
    ) -> tuple[TrackInfo, LanguageResult]:
        if not request.force_reclassify:
            if cached is _NOT_PREFETCHED:
                cached = self.db.get_track_language(track.id)
            if cached:
                should_retry = request.retry_unclassified and cached.language in {
                    "unclassified",
                    "other",
                }
                if not should_retry:
                    job.stats.cache_hits += 1
                    job.stats.processed_tracks += 1
                    return track, cached

        lookup = await self.lyrics.fetch_lyrics(track)
        result = self.language.classify(lookup, isrc=track.isrc)

        if result.source == "provider_error":
            job.stats.provider_errors += 1
            job.stats.processed_tracks += 1
            return track, result

        # Metadata fallback ONLY when no lyrics were found
        if (
            result.language == "unclassified"
            and result.source == "no_lyrics"
            and request.enable_metadata_fallback
        ):
            meta_res = self.language.classify_from_metadata(track)
            if meta_res:
                result = meta_res

        self.db.save_track_language(track.id, result, isrc=track.isrc)
        job.stats.processed_tracks += 1
        return track, result

    def _apply_artist_consensus(
        self, pairs: list[tuple[TrackInfo, LanguageResult]]
    ) -> list[tuple[TrackInfo, LanguageResult]]:
        artist_langs: dict[str, list[str]] = {}
        for track, res in pairs:
            if (
                res.language not in {"unclassified", "instrumental", "other"}
                and res.source in _VERIFIED_SOURCES
            ):
                key = normalize_key(track.primary_artist)
                if key:
                    artist_langs.setdefault(key, []).append(res.language)

        consensus_map: dict[str, str] = {}
        for artist_key, langs in artist_langs.items():
            if len(langs) < 2:
                continue
            top_lang, count = Counter(langs).most_common(1)[0]
            if (count / len(langs)) >= 0.85:
                consensus_map[artist_key] = top_lang

        updated: list[tuple[TrackInfo, LanguageResult]] = []
        to_save: list[tuple[str, LanguageResult, str | None]] = []
        for track, res in pairs:
            if res.language == "unclassified" and res.source in {"no_lyrics", "too_short"}:
                artist_key = normalize_key(track.primary_artist)
                candidate_lang = consensus_map.get(artist_key)
                if candidate_lang and not self.language.title_conflicts_with_language(
                    track.name, candidate_lang
                ):
                    new_res = LanguageResult(
                        language=candidate_lang,
                        confidence=0.85,
                        source="artist_consensus",
                    )
                    to_save.append((track.id, new_res, track.isrc))
                    updated.append((track, new_res))
                    continue
            updated.append((track, res))

        # One batched write for all consensus updates instead of one
        # SQLite connection per recovered track.
        if to_save:
            self.db.save_track_languages(to_save)

        return updated

    def _playlist_name_for(self, iso_code: str) -> str:
        return self.settings.language_playlist_names.get(iso_code, f"Songs - {iso_code.upper()}")

    async def _create_and_populate(
        self,
        user_id: str,
        pl_name: str,
        uris: list[str],
        request: OrganizeRequest,
        job: JobStatus,
        used_playlist_ids: set[str],
    ) -> None:
        """Create a missing target playlist and fill it, recovering
        from writes Spotify may have applied despite the error.

        A malformed create response used to fail the whole job and
        leave an empty orphan playlist (plus possible duplicates from
        retried creates) until the next run's cleaner reconciled it.
        Now the orphan is adopted in the same run and populated with
        replace, so its contents are exact. Likewise, a malformed
        add-items response may mean the tracks already landed;
        appending again would duplicate them, so a replace settles the
        contents instead. Errors that prove the write was rejected
        (4xx) and unrecoverable failures propagate unchanged.
        """
        try:
            created = await self.spotify.create_playlist(
                name=pl_name,
                description="Automatically generated by Spotify Language Organizer (NLP + ISRC).",
                public=request.public_playlists,
            )
        except Exception as create_exc:
            if not _write_may_have_been_applied(create_exc):
                raise
            try:
                adopted, deleted_count = (
                    await self.cleaner.recover_created_playlist(
                        user_id=user_id,
                        name=pl_name,
                        exclude_ids=used_playlist_ids,
                    )
                )
            except Exception:
                # Recovery itself failed; surface the original create
                # error, which is the actionable one.
                raise create_exc
            if adopted is None:
                raise
            job.stats.playlists_deleted += deleted_count
            used_playlist_ids.add(adopted["id"])
            await self.spotify.replace_playlist_items(adopted["id"], uris)
            return

        used_playlist_ids.add(created["id"])
        try:
            await self.spotify.add_playlist_items(created["id"], uris)
        except Exception as add_exc:
            if not _write_may_have_been_applied(add_exc):
                raise
            await self.spotify.replace_playlist_items(created["id"], uris)

    async def run_pipeline(self, request: OrganizeRequest, job: JobStatus) -> None:
        try:
            job.status = "ingesting"
            user = await self.spotify.get_current_user()
            user_id = user["id"]

            raw_tracks = await self.spotify.get_liked_tracks()
            job.stats.total_fetched = len(raw_tracks)

            tracks = self.deduplicate_tracks(raw_tracks)
            job.stats.unique_tracks = len(tracks)
            job.stats.duplicates_removed = len(raw_tracks) - len(tracks)

            job.status = "classifying"
            # One batched cache lookup (one SQLite connection) instead of a
            # connection+query per track, and bounded classification
            # concurrency instead of one unbounded task per liked track.
            prefetched = (
                {}
                if request.force_reclassify
                else self.db.get_track_languages([t.id for t in tracks])
            )
            semaphore = asyncio.Semaphore(
                max(1, self.settings.classify_max_concurrency)
            )

            async def classify_bounded(track: TrackInfo):
                async with semaphore:
                    return await self._classify_track(
                        track, request, job, cached=prefetched.get(track.id)
                    )

            classified_pairs = await asyncio.gather(
                *(classify_bounded(track) for track in tracks)
            )

            if request.enable_metadata_fallback:
                classified_pairs = self._apply_artist_consensus(classified_pairs)

            grouped_uris: dict[str, list[str]] = {}
            for track, res in classified_pairs:
                job.stats.counts_by_language[res.language] = (
                    job.stats.counts_by_language.get(res.language, 0) + 1
                )
                job.stats.counts_by_source[res.source] = (
                    job.stats.counts_by_source.get(res.source, 0) + 1
                )
                grouped_uris.setdefault(res.language, []).append(track.uri)

            if request.dry_run:
                job.status = "completed"
                return

            playlist_plan: dict[str, list[str]] = {}
            for iso_code, uris in grouped_uris.items():
                if iso_code in {"unclassified", "instrumental", "other"}:
                    continue
                if len(uris) >= request.min_tracks_per_playlist:
                    playlist_plan[self._playlist_name_for(iso_code)] = uris

            if request.create_quarantine_playlist:
                quarantine_uris = grouped_uris.get("unclassified", [])
                if quarantine_uris:
                    playlist_plan[self.settings.quarantine_playlist_name] = quarantine_uris

            job.status = "cleaning"
            all_managed_names = list(self.settings.language_playlist_names.values())
            for pl_name in playlist_plan:
                if pl_name not in all_managed_names:
                    all_managed_names.append(pl_name)
            if request.create_quarantine_playlist:
                all_managed_names.append(self.settings.quarantine_playlist_name)

            reusable_playlists, deleted_count = await self.cleaner.prepare_target_playlists(
                user_id=user_id,
                target_names=all_managed_names,
                mode=request.cleanup_mode,
            )
            job.stats.playlists_deleted = deleted_count

            job.status = "populating"
            planned_norm = {name.strip().lower() for name in playlist_plan}
            for norm_name, existing in reusable_playlists.items():
                if norm_name not in planned_norm:
                    await self.spotify.replace_playlist_items(existing["id"], [])
                    job.stats.playlists_updated.append(f"{existing['name']} (emptied)")

            # Ids already spoken for this run; orphan recovery must
            # never adopt one of these as if it were a fresh create.
            used_playlist_ids = {
                pl["id"] for pl in reusable_playlists.values() if pl.get("id")
            }

            for pl_name, uris in playlist_plan.items():
                norm_name = pl_name.strip().lower()
                existing = reusable_playlists.get(norm_name)

                if existing:
                    await self.spotify.replace_playlist_items(existing["id"], uris)
                else:
                    await self._create_and_populate(
                        user_id, pl_name, uris, request, job, used_playlist_ids
                    )

                job.stats.playlists_updated.append(f"{pl_name} ({len(uris)} tracks)")

            job.status = "completed"

        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)