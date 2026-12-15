import subprocess

import numpy as np

from ccctx import db, embed, ingest, store


class CountingEmbedder:
    """Records every text it is asked to embed."""

    def __init__(self):
        self.seen: list[str] = []

    def embed(self, texts):
        self.seen += texts
        out = np.zeros((len(texts), embed.DIM), dtype=np.float32)
        out[:, 0] = 1.0
        return out


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def commit(root, msg):
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)


def setup(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    git(root, "init", "-q")
    (root / "a.py").write_text("def alpha():\n    return 1\n")
    (root / "b.py").write_text("def beta():\n    return 2\n")
    commit(root, "one")
    conn = db.connect(tmp_path / "t.db")
    store.add_repo(conn, "r", str(root))
    return root, conn


def names(conn):
    return sorted(r[0] for r in conn.execute("SELECT name FROM symbols"))


def test_incremental_ingest(tmp_path):
    root, conn = setup(tmp_path)

    first = CountingEmbedder()
    s = ingest.ingest(conn, "r", first)
    assert (s.files, names(conn)) == (2, ["alpha", "beta"])

    assert ingest.ingest(conn, "r", CountingEmbedder()).up_to_date  # same commit, clean tree

    (root / "a.py").write_text("def alpha2():\n    return 1\n")
    (root / "b.py").unlink()
    commit(root, "two")
    e = CountingEmbedder()
    s = ingest.ingest(conn, "r", e)
    assert (s.files, s.unchanged, s.removed) == (1, 0, 1)
    assert names(conn) == ["alpha2"]
    assert len(e.seen) == 1 and "alpha2" in e.seen[0]  # only the changed file was embedded
    assert conn.execute("SELECT count(*) FROM symbols_fts WHERE symbols_fts MATCH 'beta'").fetchone()[0] == 0

    (root / "c.py").write_text("def gamma():\n    return 3\n")  # untracked: tree is dirty
    e = CountingEmbedder()
    s = ingest.ingest(conn, "r", e)
    assert (s.files, s.unchanged) == (1, 1) and "gamma" in e.seen[0]
    assert store.get_repo(conn, "r")["last_sha"] is None  # index includes uncommitted edits

    e = CountingEmbedder()
    s = ingest.ingest(conn, "r", e, full=True)
    assert (s.files, s.unchanged, len(e.seen)) == (2, 0, 2)
    assert names(conn) == ["alpha2", "gamma"]
