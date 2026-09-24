"""
tools/undeclared_route_check.py — a shipped test requests a route the app never declared
========================================================================================

Row 3 on 2026-09-23 reported `done` and `verified` and implemented one of the
four entities its prompt named:

    GET /suppliers          -> 200
    GET /products           -> 404
    GET /warehouses         -> 404
    GET /stock_movements    -> 404

The architect planned four entities, the tester wrote tests for four, the
tables and schemas were created for four, and one was implemented. Every check
that decides a verdict passed it, `feature_coverage` at 6/6. The only one that
noticed was `generated_tests`, with `assert 404 == 201`, and that check is by
design not allowed to decide a row: 72 of 86 corpus builds fail their own suite.

So this does not ask "does the suite fail". It asks one narrow question that
compares the plan against the result:

    **The pipeline's own tester wrote a request to a route that the
    pipeline's own backend never wrote, and got 404 where it expected 2xx.**

Both halves are required, and that is what makes it safe:

  * the test FAILED with `assert 404 == 2xx` (read from `generated_tests`'
    recorded output) — a test that asks for a missing path on purpose and
    expects 404 never reaches this;
  * a request in that test names a first path segment that no route, router
    prefix or mount in the application declares. Row 7 (a hand-verified PASS)
    fails `assert 404 == 204` deleting a row that does not exist, against a
    backend that declares `@app.delete("/api/tasks/{task_id}")`. The route
    exists; 404 is the correct answer; this stays silent.

Measured before it was built, over the 86-build baseline: 3 builds carry an
`assert 404 == 2xx`; 2 are genuinely undeclared (the same defect as row 3) and
1 is row 7. 2 true, 0 false.

Precision over recall, the same stance as the other static checks:

  * only a web API (`BuildShapes.is_web`);
  * a route path, prefix or mount that is not a string this module can resolve
    makes the whole check silent — it cannot know what the app serves;
  * a catch-all (`/{path}` as the first segment) or a mount at `/` makes it
    silent too;
  * a request whose first segment is computed (`f"{BASE}/x"`) is ignored.

It is `failed`, never fatal. The app runs; it is not what was asked for, and it
must not read `verified`.

Deterministic and free: no LLM, no tokens. Never raises.
"""

from __future__ import annotations

import ast
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import config
from tools.build_shape import detect_shapes
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "undeclared_route"

_ROUTE_DECORATORS = {
    "get", "post", "put", "patch", "delete", "head", "options", "trace",
    "route", "api_route", "websocket",
}
_ROUTE_CALLS = {"add_api_route", "add_route", "add_websocket_route",
                "add_url_rule"}
_PREFIX_KWARGS = {"prefix", "url_prefix"}
_REQUEST_METHODS = {"get", "post", "put", "patch", "delete", "head", "options"}

#: Served by FastAPI itself, never declared by the application.
_BUILTIN_SEGMENTS = {"docs", "redoc", "openapi.json"}

#: `FAILED tests/test_products.py::test_create_product - assert 404 == 201`
_FAILED_404 = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<file>[^\s:]+\.py)::(?P<node>\S+)"
    r".*?\b404\s*==\s*2\d\d\b")


@dataclass
class Vocabulary:
    """What the application declares, reduced to first path segments."""
    segments: set = field(default_factory=set)
    routes: int = 0
    #: Why the vocabulary cannot be trusted, if it cannot. Non-empty = silent.
    opaque: list = field(default_factory=list)
    #: Any `prefix=` / `url_prefix=` seen at all.
    prefixes: int = 0
    #: `@router.get("/{id}")` sites: relative to a prefix, so NOT a catch-all
    #: — unless the project declares no prefix anywhere.
    relative_params: list = field(default_factory=list)


@dataclass
class Undeclared:
    test_file: str
    test: str
    line: int
    path: str
    segment: str


def _is_test(rel: str) -> bool:
    parts = rel.split("/")
    return (any(p in ("tests", "test") for p in parts[:-1])
            or parts[-1].startswith("test_")
            or parts[-1].endswith("_test.py")
            or parts[-1] == "conftest.py")


def _first_segment(path: str) -> str | None:
    """`/products/{id}` -> `products`; `/` -> None; `/{x}` -> `{x}`."""
    path = path.split("?", 1)[0].split("#", 1)[0].strip()
    for seg in path.split("/"):
        if seg:
            return seg
    return None


def _is_param(seg: str) -> bool:
    return (seg.startswith("{") and seg.endswith("}")) or (
        seg.startswith("<") and seg.endswith(">"))


