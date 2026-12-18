"""Code graph: raw calls/imports per file (extract) and their targets per repo (resolve).

Adding a language = one extractor in EXTRACTORS and, if it has imports, one entry in RESOLVERS.
Resolution order for a call (each rung only if the one before found nothing):
  1. local:     same file (Go/Java: same package directory); `self.`/`this.`: same class
  2. import:    a file this file imports; `mod.f()` with `mod` an import: only that file
  3. name-only: any same-named definition in the repo, same language
A call that matches nothing, or goes through an import of an outside module, is stored with no
target. Ties link to every candidate.
"""

import posixpath
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Node

from . import store
from .chunk import _parser
from .languages import LANGUAGES, for_path

GRAPH_VERSION = 1  # bump when an extractor changes: files below it get refs re-extracted on ingest


@dataclass(frozen=True)
class Ref:
    kind: str  # call | import | import-sub (Python `from m import y`, y maybe a submodule)
    line: int  # 1-based
    name: str  # call: callee name; import: module or path as written
    qualifier: str | None = None  # call: receiver (self, mod, obj.x, new); import: local name bound


def _text(n: Node) -> str:
    return n.text.decode("utf-8", "replace")


def _line(n: Node) -> int:
    return n.start_point.row + 1


def _walk(root: Node) -> Iterator[Node]:
    stack = [root]  # not recursive: deep PowerShell expression trees would hit the recursion limit
    while stack:
        n = stack.pop()
        yield n
        stack.extend(n.named_children)


def _qual(n: Node | None) -> str | None:
    """Receiver text when it is a plain name chain (self, mod, a.b, $o), else '?' (unknown)."""
    if n is None:
        return None
    t = _text(n)
    return t if re.fullmatch(r"[\w$.]+", t) else "?"


