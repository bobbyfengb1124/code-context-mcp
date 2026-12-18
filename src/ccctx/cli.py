"""ccctx command line. Thin layer: parse args, call services, print."""

import typer

from . import db, repos

app = typer.Typer(no_args_is_help=True, add_completion=False)
repo_app = typer.Typer(no_args_is_help=True, help="Register and list codebases.")
app.add_typer(repo_app, name="repo")


def print_table(headers: list[str], rows: list[list], right: set[str] = frozenset()) -> None:
    widths = [max(len(str(x)) for x in [h, *(r[i] for r in rows)]) for i, h in enumerate(headers)]
    for row in [headers, *rows]:
        cells = [
            str(v).rjust(w) if h in right else str(v).ljust(w)
            for v, w, h in zip(row, widths, headers)
        ]
        typer.echo("  ".join(cells).rstrip())


@app.command()
def init():
    """Download the tree-sitter grammars up front (they are otherwise fetched on first use)."""
    from tree_sitter_language_pack import download

    from .languages import grammars

    download(grammars())
    typer.echo(f"Grammars ready: {', '.join(grammars())}")


@app.command("ingest")
def ingest_cmd(
    name: str,
    force: bool = typer.Option(False, "--force", help="Check every file even if the commit is unchanged."),
    full: bool = typer.Option(False, "--full", help="Rebuild the repository's index from scratch."),
):
    """Index a registered repository; only changed files are re-parsed and re-embedded."""
    from . import ingest

    try:
        s = ingest.ingest(db.connect(), name, force=force, full=full)
    except ingest.IngestError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    if s.up_to_date:
        typer.echo(f"{name} is up to date (use --force to check every file anyway)")
        return
    reasons = ", ".join(f"{n} {r}" for r, n in s.skipped.most_common() if n)
    width = len(f"{max(s.scanned, s.symbols):,}")
    typer.echo(f"Scanned  {s.scanned:>{width},} files")
    typer.echo(f"Skipped  {sum(s.skipped.values()):>{width},} files" + (f" ({reasons})" if reasons else ""))
    typer.echo(f"Same     {s.unchanged:>{width},} files (unchanged, kept)")
    typer.echo(f"Removed  {s.removed:>{width},} files")
    typer.echo(f"Indexed  {s.symbols:>{width},} symbols from {s.files:,} files in {s.seconds:.1f}s")
    typer.echo(f"Graph    {s.imports:,} imports, {s.calls:,} calls"
               + (f" ({s.regraphed:,} unchanged files re-read for the graph)" if s.regraphed else ""))
    typer.echo("         (" + ", ".join(f"{p} {t:.1f}s" for p, t in s.phases.items()) + ")")


@app.command()
def search(
    query: str,
    repo: list[str] = typer.Option(None, "--repo", help="Limit to these repositories (repeatable)."),
    limit: int = typer.Option(10, "--limit"),
    mode: str = typer.Option("hybrid", "--mode", help="vector | text | hybrid"),
):
    """Search indexed code by meaning (vector), keywords (text), or both fused (hybrid)."""
    from . import search as search_mod

    if mode not in search_mod.MODES:
        typer.echo(f"error: unknown mode '{mode}' (choose from {', '.join(search_mod.MODES)})", err=True)
        raise typer.Exit(1)
    hits = search_mod.search(db.connect(), query, repo or None, limit, mode)
    if not hits:
        typer.echo("No results.")
        return
    print_table(
        ["SCORE", "REPO", "PATH", "LINES", "KIND", "NAME"],
        [[f"{h.score:.3f}", h.repo, h.path, f"{h.start_line}-{h.end_line}", h.kind, h.name] for h in hits],
    )


STRICT = typer.Option(False, "--strict", help="Hide name-only links (guesses by name alone).")
REPO = typer.Option(None, "--repo")


def _targets(conn, spec: str, repo: str | None) -> list:
    """Definitions matching `name`, `Class.method` or `path::name` (exits if there are none)."""
    from . import store

    path, _, name = spec.rpartition("::")
    cls, _, short = name.rpartition(".")
    rows = store.find_symbols(conn, short, cls or None, path or None, repo)
    if not rows and cls:  # a name that itself contains a dot (e.g. a Bash function)
        rows = store.find_symbols(conn, name, None, path or None, repo)
    if not rows:
        typer.echo(f"error: no definition named '{spec}'", err=True)
        raise typer.Exit(1)
    return rows


