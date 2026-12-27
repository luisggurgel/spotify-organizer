import sqlite3
import time
from contextlib import contextmanager

from app.models.schemas import LanguageResult


class CacheDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_db()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS track_language_cache (
                    track_id TEXT PRIMARY KEY,
                    language TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    source TEXT NOT NULL,
                    isrc TEXT,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS oauth_tokens (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    expires_at INTEGER NOT NULL
                )
                """
            )

    def save_tokens(self, access_token: str, refresh_token: str, expires_in: int) -> None:
        expires_at = int(time.time()) + expires_in
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO oauth_tokens (id, access_token, refresh_token, expires_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    expires_at = excluded.expires_at
                """,
                (access_token, refresh_token, expires_at),
            )

    def get_tokens(self) -> dict | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM oauth_tokens WHERE id = 1").fetchone()
            return dict(row) if row else None

    def clear_tokens(self, expected_refresh_token: str | None = None) -> int:
        """Delete the stored tokens, returning how many rows went away.

        With expected_refresh_token, the row is only deleted if it still
        holds that refresh token: a reconnect that landed while the old
        credentials were being checked must not lose its fresh tokens to
        a verdict about the old ones.
        """
        with self._conn() as conn:
            if expected_refresh_token is None:
                cur = conn.execute("DELETE FROM oauth_tokens WHERE id = 1")
            else:
                cur = conn.execute(
                    "DELETE FROM oauth_tokens WHERE id = 1 AND refresh_token = ?",
                    (expected_refresh_token,),
                )
            return cur.rowcount

    def get_track_language(self, track_id: str) -> LanguageResult | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT language, confidence, source FROM track_language_cache "
                "WHERE track_id = ?",
                (track_id,),
            ).fetchone()
            if not row:
                return None
            # Preserve the ORIGINAL source: relabeling everything as "cache"
            # made weak results (e.g. artist_consensus) look verified and
            # let consensus amplify itself on the next run.
            return LanguageResult(
                language=row["language"],
                confidence=row["confidence"],
                source=row["source"],
            )

    def get_track_languages(
        self, track_ids: list[str]
    ) -> dict[str, LanguageResult]:
        """Batch lookup in one connection instead of one query per track."""
        if not track_ids:
            return {}
        results: dict[str, LanguageResult] = {}
        with self._conn() as conn:
            # Chunk to stay below SQLite's bound-variable limit.
            for start in range(0, len(track_ids), 500):
                chunk = track_ids[start : start + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    "SELECT track_id, language, confidence, source "
                    f"FROM track_language_cache WHERE track_id IN ({placeholders})",
                    chunk,
                ).fetchall()
                for row in rows:
                    results[row["track_id"]] = LanguageResult(
                        language=row["language"],
                        confidence=row["confidence"],
                        source=row["source"],
                    )
        return results

    _UPSERT_SQL = """
        INSERT INTO track_language_cache (track_id, language, confidence, source, isrc, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(track_id) DO UPDATE SET
            language = excluded.language,
            confidence = excluded.confidence,
            source = excluded.source,
            isrc = excluded.isrc,
            updated_at = excluded.updated_at
    """

    def save_track_language(
        self, track_id: str, result: LanguageResult, isrc: str | None = None
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                self._UPSERT_SQL,
                (
                    track_id,
                    result.language,
                    result.confidence,
                    result.source,
                    isrc,
                    int(time.time()),
                ),
            )

    def save_track_languages(
        self, entries: list[tuple[str, LanguageResult, str | None]]
    ) -> None:
        """Batch upsert in one connection/transaction (executemany).

        Duplicate track_ids in the batch: the last entry wins (SQLite
        applies the rows in order). Empty list is a no-op.
        """
        if not entries:
            return
        now = int(time.time())
        rows = [
            (track_id, result.language, result.confidence, result.source, isrc, now)
            for track_id, result, isrc in entries
        ]
        with self._conn() as conn:
            conn.executemany(self._UPSERT_SQL, rows)

    def clear_language_cache(self) -> int:
        with self._conn() as conn:
            cur = conn.execute("DELETE FROM track_language_cache")
            return cur.rowcount