def _module_strings(tree: ast.AST) -> dict:
    """Module-level `NAME = "literal"` — how a prefix is usually named."""
    out = {}
    for node in getattr(tree, "body", []):
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            out[node.targets[0].id] = node.value.value
    return out


def _resolve(expr, names: dict) -> str | None:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.Name) and expr.id in names:
        return names[expr.id]
    return None


def _add(vocab: Vocabulary, path: str, where: str) -> None:
    seg = _first_segment(path)
    if seg is None:
        return
    if _is_param(seg):
        vocab.opaque.append(f"{where} declares a catch-all `{path}`")
        return
    vocab.segments.add(seg)


def _scan_app_module(source: str, rel: str, vocab: Vocabulary) -> None:
    try:
        tree = ast.parse(source)
    except Exception:
        return
    names = _module_strings(tree)
    # Names bound to the application itself. A leading `{param}` on one of
    # these IS a catch-all; on a router it is relative to the router's prefix.
    # Live row 3 (c01cd42d) declared `@router.get("/{product_id}")` under
    # `prefix="/products"`, and reading that as a catch-all silenced the check
    # on exactly the shape it was written for.
    apps = {
        n.targets[0].id for n in ast.walk(tree)
        if isinstance(n, ast.Assign) and len(n.targets) == 1
        and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Call)
        and (getattr(n.value.func, "id", None) or getattr(n.value.func, "attr", ""))
        in ("FastAPI", "Flask", "Starlette")
    }

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call)
                        and isinstance(dec.func, ast.Attribute)
                        and dec.func.attr in _ROUTE_DECORATORS):
                    continue
                vocab.routes += 1
                arg = dec.args[0] if dec.args else next(
                    (k.value for k in dec.keywords if k.arg in ("path", "rule")),
                    None)
                if arg is None:
                    continue          # `@router.get()` — the router's prefix
                path = _resolve(arg, names)
                if path is None:
                    vocab.opaque.append(
                        f"{rel}:{dec.lineno} declares a route whose path is "
                        f"computed")
                else:
                    seg = _first_segment(path)
                    owner = getattr(dec.func.value, "id", None)
                    if seg is not None and _is_param(seg) and owner not in apps:
                        vocab.relative_params.append(f"{rel}:{dec.lineno} `{path}`")
                    else:
                        _add(vocab, path, f"{rel}:{dec.lineno}")

        if not isinstance(node, ast.Call):
            continue
        func = node.func
        attr = func.attr if isinstance(func, ast.Attribute) else (
            func.id if isinstance(func, ast.Name) else "")

        if attr in _ROUTE_CALLS or attr == "mount":
            if attr in _ROUTE_CALLS:
                vocab.routes += 1
            arg = node.args[0] if node.args else next(
                (k.value for k in node.keywords if k.arg in ("path", "rule")),
                None)
            path = _resolve(arg, names) if arg is not None else None
            if path is None:
                vocab.opaque.append(f"{rel}:{node.lineno} `{attr}` with a "
                                    f"computed path")
            elif attr == "mount" and _first_segment(path) is None:
                vocab.opaque.append(f"{rel}:{node.lineno} mounts at `/`")
            else:
                _add(vocab, path, f"{rel}:{node.lineno}")

        for kw in node.keywords:
            if kw.arg not in _PREFIX_KWARGS:
                continue
            vocab.prefixes += 1
            prefix = _resolve(kw.value, names)
            if prefix is None:
                vocab.opaque.append(f"{rel}:{node.lineno} `{kw.arg}=` is computed")
            else:
                _add(vocab, prefix, f"{rel}:{node.lineno}")


def declared_vocabulary(project: Path) -> Vocabulary:
    vocab = Vocabulary()
    for path in sorted(project.rglob("*.py")):
        if any(p in ("__pycache__", "venv", ".venv", "node_modules")
               for p in path.parts):
            continue
        rel = str(path.relative_to(project)).replace("\\", "/")
        if _is_test(rel):
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        _scan_app_module(source, rel, vocab)
    if vocab.relative_params and not vocab.prefixes:
        # No prefix anywhere, so a router's `/{x}` is served at the root.
        vocab.opaque.append(
            f"{vocab.relative_params[0]} is a catch-all: nothing prefixes it")
    if vocab.routes == 0:
        # A prefix on a router with no handlers serves nothing. `9733027d`
        # included six prefixed routers and declared not one handler; counting
        # the prefixes made every one of its 404s read as "declared".
        vocab.segments.clear()
    return vocab


