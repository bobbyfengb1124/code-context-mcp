import numpy as np

from ccctx import db, embed, search, store


class FakeEmbedder:
    """Maps known words to fixed unit vectors so similarities are predictable."""

    AXES = {"route": 0, "cookie": 1, "bread": 2}

    def embed(self, texts):
        out = np.zeros((len(texts), embed.DIM), dtype=np.float32)
        for i, t in enumerate(texts):
            for word, axis in self.AXES.items():
                if word in t:
                    out[i, axis] = 1.0
            out[i, 383] = 0.1  # keep every vector non-zero
        return out / np.linalg.norm(out, axis=1, keepdims=True)


SYMBOLS = {  # repo -> {name: code}
    "a": {
        "route_one": "route_one",
        "cookie_jar": "cookie_jar",
        "zebra_stripe": "zebra_stripe",
        "url_for": "def url_for(endpoint): return endpoint",
        "render_link": "def render_link(): return url_for('index') + url_for('home')",
    },
    "b": {"route_two": "route_two"},
}


def make_db(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    fake = FakeEmbedder()
    for repo, symbols in SYMBOLS.items():
        store.add_repo(conn, repo, f"/{repo}")
        rid = store.get_repo(conn, repo)["id"]
        with conn:
            fid = store.insert_file(conn, rid, "x.py", "python")
            store.insert_symbols(conn, [
                (rid, fid, "x.py", "python", n, "function", 1, 2, "sha", code,
                 f"function {n} in x.py\n{code}", embed.to_blob(fake.embed([n])[0]))
                for n, code in symbols.items()
            ])
    return conn, fake


def names(hits):
    return [h.name for h in hits]


def test_vector_ranks_and_applies_floor(tmp_path):
    conn, fake = make_db(tmp_path)
    hits = search.search(conn, "route", mode="vector", embedder=fake)
    assert set(names(hits)) == {"route_one", "route_two"}  # tied scores; cookie_jar is below the floor
    assert all(h.score >= search.MIN_SIMILARITY for h in hits)


def test_unrelated_query_returns_nothing(tmp_path):
    conn, fake = make_db(tmp_path)
    assert search.search(conn, "bread", mode="vector", embedder=fake) == []


def test_repo_filter(tmp_path):
    conn, fake = make_db(tmp_path)
    for mode in search.MODES:
        assert [h.repo for h in search.search(conn, "route", repos=["b"], mode=mode, embedder=fake)] == ["b"]


def test_text_finds_keywords(tmp_path):
    conn, fake = make_db(tmp_path)
    assert names(search.search(conn, "cookie", mode="text", embedder=fake)) == ["cookie_jar"]


def test_hybrid_is_union_and_rewards_agreement(tmp_path):
    conn, fake = make_db(tmp_path)
    # cookie_jar: found by vector and text; zebra_stripe: text only (the fake embedder doesn't know "zebra")
    assert names(search.search(conn, "cookie zebra", mode="hybrid", embedder=fake)) == ["cookie_jar", "zebra_stripe"]


def test_identifier_query_puts_definition_first(tmp_path, monkeypatch):
    conn, fake = make_db(tmp_path)
    ids = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM symbols")}
    # a mode that ranks the call site above the definition; the boost must reorder it
    monkeypatch.setitem(search.MODES, "fixed", lambda *_: [(ids["render_link"], 0.9), (ids["url_for"], 0.1)])
    assert names(search.search(conn, "url_for", mode="fixed", embedder=fake)) == ["url_for", "render_link"]
    # not an identifier: order untouched
    assert names(search.search(conn, "url_for please", mode="fixed", embedder=fake)) == ["render_link", "url_for"]
    for mode in ("text", "hybrid"):
        assert names(search.search(conn, "url_for", mode=mode, embedder=fake))[0] == "url_for"


def test_punctuation_never_reaches_fts_as_syntax(tmp_path):
    conn, fake = make_db(tmp_path)
    for q in ['"', "() - *", "", 'NEAR( "', 'a"b OR']:
        search.search(conn, q, mode="text", embedder=fake)  # must not raise
    assert search.search(conn, "() -", mode="text", embedder=fake) == []


def test_keyword_index_follows_deletes(tmp_path):
    conn, fake = make_db(tmp_path)
    with conn:
        store.clear_repo(conn, store.get_repo(conn, "a")["id"])  # symbols go by cascade
    assert search.search(conn, "cookie", mode="text", embedder=fake) == []
    assert conn.execute("SELECT count(*) FROM symbols_fts WHERE symbols_fts MATCH 'route'").fetchone()[0] == 1
