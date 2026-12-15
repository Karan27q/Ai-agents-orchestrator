"""
Lightweight, versioned schema migration runner tracked in ``schema_migrations``.

Replaces ad-hoc column checks with ordered, idempotent migrations that work
across both SQLite and PostgreSQL.
"""

from datetime import datetime
from typing import Callable, List, Tuple

from sqlalchemy import text
from sqlalchemy.engine import Engine

import database
import vector_store


def _ensure_migrations_table(conn) -> None:
    conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "  version VARCHAR(128) PRIMARY KEY,"
            "  applied_at TIMESTAMP NOT NULL"
            ")"
        )
    )


def _sqlite_column_exists(conn, table_name: str, column_name: str) -> bool:
    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).mappings().all()
    return any(row["name"] == column_name for row in rows)


def _m0001_legacy_columns(db_engine: Engine) -> None:
    database.ensure_schema_columns()


def _m0002_user_token_version(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        if db_engine.dialect.name == "sqlite":
            exists = conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='users' LIMIT 1")
            ).fetchone()
            if exists and not _sqlite_column_exists(conn, "users", "token_version"):
                conn.execute(text("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"))
        else:
            if conn.execute(text("SELECT to_regclass('public.users')")).scalar():
                conn.execute(
                    text("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0")
                )


def _m0003_pgvector_hnsw_index(db_engine: Engine) -> None:
    if db_engine.dialect.name != "postgresql":
        return
    try:
        vector_store.ensure_pgvector_hnsw_index(db_engine)
    except Exception as exc:
        print(f"[MIGRATIONS] Note: could not create HNSW index on document_chunks: {exc}")


MIGRATIONS: List[Tuple[str, Callable[[Engine], None]]] = [
    ("0001_legacy_columns_and_backfills", _m0001_legacy_columns),
    ("0002_user_token_version", _m0002_user_token_version),
    ("0003_pgvector_hnsw_index", _m0003_pgvector_hnsw_index),
]


def get_applied_migrations(db_engine: Engine) -> List[str]:
    with db_engine.begin() as conn:
        _ensure_migrations_table(conn)
        rows = conn.execute(text("SELECT version FROM schema_migrations ORDER BY version ASC")).fetchall()
        return [row[0] for row in rows]


def run_migrations(db_engine: Engine) -> List[str]:
    """Apply all pending migrations in order and return the list of newly applied versions."""
    applied = set(get_applied_migrations(db_engine))
    newly_applied: List[str] = []

    for version, fn in MIGRATIONS:
        if version in applied:
            continue
        fn(db_engine)
        with db_engine.begin() as conn:
            _ensure_migrations_table(conn)
            conn.execute(
                text("INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :ts)"),
                {"v": version, "ts": datetime.utcnow()},
            )
        newly_applied.append(version)

    return newly_applied