def _request_path(call: ast.Call) -> tuple[str, int] | None:
    """The literal leading path of `client.get("/x")` / `client.get(f"/x/{i}")`."""
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in _REQUEST_METHODS:
        arg = call.args[0] if call.args else next(
            (k.value for k in call.keywords if k.arg == "url"), None)
    elif func.attr == "request" and len(call.args) >= 2:
        arg = call.args[1]
    else:
        return None
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        text = arg.value
    elif (isinstance(arg, ast.JoinedStr) and arg.values
          and isinstance(arg.values[0], ast.Constant)):
        text = str(arg.values[0].value)
        # The first segment must be COMPLETE inside the literal: `f"/x/{i}"`
        # is fine, `f"/x{suffix}"` is not.
        if "/" not in text.lstrip("/") and len(arg.values) > 1:
            return None
    else:
        return None
    if text.startswith(("http://", "https://")):
        text = urlsplit(text).path or "/"
    if not text.startswith("/"):
        return None
    return text, getattr(call, "lineno", 0)


def _find_function(tree: ast.AST, node_id: str):
    """`TestX::test_y[param]` or `test_y[param]` -> the FunctionDef."""
    parts = [re.sub(r"\[.*$", "", p) for p in node_id.split("::")]
    scope = getattr(tree, "body", [])
    found = None
    for part in parts:
        found = next((n for n in scope
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef,
                                        ast.ClassDef))
                      and n.name == part), None)
        if found is None:
            return None
        scope = getattr(found, "body", [])
    return found if isinstance(found, (ast.FunctionDef,
                                       ast.AsyncFunctionDef)) else None


def _requests_in(func, helpers: dict, depth: int = 0) -> list:
    out = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        got = _request_path(node)
        if got:
            out.append(got)
        elif (depth == 0 and isinstance(node.func, ast.Name)
              and node.func.id in helpers):
            out.extend(_requests_in(helpers[node.func.id], helpers, depth + 1))
    return out


def failed_404_tests(tests_outcome) -> list:
    """`[(test_file, node_id), ...]` for every `assert 404 == 2xx` failure."""
    if tests_outcome is None:
        return []
    if isinstance(tests_outcome, dict):
        evidence = tests_outcome.get("evidence") or {}
        findings = tests_outcome.get("findings") or []
    else:
        evidence = getattr(tests_outcome, "evidence", None) or {}
        findings = getattr(tests_outcome, "findings", None) or []
    lines = (evidence.get("stdout") or "").splitlines() + list(findings)
    seen, out = set(), []
    for line in lines:
        m = _FAILED_404.search(line.strip())
        if not m:
            continue
        key = (m.group("file").replace("\\", "/"), m.group("node"))
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


#: pytest's final summary counts: "3 failed, 2 passed, 4 errors in 1.2s".
_RAN_COUNT = re.compile(r"\b(\d+) (passed|failed)\b")
#: A per-test result line: "FAILED tests/test_api.py::test_x - ...".
_RAN_LINE = re.compile(r"^(FAILED|PASSED) \S+::\S+", re.M)


def tests_ran(tests_outcome) -> bool:
    """Did at least one shipped test EXECUTE (pass or fail)?

    Collection errors alone ("4 errors in 2.30s", "Interrupted: N errors
    during collection") mean no test body ran, so no request was made.
    """
    if tests_outcome is None:
        return False
    if isinstance(tests_outcome, dict):
        evidence = tests_outcome.get("evidence") or {}
        findings = tests_outcome.get("findings") or []
    else:
        evidence = getattr(tests_outcome, "evidence", None) or {}
        findings = getattr(tests_outcome, "findings", None) or []
    out = "\n".join([evidence.get("stdout") or "", *map(str, findings)])
    return (any(int(m.group(1)) > 0 for m in _RAN_COUNT.finditer(out))
            or _RAN_LINE.search(out) is not None)


