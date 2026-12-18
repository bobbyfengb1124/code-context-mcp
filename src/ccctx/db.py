"""SQLite connection and schema migrations.

Each step that needs new tables/columns appends one script to MIGRATIONS;
PRAGMA user_version records how many have been applied.
"""

import os
import sqlite3
from pathlib import Path

MIGRATIONS = [
    # 1: repositories, files, symbols
    """
    CREATE TABLE repos (
        id         INTEGER PRIMARY KEY,
        name       TEXT NOT NULL UNIQUE,
        path       TEXT NOT NULL,
        last_sha   TEXT,
        indexed_at TEXT
    );
    CREATE TABLE files (
        id       INTEGER PRIMARY KEY,
        repo_id  INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
        path     TEXT NOT NULL,          -- repo-relative, forward slashes
        language TEXT,
        UNIQUE (repo_id, path)
    );
    CREATE TABLE symbols (
        id         INTEGER PRIMARY KEY,
        repo_id    INTEGER NOT NULL REFERENCES repos(id) ON DELETE CASCADE,
        file_id    INTEGER REFERENCES files(id) ON DELETE CASCADE,  -- NULL only for wiki pages
        path       TEXT NOT NULL,
        language   TEXT,
        name       TEXT NOT NULL,
        kind       TEXT NOT NULL,        -- function | method | class | window | wiki
        start_line INTEGER NOT NULL,
        end_line   INTEGER NOT NULL,
        commit_sha TEXT,
        code       TEXT NOT NULL
    );
    CREATE INDEX symbols_repo ON symbols(repo_id);
    CREATE INDEX symbols_file ON symbols(file_id);
    CREATE INDEX symbols_name ON symbols(name);
    """,
    # 2: embeddings (existing rows get NULL until re-ingested)
    """
    ALTER TABLE symbols ADD COLUMN search_text TEXT;
    ALTER TABLE symbols ADD COLUMN embedding BLOB;  -- 384 x float32, unit length
    """,
    # 3: keyword index over symbols (external content: text is read from symbols, not copied)
    """
    CREATE VIRTUAL TABLE symbols_fts USING fts5(name, search_text, content='symbols', content_rowid='id');
    CREATE TRIGGER symbols_fts_ai AFTER INSERT ON symbols BEGIN
        INSERT INTO symbols_fts(rowid, name, search_text) VALUES (new.id, new.name, new.search_text);
    END;
    CREATE TRIGGER symbols_fts_ad AFTER DELETE ON symbols BEGIN
        INSERT INTO symbols_fts(symbols_fts, rowid, name, search_text)
        VALUES ('delete', old.id, old.name, old.search_text);
    END;
    CREATE TRIGGER symbols_fts_au AFTER UPDATE ON symbols BEGIN
        INSERT INTO symbols_fts(symbols_fts, rowid, name, search_text)
        VALUES ('delete', old.id, old.name, old.search_text);
        INSERT INTO symbols_fts(rowid, name, search_text) VALUES (new.id, new.name, new.search_text);
    END;
    INSERT INTO symbols_fts(symbols_fts) VALUES ('rebuild');
    """,
    # 4: per-file content fingerprint for incremental ingest (NULL rows are re-indexed once)
    """
    ALTER TABLE files ADD COLUMN content_hash TEXT;
    """,
    # 5: code graph. refs = raw calls/imports per file (kept across ingests); imports and calls
    # = their resolved targets, rebuilt for the whole repo after every ingest.
    """
    ALTER TABLE files ADD COLUMN graph_version INTEGER NOT NULL DEFAULT 0;  -- below current: re-extract refs
    CREATE TABLE refs (
        file_id   INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        kind      TEXT NOT NULL,     -- call | import | import-sub
        line      INTEGER NOT NULL,
        name      TEXT NOT NULL,     -- callee name, or module/path as written
        qualifier TEXT               -- call receiver (self, mod, obj, new), or the local name an import binds
    );
    CREATE INDEX refs_file ON refs(file_id);
    CREATE TABLE imports (
        from_file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        to_file_id   INTEGER REFERENCES files(id) ON DELETE CASCADE,  -- NULL: outside the repo
        module       TEXT NOT NULL,
        line         INTEGER NOT NULL
    );
    CREATE INDEX imports_from ON imports(from_file_id);
    CREATE INDEX imports_to ON imports(to_file_id);
    CREATE TABLE calls (
        caller_id  INTEGER NOT NULL REFERENCES symbols(id) ON DELETE CASCADE,
        callee_id  INTEGER REFERENCES symbols(id) ON DELETE CASCADE,  -- NULL: outside the repo
        name       TEXT NOT NULL,
        qualifier  TEXT,
        line       INTEGER NOT NULL,
        resolution TEXT              -- local | import | name-only; NULL when callee_id is NULL
    );
    CREATE INDEX calls_caller ON calls(caller_id);
    CREATE INDEX calls_callee ON calls(callee_id);
    CREATE VIEW defines AS
        SELECT file_id, id AS symbol_id FROM symbols WHERE kind NOT IN ('window', 'wiki');
    """,
]


def db_path() -> Path:
    return Path(os.environ.get("CCCTX_DB") or Path.home() / ".ccctx" / "ccctx.db")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = path or db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # CLI ingest and MCP server can overlap
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    for i, script in enumerate(MIGRATIONS[version:], start=version + 1):
        with conn:
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {i}")
