from __future__ import annotations

import sqlite3
import unittest
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from psycopg.rows import dict_row

from tekz_auto_news.config import load_settings
from tekz_auto_news.database import NewsDatabase, _PostgresConnection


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

    def test_postgres_adapter_translates_qmark_parameters(self) -> None:
        raw_connection = Mock()

        with patch("tekz_auto_news.database.psycopg.connect", return_value=raw_connection) as connect:
            connection = _PostgresConnection("postgresql://example.invalid/db")
            connection.execute("SELECT * FROM articles WHERE id = ?", (7,))

        connect.assert_called_once_with(
            "postgresql://example.invalid/db",
            row_factory=dict_row,
        )
        raw_connection.execute.assert_called_once_with(
            "SELECT * FROM articles WHERE id = %s",
            (7,),
        )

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
