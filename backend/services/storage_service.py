"""
Storage service for local data persistence using SQLite.
Handles channel history, video metadata, transcripts, transcript chunks, and processing history.
"""

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from backend.config import get_settings
from backend.models import ChannelInfo
from backend.utils.logger import get_logger

logger = get_logger(__name__)
DEFAULT_DB_FILENAME = "app_data.db"
TRANSCRIPT_CHUNKS_LOG = (
    Path(__file__).parents[2] / "data" / "logs" / "transcript_chunks.log"
)


class StorageService:
    """Service for local data storage using SQLite."""

    def __init__(self, db_path: Optional[Path] = None):
        settings = get_settings()
        if db_path is None:
            if settings.sqlite_db_path:
                db_path = Path(settings.sqlite_db_path)
            else:
                data_dir = Path(__file__).parents[2] / "data"
                db_path = data_dir / DEFAULT_DB_FILENAME

        self.db_path = db_path
        self._ensure_data_dir()
        self._initialize_database()

    def _ensure_data_dir(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if os.name != "nt":
                os.chmod(self.db_path.parent, 0o700)
        except OSError:
            logger.debug(
                "Unable to tighten directory permissions for SQLite database storage."
            )

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def _initialize_database(self) -> None:
        with self._get_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS channels (
                    channel_id TEXT PRIMARY KEY,
                    channel_name TEXT NOT NULL,
                    subscriber_count INTEGER,
                    video_count INTEGER,
                    last_processed TEXT,
                    metadata TEXT
                );

                CREATE TABLE IF NOT EXISTS videos (
                    video_id TEXT PRIMARY KEY,
                    channel_id TEXT,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL,
                    published_at TEXT,
                    duration_seconds INTEGER,
                    view_count INTEGER,
                    transcript_length INTEGER,
                    transcript_checksum TEXT,
                    metadata TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS transcripts (
                    video_id TEXT PRIMARY KEY,
                    transcript TEXT NOT NULL,
                    language TEXT,
                    saved_at TEXT NOT NULL,
                    checksum TEXT,
                    FOREIGN KEY(video_id) REFERENCES videos(video_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS transcript_chunks (
                    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id TEXT NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    chunk_text TEXT NOT NULL,
                    token_count INTEGER,
                    source TEXT,
                    created_at TEXT NOT NULL,
                    UNIQUE(video_id, chunk_index),
                    FOREIGN KEY(video_id) REFERENCES videos(video_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS processing_history (
                    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    video_id TEXT NOT NULL,
                    channel_id TEXT,
                    processed_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    notion_page_url TEXT,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    error_text TEXT,
                    metadata TEXT,
                    FOREIGN KEY(video_id) REFERENCES videos(video_id) ON DELETE CASCADE
                );
                """
            )
            self._ensure_file_permissions()

    def _ensure_file_permissions(self) -> None:
        if os.name != "nt" and self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                logger.debug("Unable to tighten SQLite database file permissions.")

    def _execute(self, query: str, params: tuple[Any, ...] = ()) -> int:
        with self._get_connection() as conn:
            cursor = conn.execute(query, params)
            return cursor.rowcount

    def _query(self, query: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._get_connection() as conn:
            cursor = conn.execute(query, params)
            return cursor.fetchall()

    def save_channel(self, channel_data: dict[str, Any]) -> None:
        channel_id = channel_data.get("channel_id")
        if not channel_id:
            raise ValueError("channel_data must include channel_id")

        last_processed = datetime.utcnow().isoformat()
        metadata = json.dumps(channel_data, ensure_ascii=False)

        self._execute(
            """
            INSERT INTO channels (
                channel_id,
                channel_name,
                subscriber_count,
                video_count,
                last_processed,
                metadata
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET
                channel_name=excluded.channel_name,
                subscriber_count=excluded.subscriber_count,
                video_count=excluded.video_count,
                last_processed=excluded.last_processed,
                metadata=excluded.metadata
            """,
            (
                channel_id,
                channel_data.get("channel_name", "Unknown"),
                channel_data.get("subscriber_count"),
                channel_data.get("video_count"),
                last_processed,
                metadata,
            ),
        )
        logger.info("Saved channel %s", channel_data.get("channel_name", channel_id))

    def get_all_channels(self) -> list[ChannelInfo]:
        rows = self._query(
            "SELECT channel_id, channel_name, subscriber_count, video_count, last_processed FROM channels ORDER BY last_processed DESC"
        )
        channels: list[ChannelInfo] = []
        for row in rows:
            channels.append(
                ChannelInfo(
                    channel_id=row["channel_id"],
                    channel_name=row["channel_name"],
                    subscriber_count=row["subscriber_count"],
                    video_count=row["video_count"],
                    last_processed=self._parse_datetime(row["last_processed"]),
                )
            )
        return channels

    def get_channel(self, channel_id: str) -> Optional[ChannelInfo]:
        rows = self._query(
            "SELECT channel_id, channel_name, subscriber_count, video_count, last_processed FROM channels WHERE channel_id = ?",
            (channel_id,),
        )
        if not rows:
            return None

        row = rows[0]
        return ChannelInfo(
            channel_id=row["channel_id"],
            channel_name=row["channel_name"],
            subscriber_count=row["subscriber_count"],
            video_count=row["video_count"],
            last_processed=self._parse_datetime(row["last_processed"]),
        )

    def delete_channel(self, channel_id: str) -> bool:
        cursor = self._execute(
            "DELETE FROM channels WHERE channel_id = ?", (channel_id,)
        )
        deleted = cursor.rowcount > 0
        if deleted:
            logger.info("Deleted channel %s from local storage", channel_id)
        return deleted

    def save_video_metadata(self, video_metadata: dict[str, Any]) -> None:
        video_id = video_metadata.get("video_id")
        if not video_id:
            raise ValueError("video_metadata must include video_id")

        now = datetime.utcnow().isoformat()
        metadata = json.dumps(video_metadata, ensure_ascii=False)

        self._execute(
            """
            INSERT INTO videos (
                video_id,
                channel_id,
                title,
                url,
                published_at,
                duration_seconds,
                view_count,
                transcript_length,
                transcript_checksum,
                metadata,
                created_at,
                updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                channel_id=excluded.channel_id,
                title=excluded.title,
                url=excluded.url,
                published_at=excluded.published_at,
                duration_seconds=excluded.duration_seconds,
                view_count=excluded.view_count,
                transcript_length=excluded.transcript_length,
                transcript_checksum=excluded.transcript_checksum,
                metadata=excluded.metadata,
                updated_at=excluded.updated_at
            """,
            (
                video_id,
                video_metadata.get("channel_id"),
                video_metadata.get("title", "Unknown"),
                video_metadata.get("url", ""),
                self._to_iso(video_metadata.get("published_at")),
                video_metadata.get("duration_seconds"),
                video_metadata.get("view_count"),
                video_metadata.get("transcript_length"),
                video_metadata.get("transcript_checksum"),
                metadata,
                now,
                now,
            ),
        )

    def save_video_transcript(
        self,
        video_id: str,
        transcript: str,
        language: Optional[str] = None,
    ) -> None:
        if not video_id or transcript is None:
            raise ValueError("video_id and transcript are required")

        checksum = self._checksum(transcript)
        saved_at = datetime.utcnow().isoformat()
        self._execute(
            """
            INSERT INTO transcripts (video_id, transcript, language, saved_at, checksum)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(video_id) DO UPDATE SET
                transcript=excluded.transcript,
                language=excluded.language,
                saved_at=excluded.saved_at,
                checksum=excluded.checksum
            """,
            (video_id, transcript, language, saved_at, checksum),
        )
        self._execute(
            """
            UPDATE videos
            SET transcript_length = ?, transcript_checksum = ?
            WHERE video_id = ?
            """,
            (len(transcript), checksum, video_id),
        )

    def save_transcript_chunks(
        self,
        video_id: str,
        chunks: list[str],
        source: str = "transcript_chunker",
    ) -> None:
        if not video_id:
            raise ValueError("video_id is required")

        with self._get_connection() as conn:
            conn.execute(
                "DELETE FROM transcript_chunks WHERE video_id = ?", (video_id,)
            )
            for index, chunk in enumerate(chunks):
                conn.execute(
                    """
                    INSERT INTO transcript_chunks (
                        video_id,
                        chunk_index,
                        chunk_text,
                        token_count,
                        source,
                        created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        video_id,
                        index,
                        chunk,
                        len(chunk),
                        source,
                        datetime.utcnow().isoformat(),
                    ),
                )

        TRANSCRIPT_CHUNKS_LOG.parent.mkdir(parents=True, exist_ok=True)
        with TRANSCRIPT_CHUNKS_LOG.open("a", encoding="utf-8") as log_file:
            log_file.write(
                f"\n[{datetime.now(timezone.utc).isoformat()}] video_id={video_id} "
                f"source={source} chunks={len(chunks)}\n"
            )
            for index, chunk in enumerate(chunks, start=1):
                log_file.write(
                    f"\n--- chunk {index}/{len(chunks)} "
                    f"characters={len(chunk)} ---\n{chunk}\n"
                )

    def record_processing_result(
        self,
        video_id: str,
        channel_id: Optional[str],
        status: str,
        notion_page_url: Optional[str] = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        error: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        if not video_id:
            raise ValueError("video_id is required")

        self._execute(
            """
            INSERT INTO processing_history (
                video_id,
                channel_id,
                processed_at,
                status,
                notion_page_url,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                error_text,
                metadata
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                video_id,
                channel_id,
                datetime.utcnow().isoformat(),
                status,
                notion_page_url,
                prompt_tokens,
                completion_tokens,
                total_tokens,
                error,
                json.dumps(metadata, ensure_ascii=False) if metadata else None,
            ),
        )

    def get_video_history(self, video_id: str) -> list[dict[str, Any]]:
        rows = self._query(
            """
            SELECT history_id, processed_at, status, notion_page_url,
                   prompt_tokens, completion_tokens, total_tokens, error_text, metadata
            FROM processing_history
            WHERE video_id = ?
            ORDER BY processed_at DESC
            """,
            (video_id,),
        )

        history = []
        for row in rows:
            history.append({
                "history_id": row["history_id"],
                "processed_at": self._parse_datetime(row["processed_at"]),
                "status": row["status"],
                "notion_page_url": row["notion_page_url"],
                "prompt_tokens": row["prompt_tokens"],
                "completion_tokens": row["completion_tokens"],
                "total_tokens": row["total_tokens"],
                "error_text": row["error_text"],
                "metadata": json.loads(row["metadata"]) if row["metadata"] else None,
            })
        return history

    def get_transcript(self, video_id: str) -> Optional[str]:
        rows = self._query(
            "SELECT transcript FROM transcripts WHERE video_id = ?",
            (video_id,),
        )
        return rows[0]["transcript"] if rows else None

    def get_transcript_record(self, video_id: str) -> Optional[dict[str, Any]]:
        rows = self._query(
            "SELECT transcript, language, checksum, saved_at FROM transcripts WHERE video_id = ?",
            (video_id,),
        )
        if not rows:
            return None
        row = rows[0]
        return {
            "transcript": row["transcript"],
            "language": row["language"],
            "checksum": row["checksum"],
            "saved_at": self._parse_datetime(row["saved_at"]),
        }

    def get_transcript_chunks(self, video_id: str) -> list[str]:
        rows = self._query(
            "SELECT chunk_text FROM transcript_chunks WHERE video_id = ? ORDER BY chunk_index",
            (video_id,),
        )
        return [row["chunk_text"] for row in rows]

    def _parse_datetime(self, timestamp: Optional[str]) -> Optional[datetime]:
        if not timestamp:
            return None
        try:
            return datetime.fromisoformat(timestamp)
        except ValueError:
            return None

    def _checksum(self, text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _to_iso(self, value: Any) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        return str(value)
