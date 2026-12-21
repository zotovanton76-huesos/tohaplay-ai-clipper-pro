import logging
import re
from urllib.parse import parse_qs, urlparse

import psycopg

from .config import settings

logger = logging.getLogger(__name__)

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS clipper_processed_sources (
    source_id TEXT PRIMARY KEY,
    source_url TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing', 'completed', 'failed')),
    user_id BIGINT NOT NULL,
    worker_id INTEGER NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
)
"""

CREATE_CLIPS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS clipper_processed_clips (
    id BIGSERIAL PRIMARY KEY,
    source_id TEXT NOT NULL,
    start_seconds INTEGER NOT NULL,
    end_seconds INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed'
        CHECK (status IN ('processing', 'completed', 'failed')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ,
    UNIQUE (source_id, start_seconds, end_seconds)
)
"""


def _database_url():
    if not settings.database_url:
        raise RuntimeError(
            "PostgreSQL не подключён. Добавь Railway PostgreSQL и переменную "
            "DATABASE_URL в сервис TohaPlay AI Clipper PRO."
        )
    return settings.database_url


def _connect():
    return psycopg.connect(_database_url(), connect_timeout=10)


def extract_youtube_video_id(url):
    parsed = urlparse(str(url).strip())
    host = (parsed.hostname or "").lower()
    video_id = None

    if host in ("youtu.be", "www.youtu.be"):
        video_id = parsed.path.strip("/").split("/")[0]
    elif host == "youtube.com" or host.endswith(".youtube.com"):
        query_id = parse_qs(parsed.query).get("v", [None])[0]
        if query_id:
            video_id = query_id
        else:
            parts = [part for part in parsed.path.split("/") if part]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
                video_id = parts[1]

    if not video_id or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError(
            "Не удалось определить ID исходного YouTube-видео. "
            "Пришли обычную ссылку youtube.com/watch или youtu.be."
        )
    return video_id


def init_storage():
    if not settings.database_url:
        logger.warning(
            "DATABASE_URL is not configured. Video processing will be blocked "
            "until persistent duplicate protection is connected."
        )
        return False

    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(CREATE_TABLE_SQL)
            cursor.execute(CREATE_CLIPS_TABLE_SQL)
    logger.info("Persistent processed-video history is ready.")
    return True


def claim_source(source_url, user_id, worker_id):
    source_id = extract_youtube_video_id(source_url)
    sql = """
    INSERT INTO clipper_processed_sources
        (source_id, source_url, status, user_id, worker_id)
    VALUES (%s, %s, 'processing', %s, %s)
    ON CONFLICT (source_id) DO UPDATE
    SET source_url = EXCLUDED.source_url,
        status = 'processing',
        user_id = EXCLUDED.user_id,
        worker_id = EXCLUDED.worker_id,
        updated_at = NOW(),
        completed_at = NULL
    WHERE clipper_processed_sources.status IN ('failed', 'completed')
       OR (
            clipper_processed_sources.status = 'processing'
            AND clipper_processed_sources.updated_at < NOW() - INTERVAL '6 hours'
       )
    RETURNING source_id
    """
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (source_id, str(source_url), int(user_id), int(worker_id)))
            row = cursor.fetchone()
    return row[0] if row else None


def mark_source_completed(source_id):
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE clipper_processed_sources
                SET status = 'completed', updated_at = NOW(), completed_at = NOW()
                WHERE source_id = %s
                """,
                (source_id,),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Не удалось сохранить завершение обработки видео.")


def mark_source_failed(source_id):
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE clipper_processed_sources
                SET status = 'failed', updated_at = NOW()
                WHERE source_id = %s AND status = 'processing'
                """,
                (source_id,),
            )


def get_completed_ranges(source_id):
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT start_seconds, end_seconds
                FROM clipper_processed_clips
                WHERE source_id = %s AND status = 'completed'
                ORDER BY start_seconds
                """,
                (source_id,),
            )
            return [
                {"start_seconds": int(row[0]), "end_seconds": int(row[1])}
                for row in cursor.fetchall()
            ]


def mark_clip_completed(source_id, start_seconds, end_seconds):
    with _connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO clipper_processed_clips
                    (source_id, start_seconds, end_seconds, status, completed_at)
                VALUES (%s, %s, %s, 'completed', NOW())
                ON CONFLICT (source_id, start_seconds, end_seconds)
                DO UPDATE SET status = 'completed', completed_at = NOW()
                """,
                (source_id, int(start_seconds), int(end_seconds)),
            )
