"""
tools/symbol_inventory.py — the real functions in a project, and which routes they serve
======================================================================================

Found live on 2026-09-19. A refine asked to fix "GET /bookmarks?tag=...". The
retrieval budget returned `get_bookmark` (singular) and never the handler that
actually serves the route, `list_bookmarks`. The planner, told to name real
symbols but shown only a near-miss, invented `get_bookmarks` twice, and every
edit was refused. The user's change never landed, and 5,000 tokens were spent
learning a name the source code states plainly.

This module states it. Deterministic and free:

  * `build(root, files)` lists every top-level function and class in the
    project's Python and JavaScript, and for each FastAPI/Flask-style route
    decorator, the METHOD and path it serves.
  * `render(...)` is the compact list the planner is shown, so it can only
    name things that exist.
  * `routes_named(request, inv)` finds the handlers for any route a change
    request mentions ("GET /bookmarks?tag=x", "the /bookmarks/{id} endpoint"),
    so their source can be put in front of the planner even when vector
    retrieval missed them.

Top-level symbols only: `refine_generator` splices top-level definitions, so a
method name would be one the splice then refuses.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

_ROUTE_METHODS = {"get", "post", "put", "patch", "delete"}
_CODE_SUFFIXES = {".py", ".js", ".mjs", ".cjs"}
_JS_DEF = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\("
    r"|^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*"
    r"(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)",
    re.MULTILINE)
_JS_CLASS = re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)", re.MULTILINE)
# "GET /bookmarks", "get /bookmarks/5", or a bare "/bookmarks" path.
_REQ_ROUTE = re.compile(
    r"\b(GET|POST|PUT|PATCH|DELETE)?\s*(/[A-Za-z0-9_\-/{}.:]*)", re.IGNORECASE)


@dataclass(frozen=True)
class Symbol:
    path: str        # project-relative, forward slashes
    name: str
    kind: str        # function | class
    line: int
    method: str = ""  # GET/POST/... when this is a route handler
    route: str = ""   # the decorator's path, e.g. "/bookmarks/{bookmark_id}"
    is_test: bool = False


def _is_test(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return ("tests" in parts[:-1] or "test" in parts[:-1]
            or name.startswith("test_") or name.endswith("_test.py")
            or ".test." in name or ".spec." in name or name == "conftest.py")


def _route_of(node) -> tuple[str, str]:
    for dec in getattr(node, "decorator_list", []):
        if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
            continue
        attr = dec.func.attr.lower()
        method = attr if attr in _ROUTE_METHODS else ""
        if attr == "route":                           # Flask: @app.route("/x", methods=[...])
            method = "get"
            for kw in dec.keywords:
                if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                    vals = [e.value for e in kw.value.elts
                            if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                    if vals:
                        method = vals[0].lower()
        if method and dec.args and isinstance(dec.args[0], ast.Constant) \
                and isinstance(dec.args[0].value, str):
            return method.upper(), dec.args[0].value
    return "", ""


def _python(rel: str, text: str) -> list[Symbol]:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return []
    out = []
    test = _is_test(rel)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            method, route = _route_of(node)
            out.append(Symbol(rel, node.name, "function", node.lineno, method, route, test))
        elif isinstance(node, ast.ClassDef):
            out.append(Symbol(rel, node.name, "class", node.lineno, is_test=test))
    return out


def _javascript(rel: str, text: str) -> list[Symbol]:
    out, test = [], _is_test(rel)
    for m in _JS_DEF.finditer(text):
        name = m.group(1) or m.group(2)
        out.append(Symbol(rel, name, "function", text.count("\n", 0, m.start()) + 1,
                          is_test=test))
    for m in _JS_CLASS.finditer(text):
        out.append(Symbol(rel, m.group(1), "class", text.count("\n", 0, m.start()) + 1,
                          is_test=test))
    return sorted(out, key=lambda s: s.line)


def build(root, files) -> list[Symbol]:
    """Every top-level symbol in the project's code files. Never raises."""
    root = Path(root) if root else None
    out: list[Symbol] = []
    if root is None:
        return out
    for rel in sorted(files or []):
        rel = str(rel).replace("\\", "/")
        suffix = Path(rel).suffix.lower()
        if suffix not in _CODE_SUFFIXES:
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out.extend(_python(rel, text) if suffix == ".py" else _javascript(rel, text))
    return out


def names_in(inv: list[Symbol], path: str) -> list[str]:
    return [s.name for s in inv if s.path == path]


def render(inv: list[Symbol], char_budget: int = 1800) -> str:
    """
    One line per file, application code first, routes marked. Truncated by
    whole FILES with a count of what was left out — a list cut mid-line would
    name a symbol that is half a name.
    """
    by_file: dict[str, list[Symbol]] = {}
    for s in inv:
        by_file.setdefault(s.path, []).append(s)
    order = sorted(by_file, key=lambda p: (by_file[p][0].is_test, p))
    lines, used, dropped = [], 0, 0
    for path in order:
        parts = []
        for s in by_file[path]:
            tag = f" [{s.method} {s.route}]" if s.route else ""
            parts.append(f"{s.name}{'()' if s.kind == 'function' else ''}{tag}")
        line = f"{path}: {', '.join(parts)}"
        if used + len(line) + 1 > char_budget:
            dropped += 1
            continue
        lines.append(line)
        used += len(line) + 1
    if dropped:
        lines.append(f"(… {dropped} more file(s) not listed)")
    return "\n".join(lines)


def _route_regex(route: str) -> re.Pattern:
    body = re.sub(r"\{[^}]+\}|<[^>]+>", "[^/]+", route.rstrip("/") or "/")
    return re.compile("^" + body + "/?$")


def routes_named(request: str, inv: list[Symbol]) -> list[Symbol]:
    """
    The route handlers a change request names, most specific first.

    "GET /bookmarks?tag=x" matches `@router.get("/bookmarks")` and not
    `@router.get("/bookmarks/{id}")`. A path with no method matches every
    method on that path. Handlers are matched on the path SUFFIX, so a router
    mounted under a prefix still matches the path its decorator declares.
    """
    handlers = [s for s in inv if s.route and not s.is_test]
    found: list[Symbol] = []
    for m in _REQ_ROUTE.finditer(request or ""):
        method = (m.group(1) or "").upper()
        path = m.group(2).split("?")[0].rstrip(".,;:)").rstrip("/") or "/"
        if path == "/":
            continue
        for h in handlers:
            if method and h.method != method:
                continue
            pattern = _route_regex(h.route)
            # Exact match, or the request path ends with the handler's path
            # (a router included under a prefix).
            if pattern.match(path) or any(
                    pattern.match("/" + "/".join(path.strip("/").split("/")[i:]))
                    for i in range(1, path.count("/"))):
                if h not in found:
                    found.append(h)
    return found


def source_of(root, sym: Symbol) -> str:
    """The exact source of a top-level Python symbol, decorators included."""
    try:
        text = (Path(root) / sym.path).read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(text)
    except (OSError, SyntaxError, ValueError):
        return ""
    lines = text.splitlines()
    for node in tree.body:
        if getattr(node, "name", None) == sym.name:
            start = min([d.lineno for d in getattr(node, "decorator_list", [])]
                        + [node.lineno])
            return "\n".join(lines[start - 1:node.end_lineno])
    return ""
