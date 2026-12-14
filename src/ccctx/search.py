"""Search the index. Modes share one signature and are looked up by name."""

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from . import embed, store
from .embed import Embedder

MIN_SIMILARITY = 0.3  # below this a match is noise; better to return nothing


@dataclass
class Hit:
    id: int
    repo: str
    path: str
    name: str
    kind: str
    language: str | None
    start_line: int
    end_line: int
    score: float
    code: str


Mode = Callable[[sqlite3.Connection, str, list[str] | None, int, Embedder], list[tuple[int, float]]]


def vector(conn, query, repos, limit, embedder) -> list[tuple[int, float]]:
    """(symbol id, cosine similarity) for the closest symbols at or above MIN_SIMILARITY."""
    # shortcut: brute-force over every embedding in numpy; fine to ~200k symbols, then move to sqlite-vec
    ids, blobs = store.embeddings(conn, repos)
    if not ids:
        return []
    sims = embed.from_blobs(blobs) @ embedder.embed([query])[0]
    top = np.argsort(-sims)[:limit]
    return [(ids[i], float(sims[i])) for i in top if sims[i] >= MIN_SIMILARITY]


def text(conn, query, repos, limit, embedder) -> list[tuple[int, float]]:
    """(symbol id, -bm25) for symbols containing any query word; each word is quoted so user
    input never reaches FTS5 as syntax ("url_for" becomes the phrase "url for")."""
    words = [w for w in query.split() if re.search(r"\w", w)]
    if not words:
        return []
    return store.keyword(conn, " OR ".join('"' + w.replace('"', '""') + '"' for w in words), repos, limit)


RRF_K = 60  # standard Reciprocal Rank Fusion constant; damps the gap between rank 1 and rank 2


def hybrid(conn, query, repos, limit, embedder) -> list[tuple[int, float]]:
    """Union of vector and text results, scored by sum(1 / (RRF_K + rank)) over both lists."""
    fused: dict[int, float] = {}
    for ranked in (vector(conn, query, repos, limit, embedder), text(conn, query, repos, limit, embedder)):
        for rank, (i, _) in enumerate(ranked, start=1):
            fused[i] = fused.get(i, 0.0) + 1 / (RRF_K + rank)
    return sorted(fused.items(), key=lambda kv: -kv[1])


MODES: dict[str, Mode] = {"vector": vector, "text": text, "hybrid": hybrid}

IDENTIFIER = re.compile(r"[A-Za-z_$][\w$]*")


def search(conn: sqlite3.Connection, query: str, repos: list[str] | None = None, limit: int = 10,
           mode: str = "hybrid", embedder: Embedder | None = None) -> list[Hit]:
    # fetch a wider pool so a definition ranked below `limit` can still be boosted into view
    scored = MODES[mode](conn, query, repos, limit * 5, embedder or embed.default())
    rows = store.symbols_by_id(conn, [i for i, _ in scored])
    hits = [
        Hit(i, r["repo"], r["path"], r["name"], r["kind"], r["language"],
            r["start_line"], r["end_line"], score, r["code"])
        for i, score in scored if (r := rows.get(i))
    ]
    if IDENTIFIER.fullmatch(query.strip()):  # definition first: stable sort keeps score order otherwise
        hits.sort(key=lambda h: not (h.name == query.strip() and h.kind != "window"))
    return hits[:limit]
