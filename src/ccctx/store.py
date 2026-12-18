"""All SQL lives here; callers get plain rows back."""

import sqlite3


def add_repo(conn: sqlite3.Connection, name: str, path: str) -> None:
    with conn:
        conn.execute("INSERT INTO repos (name, path) VALUES (?, ?)", (name, path))


def get_repo(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM repos WHERE name = ?", (name,)).fetchone()


def clear_repo(conn: sqlite3.Connection, repo_id: int) -> None:
    """Remove every indexed file of a repo (symbols cascade)."""
    conn.execute("DELETE FROM files WHERE repo_id = ?", (repo_id,))


def file_hashes(conn: sqlite3.Connection, repo_id: int) -> dict[str, str | None]:
    """path -> content hash of every indexed file of a repo."""
    return dict(conn.execute("SELECT path, content_hash FROM files WHERE repo_id = ?", (repo_id,)).fetchall())


def delete_files(conn: sqlite3.Connection, repo_id: int, paths: list[str]) -> None:
    """Remove these files of a repo (symbols cascade)."""
    conn.executemany("DELETE FROM files WHERE repo_id = ? AND path = ?", [(repo_id, p) for p in paths])


def insert_file(conn: sqlite3.Connection, repo_id: int, path: str, language: str | None,
                content_hash: str | None = None, graph_version: int = 0) -> int:
    return conn.execute(
        "INSERT INTO files (repo_id, path, language, content_hash, graph_version) VALUES (?, ?, ?, ?, ?)",
        (repo_id, path, language, content_hash, graph_version),
    ).lastrowid


def stale_graph_files(conn: sqlite3.Connection, repo_id: int, version: int) -> dict[str, int]:
    """path -> file id of files whose refs were extracted by an older graph version (or never)."""
    return dict(conn.execute(
        "SELECT path, id FROM files WHERE repo_id = ? AND graph_version < ?", (repo_id, version)
    ).fetchall())


def insert_refs(conn: sqlite3.Connection, file_id: int, refs: list) -> None:
    """refs: graph.Ref (kind, line, name, qualifier)"""
    conn.executemany(
        "INSERT INTO refs (file_id, kind, line, name, qualifier) VALUES (?, ?, ?, ?, ?)",
        [(file_id, r.kind, r.line, r.name, r.qualifier) for r in refs],
    )


def replace_refs(conn: sqlite3.Connection, file_id: int, refs: list, version: int) -> None:
    conn.execute("DELETE FROM refs WHERE file_id = ?", (file_id,))
    insert_refs(conn, file_id, refs)
    conn.execute("UPDATE files SET graph_version = ? WHERE id = ?", (version, file_id))


def graph_inputs(conn: sqlite3.Connection, repo_id: int) -> tuple[list, list, list]:
    """(files, symbols, refs) of a repo: everything resolution needs, no code text."""
    files = conn.execute("SELECT id, path, language FROM files WHERE repo_id = ?", (repo_id,)).fetchall()
    symbols = conn.execute(
        "SELECT id, file_id, name, kind, start_line, end_line FROM symbols"
        " WHERE repo_id = ? AND file_id IS NOT NULL", (repo_id,)
    ).fetchall()
    refs = conn.execute(
        "SELECT r.file_id, r.kind, r.line, r.name, r.qualifier FROM refs r"
        " JOIN files f ON f.id = r.file_id WHERE f.repo_id = ? ORDER BY r.file_id", (repo_id,)
    ).fetchall()
    return files, symbols, refs


def replace_edges(conn: sqlite3.Connection, repo_id: int, imports: list[tuple], calls: list[tuple]) -> None:
    """imports: (from_file_id, to_file_id, module, line); calls: (caller_id, callee_id, name,
    qualifier, line, resolution)"""
    conn.execute("DELETE FROM calls WHERE caller_id IN (SELECT id FROM symbols WHERE repo_id = ?)", (repo_id,))
    conn.execute("DELETE FROM imports WHERE from_file_id IN (SELECT id FROM files WHERE repo_id = ?)", (repo_id,))
    conn.executemany("INSERT INTO imports (from_file_id, to_file_id, module, line) VALUES (?, ?, ?, ?)", imports)
    conn.executemany(
        "INSERT INTO calls (caller_id, callee_id, name, qualifier, line, resolution) VALUES (?, ?, ?, ?, ?, ?)",
        calls,
    )


def find_symbols(conn: sqlite3.Connection, name: str, cls: str | None, path: str | None,
                 repo: str | None) -> list[sqlite3.Row]:
    """Definitions named `name`, optionally inside class `cls`, in file `path`, in `repo`."""
    return conn.execute(
        """SELECT s.id, r.name AS repo, s.path, s.name, s.kind, s.start_line, s.end_line
           FROM symbols s JOIN repos r ON r.id = s.repo_id
           WHERE s.name = :name AND s.kind NOT IN ('window', 'wiki')
             AND (:repo IS NULL OR r.name = :repo) AND (:path IS NULL OR s.path = :path)
             AND (:cls IS NULL OR EXISTS (
                 SELECT 1 FROM symbols c WHERE c.file_id = s.file_id AND c.kind = 'class' AND c.name = :cls
                   AND c.id != s.id AND c.start_line <= s.start_line AND s.end_line <= c.end_line))
           ORDER BY r.name, s.path, s.start_line""",
        {"name": name, "cls": cls, "path": path, "repo": repo},
    ).fetchall()


def callers(conn: sqlite3.Connection, symbol_id: int, strict: bool) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT c.line, c.resolution, s.path, s.name, s.kind
           FROM calls c JOIN symbols s ON s.id = c.caller_id
           WHERE c.callee_id = :id AND (NOT :strict OR c.resolution != 'name-only')
           ORDER BY s.path, c.line""",
        {"id": symbol_id, "strict": strict},
    ).fetchall()


def callees(conn: sqlite3.Connection, symbol_id: int, external: bool, strict: bool) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT c.line, c.name, c.qualifier, c.resolution, t.path, t.start_line, t.kind
           FROM calls c LEFT JOIN symbols t ON t.id = c.callee_id
           WHERE c.caller_id = :id AND (:external OR c.callee_id IS NOT NULL)
             AND (NOT :strict OR c.resolution IS NOT 'name-only')
           ORDER BY c.line, t.path""",
        {"id": symbol_id, "external": external, "strict": strict},
    ).fetchall()


