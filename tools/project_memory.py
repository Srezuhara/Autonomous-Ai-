"""
tools/project_memory.py — an index over a project, never a second copy of it
============================================================================

What this is for
----------------
A refine has to answer "which functions and components does this change
request touch?" before it can plan an edit, and it cannot answer it by reading
the project: only ~2,500 characters of code fit in a prompt, and matrix row 3
shipped twelve dead endpoints because a 10,775-character `routes.py` sat on
exactly that wall (see `tools/code_patcher.py`).

So the project is chunked by SYMBOL — one function, one class, one component —
and the chunks are embedded. A change request retrieves the handful that are
relevant, and the generator sees those instead of a truncated file.

**The index is derived data.** The source of truth is the parent version's
files on disk, plus its intent, architecture and verification outcomes. If the
index is lost, corrupt, or was never built, it is rebuilt from disk, and a
project is never lost with it. Everything here is written to that rule: there
is no state in Chroma that cannot be reconstructed by re-reading the build
directory.

Embedded mode ONLY
------------------
`chromadb.PersistentClient`, a local directory, a local embedder. This module
must never grow a `chromadb.HttpClient`, never shell out to `chroma run`, and
never pass `trust_remote_code` to an embedding function.

That is not a style preference. All four open chromadb CVEs found in the Phase
24 audit are in the SERVER, and none is fixed. Running the server would take a
free local index and turn it into the platform's largest attack surface;
`trust_remote_code` downloads and executes arbitrary code from a model repo.
`test_phase31.py` asserts on the source of this file for all three, because a
comment saying "never do this" has never once stopped anybody.

Degrading, not failing
----------------------
Chroma is optional. If it is missing, if the embedder cannot be built, or if
the index cannot be opened, `retrieve` falls back to a plain listing of the
project's files with a one-line summary of each, and the refine goes ahead on
that. A worse index is a worse plan; a raised exception is no build at all.
Every fallback says which one it is — `Retrieval.mode` and a log line — because
a silent degrade is indistinguishable from a working one (26.5).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from tools.code_patcher import Block, block_kind, iter_blocks

logger = logging.getLogger(__name__)

#: Where the index lives. One directory for the whole platform; collections
#: inside it are per user, and every query filters by `project_id` on top.
#: Dot-prefixed so it sorts and reads as infrastructure rather than as one of
#: the builds it sits beside. It IS generated data and belongs next to
#: platform.db, but `tools/verify_corpus.py` enumerates every directory under
#: OUTPUT_DIR as a project — the index turned up in a corpus run as "new in the
#: corpus (no baseline)" and would have been probed as if it were an app.
DEFAULT_INDEX_DIR = os.getenv(
    "PROJECT_MEMORY_DIR",
    str(Path(os.getenv("OUTPUT_DIR", "generated_projects")) / ".project_memory"),
)

#: Files worth indexing. Everything else in a build directory is either
#: generated (`__pycache__`, `.pytest_cache`), a lockfile, or a binary.
_INDEXABLE_SUFFIXES = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".html", ".css", ".sql", ".md",
}

#: Documents the PIPELINE wrote about a build, not documents the project has.
#: They describe a previous build session — which steps ran, what the quota did
#: — and retrieving them puts the pipeline's own history in front of a planner
#: that asked about the app. README.md and SETUP.md are the project's and stay.
_PIPELINE_DOCS = {"BUILD_CONTEXT.md", "SESSION_CONTEXT.md", "BUILD_REPORT.md"}

#: Directories never to walk into. `node_modules` alone would be tens of
#: thousands of chunks of code nobody wrote and nobody will edit.
_SKIP_DIRS = {
    "__pycache__", ".pytest_cache", "node_modules", ".git", ".venv", "venv",
    "dist", "build", ".next", ".mypy_cache", ".ruff_cache", "htmlcov",
}

#: A single chunk larger than this is stored truncated, with a marker. The
#: limit is generous — a 6,000-character class is real — but an entire
#: minified bundle arriving as "one symbol" must not become one embedding.
MAX_CHUNK_CHARS = 8_000

#: How many chunks a query asks Chroma for before the budget trims them. Asking
#: for more than the budget can hold is deliberate: relevance ordering is the
#: point, and the trim keeps the best ones.
#:
#: This is a FLOOR, not the number used. A collection holds every version of
#: every one of a user's projects, and `query` returns at most `n_results`
#: across the whole collection — so a fixed 24 against a collection of 27
#: chunks dropped relevant code from a 13-chunk version, intermittently. The
#: query now asks for as many as the filter can actually match (see
#: `_population`), and this is only the minimum.
DEFAULT_N_RESULTS = 24

#: The ceiling on that. A large project must not turn one retrieval into a
#: full-collection scan; the budget would throw almost all of it away anyway.
MAX_N_RESULTS = 256


# ── What a chunk is ───────────────────────────────────────────────────────────

@dataclass
class Chunk:
    """
    One indexable unit of a project: a symbol, and where it lives.

    `checks` is the honest part. It names the verification checks whose own
    evidence mentions this file — so a planner can be told "this module is
    covered by cli_smoke" rather than guessing. When nothing covers it, the
    list is EMPTY, and empty means "no check named this file", never "fine".
    """

    path: str            # project-relative, forward slashes
    symbol: str
    kind: str            # def | class | import | statement | component | file
    text: str
    start_line: int = 0
    end_line: int = 0
    checks: list = field(default_factory=list)
    #: Does the artifact's entry point reach this code? True, False, or None
    #: for "not judged" (not Python, or the analysis was blind). Only False is
    #: ever shown to the planner, and only False lowers a chunk's rank. The
    #: first live refine edited a function the CLI never called, because it
    #: looked exactly like the right one and nothing said otherwise.
    reachable: bool | None = None
    #: The entry point(s) that judgement was made from, e.g. "main.py".
    entry: str = ""

    @property
    def chunk_id(self) -> str:
        return f"{self.path}::{self.symbol}::{self.start_line}"

    def header(self) -> str:
        """The line that tells a reader where this code came from."""
        where = f"{self.path}:{self.start_line}" if self.start_line else self.path
        covered = f"  [covered by: {', '.join(self.checks)}]" if self.checks else ""
        dead = (f"  [NOT reached from {self.entry or 'the entry point'}]"
                if self.reachable is False else "")
        return f"# ── {where}  ({self.kind} {self.symbol}){covered}{dead}"

    def render(self) -> str:
        return f"{self.header()}\n{self.text}"


@dataclass
class Retrieval:
    """
    What `retrieve` came back with, and HOW.

    `mode` is not decoration. "vector" means the index answered the question;
    "file_list" means it could not and this is a directory listing wearing the
    same shape. A caller that cannot tell them apart will report a degraded
    refine as a normal one, which is the exact failure 26.5 was about.
    """

    chunks: list = field(default_factory=list)
    mode: str = "vector"          # vector | file_list | empty
    reason: str = ""              # why, when mode is not "vector"
    chars: int = 0

    @property
    def degraded(self) -> bool:
        return self.mode != "vector"

    def render(self) -> str:
        return "\n\n".join(c.render() for c in self.chunks)


# ── Chunking ──────────────────────────────────────────────────────────────────

#: Top-level JS/TS declarations. No JavaScript parser is available in this
#: process, so the split is anchored on the declaration lines a generated
#: frontend actually emits and the NEXT such line ends the previous chunk.
#: Deliberately conservative: a file it cannot split becomes one chunk, which
#: is a worse index entry, not a wrong one.
_JS_DECL = re.compile(
    r"^(?:export\s+default\s+|export\s+)?"
    r"(?:async\s+)?"
    r"(?:function\s+(?P<fn>[A-Za-z_$][\w$]*)"
    r"|class\s+(?P<cls>[A-Za-z_$][\w$]*)"
    r"|(?:const|let|var)\s+(?P<var>[A-Za-z_$][\w$]*)\s*=)",
    re.MULTILINE,
)


def _js_kind(name: str, text: str) -> str:
    """
    Whether a top-level JS declaration is a component, a function or a value.

    Capitalisation alone is not enough, and getting it wrong is not harmless:
    `const API_URL = "http://…"` is SCREAMING_CASE and was labelled a
    "component" by the first version of this, which is a lie told to the change
    planner in the one field that is supposed to orient it. A component is
    capitalised AND callable — it has a parameter list or returns markup.
    """
    if not name:
        return "def"
    callable_shaped = ("=>" in text or "function" in text
                       or re.search(r"\breturn\s*\(", text) is not None)
    if name[0].isupper() and callable_shaped and not name.isupper():
        return "component"
    if callable_shaped:
        return "def"
    return "const"


def _js_chunks(path: str, source: str) -> list:
    """
    Split a JS/TS/JSX file at its top-level declarations.

    A React component is a top-level `function Foo()` or `const Foo = () =>`,
    which is the same shape as everything else here, so components and plain
    functions fall out of one rule rather than two.
    """
    lines = source.splitlines()
    starts = []
    for m in _JS_DECL.finditer(source):
        # Column 0 only: an indented `const` is a local, not a declaration.
        line_start = source.rfind("\n", 0, m.start()) + 1
        if m.start() != line_start:
            continue
        name = m.group("fn") or m.group("cls") or m.group("var")
        starts.append((source[:m.start()].count("\n"), name))

    if not starts:
        return []

    chunks = []
    # Anything above the first declaration — imports, constants — is its own
    # chunk. A planner that cannot see the imports plans an edit that uses a
    # symbol the file never imported.
    if starts[0][0] > 0:
        head = "\n".join(lines[:starts[0][0]]).strip()
        if head:
            chunks.append(Chunk(path=path, symbol="<module>", kind="import",
                                text=head, start_line=1,
                                end_line=starts[0][0]))

    for i, (line_no, name) in enumerate(starts):
        end = starts[i + 1][0] if i + 1 < len(starts) else len(lines)
        text = "\n".join(lines[line_no:end]).rstrip()
        if not text.strip():
            continue
        chunks.append(Chunk(path=path, symbol=name or "<anonymous>",
                            kind=_js_kind(name, text),
                            text=text, start_line=line_no + 1, end_line=end))
    return chunks


def chunk_file(path: str, source: str) -> list:
    """
    Split one file into symbol-sized chunks.

    Python goes through `code_patcher.iter_blocks`, so chunk boundaries here
    and splice boundaries in a repair are the SAME boundaries. That is what
    makes "retrieve this symbol, then splice this symbol" a single coherent
    operation rather than two guesses that usually agree.

    Anything else — a stylesheet, a schema, a README — is one chunk. Falling
    back to the whole file is always correct and never silent: the chunk's
    `kind` is "file", which a reader can see.
    """
    if not source or not source.strip():
        return []

    suffix = Path(path).suffix.lower()
    chunks: list = []

    if suffix == ".py":
        for block in iter_blocks(source):
            if not block.source.strip():
                continue
            chunks.append(Chunk(
                path=path, symbol=block.name,
                kind=block_kind(source, block),
                text=block.source,
                start_line=block.start_line, end_line=block.end_line,
            ))
    elif suffix in {".js", ".jsx", ".ts", ".tsx"}:
        chunks = _js_chunks(path, source)

    if not chunks:
        chunks = [Chunk(path=path, symbol=Path(path).name, kind="file",
                        text=source, start_line=1,
                        end_line=source.count("\n") + 1)]

    for chunk in chunks:
        if len(chunk.text) > MAX_CHUNK_CHARS:
            chunk.text = (chunk.text[:MAX_CHUNK_CHARS]
                          + f"\n# … truncated at {MAX_CHUNK_CHARS} characters")
    return chunks


def _iter_source_files(root: Path):
    """Every indexable file under a build directory, project-relative."""
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.suffix.lower() not in _INDEXABLE_SUFFIXES:
                continue
            if name in _PIPELINE_DOCS:
                continue
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            yield rel, full


def checks_by_file(verification: str | list | None) -> dict:
    """
    `{project-relative path: [check names]}` from a build's verification record.

    Two path conventions meet here and both have to be handled, because the
    pipeline has both: `cli_smoke` reports OUTPUT_DIR-relative paths
    (`bulk_file_renamer_d56d6b21/cli/main.py`) while `generated_tests` reports
    project-relative ones (`tests/test_main.py`). Matching on the SUFFIX of the
    path handles both without having to know which check wrote it.

    **An unreadable record returns {}, and {} means "no coverage information",
    never "nothing is covered".** That distinction is the Phase 30 integrity
    bucket restated: a record cut mid-JSON does not parse, and reading it as
    "no findings" scores a broken record as a clean build.
    """
    if not verification:
        return {}
    if isinstance(verification, str):
        try:
            verification = json.loads(verification)
        except Exception as e:
            logger.warning(
                f"project_memory: verification record does not parse ({e}); "
                "indexing with NO coverage metadata rather than guessing")
            return {}
    if not isinstance(verification, list):
        return {}

    out: dict = {}

    def _note(raw_path, check):
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        norm = raw_path.replace("\\", "/").lstrip("./")
        out.setdefault(norm, [])
        if check not in out[norm]:
            out[norm].append(check)

    for outcome in verification:
        if not isinstance(outcome, dict):
            continue
        check = outcome.get("check")
        evidence = outcome.get("evidence") or {}
        if not check or not isinstance(evidence, dict):
            continue
        for value in evidence.values():
            if isinstance(value, str):
                continue
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, str):
                        _note(item, check)
                    elif isinstance(item, dict):
                        _note(item.get("path") or item.get("file"), check)
    return out


def _coverage_for(rel_path: str, table: dict) -> list:
    """The checks that named this file, matching on path suffix."""
    if not table:
        return []
    direct = table.get(rel_path)
    if direct:
        return list(direct)
    for known, checks in table.items():
        if known.endswith("/" + rel_path) or rel_path.endswith("/" + known):
            return list(checks)
    return []


def chunk_project(root, verification=None) -> list:
    """
    Every chunk of a build directory, with per-file check coverage attached.

    This is the whole index, computed from disk alone. It is also the fallback
    path's raw material, which is why it lives outside anything Chroma-shaped:
    when there is no vector store, there is still this.
    """
    root = Path(root)
    if not root.is_dir():
        logger.warning(f"project_memory: {root} is not a directory; nothing to index")
        return []

    table = checks_by_file(verification)
    chunks: list = []
    for rel, full in _iter_source_files(root):
        try:
            source = full.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            logger.warning(f"project_memory: cannot read {rel} ({e}); skipping")
            continue
        covers = _coverage_for(rel, table)
        for chunk in chunk_file(rel, source):
            chunk.checks = list(covers)
            chunks.append(chunk)
    mark_reachability(root, chunks)
    return chunks


#: Chunk kinds judged by NAME. Every other kind (an import block, a module
#: statement, `router = APIRouter()`) is judged by whether its MODULE is
#: reached: the reachable set holds only functions and classes, so asking it
#: about an assignment would call every module-level `app`/`router` dead.
_SYMBOL_KINDS = ("def", "async def", "class")


def mark_reachability(root, chunks) -> None:
    """
    Set `reachable` and `entry` on every Python chunk. Never raises.

    Only `.py` paths are judged: the graph is keyed by module stem, so asking
    it about `frontend/main.js` would answer about `main.py`. A blind analysis
    (no entry point, nothing parsed) judges nothing: `None`, never `False`.
    """
    try:
        from tools import reachability
        graph = reachability.analyse(root)
    except Exception as e:                              # pragma: no cover
        logger.warning(f"project_memory: reachability not analysed ({e})")
        return
    if graph.blind:
        return
    root = Path(root)
    entry = ", ".join(
        sorted(graph.modules[e].relative_to(root).as_posix()
               for e in graph.entry_points if e in graph.modules))
    for chunk in chunks:
        if not chunk.path.endswith(".py"):
            continue
        symbol = chunk.symbol if chunk.kind in _SYMBOL_KINDS else ""
        chunk.reachable = bool(graph.reaches(chunk.path, symbol))
        chunk.entry = entry


def _reach_flag(value) -> str:
    """Chroma metadata must be a scalar, and None is not stored reliably."""
    return "yes" if value is True else "no" if value is False else "unknown"


def _reach_value(flag):
    return True if flag == "yes" else False if flag == "no" else None


def _prefer_reachable(documents, metadatas):
    """
    Stable partition: reachable first, then unjudged, then unreachable.

    ORDER only. Nothing is dropped: an unreachable chunk is still offered to
    the planner, after the code the app actually runs, and labelled. A static
    import reading can be wrong about dynamic loading, so it may rank but it
    may never remove. The budget loop runs AFTER this, which is the point:
    when the budget binds, it is the dead decoy that misses out.
    """
    metadatas = list(metadatas or [{}] * len(documents))
    rank = {"yes": 0, "unknown": 1, "no": 2}
    order = sorted(range(len(documents)),
                   key=lambda i: rank.get((metadatas[i] or {}).get(
                       "reachable", "unknown"), 1))
    return [documents[i] for i in order], [metadatas[i] for i in order]


# ── Chroma, embedded and optional ─────────────────────────────────────────────

class ChromaUnavailable(RuntimeError):
    """Chroma could not be used. Always caught; never reaches a build."""


def _forbidden_env() -> str:
    """
    Refuse to run if the environment is pointing Chroma at a server.

    `CHROMA_SERVER_HOST` and friends are how an embedded client becomes a
    remote one without a line of this file changing, and the CVEs are all in
    the server. A configuration that would produce the forbidden mode is a
    refusal here, with the variable named, rather than a connection nobody
    meant to make.
    """
    for var in ("CHROMA_SERVER_HOST", "CHROMA_SERVER_HTTP_PORT",
                "CHROMA_SERVER_SSL_ENABLED", "CHROMA_API_IMPL"):
        value = os.getenv(var, "").strip()
        if value:
            return f"{var}={value!r} is set; this module is embedded-only"
    return ""


def _client(index_dir: str | None = None):
    """
    A `PersistentClient` on a local directory. No other kind exists here.

    Raises `ChromaUnavailable` for every failure — a missing package, a
    server-shaped environment, an unwritable directory. The caller's job is to
    degrade, and it can only do that if this never raises something else.
    """
    blocked = _forbidden_env()
    if blocked:
        raise ChromaUnavailable(blocked)

    try:
        import chromadb
        from chromadb.config import Settings
    except Exception as e:                       # ImportError, and worse
        raise ChromaUnavailable(f"chromadb is not importable: {e}") from e

    path = Path(index_dir or DEFAULT_INDEX_DIR)
    try:
        path.mkdir(parents=True, exist_ok=True)
        return chromadb.PersistentClient(
            path=str(path),
            settings=Settings(anonymized_telemetry=False),
        )
    except Exception as e:
        raise ChromaUnavailable(f"cannot open the index at {path}: {e}") from e


def collection_name(owner_id: str | None) -> str:
    """
    A user's collection name, in the only form Chroma will accept.

    Chroma requires 3-512 characters from `[a-zA-Z0-9._-]`, starting and
    ending alphanumeric, and it raises rather than sanitising. A user id is a
    32-char hex string today, so the plain form is always legal — but "always
    legal today" is how a display name or an email ends up here in Phase 32
    and takes the whole refine path down with it. Sanitising is three lines.
    """
    raw = (owner_id or "anonymous").strip() or "anonymous"
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", raw)[:120]
    name = f"user_{safe}"
    # Must END alphanumeric: a trailing "_" or "." is rejected outright.
    name = name.rstrip("._-") or "user_anonymous"
    return name


def _collection(client, owner_id: str | None, embedding_function=None):
    """
    One collection per user, as the roadmap specifies, plus a project filter.

    Two layers, on purpose. The collection keeps one user's vectors physically
    apart from another's, and every query ALSO filters `project_id`, so a bug
    in either one is not enough to return another project's code.
    """
    kwargs = {"name": collection_name(owner_id),
              "metadata": {"hnsw:space": "cosine"}}
    if embedding_function is not None:
        kwargs["embedding_function"] = embedding_function
    return client.get_or_create_collection(**kwargs)


# ── The three operations ──────────────────────────────────────────────────────

@dataclass
class IndexResult:
    indexed: int = 0
    files: int = 0
    mode: str = "vector"
    reason: str = ""

    @property
    def degraded(self) -> bool:
        return self.mode != "vector"


def index_version(
    build_id: str,
    *,
    output_path=None,
    project_id: str | None = None,
    owner_id: str | None = None,
    version: int | None = None,
    verification=None,
    index_dir: str | None = None,
    embedding_function=None,
) -> IndexResult:
    """
    Index one version of a project.

    Everything the caller does not supply is read from the database, so a
    caller that has a build_id and nothing else still works. Returns an
    `IndexResult` and never raises: a refine whose index failed is worth
    running, and a refine that died indexing is not.
    """
    meta = {}
    if output_path is None or project_id is None or version is None:
        try:
            from api_platform import database as db
            meta = db.get_project(build_id) or {}
        except Exception as e:
            logger.warning(f"project_memory: cannot read build {build_id} ({e})")
            meta = {}

    output_path = output_path or meta.get("output_path")
    project_id = project_id or meta.get("project_id")
    owner_id = owner_id if owner_id is not None else meta.get("owner_id")
    version = version if version is not None else meta.get("version")
    if verification is None:
        verification = meta.get("verification")

    if not output_path:
        return IndexResult(mode="file_list",
                           reason=f"build {build_id} has no output_path on disk")

    chunks = chunk_project(_resolve(output_path), verification=verification)
    if not chunks:
        return IndexResult(mode="empty",
                           reason=f"no indexable files under {output_path}")

    files = len({c.path for c in chunks})

    try:
        client = _client(index_dir)
        collection = _collection(client, owner_id, embedding_function)
    except ChromaUnavailable as e:
        logger.warning(
            f"project_memory: not indexing {build_id} — {e}. "
            "Refines on this project will use the file-list fallback.")
        return IndexResult(indexed=0, files=files, mode="file_list",
                           reason=str(e))

    ids, documents, metadatas = [], [], []
    for chunk in chunks:
        ids.append(f"{build_id}::{chunk.chunk_id}")
        documents.append(chunk.render())
        metadatas.append({
            "build_id": build_id,
            "project_id": project_id or "",
            "version": int(version or 0),
            "path": chunk.path,
            "symbol": chunk.symbol,
            "kind": chunk.kind,
            "start_line": chunk.start_line,
            # Chroma metadata values must be scalars, so the list is joined.
            "checks": ",".join(chunk.checks),
            "reachable": _reach_flag(chunk.reachable),
            "entry": chunk.entry,
        })

    try:
        # Upsert, not add: re-indexing a version must not raise on the ids it
        # already holds, because "rebuild the index from disk" is the stated
        # recovery path for a corrupt one.
        collection.upsert(ids=ids, documents=documents, metadatas=metadatas)
    except Exception as e:
        logger.warning(
            f"project_memory: indexing {build_id} failed ({e}); "
            "falling back to the file list for this project")
        return IndexResult(indexed=0, files=files, mode="file_list",
                           reason=str(e))

    logger.info(
        f"project_memory: indexed {len(ids)} chunk(s) from {files} file(s) "
        f"for build {build_id} (version {version}, project {project_id})")
    return IndexResult(indexed=len(ids), files=files, mode="vector")


def _resolve(output_path) -> Path:
    """
    A build's directory on disk.

    `output_path` is stored relative to the repository root and already
    contains OUTPUT_DIR — `generated_projects/bookmark_manager_9e0db56c`. This
    is the project's second path convention, and a bare `open()` against the
    wrong one reads nothing and reports no error.
    """
    path = Path(output_path)
    if path.is_absolute() or path.exists():
        return path
    candidate = Path(os.getenv("OUTPUT_DIR", "generated_projects")) / path.name
    return candidate if candidate.exists() else path


def _ranked_matches(collection, change_request, where, n_results):
    """
    Every chunk the filter matches, ordered by relevance.

    **`query` decides the ORDER. `get` decides the MEMBERSHIP.** They are
    separated because they give different guarantees, and relying on `query`
    for both silently loses code.

    Measured, not assumed: on a collection of 29 chunks with the filter
    matching 14, `get` returned 14 every time while `query` with `n_results`
    well above 14 returned 12, 13 or 14 — stable within a process, different
    between processes. HNSW is an approximate index and a filtered search may
    end before it has found every match. The effect on a refine is that a
    relevant function is invisible to the change planner perhaps one run in
    three, with nothing anywhere saying so. That is the failure mode this
    module was written to avoid, arriving through the library instead of
    through the code.

    So: take the complete set from `get`, take the ordering from `query`, and
    put anything the ranker did not reach at the end in a stable order rather
    than dropping it. The budget then does the trimming, which is the one limit
    that is supposed to bind.

    Above `MAX_N_RESULTS` matches this degrades to `query` alone. Pulling
    thousands of documents back to rank a handful would cost more than the
    approximation does, and a project that large has bigger problems than
    ordering.
    """
    matched = collection.get(where=where, include=["documents", "metadatas"]) or {}
    ids = list(matched.get("ids") or [])
    documents = list(matched.get("documents") or [])
    metadatas = list(matched.get("metadatas") or [])

    if not ids:
        return [], []

    if len(ids) > MAX_N_RESULTS:
        logger.info(
            f"project_memory: {len(ids)} chunks match; ranking with the "
            f"approximate index alone above {MAX_N_RESULTS}")
        result = collection.query(
            query_texts=[change_request],
            n_results=MAX_N_RESULTS,
            where=where,
        )
        return ((result.get("documents") or [[]])[0],
                (result.get("metadatas") or [[]])[0])

    by_id = {
        cid: (doc, meta)
        for cid, doc, meta in zip(ids, documents, metadatas or [{}] * len(ids))
    }

    try:
        result = collection.query(
            query_texts=[change_request],
            n_results=max(1, min(len(ids), MAX_N_RESULTS)),
            where=where,
        )
        ranked_ids = [
            cid for cid in ((result.get("ids") or [[]])[0]) if cid in by_id
        ]
    except Exception as e:
        # Ordering is a nice-to-have; membership is not. A ranker that fell
        # over leaves every matching chunk in a stable order, which is a worse
        # retrieval than a ranked one and an enormously better one than none.
        logger.warning(
            f"project_memory: ranking failed ({e}); returning matches unranked")
        ranked_ids = []

    seen = set(ranked_ids)
    tail = sorted(cid for cid in by_id if cid not in seen)
    if tail and ranked_ids:
        logger.debug(
            f"project_memory: the index ranked {len(ranked_ids)} of "
            f"{len(by_id)} matches; appending {len(tail)} unranked")

    ordered = ranked_ids + tail
    return ([by_id[cid][0] for cid in ordered],
            [by_id[cid][1] for cid in ordered])


def _file_list_fallback(build_id, output_path, verification, reason) -> Retrieval:
    """
    What a refine gets when there is no index: the files, and one line each.

    This is not a placeholder. A change planner given "backend/routes.py — 12
    defs including list_tasks, create_task" can still name the files it wants
    to edit, and the generator reads those files directly. It is a worse plan
    than a retrieved one, not an absent one.
    """
    chunks = chunk_project(_resolve(output_path), verification=verification)
    if not chunks:
        return Retrieval(mode="empty", reason=reason or "nothing on disk to list")

    by_file: dict = {}
    for chunk in chunks:
        by_file.setdefault(chunk.path, []).append(chunk)

    summaries = []
    for path, file_chunks in sorted(by_file.items()):
        named = [c for c in file_chunks if not c.symbol.startswith("<")]
        # Live names first, so the eight that fit are the ones the app runs.
        named.sort(key=lambda c: c.reachable is False)
        names = [c.symbol for c in named]
        covers = file_chunks[0].checks
        summary = f"{len(file_chunks)} symbol(s)"
        if names:
            summary += ": " + ", ".join(names[:8])
            if len(names) > 8:
                summary += f", … {len(names) - 8} more"
        if covers:
            summary += f"  [covered by: {', '.join(covers)}]"
        # A whole file is dead only when every chunk in it was judged dead.
        dead = all(c.reachable is False for c in file_chunks)
        summaries.append(Chunk(path=path, symbol="<file summary>", kind="file",
                               text=summary, checks=list(covers),
                               reachable=False if dead else None,
                               entry=file_chunks[0].entry if dead else ""))
    summaries.sort(key=lambda c: c.reachable is False)       # stable: dead last

    return Retrieval(chunks=summaries, mode="file_list",
                     reason=reason,
                     chars=sum(len(c.render()) for c in summaries))


def retrieve(
    project_id: str,
    change_request: str,
    char_budget: int = 2_500,
    *,
    owner_id: str | None = None,
    build_id: str | None = None,
    output_path=None,
    verification=None,
    version: int | None = None,
    index_dir: str | None = None,
    embedding_function=None,
    n_results: int = DEFAULT_N_RESULTS,
) -> Retrieval:
    """
    The chunks of `project_id` most relevant to `change_request`, within budget.

    `char_budget` is a hard ceiling on the rendered text, not a target. It is
    the whole reason this module exists — the prompt has a wall and going over
    it does not produce a longer prompt, it produces a truncated one. Chunks
    are taken in relevance order until the next one would not fit, and a single
    chunk larger than the entire budget is skipped rather than cut: half a
    function is not a smaller function, it is a broken one. (The same mistake
    as `_safe_json`'s `json.dumps(value)[:20000]`, which made records that did
    not parse.)
    """
    if char_budget <= 0:
        return Retrieval(mode="empty", reason="char_budget is zero")

    def _fallback(reason: str) -> Retrieval:
        logger.info(f"project_memory: retrieving via the file list — {reason}")
        return _file_list_fallback(build_id, output_path, verification, reason)

    if not (change_request or "").strip():
        return _fallback("the change request is empty; nothing to match on")

    try:
        client = _client(index_dir)
        collection = _collection(client, owner_id, embedding_function)
    except ChromaUnavailable as e:
        return _fallback(str(e))

    where = {"project_id": project_id}
    if version is not None:
        # A refine plans against ONE version — the parent. Without this, an
        # older version's copy of a function competes with the current one and
        # can win on similarity, so the planner edits code that is not there.
        where = {"$and": [{"project_id": project_id}, {"version": int(version)}]}

    try:
        documents, metadatas = _ranked_matches(
            collection, change_request, where, n_results)
    except Exception as e:
        return _fallback(f"the index could not be queried: {e}")

    if not documents:
        return _fallback(
            f"the index holds nothing for project {project_id}"
            + (f" at version {version}" if version is not None else ""))

    documents, metadatas = _prefer_reachable(documents, metadatas)

    chunks, used = [], 0
    for doc, meta in zip(documents, metadatas or [{}] * len(documents)):
        meta = meta or {}
        rendered_len = len(doc) + 2          # the blank line between chunks
        if used + rendered_len > char_budget:
            continue
        checks = [c for c in (meta.get("checks") or "").split(",") if c]
        # The stored document already carries its header; strip it back off so
        # `Chunk.render()` does not print two.
        text = doc.split("\n", 1)[1] if doc.startswith("# ── ") else doc
        chunks.append(Chunk(
            path=meta.get("path", "?"), symbol=meta.get("symbol", "?"),
            kind=meta.get("kind", "?"), text=text,
            start_line=int(meta.get("start_line") or 0), checks=checks,
            reachable=_reach_value(meta.get("reachable")),
            entry=meta.get("entry") or "",
        ))
        used += rendered_len

    if not chunks:
        return _fallback(
            f"every retrieved chunk is larger than the {char_budget}-character "
            "budget on its own")

    logger.info(
        f"project_memory: retrieved {len(chunks)} chunk(s), {used} chars of "
        f"{char_budget}, for project {project_id}")
    return Retrieval(chunks=chunks, mode="vector", chars=used)


def forget(project_id: str, *, owner_id: str | None = None,
           index_dir: str | None = None, embedding_function=None,
           build_id: str | None = None) -> int:
    """
    Drop every chunk of a project, or with `build_id` only that version's.
    Returns how many went.

    Phase 33 measures account deletion by what is GONE, and a vector store
    holding a deleted user's source code is exactly the kind of leftover that
    test is looking for. Never raises: a project whose index cannot be reached
    still has to be deletable.

    Deleting ONE version (retention, or the delete button) passes `build_id`.
    It used to forget the whole lineage, so sweeping an old version wiped the
    chunks of the protected current version too, and its next refine fell
    back to the file list.
    """
    where = {"build_id": build_id} if build_id else {"project_id": project_id}
    try:
        client = _client(index_dir)
        collection = _collection(client, owner_id, embedding_function)
    except ChromaUnavailable as e:
        logger.info(f"project_memory: nothing to forget for {project_id} — {e}")
        return 0

    try:
        existing = collection.get(where=where, include=[])
        ids = existing.get("ids") or []
        if ids:
            collection.delete(ids=ids)
        logger.info(f"project_memory: forgot {len(ids)} chunk(s) of "
                    f"{build_id or project_id}")
        return len(ids)
    except Exception as e:
        logger.warning(f"project_memory: could not forget {project_id}: {e}")
        return 0