def _graph_report(spec: str, repo: str | None, headers: list[str], rows_for) -> None:
    """One block per matching definition: a header line, then its rows."""
    conn = db.connect()
    for i, t in enumerate(_targets(conn, spec, repo)):
        typer.echo(("\n" if i else "") + f"{t['repo']}  {t['path']}:{t['start_line']}-{t['end_line']}"
                   f"  {t['kind']} {t['name']}")
        rows = rows_for(conn, t)
        print_table(headers, rows, right={"LINE", "HOPS"}) if rows else typer.echo("(none)")


@app.command()
def callers(name: str, repo: str = REPO, strict: bool = STRICT):
    """Who calls NAME (name, Class.method or path::name)."""
    from . import store

    _graph_report(name, repo, ["PATH", "LINE", "CALLER", "HOW"], lambda conn, t: [
        [r["path"], r["line"], f"{r['name']} ({r['kind']})", r["resolution"]]
        for r in store.callers(conn, t["id"], strict)])


@app.command()
def calls(
    name: str, repo: str = REPO, strict: bool = STRICT,
    all_: bool = typer.Option(False, "--all", help="Also show calls to code outside the repo."),
):
    """What NAME calls (name, Class.method or path::name)."""
    from . import store

    _graph_report(name, repo, ["LINE", "CALLS", "TARGET", "HOW"], lambda conn, t: [
        [r["line"], (f"{r['qualifier']}." if r["qualifier"] and r["qualifier"] != "new" else "") + r["name"],
         f"{r['path']}:{r['start_line']} ({r['kind']})" if r["path"] else "(external)", r["resolution"] or ""]
        for r in store.callees(conn, t["id"], all_, strict)])


@app.command()
def impact(
    name: str, repo: str = REPO, strict: bool = STRICT,
    depth: int = typer.Option(3, "--depth", min=1, help="How many call steps to follow."),
):
    """Everything that calls NAME directly or through a chain, with the fewest steps (hops)."""
    from . import store

    _graph_report(name, repo, ["HOPS", "PATH", "LINES", "KIND", "NAME"], lambda conn, t: [
        [r["hops"], r["path"], f"{r['start_line']}-{r['end_line']}", r["kind"], r["name"]]
        for r in store.impact(conn, t["id"], depth, strict)])


@app.command()
def symbols(
    repo: str = typer.Option(None, "--repo"),
    kind: str = typer.Option(None, "--kind", help="function | method | class | window"),
    limit: int = typer.Option(20, "--limit"),
):
    """List indexed symbols."""
    from . import store

    rows = store.list_symbols(db.connect(), repo, kind, limit)
    print_table(
        ["REPO", "PATH", "LINES", "KIND", "NAME"],
        [[r["repo"], r["path"], f"{r['start_line']}-{r['end_line']}", r["kind"], r["name"]] for r in rows],
    )


@app.command()
def stats(
    by_language: bool = typer.Option(False, "--by-language", help="Break counts down by language."),
    repo: str = typer.Option(None, "--repo"),
):
    """Index statistics."""
    from . import store

    conn = db.connect()
    if not by_language:
        return repo_list()
    rows = store.stats_by_language(conn, repo)
    print_table(
        ["REPO", "LANGUAGE", "FILES", "SYMBOLS", "WINDOWS"],
        [[r["repo"], r["language"], f"{r['files']:,}", f"{r['symbols']:,}", f"{r['windows']:,}"] for r in rows],
        right={"FILES", "SYMBOLS", "WINDOWS"},
    )


@repo_app.command("add")
def repo_add(path: str, name: str = typer.Option(None, "--name", help="Short name (default: folder name).")):
    """Register a local git repository."""
    try:
        name, root = repos.add(db.connect(), path, name)
    except repos.RepoError as e:
        typer.echo(f"error: {e}", err=True)
        raise typer.Exit(1)
    typer.echo(f"Registered {name} -> {root}")


@repo_app.command("list")
def repo_list():
    """List registered repositories with file and symbol counts."""
    rows = repos.list_all(db.connect())
    print_table(
        ["NAME", "PATH", "FILES", "SYMBOLS"],
        [[r["name"], r["path"], f"{r['files']:,}", f"{r['symbols']:,}"] for r in rows],
        right={"FILES", "SYMBOLS"},
    )
