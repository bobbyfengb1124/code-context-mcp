from ccctx import db, graph, ingest, store
from ccctx.graph import Ref, extract
from test_ingest import CountingEmbedder, commit, git

PKG = {
    "pkg/__init__.py": "",
    "pkg/util.py": "def helper():\n    return 1\n\ndef dup():\n    pass\n",
    "pkg/other.py": "def dup():\n    pass\n",
    "pkg/os.py": "def getcwd():\n    pass\n",  # `import os` in the package still means the stdlib
    "pkg/app.py": (
        "import os\n"
        "from . import util\n"
        "from .util import helper\n"
        "class App:\n"
        "    def run(self):\n"
        "        return self.step()\n"
        "    def step(self):\n"
        "        return helper() + util.helper() + os.getcwd()\n"
        "def main():\n"
        "    App().run(); local(); dup(); os.path.join('a')\n"
        "def local():\n"
        "    return main()\n"  # main -> local -> main: a cycle
    ),
}


def repo_with(tmp_path, files):
    root = tmp_path / "r"
    root.mkdir()
    git(root, "init", "-q")
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    commit(root, "one")
    conn = db.connect(tmp_path / "t.db")
    store.add_repo(conn, "r", str(root))
    ingest.ingest(conn, "r", CountingEmbedder())
    return root, conn


def edges(conn):
    """(caller, callee name, target path or None, resolution) for every call row."""
    return sorted(conn.execute(
        """SELECT a.name, c.name, t.path, c.resolution FROM calls c
           JOIN symbols a ON a.id = c.caller_id LEFT JOIN symbols t ON t.id = c.callee_id"""
    ).fetchall(), key=lambda r: (r[0], r[1], r[2] or ""))


def test_resolution_rungs(tmp_path):
    _, conn = repo_with(tmp_path, PKG)
    got = {tuple(r) for r in edges(conn)}
    assert ("run", "step", "pkg/app.py", "local") in got  # self. -> same class
    assert ("step", "helper", "pkg/util.py", "import") in got  # from .util import helper
    assert ("step", "helper", "pkg/util.py", "import") in got  # util.helper(): bound submodule
    assert ("step", "getcwd", None, None) in got  # os is outside the repo
    assert ("main", "App", "pkg/app.py", "local") in got  # instantiation
    assert ("main", "join", None, None) in got  # os.path.join: outside, not a repo `join`
    assert {("main", "dup", "pkg/other.py", "name-only"), ("main", "dup", "pkg/util.py", "import")} & got
    imports = conn.execute(
        "SELECT f.path, t.path, i.module FROM imports i JOIN files f ON f.id = i.from_file_id"
        " LEFT JOIN files t ON t.id = i.to_file_id"
    ).fetchall()
    assert ("pkg/app.py", None, "os") in {tuple(r) for r in imports}
    assert ("pkg/app.py", "pkg/util.py", ".util") in {tuple(r) for r in imports}


def test_tie_links_to_all(tmp_path):
    _, conn = repo_with(tmp_path, {"a.py": "def x():\n    pass\n", "b.py": "def x():\n    pass\n",
                                   "c.py": "def y():\n    x()\n"})
    assert [tuple(r) for r in edges(conn)] == [("y", "x", "a.py", "name-only"), ("y", "x", "b.py", "name-only")]


def test_impact_handles_cycles_and_hops(tmp_path):
    _, conn = repo_with(tmp_path, PKG)
    helper = store.find_symbols(conn, "helper", None, "pkg/util.py", None)[0]
    got = {(r["name"], r["hops"]) for r in store.impact(conn, helper["id"], 5, False)}
    assert {("step", 1), ("run", 2), ("main", 3), ("local", 4)} <= got
    assert ("helper", 0) not in got
    assert {r["name"] for r in store.impact(conn, helper["id"], 1, False)} == {"step"}
    main = store.find_symbols(conn, "main", None, None, None)[0]
    assert {(r["name"], r["hops"]) for r in store.impact(conn, main["id"], 3, False)} == {("local", 1)}


def test_edit_one_file_keeps_edges_into_it(tmp_path):
    root, conn = repo_with(tmp_path, PKG)
    before = edges(conn)
    (root / "pkg/util.py").write_text("# moved down\n\ndef helper():\n    return 1\n\ndef dup():\n    pass\n")
    commit(root, "two")
    s = ingest.ingest(conn, "r", CountingEmbedder())
    assert s.files == 1  # only util.py re-indexed; app.py's refs are reused
    assert edges(conn) == before  # links from app.py now point at util.py's new symbol rows
    assert ingest.ingest(conn, "r", CountingEmbedder()).up_to_date


