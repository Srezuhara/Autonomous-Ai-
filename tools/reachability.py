"""
tools/reachability.py — did the change reach code the artifact actually runs?

The defect this exists for
--------------------------
The first live refine (2026-09-19) was asked to fix a glob-renaming bug. It
planned one edit, applied it cleanly, passed the regression gate, and reported
`done` with "Every check that passed on the previous version still passes".

The bug was not fixed. The planner had edited `renamer.preview_renames`, which
*looks* exactly like the right function — and which the CLI never calls. The
entry point `main.py` imports only `discover_files` and `compile_pattern` and
does the renaming itself. `renamer.py` holds a parallel, better implementation
that nothing reaches, and the refine improved that one.

**The regression gate cannot see this.** It compares the child's checks against
the parent's, and nothing regressed — correctly. "Nothing broke" and "the thing
you asked for happened" are different questions, and only the first was being
asked. This is the refine-mode twin of a build that is `verified` with every
route a stub.

What this module does, and what it deliberately does not
--------------------------------------------------------
It answers one question: **starting from the artifact's entry points, and
following imports, is this symbol reachable?** A symbol that is not reachable
cannot change what the artifact does, however good the edit.

It **reports**; it does not gate. A refine is not failed for this. Python is
dynamic — `importlib`, `getattr`, plugin registries, framework auto-discovery —
so an unreachable verdict is evidence, not proof, and a checker that fails
builds on evidence this soft would be a false-positive machine. (Four of six
verifiers written on 2026-08-30 reported defects that did not exist.)

The analysis is deliberately conservative: anything it cannot resolve is
treated as REACHABLE, so the only thing it ever says is "I am confident nothing
reaches this", and it says that having assumed the best everywhere else.
"""

from __future__ import annotations

import ast
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)

#: Files that are entry points by convention. A CLI's `main.py`, a package's
#: `__main__.py`, a web app's `app.py`/`main.py`. Everything reachable is
#: reachable from one of these.
_ENTRY_NAMES = ("main.py", "__main__.py", "app.py", "cli.py", "server.py",
                "run.py", "manage.py", "wsgi.py", "asgi.py")

_SKIP_DIRS = {
    "__pycache__", ".pytest_cache", "node_modules", ".git", ".venv", "venv",
    "dist", "build", ".mypy_cache", ".ruff_cache", "htmlcov",
}

#: A test file is not an entry point, but a symbol a test exercises is not
#: "dead" either — it is just not in the product's path. Tests are excluded
#: from the graph so that "reachable" means "reachable when the user runs it".
_TEST_MARKERS = ("test_", "_test.py", "conftest.py")


@dataclass
class Reachability:
    entry_points: list = field(default_factory=list)
    #: `{module stem: {symbol names reached}}`. A module present with an empty
    #: set is imported but has no named symbol reached through it.
    reached: dict = field(default_factory=dict)
    modules: dict = field(default_factory=dict)   # stem -> Path
    #: True when the analysis could not be trusted — no entry point, nothing
    #: parsed. Every query then answers "reachable", because a blind analysis
    #: must not accuse anybody.
    blind: bool = True
    reason: str = ""

    def reaches(self, rel_path: str, symbol: str = "") -> bool:
        """
        Is `symbol` in `rel_path` reachable from an entry point?

        Answers True whenever it is not sure. The only False it returns is one
        it is confident about: the module was found, the graph was built, and
        nothing in the reachable set names this symbol.
        """
        if self.blind:
            return True
        stem = Path(rel_path).stem
        if stem not in self.modules:
            return True                      # not a module we mapped
        if stem in self.entry_points:
            return True                      # an entry point runs itself
        if stem not in self.reached:
            return False                     # module never imported at all
        if not symbol or symbol.startswith("<"):
            return True                      # the module is reached; no symbol asked
        return symbol in self.reached[stem]


def _iter_modules(root: Path) -> dict:
    """
    `{stem: path}` for every non-test module, plus each PACKAGE under its
    directory name, pointing at its `__init__.py`.

    Packages used to be invisible: every `__init__.py` shared the stem
    `__init__`, so `import pkg` resolved to nothing and whatever `pkg/__init__`
    re-exported was never followed — a false "unreachable" for any code reached
    only through a package. A package name that collides with a real module is
    left to the module; the graph is approximate, and the existing
    last-one-wins rule already errs permissive.
    """
    out: dict = {}
    packages: dict = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for name in filenames:
            if not name.endswith(".py"):
                continue
            if any(m in name for m in _TEST_MARKERS):
                continue
            full = Path(dirpath) / name
            if name == "__init__.py":
                if Path(dirpath) != root:
                    packages[Path(dirpath).name] = full
                continue
            # Last one wins on a stem collision; the graph is approximate and
            # a collision is a reason to be MORE permissive, not less.
            out[full.stem] = full
    for pkg, init in packages.items():
        out.setdefault(pkg, init)
    return out


def _imports_of(source: str, own_package: str = "") -> list:
    """
    `[(module_stem, [names] or None)]` — None means the whole module.

    Three forms reach MORE than the module named, and each once read as
    "nothing" here, which is the unsafe direction for this analysis:

    * `from . import renamer` has no `module` at all. Each name is a sibling
      module (or, failing that, something the package's own `__init__`
      defines), so each is followed whole.
    * `from pkg import submodule` names a module as if it were a symbol. The
      caller follows any imported name that is itself a module.
    * `import pkg.sub` / `from pkg.sub import x` run `pkg/__init__.py` first,
      so every package on the dotted path is followed whole too.
    """
    out = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return out
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [a.name for a in node.names]
            if not node.module:
                for n in names:
                    out.append((n, None))
                if own_package:
                    out.append((own_package, None))
                continue
            parts = node.module.split(".")
            for parent in parts[:-1]:
                out.append((parent, None))
            out.append((parts[-1], None if "*" in names else names))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                for parent in parts[:-1]:
                    out.append((parent, None))
                out.append((parts[-1], None))
    return out