def _python(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type == "call":
            f = n.child_by_field_name("function")
            if f.type == "identifier":
                yield Ref("call", _line(n), _text(f))
            elif f.type == "attribute":
                yield Ref("call", _line(n), _text(f.child_by_field_name("attribute")),
                          _qual(f.child_by_field_name("object")))
        elif n.type == "import_statement":
            for c in n.children_by_field_name("name"):
                if c.type == "aliased_import":
                    yield Ref("import", _line(n), _text(c.child_by_field_name("name")),
                              _text(c.child_by_field_name("alias")))
                else:
                    yield Ref("import", _line(n), _text(c), _text(c))
        elif n.type == "import_from_statement":
            module = _text(n.child_by_field_name("module_name"))
            names = n.children_by_field_name("name")
            if not names:  # from m import *
                yield Ref("import", _line(n), module)
            for c in names:
                name, alias = ((c.child_by_field_name("name"), c.child_by_field_name("alias"))
                               if c.type == "aliased_import" else (c, c))
                yield Ref("import", _line(n), module, _text(alias))
                sep = "" if module.endswith(".") else "."
                yield Ref("import-sub", _line(n), module + sep + _text(name), _text(alias))


def _typescript(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type in ("call_expression", "new_expression"):
            new = n.type == "new_expression"
            f = n.child_by_field_name("constructor" if new else "function")
            if f is None:
                continue
            if f.type == "identifier":
                args = n.child_by_field_name("arguments")
                first = args.named_children[0] if args is not None and args.named_children else None
                if _text(f) == "require" and first is not None and first.type == "string":
                    yield Ref("import", _line(n), _text(first)[1:-1])
                else:
                    yield Ref("call", _line(n), _text(f), "new" if new else None)
            elif f.type == "member_expression":
                yield Ref("call", _line(n), _text(f.child_by_field_name("property")),
                          "new" if new else _qual(f.child_by_field_name("object")))
        elif n.type in ("import_statement", "export_statement"):
            src = n.child_by_field_name("source")
            if src is None:
                continue  # an export without `from`
            module, bound = _text(src)[1:-1], []
            for clause in (c for c in n.named_children if c.type == "import_clause"):
                for c in clause.named_children:
                    if c.type == "identifier":  # default import
                        bound.append(_text(c))
                    elif c.type == "namespace_import":
                        bound += [_text(i) for i in c.named_children if i.type == "identifier"]
                    elif c.type == "named_imports":
                        for spec in (s for s in c.named_children if s.type == "import_specifier"):
                            alias = spec.child_by_field_name("alias") or spec.child_by_field_name("name")
                            bound.append(_text(alias))
            for b in bound or [None]:
                yield Ref("import", _line(n), module, b)


def _go(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type == "call_expression":
            f = n.child_by_field_name("function")
            if f.type == "identifier":
                yield Ref("call", _line(n), _text(f))
            elif f.type == "selector_expression":
                yield Ref("call", _line(n), _text(f.child_by_field_name("field")),
                          _qual(f.child_by_field_name("operand")))
        elif n.type == "import_spec":
            path = _text(n.child_by_field_name("path"))[1:-1]
            alias = n.child_by_field_name("name")
            bound = _text(alias) if alias is not None else path.rsplit("/", 1)[-1]
            yield Ref("import", _line(n), path, None if bound in ("_", ".") else bound)


def _java(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type == "method_invocation":
            yield Ref("call", _line(n), _text(n.child_by_field_name("name")),
                      _qual(n.child_by_field_name("object")))
        elif n.type == "object_creation_expression":
            type_name = re.sub(r"<.*", "", _text(n.child_by_field_name("type"))).rsplit(".", 1)[-1]
            yield Ref("call", _line(n), type_name, "new")
        elif n.type == "import_declaration":
            name = next(_text(c) for c in n.named_children if c.type in ("scoped_identifier", "identifier"))
            wildcard = any(c.type == "asterisk" for c in n.named_children)
            yield Ref("import", _line(n), name + ".*" if wildcard else name,
                      None if wildcard else name.rsplit(".", 1)[-1])


def _bash(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type != "command" or (cmd := n.child_by_field_name("name")) is None:
            continue
        name = _text(cmd)
        if name in ("source", "."):
            args = n.children_by_field_name("argument")
            if args and args[0].type in ("word", "raw_string", "string") and "$" not in _text(args[0]):
                yield Ref("import", _line(n), _text(args[0]).strip("'\""))
        elif name and "$" not in name:
            yield Ref("call", _line(n), name)


def _powershell(root: Node) -> Iterator[Ref]:
    for n in _walk(root):
        if n.type == "command":
            op = next((c for c in n.named_children if c.type == "command_invokation_operator"), None)
            target = next((c for c in n.named_children if c.type in ("command_name", "command_name_expr")), None)
            if target is None:
                continue
            text = _text(target)
            if op is not None:
                path = re.sub(r"^\$PSScriptRoot[\\/]?", "", text)
                if _text(op) == "." and "$" not in path:  # dot-source of a literal path
                    yield Ref("import", _line(n), path.replace("\\", "/"))
            elif "$" not in text:
                yield Ref("call", _line(n), text)
        elif n.type == "invokation_expression":
            member = next((c for c in n.named_children if c.type == "member_name"), None)
            name = member and next((c for c in member.named_children if c.type == "simple_name"), None)
            if name is None:
                continue
            qual = _text(n.named_children[0])
            if qual.startswith("[") and _text(name).lower() == "new":  # [Type]::new()
                yield Ref("call", _line(n), qual.strip("[]"), "new")
            else:
                yield Ref("call", _line(n), _text(name), qual if re.fullmatch(r"[\w$.\[\]:]+", qual) else "?")


EXTRACTORS = {
    "python": _python, "typescript": _typescript, "go": _go,
    "java": _java, "bash": _bash, "powershell": _powershell,
}


def extract(path: str, source: bytes) -> list[Ref]:
    """Raw calls and imports of one file. Calls inside comments and strings are never call nodes."""
    spec = for_path(path)
    fn = spec and EXTRACTORS.get(spec.name)
    return list(fn(_parser(spec.grammar).parse(source).root_node)) if fn else []


# ---------------------------------------------------------------- resolve: import -> files

SELF = {"self", "cls", "this", "$this"}
PACKAGE_SCOPED = {"go", "java"}  # rung 1 is the whole package directory
BARE_METHOD_CALLS = {"java"}  # an unqualified call can mean a method (elsewhere it needs a receiver)


class _Index:
    """Repo file paths arranged for module lookups."""

    def __init__(self, root: Path, paths: dict[str, str | None]):
        self.paths = paths  # path -> language
        self.by_dir: dict[tuple[str | None, str], list[str]] = defaultdict(list)
        self.suffix: dict[str, set[str]] = defaultdict(set)  # python/java path suffix -> paths
        # dir -> is a package; read from disk: an empty __init__.py has no symbols, so it is not indexed
        is_pkg: dict[str, bool] = {}
        for p, lang in paths.items():
            self.by_dir[(lang, posixpath.dirname(p))].append(p)
            if lang not in ("python", "java"):
                continue
            parts = p.split("/")
            for i in range(len(parts)):
                prefix = "/".join(parts[:i])
                if lang == "python" and prefix:
                    if prefix not in is_pkg:
                        is_pkg[prefix] = (root / prefix / "__init__.py").is_file()
                    if is_pkg[prefix]:
                        continue  # inside a package: an absolute import cannot start here
                self.suffix["/".join(parts[i:])].add(p)
                if lang == "java":
                    self.suffix["/".join(parts[i:-1]) + "/*"].add(p)
        # shortcut: only the root go.mod is read; nested Go modules resolve as outside the repo
        mod = root / "go.mod"
        m = re.search(r"^module\s+(\S+)", mod.read_text("utf-8", "replace"), re.M) if mod.is_file() else None
        self.go_module = m and m.group(1)


def _py_module(ix: _Index, importer: str, module: str) -> list[str]:
    dots = len(module) - len(module.lstrip("."))
    rest = module[dots:].replace(".", "/")
    if not dots:
        return sorted(set().union(*(ix.suffix.get(rest + s, set()) for s in (".py", ".pyi", "/__init__.py"))))
    base = posixpath.dirname(importer)
    for _ in range(dots - 1):
        base = posixpath.dirname(base)
    stem = posixpath.join(base, rest) if rest else base
    cands = [stem + ".py", stem + ".pyi"] if rest else []
    return [c for c in [*cands, posixpath.join(stem, "__init__.py")] if c in ix.paths][:1]  # empty __init__: none


_TS_EXT = tuple(dict.fromkeys(e for s in LANGUAGES if s.name == "typescript" for e in s.extensions))


def _ts_module(ix: _Index, importer: str, spec: str) -> list[str]:
    if not spec.startswith("."):
        return []  # a package; shortcut: tsconfig path aliases are not followed, add if a repo needs them
    stem = posixpath.normpath(posixpath.join(posixpath.dirname(importer), spec))
    base = re.sub(r"\.[mc]?jsx?$", "", stem)  # TS source imports './x.js' meaning ./x.ts
    for c in [stem, *(base + e for e in _TS_EXT), *(f"{stem}/index{e}" for e in _TS_EXT)]:
        if c in ix.paths:
            return [c]
    return []


def _go_module(ix: _Index, importer: str, path: str) -> list[str]:
    mod = ix.go_module
    if not mod or not (path == mod or path.startswith(mod + "/")):
        return []
    return [p for p in ix.by_dir[("go", path[len(mod) + 1:])] if not p.endswith("_test.go")]


def _java_module(ix: _Index, importer: str, name: str) -> list[str]:
    if name.endswith(".*"):
        return sorted(ix.suffix.get(name[:-2].replace(".", "/") + "/*", set()))
    parts = name.split(".")
    for k in (len(parts), len(parts) - 1):  # a.b.C, or a.b.C.member for static imports
        if hits := ix.suffix.get("/".join(parts[:k]) + ".java"):
            return sorted(hits)
    return []


def _rel_path(ix: _Index, importer: str, path: str) -> list[str]:
    p = posixpath.normpath(posixpath.join(posixpath.dirname(importer), path))
    return [p] if p in ix.paths else []


RESOLVERS = {
    "python": _py_module, "typescript": _ts_module, "go": _go_module,
    "java": _java_module, "bash": _rel_path, "powershell": _rel_path,
}


# ---------------------------------------------------------------- resolve: call -> symbols

def _binding(bound: dict[str, set[int]], qualifier: str) -> set[int] | None:
    """Files an import bound to `qualifier` (or its longest bound prefix); empty set = outside."""
    while qualifier:
        if qualifier in bound:
            return bound[qualifier]
        qualifier = qualifier.rpartition(".")[0]
    return None


def resolve(conn: sqlite3.Connection, repo_id: int, root: Path) -> tuple[int, int]:
    """Rebuild a repo's imports and calls from its stored refs. Returns (import rows, call rows)."""
    files, symbols, refs = store.graph_inputs(conn, repo_id)
    path_of = {f["id"]: f["path"] for f in files}
    lang_of = {f["id"]: f["language"] for f in files}
    file_id = {f["path"]: f["id"] for f in files}
    ix = _Index(root, {f["path"]: f["language"] for f in files})

    in_file: dict[int, list] = defaultdict(list)  # file id -> its symbols, smallest first
    defs: dict[tuple[str, str], list] = defaultdict(list)  # (language, name) -> definitions
    for s in sorted(symbols, key=lambda s: s["end_line"] - s["start_line"]):
        in_file[s["file_id"]].append(s)
        if s["kind"] != "window":
            defs[(lang_of[s["file_id"]], s["name"])].append(s)

    def innermost(fid: int, line: int, kind: str | None = None):
        return next((s for s in in_file[fid] if s["start_line"] <= line <= s["end_line"]
                     and (kind is None or s["kind"] == kind)), None)

    # imports -> rows, plus per file: the files it imports and what each local name is bound to
    import_rows: list[tuple] = []
    imported: dict[int, set[int]] = defaultdict(set)
    bound: dict[int, dict[str, set[int]]] = defaultdict(dict)
    subs: list[tuple[int, str, set[int]]] = []
    calls = []
    for r in refs:
        fid = r["file_id"]
        if r["kind"] == "call":
            calls.append(r)
            continue
        resolver = RESOLVERS.get(lang_of[fid])
        targets = {file_id[p] for p in resolver(ix, path_of[fid], r["name"])} if resolver else set()
        if r["kind"] == "import-sub":  # counts only when it is a real submodule
            if targets:
                subs.append((fid, r["qualifier"], targets))
                import_rows += [(fid, t, r["name"], r["line"]) for t in targets]
                imported[fid] |= targets
            continue
        import_rows += [(fid, t, r["name"], r["line"]) for t in targets] or [(fid, None, r["name"], r["line"])]
        imported[fid] |= targets
        if r["qualifier"]:
            bound[fid].setdefault(r["qualifier"], set()).update(targets)
    for fid, name, targets in subs:
        bound[fid][name] = targets  # `from pkg import mod`: mod.f() looks in mod, not in pkg

    def scope(fid: int) -> set[int]:
        if lang_of[fid] in PACKAGE_SCOPED:
            return {file_id[p] for p in ix.by_dir[(lang_of[fid], posixpath.dirname(path_of[fid]))]}
        return {fid}

    def targets_of(fid: int, line: int, name: str, q: str | None) -> tuple[list, str | None]:
        lang = lang_of[fid]
        named = defs.get((lang, name), [])
        if q in SELF:
            cls = innermost(fid, line, "class")
            hit = [s for s in named if cls is not None and s["file_id"] == fid and s["id"] != cls["id"]
                   and cls["start_line"] <= s["start_line"] and s["end_line"] <= cls["end_line"]]
            return (hit, "local") if hit else (named, "name-only")  # inherited: could be anywhere
        if q and q != "new":
            b = _binding(bound[fid], q)
            if b is not None and not b:
                return [], None  # receiver is an outside module (os.path, fmt, ...)
            hit = [s for s in named if b and s["file_id"] in b]
            # re-exports are not followed: a name the imported file only re-exports falls through
            return (hit, "import") if hit else (named, "name-only")
        if q == "new":
            named = [s for s in named if s["kind"] == "class"]
        elif lang not in BARE_METHOD_CALLS:
            named = [s for s in named if s["kind"] != "method"]
        if hit := [s for s in named if s["file_id"] in scope(fid)]:
            return hit, "local"
        b = bound[fid].get(name)
        if b is not None and not b:
            return [], None  # imported from outside the repo
        if hit := [s for s in named if s["file_id"] in imported[fid]]:
            return hit, "import"
        return named, "name-only"

    call_rows: list[tuple] = []
    for r in calls:
        fid = r["file_id"]
        caller = innermost(fid, r["line"])
        if caller is None:
            continue
        hit, how = targets_of(fid, r["line"], r["name"], r["qualifier"])
        call_rows += ([(caller["id"], s["id"], r["name"], r["qualifier"], r["line"], how) for s in hit]
                      or [(caller["id"], None, r["name"], r["qualifier"], r["line"], None)])
    store.replace_edges(conn, repo_id, import_rows, call_rows)
    return len(import_rows), len(call_rows)
