from __future__ import annotations

import sqlite3
import unittest
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from psycopg.rows import dict_row

from tekz_auto_news.config import load_settings
from tekz_auto_news.database import NewsDatabase, _PostgresConnection, _postgres_sslmode


class SupabaseDatabaseTests(unittest.TestCase):
    def test_supabase_url_is_loaded_and_validated(self) -> None:
        required_env = {
            "OPENROUTER_API_KEY": "test",
            "TELEGRAM_BOT_TOKEN": "test",
            "TELEGRAM_CHAT_ID": "@test",
            "TELEGRAM_CHANNEL_URL": "https://t.me/test_channel",
            "TELEGRAM_GROUP_URL": "https://t.me/test_group",
        }

        with patch.dict(
            os.environ,
            {**required_env, "SUPABASE_DATABASE_URL": "postgresql://example.invalid/db"},
            clear=True,
        ):
            settings = load_settings()
        self.assertEqual(
            settings.supabase_database_url,
            "postgresql://example.invalid/db",
        )

        with patch.dict(
            os.environ,
            {**required_env, "SUPABASE_DATABASE_URL": "https://example.invalid"},
            clear=True,
        ):
            with self.assertRaisesRegex(ValueError, "PostgreSQL connection URL"):
                load_settings()

    def test_missing_supabase_url_fails_closed_instead_of_using_sqlite(self) -> None:
        required_env = {
            "OPENROUTER_API_KEY": "test",
            "TELEGRAM_BOT_TOKEN": "test",
            "TELEGRAM_CHAT_ID": "@test",
            "TELEGRAM_CHANNEL_URL": "https://t.me/test_channel",
            "TELEGRAM_GROUP_URL": "https://t.me/test_group",
        }
        with patch.dict(os.environ, required_env, clear=True):
            with self.assertRaisesRegex(ValueError, "refusing to use SQLite"):
                load_settings()

    def test_supabase_ssl_is_required_without_weakening_stronger_modes(self) -> None:
        self.assertEqual(
            _postgres_sslmode("postgresql://example.invalid/db"),
            "require",
        )
        self.assertEqual(
            _postgres_sslmode("postgresql://example.invalid/db?sslmode=disable"),
            "require",
        )
        self.assertEqual(
            _postgres_sslmode("postgresql://example.invalid/db?sslmode=verify-full"),
            "verify-full",
        )

    def test_postgres_adapter_translates_qmark_parameters(self) -> None:
        raw_connection = Mock()
        pooled_connection = Mock()
        pooled_connection.__enter__ = Mock(return_value=raw_connection)
        pooled_connection.__exit__ = Mock(return_value=False)

        with _PostgresConnection(pooled_connection) as connection:
            connection.execute("SELECT * FROM articles WHERE id = ?", (7,))

        raw_connection.execute.assert_called_once_with(
            "SELECT * FROM articles WHERE id = %s",
            (7,),
        )
        pooled_connection.__enter__.assert_called_once()
        pooled_connection.__exit__.assert_called_once()

    def test_supabase_startup_does_not_import_or_modify_sqlite_history(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "legacy.sqlite"
            with sqlite3.connect(source_path) as source:
                source.execute(
                    "CREATE TABLE articles (article_url TEXT PRIMARY KEY, original_title TEXT)"
                )
                source.execute(
                    "INSERT INTO articles VALUES (?, ?)",
                    ("https://example.com/kept", "Existing local history"),
                )

            with (
                patch("tekz_auto_news.database.ConnectionPool") as pool_factory,
                patch.object(NewsDatabase, "_initialize_postgres"),
                patch.object(NewsDatabase, "migrate_sqlite_history") as migrate,
            ):
                database = NewsDatabase(source_path, "postgresql://example.invalid/db")
                database.close()

            migrate.assert_not_called()
            pool_factory.return_value.open.assert_called_once_with(wait=True, timeout=10)
            with sqlite3.connect(source_path) as source:
                row = source.execute(
                    "SELECT original_title FROM articles WHERE article_url = ?",
                    ("https://example.com/kept",),
                ).fetchone()
            self.assertEqual(row[0], "Existing local history")

    def test_sqlite_history_migration_preserves_rows_without_overwriting(self) -> None:
        with TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "legacy.sqlite"
            with sqlite3.connect(source_path) as source:
                source.execute(
                    """
                    CREATE TABLE articles (
                        id INTEGER PRIMARY KEY,
                        article_url TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        source_name TEXT NOT NULL,
                        original_title TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempts INTEGER NOT NULL,
                        first_seen_at TEXT NOT NULL
                    )
                    """
                )
                source.execute(
                    """
                    INSERT INTO articles (
                        article_url, fingerprint, source_name, original_title,
                        status, attempts, first_seen_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "https://example.com/story",
                        "fingerprint",
                        "Example Feed",
                        "Example story",
                        "posted",
                        1,
                        "2026-11-15T10:00:00+00:00",
                    ),
                )
                source.execute(
                    """
                    CREATE TABLE polls (
                        poll_id TEXT PRIMARY KEY,
                        article_url TEXT NOT NULL,
                        question TEXT NOT NULL,
                        options_json TEXT NOT NULL,
                        total_voter_count INTEGER NOT NULL,
                        results_json TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                source.execute(
                    """
                    INSERT INTO polls VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "poll-1",
                        "https://example.com/story",
                        "A question",
                        "[]",
                        3,
                        "{}",
                        "2026-11-15T10:00:00+00:00",
                        "2026-11-15T10:00:00+00:00",
                    ),
                )

            database = NewsDatabase.__new__(NewsDatabase)
            database.database_url = "postgresql://example.invalid/db"
            database._pool = Mock()
            postgres = Mock()
            postgres.__enter__ = Mock(return_value=postgres)
            postgres.__exit__ = Mock(return_value=False)

            with patch(
                "tekz_auto_news.database._PostgresConnection",
                return_value=postgres,
            ):
                result = database.migrate_sqlite_history(source_path)

        self.assertEqual(result, {"articles": 1, "polls": 1})
        self.assertEqual(postgres.execute.call_count, 2)
        article_sql, article_values = postgres.execute.call_args_list[0].args
        poll_sql, poll_values = postgres.execute.call_args_list[1].args
        self.assertIn("ON CONFLICT DO NOTHING", article_sql)
        self.assertEqual(article_values[0], "https://example.com/story")
        self.assertEqual(article_values[6], None)  # Legacy rows have no arabic_hook.
        self.assertIn("ON CONFLICT (poll_id) DO UPDATE", poll_sql)
        self.assertIn("GREATEST", poll_sql)
        self.assertEqual(poll_values[0], "poll-1")


if __name__ == "__main__":
    unittest.main()