def test_old_graph_version_fills_without_embedding(tmp_path):
    _, conn = repo_with(tmp_path, PKG)
    n = len(edges(conn))
    conn.execute("DELETE FROM refs")
    conn.execute("UPDATE files SET graph_version = 0")
    conn.commit()
    graph.resolve(conn, 1, tmp_path / "r")
    conn.commit()
    assert edges(conn) == []
    e = CountingEmbedder()
    s = ingest.ingest(conn, "r", e)  # same commit, but the graph is stale: not "up to date"
    assert (s.up_to_date, s.files, s.regraphed, e.seen) == (False, 0, 4, [])  # empty __init__ not indexed
    assert len(edges(conn)) == n


def refs(path, src):
    return sorted((r.kind, r.line, r.name, r.qualifier) for r in extract(path, src.encode()))


def calls(path, src):
    return [(n, q) for k, _, n, q in refs(path, src) if k == "call"]


def test_python_calls_and_imports_ignore_comments_and_docstrings():
    src = '''import os.path as p
import json
from . import views
from .a.b import c, d as e
class K:
    def m(self):
        """Docstring mentioning fake() is not a call."""
        # nor is commented() here
        self.n(); f(); p.join(1); K(); obj.attr.go(); g()()
'''
    got = refs("x.py", src)
    assert ("import", 1, "os.path", "p") in got
    assert ("import", 2, "json", "json") in got
    assert ("import", 3, ".", "views") in got and ("import-sub", 3, ".views", "views") in got
    assert ("import-sub", 4, ".a.b.d", "e") in got and ("import", 4, ".a.b", "c") in got
    names = calls("x.py", src)
    assert ("n", "self") in names and ("f", None) in names and ("join", "p") in names
    assert ("K", None) in names and ("go", "obj.attr") in names
    assert not {"fake", "commented"} & {n for n, _ in names}


def test_typescript_calls_imports_and_new():
    src = """import x, {a, b as c} from './m.js'
import * as ns from '../n'
import './side'
export * from './o'
const r = require('./r')
// h2() in a comment
new Foo(); ns.f(); this.g(); h()
"""
    got = refs("x.ts", src)
    assert {("import", 1, "./m.js", b) for b in ("x", "a", "c")} <= set(got)
    assert ("import", 2, "../n", "ns") in got
    assert ("import", 3, "./side", None) in got and ("import", 4, "./o", None) in got
    assert ("import", 5, "./r", None) in got
    assert calls("x.ts", src) == [("Foo", "new"), ("f", "ns"), ("g", "this"), ("h", None)]


def test_go_calls_and_imports():
    src = '''package p
import (
  "fmt"
  al "github.com/x/y/render"
  _ "embed"
)
// z() is a comment
func f() { fmt.Println(1); g(); al.R(); c.Next() }
'''
    got = refs("x.go", src)
    assert ("import", 3, "fmt", "fmt") in got and ("import", 4, "github.com/x/y/render", "al") in got
    assert ("import", 5, "embed", None) in got
    assert calls("x.go", src) == [("Next", "c"), ("Println", "fmt"), ("R", "al"), ("g", None)]


def test_java_calls_new_and_imports():
    src = """package a.b;
import a.c.D;
import a.e.*;
import static a.f.G.h;
class X { /** see z() */ void m() { foo(); this.bar(); o.baz(); new D(); new java.util.ArrayList<String>(); } }
"""
    got = refs("X.java", src)
    assert ("import", 2, "a.c.D", "D") in got and ("import", 3, "a.e.*", None) in got
    assert ("import", 4, "a.f.G.h", "h") in got
    assert calls("X.java", src) == [("ArrayList", "new"), ("D", "new"), ("bar", "this"), ("baz", "o"), ("foo", None)]


def test_bash_commands_and_source():
    src = """source ./lib.sh
. "$DIR/x.sh"
# hidden arg
f() { echo hi; g 1; }
f
"""
    got = refs("x.sh", src)
    assert ("import", 1, "./lib.sh", None) in got
    assert not any(k == "import" and n.endswith("x.sh") for k, _, n, _ in got)  # has a variable
    assert calls("x.sh", src) == [("echo", None), ("g", None), ("f", None)]  # by line


def test_powershell_commands_methods_and_dot_source():
    src = r""". $PSScriptRoot\Helpers.ps1
. .\other.ps1
# Hidden-Call
function A { Get-Thing -x 1; B; $o.Method(1); [K]::new() }
"""
    got = refs("x.ps1", src)
    assert ("import", 1, "Helpers.ps1", None) in got and ("import", 2, "./other.ps1", None) in got
    assert calls("x.ps1", src) == [("B", None), ("Get-Thing", None), ("K", "new"), ("Method", "$o")]


def test_unknown_language_has_no_refs():
    assert extract("notes.txt", b"call() import x") == []
    assert Ref("call", 1, "f") == Ref("call", 1, "f", None)
