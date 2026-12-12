"""
The backend's API contract, read from its source, and the frontend calls that
break it. Deterministic (AST + regex), no LLM, never raises.

Row 7 (`ededed9e`, 2026-09-27): the prompt says a task has `done`, the
backend developer wrote `completed` everywhere, and the frontend generator,
which was never shown the backend, sent `{done: !done}` to a
`TaskUpdate {completed: bool}`. Every "mark done" answered 422. Rows 1-3
shipped the same class (a field named one way in the request or the model
and another in the code that uses it).

  * `extract_contract` reads every FastAPI route: method, full path (router
    prefix applied), the request-body model and its fields, the response
    model and its fields.
  * `render_contract` is the text the frontend generator is shown.
  * `find_body_key_mismatches` finds a frontend request whose body is an
    object literal sending a key the matched route's body model does not
    declare. It fires only when the route is matched unambiguously, the
    model is closed (every base in the project, no `extra` allowed) and the
    literal has no spread, so what it reports is a key the backend will
    ignore or refuse.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

_METHODS = ("get", "post", "put", "patch", "delete")
_BASE_MODELS = {"BaseModel", "SQLModel"}
_SKIP_DIRS = {"node_modules", ".git", "dist", "build", "__pycache__", ".venv",
              "venv", ".pytest_cache", "tests", "__tests__"}
_JS_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs")


def _skipped(path: Path) -> bool:
    return any(part in _SKIP_DIRS for part in path.parts)


def _py_sources(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*.py")):
        if _skipped(p.relative_to(root)) or p.name.startswith("test_"):
            continue
        try:
            out[p] = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
    return out


def _name_of(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):          # Optional[X] -> X, List[X] -> ""
        outer = _name_of(node.value)
        if outer == "Optional":
            return _name_of(node.slice)
        return ""
    return ""


def _type_text(node) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return "?"


def _field_required(value) -> bool:
    """`Field(...)` / `Field()` with no default is required; anything else is not."""
    if not (isinstance(value, ast.Call) and _name_of(value.func) == "Field"):
        return False
    if any(k.arg in ("default", "default_factory") for k in value.keywords):
        return False
    if not value.args:
        return True
    first = value.args[0]
    return isinstance(first, ast.Constant) and first.value is Ellipsis


def _classes(sources: dict) -> dict:
    """{(file, class name): (base names, [(field, type, required)], accepts_extra)}"""
    found = {}
    for path, src in sources.items():
        try:
            tree = ast.parse(src)
        except Exception:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            bases = [_name_of(b) for b in node.bases]
            fields, extra = [], False
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    name = stmt.target.id
                    if name.startswith("_") or name == "model_config":
                        continue
                    ann = _type_text(stmt.annotation)
                    # Pydantic v2: `Optional[X]` with no default is still required,
                    # and so is `Field(...)` (row 7's TaskCreate.title).
                    required = stmt.value is None or _field_required(stmt.value)
                    fields.append((name, ann, required))
                text = _type_text(stmt) if isinstance(stmt, (ast.Assign, ast.ClassDef)) else ""
                if "extra" in text and ("allow" in text or "Extra.allow" in text):
                    extra = True
            found[(path, node.name)] = (bases, fields, extra)
    return found


def _resolve_model(name: str, near: Path, classes: dict, seen=None):
    """(fields, closed) for a model name, preferring the class in `near`."""
    if not name or name in _BASE_MODELS:
        return [], True
    seen = seen or set()
    keys = [k for k in classes if k[1] == name]
    if not keys:
        return None, False
    key = next((k for k in keys if k[0] == near), None)
    if key is None:
        if len(keys) > 1:
            return None, False                    # ambiguous across files
        key = keys[0]
    if key in seen:
        return None, False
    seen.add(key)
    bases, fields, extra = classes[key]
    merged, closed, is_model = [], not extra, False
    for base in bases:
        if base in _BASE_MODELS:
            is_model = True
            continue
        base_fields, base_closed = _resolve_model(base, key[0], classes, seen)
        if base_fields is None:
            return None, False                   # a base we cannot read
        is_model = True
        merged.extend(base_fields)
        closed = closed and base_closed
    if not is_model:
        return None, False
    own = {f[0] for f in fields}
    merged = [f for f in merged if f[0] not in own] + fields
    return merged, closed


def _str_const(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def extract_contract(project_dir) -> list[dict]:
    """Every route: {method, path, body, body_fields, body_closed, response, response_fields, file}."""
    try:
        root = Path(project_dir)
        sources = _py_sources(root)
        classes = _classes(sources)
    except Exception:
        return []

    prefixes: dict = {}                            # (file, router var) -> prefix
    mounts: dict = {}                              # router var name -> include prefix
    trees = {}
    for path, src in sources.items():
        try:
            trees[path] = tree = ast.parse(src)
        except Exception:
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and _name_of(node.value.func) == "APIRouter"):
                prefix = next((_str_const(k.value) for k in node.value.keywords
                               if k.arg == "prefix"), "") or ""
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        prefixes[(path, t.id)] = prefix
            if (isinstance(node, ast.Call) and _name_of(node.func) == "include_router"
                    and node.args):
                prefix = next((_str_const(k.value) for k in node.keywords
                               if k.arg == "prefix"), "") or ""
                mounts[_name_of(node.args[0])] = prefix

    routes = []
    for path, tree in trees.items():
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in fn.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in _METHODS and dec.args):
                    continue
                route = _str_const(dec.args[0])
                if route is None:
                    continue
                owner = _name_of(dec.func.value)
                full = (mounts.get(owner, "") + prefixes.get((path, owner), "") + route) or "/"
                response = next((k.value for k in dec.keywords if k.arg == "response_model"), None)
                response_name = _name_of(response) if response is not None else ""
                body_name, body_fields, body_closed = "", None, False
                for arg in fn.args.args + fn.args.kwonlyargs:
                    candidate = _name_of(arg.annotation) if arg.annotation is not None else ""
                    if not candidate:
                        continue
                    fields, closed = _resolve_model(candidate, path, classes)
                    if fields is not None:
                        body_name, body_fields, body_closed = candidate, fields, closed
                        break
                resp_fields, _ = (_resolve_model(response_name, path, classes)
                                  if response_name else (None, False))
                # What ONE item of the answer carries, for `list[X]` too
                # (2026-12-12). A separate key, so `response_fields` and every
                # caller that reads it (the frontend generator's contract,
                # requested_fields) are byte-identical to before. None when the
                # model cannot be read whole.
                item_name, item_fields = _item_model(response, path, classes)
                routes.append({
                    "method": dec.func.attr.upper(), "path": full, "function": fn.name,
                    "body": body_name, "body_fields": body_fields or [],
                    "body_closed": bool(body_fields is not None and body_closed),
                    "response": response_name, "response_fields": resp_fields or [],
                    "item_model": item_name, "item_fields": item_fields,
                    "file": str(path.relative_to(root)).replace("\\", "/"),
                })
    return routes


def _item_model(node, near: Path, classes: dict):
    """(name, field names) of one item of a response model: `X`, `list[X]`,
    `List[X]`, `Optional[X]`. (\"\", None) when it is absent or unreadable."""
    if node is None:
        return "", None
    if isinstance(node, ast.Subscript) and _name_of(node.value) in (
            "list", "List", "Sequence", "Optional"):
        node = node.slice
    name = _name_of(node)
    if not name:
        return "", None
    fields, _closed = _resolve_model(name, near, classes)
    if fields is None:
        return name, None
    return name, [f[0] for f in fields]


def render_contract(routes: list[dict], limit: int = 40) -> str:
    """The contract as the frontend generator is shown it. Empty when there is none."""
    if not routes:
        return ""

    def fields(fs):
        return ", ".join(f"{n}: {t}{'' if req else ' (optional)'}" for n, t, req in fs)

    lines = []
    for r in routes[:limit]:
        line = f"{r['method']:6} {r['path']}"
        if r["body"]:
            line += f"   body {r['body']} {{{fields(r['body_fields'])}}}"
        if r["response"]:
            line += f"   -> {r['response']} {{{fields(r['response_fields'])}}}"
        lines.append(line)
    return "\n".join(lines)


# ── The frontend side ─────────────────────────────────────────────────────────

_CALL_RE = re.compile(
    r"""\b(?:api|axios|client|http)\s*\.\s*(post|put|patch)\s*\(\s*([`'"])(.*?)\2\s*,\s*\{""",
    re.S)
_FETCH_RE = re.compile(r"""\bfetch\s*\(\s*([`'"])(.*?)\1\s*,\s*\{""", re.S)


def _object_at(text: str, start: int) -> str | None:
    """The `{...}` literal whose opening brace is at `start`, or None."""
    depth, i, quote = 0, start, None
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 2
                continue
            if c == quote:
                quote = None
        elif c in "'\"`":
            quote = c
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
        i += 1
    return None


def _top_level_keys(obj: str) -> list[str] | None:
    """Keys of an object literal's top level; None if it spreads or computes keys."""
    inner, depth, quote, part, parts = obj[1:-1], 0, None, [], []
    for c in inner:
        if quote:
            part.append(c)
            if c == quote:
                quote = None
            continue
        if c in "'\"`":
            quote = c
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        if c == "," and depth == 0:
            parts.append("".join(part))
            part = []
            continue
        part.append(c)
    parts.append("".join(part))
    keys = []
    for p in (x.strip() for x in parts):
        if not p:
            continue
        if p.startswith("...") or p.startswith("["):
            return None
        m = re.match(r"""^['"]?([A-Za-z_$][\w$]*)['"]?\s*(:|$)""", p)
        if not m:
            return None
        keys.append(m.group(1))
    return keys


def _path_pattern(literal: str) -> str:
    """A JS path literal as a comparable pattern: `${x}` -> {}, query dropped."""
    p = re.sub(r"\$\{[^}]*\}", "{}", literal).split("?")[0]
    p = re.sub(r"^https?://[^/]+", "", p)
    return "/" + p.strip("/")


def _route_pattern(path: str) -> str:
    return "/" + re.sub(r"\{[^}]+\}", "{}", path).strip("/")


def _match(method: str, literal: str, routes: list[dict]):
    """The one route a frontend call reaches, trying it with and without an `/api` base."""
    want = _path_pattern(literal)
    tries = {want, "/api" + want if not want.startswith("/api") else want[4:] or "/"}
    hits = [r for r in routes if r["method"] == method and _route_pattern(r["path"]) in tries]
    return hits[0] if len(hits) == 1 else None


def find_body_key_mismatches(project_dir) -> list[dict]:
    """
    Frontend requests whose literal body sends a key the matched route's body
    model does not declare. [{file, method, path, route, model, sent, unknown,
    declared}]. Never raises.
    """
    try:
        root = Path(project_dir)
        routes = extract_contract(root)
    except Exception:
        return []
    if not routes:
        return []
    found = []
    for p in sorted(root.rglob("*")):
        try:
            if not p.is_file() or p.suffix not in _JS_EXTS or _skipped(p.relative_to(root)):
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        calls = []
        for m in _CALL_RE.finditer(text):
            calls.append((m.group(1).upper(), m.group(3), m.end() - 1))
        for m in _FETCH_RE.finditer(text):
            opts = _object_at(text, m.end() - 1) or ""
            method = re.search(r"""method\s*:\s*['"](\w+)['"]""", opts)
            body = re.search(r"body\s*:\s*JSON\.stringify\(\s*\{", opts)
            if method and body:
                calls.append((method.group(1).upper(), m.group(2),
                              m.end() - 1 + body.end() - 1))
        for method, literal, brace in calls:
            obj = _object_at(text, brace)
            keys = _top_level_keys(obj) if obj else None
            if not keys:
                continue
            route = _match(method, literal, routes)
            if not route or not route["body"] or not route["body_closed"]:
                continue
            declared = [f[0] for f in route["body_fields"]]
            unknown = [k for k in keys if k not in declared]
            if unknown:
                found.append({
                    "file": str(p.relative_to(root)).replace("\\", "/"),
                    "method": method, "path": literal, "route": route["path"],
                    "model": route["body"], "sent": keys, "unknown": unknown,
                    "declared": declared,
                })
    return found


def describe(m: dict) -> str:
    return (f"{m['file']} sends {', '.join(f'`{k}`' for k in m['unknown'])} to "
            f"{m['method']} {m['route']}, whose body {m['model']} declares "
            f"{', '.join(f'`{d}`' for d in m['declared']) or 'no fields'}")


# ── The other two halves of the same contract (2026-12-12) ──────────────────
#
# Found by the live repairs of `7162cc4d`. Once the app started, the page still
# could not mark a task done or delete one, and no check said so:
#
#   * every route answered `response_model=TaskBase`, which has no `id`, so the
#     page's `/tasks/${task.id}` was `/tasks/undefined` for every task;
#   * the page sent `{done: !task.done}` to a PATCH whose body model REQUIRES
#     `title`, so every "mark done" answered 422.
#
# `find_body_key_mismatches` asks "does the page send a key the model does not
# declare?". These ask the two questions it does not.

def _calls(root: Path):
    """(file rel, method, path literal, keys or None) for every frontend write."""
    for p in sorted(root.rglob("*")):
        try:
            if not p.is_file() or p.suffix not in _JS_EXTS or _skipped(p.relative_to(root)):
                continue
            text = p.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        rel = str(p.relative_to(root)).replace("\\", "/")
        for m in _CALL_RE.finditer(text):
            obj = _object_at(text, m.end() - 1)
            yield rel, m.group(1).upper(), m.group(3), (_top_level_keys(obj) if obj else None)
        for m in _FETCH_RE.finditer(text):
            opts = _object_at(text, m.end() - 1) or ""
            method = re.search(r"""method\s*:\s*['"](\w+)['"]""", opts)
            body = re.search(r"body\s*:\s*JSON\.stringify\(\s*\{", opts)
            if method and body:
                obj = _object_at(text, m.end() - 1 + body.end() - 1)
                yield rel, method.group(1).upper(), m.group(2), (_top_level_keys(obj) if obj else None)


def find_missing_required(project_dir) -> list[dict]:
    """
    Frontend requests whose literal body OMITS a field the matched route's
    body model requires: FastAPI answers 422 to every one of them.
    [{file, method, path, route, model, sent, missing}]. Never raises.

    Fires only when the route is matched unambiguously, its body model is read
    whole (every base resolved), and the literal has no spread or computed
    key, so `sent` is everything the request carries.
    """
    try:
        root = Path(project_dir)
        routes = extract_contract(root)
    except Exception:
        return []
    if not routes:
        return []
    found = []
    try:
        for rel, method, literal, keys in _calls(root):
            if not keys:
                continue
            route = _match(method, literal, routes)
            if not route or not route["body"] or not route["body_fields"]:
                continue
            declared = {f[0] for f in route["body_fields"]}
            if route["body_closed"] and any(k not in declared for k in keys):
                # A RENAMED field (`done` sent, `completed` required): the
                # request also sends a key the model does not declare, and
                # `find_body_key_mismatches` already reports it. Saying it
                # twice describes the checker, not the build.
                continue
            missing = [n for n, _t, req in route["body_fields"] if req and n not in keys]
            if missing:
                found.append({"file": rel, "method": method, "path": literal,
                              "route": route["path"], "model": route["body"],
                              "sent": keys, "missing": missing})
    except Exception:
        return found
    return found


def describe_missing(m: dict) -> str:
    return (f"{m['file']} sends only {', '.join(f'`{k}`' for k in m['sent'])} to "
            f"{m['method']} {m['route']}, but its body {m['model']} requires "
            f"{', '.join(f'`{k}`' for k in m['missing'])}, so every such request "
            f"answers 422")


_ID_FIELDS = ("id", "_id", "uuid", "pk")


def find_unaddressable_items(project_dir) -> list[dict]:
    """
    Item routes (`/tasks/{task_id}`) whose collection never tells a client the
    item's key: every readable response model of the collection's GET and POST
    lacks both `id` and the path parameter's own name. A client then has
    nothing to put in the URL. [{collection, item_route, param, models}].
    Never raises.

    Fires only when every such response model is read whole: a route without
    a response model returns whatever the handler returns, and may well carry
    the key, so it says nothing.
    """
    try:
        routes = extract_contract(Path(project_dir))
    except Exception:
        return []
    found, seen = [], set()
    for r in routes:
        m = re.match(r"^(.*)/\{(\w+)\}/?$", r["path"])
        if not m:
            continue
        collection, param = (m.group(1) or "/"), m.group(2)
        if (collection, param) in seen:
            continue
        seen.add((collection, param))
        coll = [c for c in routes
                if c["method"] in ("GET", "POST")
                and c["path"].rstrip("/") == collection.rstrip("/")]
        if not coll or any(c["item_fields"] is None for c in coll):
            continue
        keys = set(_ID_FIELDS) | {param}
        if any(keys & set(c["item_fields"]) for c in coll):
            continue
        found.append({
            "collection": collection, "item_route": r["path"], "param": param,
            "models": sorted({c["item_model"] for c in coll}),
            "file": r["file"],
        })
    return found


def describe_unaddressable(m: dict) -> str:
    return (f"{m['item_route']} needs `{m['param']}`, but every answer of "
            f"{m['collection']} ({', '.join(m['models'])}) omits `id` and "
            f"`{m['param']}`, so a client cannot address an item it was given "
            f"(add `id` to the response model)")