def impact(conn: sqlite3.Connection, symbol_id: int, depth: int, strict: bool) -> list[sqlite3.Row]:
    """Everything that calls symbol_id directly or transitively, within `depth` hops, with the
    fewest hops. UNION drops repeated (id, hops) pairs and hops is capped, so cycles terminate."""
    return conn.execute(
        """WITH RECURSIVE walk(id, hops) AS (
               SELECT :id, 0
               UNION
               SELECT c.caller_id, w.hops + 1 FROM walk w JOIN calls c ON c.callee_id = w.id
               WHERE w.hops < :depth AND (NOT :strict OR c.resolution != 'name-only'))
           SELECT MIN(w.hops) AS hops, s.path, s.name, s.kind, s.start_line, s.end_line
           FROM walk w JOIN symbols s ON s.id = w.id
           WHERE w.id != :id GROUP BY w.id ORDER BY hops, s.path, s.start_line""",
        {"id": symbol_id, "depth": depth, "strict": strict},
    ).fetchall()


def insert_symbols(conn: sqlite3.Connection, rows: list[tuple]) -> None:
    """rows: (repo_id, file_id, path, language, name, kind, start_line, end_line, commit_sha, code,
              search_text, embedding)"""
    conn.executemany(
        """INSERT INTO symbols (repo_id, file_id, path, language, name, kind,
                                start_line, end_line, commit_sha, code, search_text, embedding)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )


def _repo_filter(repos: list[str] | None) -> tuple[str, list]:
    if not repos:
        return "", []
    return f" AND r.name IN ({','.join('?' * len(repos))})", list(repos)


def embeddings(conn: sqlite3.Connection, repos: list[str] | None) -> tuple[list[int], list[bytes]]:
    where, args = _repo_filter(repos)
    rows = conn.execute(
        "SELECT s.id, s.embedding FROM symbols s JOIN repos r ON r.id = s.repo_id"
        f" WHERE s.embedding IS NOT NULL{where}",
        args,
    ).fetchall()
    return [r[0] for r in rows], [r[1] for r in rows]


def keyword(conn: sqlite3.Connection, match: str, repos: list[str] | None, limit: int) -> list[tuple[int, float]]:
    """(symbol id, -bm25) for an FTS5 match expression; a name hit weighs 10x a body hit."""
    where, args = _repo_filter(repos)
    rows = conn.execute(
        "SELECT s.id, -bm25(symbols_fts, 10.0, 1.0) AS score"
        " FROM symbols_fts JOIN symbols s ON s.id = symbols_fts.rowid JOIN repos r ON r.id = s.repo_id"
        f" WHERE symbols_fts MATCH ?{where} ORDER BY score DESC LIMIT ?",
        [match, *args, limit],
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def symbols_by_id(conn: sqlite3.Connection, ids: list[int]) -> dict[int, sqlite3.Row]:
    rows = conn.execute(
        f"""SELECT s.id, r.name AS repo, s.path, s.name, s.kind, s.language,
                   s.start_line, s.end_line, s.code
            FROM symbols s JOIN repos r ON r.id = s.repo_id
            WHERE s.id IN ({','.join('?' * len(ids))})""",
        ids,
    ).fetchall() if ids else []
    return {r["id"]: r for r in rows}


def set_indexed(conn: sqlite3.Connection, repo_id: int, sha: str | None) -> None:
    """sha: the commit the index exactly matches, or None if it includes uncommitted edits."""
    conn.execute(
        "UPDATE repos SET last_sha = ?, indexed_at = datetime('now') WHERE id = ?", (sha, repo_id)
    )


def list_symbols(conn: sqlite3.Connection, repo: str | None, kind: str | None, limit: int) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT r.name AS repo, s.path, s.name, s.kind, s.language, s.start_line, s.end_line
           FROM symbols s JOIN repos r ON r.id = s.repo_id
           WHERE (:repo IS NULL OR r.name = :repo) AND (:kind IS NULL OR s.kind = :kind)
             AND s.kind != 'wiki'
           ORDER BY s.kind = 'window', s.path, s.start_line LIMIT :limit""",  # real symbols before windows
        {"repo": repo, "kind": kind, "limit": limit},
    ).fetchall()


def stats_by_language(conn: sqlite3.Connection, repo: str | None) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT r.name AS repo, COALESCE(s.language, '-') AS language,
                  SUM(s.kind != 'window') AS symbols, SUM(s.kind = 'window') AS windows,
                  COUNT(DISTINCT s.file_id) AS files
           FROM symbols s JOIN repos r ON r.id = s.repo_id
           WHERE (:repo IS NULL OR r.name = :repo) AND s.kind != 'wiki'
           GROUP BY r.name, s.language ORDER BY r.name, COUNT(*) DESC""",
        {"repo": repo},
    ).fetchall()


def list_repos(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        """
        SELECT r.name, r.path, r.last_sha, r.indexed_at,
               (SELECT COUNT(*) FROM files f WHERE f.repo_id = r.id) AS files,
               (SELECT COUNT(*) FROM symbols s WHERE s.repo_id = r.id AND s.kind != 'wiki') AS symbols
        FROM repos r ORDER BY r.name
        """
    ).fetchall()