def _own_package(path: Path, modules: dict) -> str:
    """The package `path` lives in, if that package is a mapped module."""
    parent = path.parent.name
    init = modules.get(parent)
    return parent if init is not None and init.name == "__init__.py" else ""


def _defined_symbols(source: str) -> set:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {
        n.name for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }


def _calls_within(source: str, symbol: str) -> set:
    """
    Names called or referenced inside one top-level symbol's body.

    This is what makes the analysis transitive WITHIN a module: a reached
    function that calls a sibling reaches it too. A sibling called only by an
    unreached function stays unreached, which is precisely the case that made
    this module necessary.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    for node in tree.body:
        if getattr(node, "name", None) != symbol:
            continue
        used = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                used.add(sub.id)
            elif isinstance(sub, ast.Attribute):
                used.add(sub.attr)
        return used
    return set()


def analyse(project_root, entry_points=None) -> Reachability:
    """
    Build the reachable set for a project. Deterministic, free, never raises.
    """
    root = Path(project_root)
    out = Reachability()
    if not root.is_dir():
        out.reason = f"{root} is not a directory"
        return out

    modules = _iter_modules(root)
    out.modules = modules
    if not modules:
        out.reason = "no Python modules found"
        return out

    sources: dict = {}
    for stem, path in modules.items():
        try:
            sources[stem] = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            sources[stem] = ""

    if entry_points:
        entries = [Path(e).stem for e in entry_points if Path(e).stem in modules]
    else:
        entries = [s for s, p in modules.items() if p.name in _ENTRY_NAMES]
    if not entries:
        out.reason = "no entry point found; every symbol is assumed reachable"
        return out

    out.entry_points = entries
    reached: dict = {}

    # Seed: every symbol defined in an entry point is reached, and so is
    # anything an entry point imports.
    frontier = []
    for entry in entries:
        reached.setdefault(entry, set()).update(_defined_symbols(sources[entry]))
        frontier.append((entry, None))

    seen_edges = set()
    while frontier:
        stem, symbol = frontier.pop()
        if (stem, symbol) in seen_edges:
            continue
        seen_edges.add((stem, symbol))
        source = sources.get(stem, "")

        # Whatever this module imports, follow.
        own = _own_package(modules[stem], modules) if stem in modules else ""
        for target, names in _imports_of(source, own):
            if target not in modules:
                continue
            bucket = reached.setdefault(target, set())
            if names is None:
                # `import x` or `from x import *`: the whole module is in play.
                bucket.update(_defined_symbols(sources.get(target, "")))
                frontier.append((target, None))
            else:
                target_defs = _defined_symbols(sources.get(target, ""))
                for n in names:
                    if n in modules and n not in target_defs:
                        # `from pkg import submodule`: the name is a module.
                        reached.setdefault(n, set()).update(
                            _defined_symbols(sources.get(n, "")))
                        frontier.append((n, None))
                    if n not in target_defs:
                        # The imported name is not a function or class in that
                        # module — it is an assignment, a re-export, or
                        # something this analysis cannot follow. The commonest
                        # case by far is `from routes import router`, where
                        # `router = APIRouter()` carries every decorated
                        # handler with it.
                        #
                        # Resolving it to "nothing" and propagating nothing is
                        # what made this analysis report 0 reachable symbols
                        # out of 50 on a working FastAPI build. The contract is
                        # to assume the best whenever unsure, so an
                        # unresolvable import reaches the WHOLE module.
                        bucket.update(target_defs)
                        frontier.append((target, None))
                        continue
                    if n not in bucket:
                        bucket.add(n)
                        frontier.append((target, n))

        # Within this module, a reached symbol reaches what it references.
        targets = ([symbol] if symbol
                   else list(reached.get(stem, set())))
        defined_here = _defined_symbols(source)
        for owner in targets:
            for used in _calls_within(source, owner):
                if used in defined_here and used not in reached.get(stem, set()):
                    reached.setdefault(stem, set()).add(used)
                    frontier.append((stem, used))

    out.reached = reached
    out.blind = False
    return out


def unreached_edits(project_root, edits, entry_points=None) -> list:
    """
    Which of `edits` (objects with `.path` and `.symbol`) the artifact cannot
    reach. `[]` when every edit is reachable, or when the analysis is blind.

    This is the whole public surface used by the pipeline: a list to put in a
    report, never a verdict to fail a build on.
    """
    graph = analyse(project_root, entry_points)
    if graph.blind:
        logger.info(f"reachability: not analysed — {graph.reason}")
        return []

    out = []
    for edit in edits or []:
        # A refused edit is already reported as refused. Calling it unreachable
        # as well is two complaints about one thing, and the louder one would
        # be the wrong one. The pipeline filters before calling; this is here
        # so the contract holds for any caller.
        if getattr(edit, "applied", True) is False:
            continue
        path = getattr(edit, "path", "") or ""
        if not path.endswith(".py"):
            continue                          # only Python is analysed
        symbol = getattr(edit, "symbol", "") or ""
        if not graph.reaches(path, symbol):
            out.append(edit)
    if out:
        logger.warning(
            "reachability: %d edit(s) are in code the entry point(s) %s do not "
            "reach: %s",
            len(out), graph.entry_points,
            ", ".join(f"{getattr(e, 'path', '?')}::{getattr(e, 'symbol', '?')}"
                      for e in out))
    return out
