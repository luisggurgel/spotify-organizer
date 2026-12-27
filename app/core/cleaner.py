from app.models.schemas import CleanupMode
from app.services.spotify_service import SpotifyService


class PlaylistCleaner:
    def __init__(self, spotify: SpotifyService):
        self.spotify = spotify

    async def prepare_target_playlists(
        self,
        user_id: str,
        target_names: list[str],
        mode: CleanupMode,
    ) -> tuple[dict[str, dict], int]:
        all_playlists = await self.spotify.get_user_playlists()
        normalized_targets = {name.strip().lower() for name in target_names}

        collisions_by_name: dict[str, list[dict]] = {}
        for pl in all_playlists:
            if not pl:
                continue
            owner_id = (pl.get("owner") or {}).get("id")
            pl_name_norm = (pl.get("name") or "").strip().lower()
            if owner_id == user_id and pl_name_norm in normalized_targets:
                collisions_by_name.setdefault(pl_name_norm, []).append(pl)

        reusable: dict[str, dict] = {}
        uris_to_delete: list[str] = []

        for norm_name, matched in collisions_by_name.items():
            if mode == CleanupMode.HARD_DELETE:
                uris_to_delete.extend(pl["uri"] for pl in matched if pl.get("uri"))
            else:
                reusable[norm_name] = matched[0]
                if len(matched) > 1:
                    uris_to_delete.extend(pl["uri"] for pl in matched[1:] if pl.get("uri"))

        if uris_to_delete:
            await self.spotify.delete_playlists(uris_to_delete)

        return reusable, len(uris_to_delete)

    async def recover_created_playlist(
        self,
        user_id: str,
        name: str,
        exclude_ids: set[str] | None = None,
    ) -> tuple[dict | None, int]:
        """Adopt a playlist orphaned by a create whose response was
        lost or malformed (Spotify applied the write but returned no
        usable id, so the caller never learned it).

        Safe to call right after a failed create in the same run:
        ``prepare_target_playlists`` already reused or deleted every
        owned playlist with a managed name, so an owned playlist
        matching ``name`` now (and not in ``exclude_ids``, the ids
        already in use this run) can only be the orphan from that
        create -- or a duplicate from a retried create. The first
        match is adopted and any extra matches are deleted, mirroring
        the duplicate handling in ``prepare_target_playlists``, instead
        of leaving duplicates visible until the next run. Playlists
        owned by someone else are never adopted or deleted.

        Returns (adopted_playlist_or_None, deleted_count).
        """
        normalized_name = name.strip().lower()
        excluded = exclude_ids or set()

        matched: list[dict] = []
        for pl in await self.spotify.get_user_playlists():
            if not pl:
                continue
            playlist_id = pl.get("id")
            if not isinstance(playlist_id, str) or not playlist_id:
                continue
            if playlist_id in excluded:
                continue
            owner_id = (pl.get("owner") or {}).get("id")
            pl_name_norm = (pl.get("name") or "").strip().lower()
            if owner_id == user_id and pl_name_norm == normalized_name:
                matched.append(pl)

        if not matched:
            return None, 0

        adopted, *extras = matched
        uris_to_delete = [pl["uri"] for pl in extras if pl.get("uri")]
        if uris_to_delete:
            await self.spotify.delete_playlists(uris_to_delete)

        return adopted, len(uris_to_delete)
