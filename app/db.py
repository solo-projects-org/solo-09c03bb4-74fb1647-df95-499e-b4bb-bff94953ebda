"""SQLite 连接管理与表结构。"""
import sqlite3

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ref        TEXT NOT NULL,
    kind       TEXT NOT NULL CHECK (kind IN ('training', 'eval')),
    issue      TEXT NOT NULL,
    edition    TEXT NOT NULL,
    page_start INTEGER NOT NULL,
    page_end   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mapping_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('active', 'rejected')),
    note          TEXT DEFAULT '',
    reject_reason TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mapping_entries (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL REFERENCES mapping_versions(id),
    issue      TEXT NOT NULL,
    edition    TEXT NOT NULL,
    facs_page  INTEGER NOT NULL,
    base_page  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS migration_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    issue         TEXT NOT NULL,
    src_edition   TEXT NOT NULL,
    dst_edition   TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('applied', 'rejected', 'stale')),
    mapping_version INTEGER,
    note          TEXT DEFAULT '',
    reject_reason TEXT DEFAULT '',
    plan_json     TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_entries_issue_kind ON entries(issue, kind);
CREATE INDEX IF NOT EXISTS idx_mapping_version    ON mapping_entries(version_id);
CREATE INDEX IF NOT EXISTS idx_migration_batches  ON migration_batches(issue);
"""


def connect(path):
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # WAL：慢下载（读）期间允许换表（写）并发进行。
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def init_db(conn):
    conn.executescript(SCHEMA)
    conn.commit()


def init_app(app):
    app.teardown_appcontext(close_db)


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DB_PATH"])
    return g.db


def close_db(error=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()