def find_undeclared(project: Path, failures: list,
                    vocab: Vocabulary) -> list[Undeclared]:
    out: list[Undeclared] = []
    trees: dict = {}
    for test_file, node_id in failures:
        path = project / test_file
        if test_file not in trees:
            try:
                trees[test_file] = ast.parse(
                    path.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                trees[test_file] = None
        tree = trees[test_file]
        if tree is None:
            continue
        func = _find_function(tree, node_id)
        if func is None:
            continue
        helpers = {n.name: n for n in tree.body
                   if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                   and not n.name.startswith("test")}
        for text, line in _requests_in(func, helpers):
            seg = _first_segment(text)
            if (seg is None or _is_param(seg) or seg in _BUILTIN_SEGMENTS
                    or seg in vocab.segments):
                continue
            out.append(Undeclared(test_file, node_id, line,
                                  text.split("?", 1)[0], seg))
    return out


def check_undeclared_routes(root: str, tests_outcome=None) -> VerificationOutcome:
    """
    `tests_outcome` is `generated_tests`' outcome (object or stored dict) for
    the same run. Without one there is nothing to compare, and the check says
    so rather than reading as a pass.
    """
    try:
        base = Path(config.OUTPUT_DIR)
        project = base / root
        if not project.is_dir():
            return VerificationOutcome.not_applicable(
                CHECK, detail="the project directory does not exist")
        shapes = detect_shapes(project, rel_to=base)
    except Exception as e:
        return VerificationOutcome.not_run(
            CHECK, detail=f"cannot read the project: {e}")

    if not shapes.is_web:
        return VerificationOutcome.not_applicable(
            CHECK, detail="this project is not a web API")

    status = (tests_outcome.get("status") if isinstance(tests_outcome, dict)
              else getattr(getattr(tests_outcome, "status", None), "value", None))
    if status is None:
        return VerificationOutcome.not_run(
            CHECK, detail="no result from the shipped test suite to compare "
                          "against", shape=shapes.describe())
    if status != "failed":
        return VerificationOutcome.not_applicable(
            CHECK, detail=f"the shipped suite is {status}, so no test was "
                          f"refused a route", shape=shapes.describe())

    try:
        failures = failed_404_tests(tests_outcome)
        if not failures:
            # "No test got a 404" is evidence only if some test RAN. Live row
            # 3 on 2026-09-24: pytest exit 2, "Interrupted: 4 errors during
            # collection", zero tests executed because the app could not be
            # imported, and this said `verified`. Silence is not a pass.
            #
            # NOT_APPLICABLE, not NOT_RUN: the row verdict fails any NOT_RUN,
            # and the missing input here is the shipped suite, which by design
            # never decides a row (`generated_tests` is a manual check). The
            # first version said NOT_RUN and the Docker corpus showed it would
            # have failed 24 builds, row 1's hand-verified pass among them,
            # for their test files alone. Not applicable is never evidence,
            # so this still claims nothing.
            if not tests_ran(tests_outcome):
                return VerificationOutcome.not_applicable(
                    CHECK, detail="the shipped suite failed before any test "
                                  "ran (collection or import errors), so no "
                                  "request ever reached a route",
                    shape=shapes.describe())
            return VerificationOutcome.verified(
                CHECK, detail="no shipped test was answered 404 where it "
                              "expected success", shape=shapes.describe())

        vocab = declared_vocabulary(project)
        if vocab.opaque:
            return VerificationOutcome.not_applicable(
                CHECK, detail=(f"{len(failures)} test(s) got 404, but the "
                               f"declared routes cannot be read statically: "
                               f"{vocab.opaque[0]}"),
                shape=shapes.describe())

        missing = find_undeclared(project, failures, vocab)
    except Exception as e:
        return VerificationOutcome.not_run(
            CHECK, detail=f"the check itself raised {type(e).__name__}: {e}")

    declared = (", ".join(f"/{s}" for s in sorted(vocab.segments))
                or "no routes at all")
    detail = (f"{len(failures)} test(s) answered 404 where they expected "
              f"success; the application declares {declared}")
    if not missing:
        return VerificationOutcome.verified(
            CHECK, detail=detail + " — every path they request is declared",
            shape=shapes.describe())

    by_segment: dict = {}
    for m in missing:
        by_segment.setdefault(m.segment, []).append(m)
    findings = []
    for seg, hits in sorted(by_segment.items()):
        first = hits[0]
        more = f" and {len(hits) - 1} more request(s)" if len(hits) > 1 else ""
        findings.append(
            f"the shipped tests request `/{seg}` ({first.test_file}:{first.line}"
            f" `{first.path}` in {first.test}{more}) and got 404: the "
            f"application declares no route under `/{seg}`. What it declares: "
            f"{declared}. Part of what was planned was never built — add the "
            f"`/{seg}` handlers.")

    return VerificationOutcome.failed(
        CHECK, findings, detail=detail, shape=shapes.describe(),
        evidence={
            "missing_segments": sorted(by_segment),
            "declared_segments": sorted(vocab.segments),
            "failed_404_tests": [f"{f}::{n}" for f, n in failures],
        })
