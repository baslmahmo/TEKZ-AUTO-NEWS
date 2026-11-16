from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool
from psycopg.rows import dict_row

from tekz_auto_news.models import NewsArticle


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical_url(value: str) -> str:
    value = value.strip()
    value = re.sub(r"#.*$", "", value)
    value = re.sub(r"([?&])(utm_[^=&]+|fbclid|gclid|mc_cid|mc_eid)=[^&]*", "", value, flags=re.I)
    value = value.replace("?&", "?").rstrip("?&")
    return value


def _fingerprint(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).casefold()
    normalized = "".join(char for char in normalized if char.isalnum() or char.isspace())
    normalized = " ".join(normalized.split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _postgres_sslmode(database_url: str) -> str:
    requested = (conninfo_to_dict(database_url).get("sslmode") or "").lower()
    if requested in {"require", "verify-ca", "verify-full"}:
        return requested
    return "require"


class NewsDatabase:
    """Persistent article history and duplicate guard."""

    def __init__(self, path: Path, database_url: str | None = None) -> None:
        self.path = path
        self.database_url = database_url.strip() if database_url else None
        self.backend = "supabase" if self.database_url else "sqlite"
        self._pool: ConnectionPool | None = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.database_url:
            try:
                self._pool = ConnectionPool(
                    conninfo=self.database_url,
                    kwargs={
                        "row_factory": dict_row,
                        "sslmode": _postgres_sslmode(self.database_url),
                    },
                    min_size=1,
                    max_size=4,
                    timeout=10,
                    open=False,
                )
                self._pool.open(wait=True, timeout=10)
            except Exception:
                self.close()
                raise RuntimeError(
                    "Could not connect to Supabase PostgreSQL. Check the project connection URL and network access."
                ) from None
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _connect(self) -> Any:
        if self.database_url:
            if self._pool is None:
                raise RuntimeError("Supabase PostgreSQL connection pool is not available.")
            return _PostgresConnection(self._pool.connection(timeout=10))
        connection = sqlite3.connect(self.path, timeout=20)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 20000")
        return connection

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def _initialize(self) -> None:
        if self.database_url:
            self._initialize_postgres()
            return

        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    article_url TEXT NOT NULL UNIQUE,
                    fingerprint TEXT NOT NULL UNIQUE,
                    source_name TEXT NOT NULL,
                    original_title TEXT NOT NULL,
                    arabic_title TEXT,
                    arabic_summary TEXT,
                    arabic_hook TEXT,
                    hashtags_json TEXT,
                    post_style TEXT,
                    image_url TEXT,
                    telegram_message_id TEXT,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'processing', 'posted', 'skipped', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    last_attempt_at TEXT,
                    posted_at TEXT,
                    last_error TEXT
                )
                """
            )
            existing_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(articles)").fetchall()
            }
            for column, definition in (
                ("arabic_hook", "TEXT"),
                ("hashtags_json", "TEXT"),
                ("post_style", "TEXT"),
                ("telegram_message_id", "TEXT"),
            ):
                if column not in existing_columns:
                    connection.execute(f"ALTER TABLE articles ADD COLUMN {column} {definition}")

            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS polls (
                    poll_id TEXT PRIMARY KEY,
                    article_url TEXT NOT NULL,
                    question TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    total_voter_count INTEGER NOT NULL DEFAULT 0,
                    results_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status, last_attempt_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_polls_created_at ON polls(created_at)"
            )

    def _initialize_postgres(self) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS articles (
                    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                    article_url TEXT NOT NULL UNIQUE,
                    fingerprint TEXT NOT NULL UNIQUE,
                    source_name TEXT NOT NULL,
                    original_title TEXT NOT NULL,
                    arabic_title TEXT,
                    arabic_summary TEXT,
                    arabic_hook TEXT,
                    hashtags_json TEXT,
                    post_style TEXT,
                    image_url TEXT,
                    telegram_message_id TEXT,
                    status TEXT NOT NULL DEFAULT 'queued'
                        CHECK (status IN ('queued', 'processing', 'posted', 'skipped', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    last_attempt_at TEXT,
                    posted_at TEXT,
                    last_error TEXT
                )
                """
            )
            for column, definition in (
                ("arabic_hook", "TEXT"),
                ("hashtags_json", "TEXT"),
                ("post_style", "TEXT"),
                ("telegram_message_id", "TEXT"),
            ):
                connection.execute(
                    f"ALTER TABLE articles ADD COLUMN IF NOT EXISTS {column} {definition}"
                )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS polls (
                    poll_id TEXT PRIMARY KEY,
                    article_url TEXT NOT NULL,
                    question TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    total_voter_count INTEGER NOT NULL DEFAULT 0,
                    results_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status, last_attempt_at)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_polls_created_at ON polls(created_at)"
            )

    def claim(self, article: NewsArticle, *, retry_after_hours: int = 1) -> bool:
        """Reserve an article for one attempt; posted stories are never claimed again."""
        url = _canonical_url(article.link)
        fingerprint = _fingerprint(article.title)
        now = _utc_now()

        with self._connect() as connection:
            connection.execute("BEGIN" if self.database_url else "BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT id, status, last_attempt_at
                       , last_error
                FROM articles
                WHERE article_url = ? OR fingerprint = ?
                LIMIT 1
                """,
                (url, fingerprint),
            ).fetchone()

            if row:
                if row["status"] in {"posted", "skipped"}:
                    return False
                last_attempt = row["last_attempt_at"]
                last_error = str(row["last_error"] or "").lower()
                bypass_retry_window = any(
                    marker in last_error
                    for marker in (
                        "credit_balance_exhausted",
                        "insufficient_quota",
                        "openai api credits are exhausted",
                        "insufficient credits",
                        "credits exhausted",
                        "payment required",
                        "not enough rights",
                        "telegram permission",
                        "bot was kicked",
                        "bot was blocked",
                        "chat not found",
                    )
                )
                if last_attempt and not bypass_retry_window:
                    try:
                        attempted_at = datetime.fromisoformat(last_attempt)
                    except ValueError:
                        attempted_at = now - timedelta(days=1)
                    if now - attempted_at < timedelta(hours=retry_after_hours):
                        return False
                connection.execute(
                    """
                    UPDATE articles
                    SET status = 'processing', attempts = attempts + 1,
                        last_attempt_at = ?, last_error = NULL
                    WHERE id = ?
                    """,
                    (now.isoformat(), row["id"]),
                )
                return True

            connection.execute(
                """
                INSERT INTO articles (
                    article_url, fingerprint, source_name, original_title,
                    status, attempts, first_seen_at, last_attempt_at
                )
                VALUES (?, ?, ?, ?, 'processing', 1, ?, ?)
                """,
                (url, fingerprint, article.source_name, article.title, now.isoformat(), now.isoformat()),
            )
            return True

    def mark_posted(
        self,
        article: NewsArticle,
        arabic_title: str,
        arabic_summary: str,
        image_url: str,
        *,
        arabic_hook: str = "",
        hashtags: tuple[str, ...] = (),
        message_id: str | None = None,
        post_style: str = "blog_story",
    ) -> None:
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE articles
                SET status = 'posted', arabic_title = ?, arabic_summary = ?,
                    arabic_hook = ?, hashtags_json = ?, post_style = ?, image_url = ?,
                    telegram_message_id = ?, posted_at = ?, last_error = NULL
                WHERE article_url = ? OR fingerprint = ?
                """,
                (
                    arabic_title,
                    arabic_summary,
                    arabic_hook,
                    json.dumps(hashtags, ensure_ascii=False),
                    post_style,
                    image_url,
                    message_id,
                    _utc_now().isoformat(),
                    _canonical_url(article.link),
                    _fingerprint(article.title),
                ),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Could not mark the published article in the history database.")

    def mark_skipped(self, article: NewsArticle, reason: str) -> None:
        self._update_status(article, "skipped", reason[:800])

    def mark_failed(self, article: NewsArticle, reason: str) -> None:
        self._update_status(article, "failed", reason[:800])

    def _update_status(self, article: NewsArticle, status: str, error: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE articles
                SET status = ?, last_error = ?
                WHERE article_url = ? OR fingerprint = ?
                """,
                (status, error, _canonical_url(article.link), _fingerprint(article.title)),
            )

    def posted_count(self) -> int:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS total FROM articles WHERE status = 'posted'"
            ).fetchone()
        return int(row["total"])

    def recent_post_styles(self, limit: int = 2) -> list[str]:
        limit = max(1, min(limit, 10))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT post_style
                FROM articles
                WHERE status = 'posted' AND post_style IS NOT NULL
                ORDER BY posted_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(row["post_style"]) for row in rows]

    def record_poll(self, article: NewsArticle, poll: dict) -> None:
        poll_id = str(poll.get("id", "")).strip()
        question = str(poll.get("question", "")).strip()
        if not poll_id or not question:
            raise ValueError("Telegram returned an incomplete poll.")
        options = poll.get("options", [])
        now = _utc_now().isoformat()
        with self._connect() as connection:
            if self.database_url:
                connection.execute(
                    """
                    INSERT INTO polls (
                        poll_id, article_url, question, options_json,
                        total_voter_count, results_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(poll_id) DO UPDATE SET
                        article_url = CASE
                            WHEN excluded.article_url <> '' THEN excluded.article_url
                            ELSE polls.article_url
                        END,
                        question = excluded.question,
                        options_json = CASE
                            WHEN polls.total_voter_count > excluded.total_voter_count
                            THEN polls.options_json ELSE excluded.options_json
                        END,
                        total_voter_count = GREATEST(
                            polls.total_voter_count, excluded.total_voter_count
                        ),
                        results_json = CASE
                            WHEN polls.total_voter_count > excluded.total_voter_count
                            THEN polls.results_json ELSE excluded.results_json
                        END,
                        created_at = LEAST(polls.created_at, excluded.created_at),
                        updated_at = GREATEST(polls.updated_at, excluded.updated_at)
                    """,
                    (
                        poll_id,
                        _canonical_url(article.link),
                        question,
                        json.dumps(options, ensure_ascii=False),
                        int(poll.get("total_voter_count", 0)),
                        json.dumps(poll, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                return

            connection.execute(
                """
                INSERT INTO polls (
                    poll_id, article_url, question, options_json,
                    total_voter_count, results_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(poll_id) DO UPDATE SET
                    article_url = CASE
                        WHEN excluded.article_url <> '' THEN excluded.article_url
                        ELSE polls.article_url
                    END,
                    question = excluded.question,
                    options_json = CASE
                        WHEN polls.total_voter_count > excluded.total_voter_count
                        THEN polls.options_json ELSE excluded.options_json
                    END,
                    total_voter_count = MAX(polls.total_voter_count, excluded.total_voter_count),
                    results_json = CASE
                        WHEN polls.total_voter_count > excluded.total_voter_count
                        THEN polls.results_json ELSE excluded.results_json
                    END,
                    created_at = MIN(polls.created_at, excluded.created_at),
                    updated_at = MAX(polls.updated_at, excluded.updated_at)
                """,
                (
                    poll_id,
                    _canonical_url(article.link),
                    question,
                    json.dumps(options, ensure_ascii=False),
                    int(poll.get("total_voter_count", 0)),
                    json.dumps(poll, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def update_poll(self, poll: dict) -> None:
        poll_id = str(poll.get("id", "")).strip()
        if not poll_id:
            return
        now = _utc_now().isoformat()
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO polls (
                    poll_id, article_url, question, options_json,
                    total_voter_count, results_json, created_at, updated_at
                )
                VALUES (?, '', ?, ?, ?, ?, ?, ?)
                ON CONFLICT(poll_id) DO UPDATE SET
                    question = excluded.question,
                    options_json = excluded.options_json,
                    total_voter_count = excluded.total_voter_count,
                    results_json = excluded.results_json,
                    updated_at = excluded.updated_at
                """,
                (
                    poll_id,
                    str(poll.get("question", "")),
                    json.dumps(poll.get("options", []), ensure_ascii=False),
                    int(poll.get("total_voter_count", 0)),
                    json.dumps(poll, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def poll_created_within(self, hours: int) -> bool:
        cutoff = (_utc_now() - timedelta(hours=hours)).isoformat()
        with self._connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM polls WHERE created_at >= ? LIMIT 1",
                (cutoff,),
            ).fetchone()
        return row is not None

    def stats(self) -> dict[str, int | str | None]:
        with self._connect() as connection:
            article_row = connection.execute(
                """
                SELECT COUNT(*) AS posted,
                       MAX(posted_at) AS last_posted_at
                FROM articles
                WHERE status = 'posted'
                """
            ).fetchone()
            attempts_row = connection.execute(
                "SELECT COALESCE(SUM(attempts), 0) AS attempts FROM articles"
            ).fetchone()
            poll_row = connection.execute(
                """
                SELECT COUNT(*) AS polls,
                       COALESCE(SUM(total_voter_count), 0) AS votes
                FROM polls
                """
            ).fetchone()
        return {
            "posted": int(article_row["posted"]),
            "attempts": int(attempts_row["attempts"]),
            "last_posted_at": article_row["last_posted_at"],
            "polls": int(poll_row["polls"]),
            "votes": int(poll_row["votes"]),
        }

    def is_empty(self) -> bool:
        with self._connect() as connection:
            row = connection.execute("SELECT 1 FROM articles LIMIT 1").fetchone()
        return row is None

    def mark_initial_backlog_skipped(self, articles: list[NewsArticle]) -> None:
        """Remember first-run backlog without sending it to the channel later."""
        if not articles:
            return
        now = _utc_now().isoformat()
        with self._connect() as connection:
            if self.database_url:
                connection.executemany(
                    """
                    INSERT INTO articles (
                        article_url, fingerprint, source_name, original_title,
                        status, attempts, first_seen_at, last_error
                    )
                    VALUES (?, ?, ?, ?, 'skipped', 0, ?, 'Initial backlog skipped to prevent a burst of posts.')
                    ON CONFLICT DO NOTHING
                    """,
                    [
                        (
                            _canonical_url(article.link),
                            _fingerprint(article.title),
                            article.source_name,
                            article.title,
                            now,
                        )
                        for article in articles
                    ],
                )
                return

            connection.executemany(
                """
                INSERT OR IGNORE INTO articles (
                    article_url, fingerprint, source_name, original_title,
                    status, attempts, first_seen_at, last_error
                )
                VALUES (?, ?, ?, ?, 'skipped', 0, ?, 'Initial backlog skipped to prevent a burst of posts.')
                """,
                [
                    (
                        _canonical_url(article.link),
                        _fingerprint(article.title),
                        article.source_name,
                        article.title,
                        now,
                    )
                    for article in articles
                ],
            )

    def migrate_sqlite_history(self, source_path: Path) -> dict[str, int]:
        """Copy existing SQLite history into Supabase without overwriting remote rows."""
        if not self.database_url:
            raise RuntimeError("Set SUPABASE_DATABASE_URL before migrating history.")
        if not source_path.is_file():
            raise FileNotFoundError(f"SQLite history file not found: {source_path}")

        source = sqlite3.connect(source_path)
        source.row_factory = sqlite3.Row
        try:
            article_rows = source.execute("SELECT * FROM articles").fetchall()
            existing_tables = {
                row["name"]
                for row in source.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            poll_rows = (
                source.execute("SELECT * FROM polls").fetchall()
                if "polls" in existing_tables
                else []
            )
        finally:
            source.close()

        article_columns = (
            "article_url",
            "fingerprint",
            "source_name",
            "original_title",
            "arabic_title",
            "arabic_summary",
            "arabic_hook",
            "hashtags_json",
            "post_style",
            "image_url",
            "telegram_message_id",
            "status",
            "attempts",
            "first_seen_at",
            "last_attempt_at",
            "posted_at",
            "last_error",
        )
        article_defaults = {
            "arabic_hook": None,
            "hashtags_json": None,
            "post_style": None,
            "telegram_message_id": None,
            "arabic_title": None,
            "arabic_summary": None,
            "image_url": None,
            "last_attempt_at": None,
            "posted_at": None,
            "last_error": None,
            "status": "queued",
            "attempts": 0,
        }
        article_sql = f"""
            INSERT INTO articles ({", ".join(article_columns)})
            VALUES ({", ".join("?" for _ in article_columns)})
            ON CONFLICT DO NOTHING
        """
        poll_columns = (
            "poll_id",
            "article_url",
            "question",
            "options_json",
            "total_voter_count",
            "results_json",
            "created_at",
            "updated_at",
        )
        poll_sql = f"""
            INSERT INTO polls ({", ".join(poll_columns)})
            VALUES ({", ".join("?" for _ in poll_columns)})
            ON CONFLICT (poll_id) DO UPDATE SET
                article_url = CASE
                    WHEN excluded.article_url <> '' THEN excluded.article_url
                    ELSE polls.article_url
                END,
                question = excluded.question,
                options_json = CASE
                    WHEN polls.total_voter_count > excluded.total_voter_count
                    THEN polls.options_json ELSE excluded.options_json
                END,
                total_voter_count = GREATEST(
                    polls.total_voter_count, excluded.total_voter_count
                ),
                results_json = CASE
                    WHEN polls.total_voter_count > excluded.total_voter_count
                    THEN polls.results_json ELSE excluded.results_json
                END,
                created_at = LEAST(polls.created_at, excluded.created_at),
                updated_at = GREATEST(polls.updated_at, excluded.updated_at)
        """

        with self._connect() as connection:
            for row in article_rows:
                values = {
                    key: row[key] if key in row.keys() else article_defaults.get(key)
                    for key in article_columns
                }
                connection.execute(article_sql, tuple(values[key] for key in article_columns))
            for row in poll_rows:
                values = {key: row[key] for key in poll_columns if key in row.keys()}
                if not all(key in values for key in poll_columns):
                    continue
                connection.execute(poll_sql, tuple(values[key] for key in poll_columns))

        return {"articles": len(article_rows), "polls": len(poll_rows)}


class _PostgresConnection:
    """Small adapter for the qmark SQL already used by the SQLite implementation."""

    def __init__(self, pooled_connection: Any) -> None:
        self._pooled_connection = pooled_connection
        self._connection: Any | None = None

    def __enter__(self) -> "_PostgresConnection":
        self._connection = self._pooled_connection.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> Any:
        return self._pooled_connection.__exit__(exc_type, exc_value, traceback)

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> Any:
        if self._connection is None:
            raise RuntimeError("PostgreSQL connection must be entered before executing queries.")
        return self._connection.execute(query.replace("?", "%s"), params)

    def executemany(self, query: str, params: list[tuple[Any, ...]]) -> Any:
        if self._connection is None:
            raise RuntimeError("PostgreSQL connection must be entered before executing queries.")
        cursor = self._connection.cursor()
        cursor.executemany(query.replace("?", "%s"), params)
        return cursor