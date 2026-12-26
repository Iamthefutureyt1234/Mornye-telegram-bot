"""SQLite connection and schema migrations.

The bot owns its database (jobs, preferences, history).  Migrations are plain
numbered SQL scripts stored in :data:`MIGRATIONS`; the applied version is
tracked in the ``schema_migrations`` table, and the whole mechanism is
append-only - never edit a shipped migration, add a new numbered one.
"""

from __future__ import annotations

import time
from pathlib import Path

import aiosqlite

MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE IF NOT EXISTS parent_jobs (
        id TEXT PRIMARY KEY,
        telegram_user_id INTEGER NOT NULL,
        chat_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        request_type TEXT NOT NULL DEFAULT 'unknown',
        title TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        error_category TEXT,
        error_message TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_parent_user_status
        ON parent_jobs(telegram_user_id, status);
    CREATE INDEX IF NOT EXISTS idx_parent_status_created
        ON parent_jobs(status, created_at);

    CREATE TABLE IF NOT EXISTS item_jobs (
        id TEXT PRIMARY KEY,
        parent_id TEXT NOT NULL REFERENCES parent_jobs(id),
        item_index INTEGER NOT NULL,
        remote_ref TEXT NOT NULL DEFAULT '',
        title TEXT NOT NULL DEFAULT '',
        performer TEXT NOT NULL DEFAULT '',
        duration_s REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        error_category TEXT,
        error_message TEXT,
        output_filename TEXT,
        output_size INTEGER,
        output_format TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        UNIQUE(parent_id, item_index)
    );
    CREATE INDEX IF NOT EXISTS idx_item_parent ON item_jobs(parent_id);
    CREATE INDEX IF NOT EXISTS idx_item_status ON item_jobs(status, created_at);

    CREATE TABLE IF NOT EXISTS user_prefs (
        telegram_user_id INTEGER NOT NULL,
        pref_key TEXT NOT NULL,
        pref_value TEXT NOT NULL,
        PRIMARY KEY (telegram_user_id, pref_key)
    );

    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at REAL NOT NULL
    );
    """,
    2: "ALTER TABLE parent_jobs ADD COLUMN status_message_id INTEGER",
    # Exactly-once terminal notification claim.  Existing rows default to 1
    # (assumed already notified) so an upgrade never re-notifies history;
    # newly created parents are inserted with 0 explicitly.
    3: "ALTER TABLE parent_jobs ADD COLUMN terminal_notified INTEGER NOT NULL DEFAULT 1",
}


class DatabaseError(Exception):
    """Raised when a persistence operation fails."""


async def open_database(path: Path) -> aiosqlite.Connection:
    """Open (and create) the bot database, applying pending migrations."""
    path = path.expanduser()
    if path.parent and not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = await aiosqlite.connect(str(path), isolation_level=None)
    conn.row_factory = aiosqlite.Row
    await conn.execute("PRAGMA journal_mode=WAL")
    await conn.execute("PRAGMA foreign_keys=ON")
    await conn.execute("PRAGMA busy_timeout=5000")
    await apply_migrations(conn)
    return conn


async def apply_migrations(conn: aiosqlite.Connection) -> None:
    """Apply every pending migration in version order.

    Statements run one-by-one in autocommit mode.  Every statement in a
    migration is idempotent (``CREATE ... IF NOT EXISTS``), so a process
    that dies mid-migration will simply re-apply it on the next start and
    finish; the version row is written only after the script is complete.
    """
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
    )
    cursor = await conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations")
    row = await cursor.fetchone()
    current = int(row["v"]) if row else 0

    for version in sorted(MIGRATIONS):
        if version <= current:
            continue
        for statement in MIGRATIONS[version].split(";"):
            statement = statement.strip()
            if not statement:
                continue
            # ALTER ... ADD COLUMN is not idempotent: a crash between the
            # ALTER and the version row must not crash-loop the next start.
            m = __import__("re").match(
                r"ALTER TABLE (\w+) ADD COLUMN (\w+)", statement, __import__("re").I
            )
            if m:
                cur = await conn.execute(f"PRAGMA table_info({m.group(1)})")
                cols = {row[1] for row in await cur.fetchall()}
                if m.group(2) in cols:
                    continue
            await conn.execute(statement)
        await conn.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, time.time()),
        )
