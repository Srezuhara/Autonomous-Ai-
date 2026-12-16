"""
tools/runtime_smoke.py — Phase 22
==================================
Boot the generated FastAPI app in a subprocess and actually call its routes.

WHY
---
Every gate before this one answers a weaker question than the user's:

  import check  → "does `python routes.py` exit 0?"   (module-level code only)
  debug score   → same question, retried
  static audit  → "does anything LOOK wrong on disk?"  (never executes)

None of them answer "does the app respond?". The todo_app build scored debug
3/3 while every endpoint was either an empty stub or a guaranteed 500 — the
phantom `from weather import get_weather` sat inside a handler body, so it only
raised when a request arrived, which nothing ever did.

This module sends the requests. It costs zero LLM tokens and is the first check
in the pipeline whose failure means "the shipped app does not work".

The probe runs in a subprocess because importing a generated app executes
arbitrary generated code, which can hang, exit, or corrupt the parent process.
"""
from __future__ import annotations

import json
from tools.build_files import write_text_nofollow
import logging
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import config
from tools import sandbox
from tools.build_shape import detect_shapes

logger = logging.getLogger(__name__)

SMOKE_TIMEOUT = 120

#: Phase 26.1. ON since 2026-09-16, and only since: a checker is a
#: hypothesis until it has been run against real builds, and turning this
#: on changes what a shipped build is SAID to be. What the 67-build corpus
#: said, with it on:
#:   * 32 new findings, all labelled, no finding removed and no minimal
#:     answer changed -- the minimal request is unaffected by its presence;
#:   * exactly TWO builds changed verdict, `bookmark_manager_464da0fb`
#:     (`GET /bookmarks?tag=` -> `no such table: bookmarks_tags`, a defect
#:     the build's own BUILD_CONTEXT.md already recorded and this probe had
#:     never asked about) and `bookmark_manager_3aea19e3` (`tags:
#:     List[TagRead]` iterated as names and bound into SQL). Both were
#:     hand-verified in the source;
#:   * the designated control, `task_manager_api_1350215f`, kept its
#:     required-only failure and added the matching full one -- still
#:     failing, for the same reason, not for a new one;
#:   * the other 30 findings were ECHOES, which is why `_mark_redundant`
#:     exists.
#: `verify_corpus.py --no-full-probe` still runs the minimal probe alone,
#: so the two can be compared again.
FULL_PROBE_DEFAULT = True

# Entry points to try, in order of likelihood.
_ENTRY_CANDIDATES = ("main.py", "app.py", "api.py", "server.py")


def _parse_frames(error: str) -> list:
    """
    The project files named in a probe error, in call order.

    Parsed from the `(at a.py:1 in f -> b.py:2 in g)` suffix the probe writes.
    Empty when the failure produced no traceback at all — a 500 the app
    returned deliberately, for instance.
    """
    match = re.search(r"\(at ([^)]+)\)\s*$", error or "")
    if not match:
        return []
    out = []
    for part in match.group(1).split("->"):
        frame = re.match(r"\s*(\S+\.py):(\d+) in (\S+)\s*$", part)
        if frame:
            out.append({
                "file": frame.group(1),
                "line": int(frame.group(2)),
                "function": frame.group(3),
            })
    return out


@dataclass
class RouteProbe:
    path:   str
    method: str
    status: int | None = None
    error:  str = ""
    constraint: bool = False
    swallowed: bool = False     # a 4xx whose body is a caught server exception
    #: This entry came from the FULL probe — every optional field populated,
    #: one element in every list, optional query parameters supplied — rather
    #: than from the minimal required-fields-only request. Kept as a field so a
    #: finding can say which request produced it: the two are different
    #: questions about the same route, and a corpus diff has to separate them.
    full: bool = False
    #: Pydantic model names this route's signature exposes (body field and
    #: response model, one level of nesting). Phase 26.2 uses it to re-run
    #: exactly the routes a field repair could have affected.
    models: list = field(default_factory=list)
    #: `{"kind": list|dict|scalar|empty|non_json, "n": size}` for a 2xx
    #: answer, `{}` otherwise. Phase 31.10's regression gate compares these
    #: between versions, because a route stubbed to `return []` keeps its 200.
    shape: dict = field(default_factory=dict)
    #: A full probe that told us nothing the minimal probe had not already
    #: said: same method, same path, same status. Set by `_mark_redundant`
    #: after the run, never inside the sandbox -- the sandbox sees one request
    #: at a time and cannot know what the other one answered. Such an entry is
    #: still a probe that ran (it counts in `total`), but it is not a separate
    #: finding, because reporting `POST /products/ -> 500` twice describes the
    #: prober, not the build.
    redundant: bool = False

    @property
    def ok(self) -> bool:
        if self.swallowed:
            return False
        # A route that answers at all is working: 4xx is a valid answer to an
        # unauthenticated / unparameterised probe. 5xx is the app breaking.
        #
        # The exception is a 5xx raised by a database constraint rejecting the
        # synthetic body the probe invented (a supplier_id that does not exist,
        # a name already taken). That says nothing about the handler, and
        # blaming it would spend a repair call on correct code.
        if self.constraint:
            return True
        return self.status is not None and self.status < 500

    @property
    def frames(self) -> list:
        """The project files in this probe's traceback, in call order."""
        return _parse_frames(self.error)

    @property
    def blame_file(self) -> str:
        """
        The file a repair should be aimed at: the outermost project frame.

        That is the handler the router called. When a handler hands a helper
        the wrong thing, the exception surfaces in the helper — repairing there
        would harden the helper against bad input instead of fixing the caller.
        """
        frames = self.frames
        return frames[0]["file"] if frames else ""


@dataclass
class SmokeResult:
    ran:        bool = False
    app_loaded: bool = False
    probes:     list[RouteProbe] = field(default_factory=list)
    error:      str = ""
    entry:      str = ""
    #: The probe ran out of time twice. Kept separate from `error` because a
    #: timeout is not evidence of the same thing a failed import is: the app
    #: may boot perfectly and simply not have finished within the budget. The
    #: caller needs to be able to say which of the two it saw.
    timed_out:  bool = False
    #: The sandbox raised before the probe could run (a Docker daemon error).
    #: A hole in the evidence, never a verdict on the app: without this a
    #: working web app was `unusable` — "could not be started at all" — when
    #: the engine failed (measured 2026-09-19 by making `sandbox.run` raise).
    harness_error: str = ""

    @property
    def failures(self) -> list[RouteProbe]:
        """The probes worth reporting: every failure except a redundant echo.

        A redundant entry is dropped here rather than never recorded, so
        `total` still counts every request that was actually sent. Dropping it
        cannot turn a failed build into a verified one: an echo exists only
        because the minimal probe of the same route failed, and that failure is
        never itself redundant.
        """
        return [p for p in self.probes if not p.ok and not p.redundant]

    @property
    def total(self) -> int:
        return len(self.probes)

    @property
    def passed(self) -> int:
        return sum(1 for p in self.probes if p.ok)

    @property
    def blame_file(self) -> str:
        """
        The generated file to repair when the app never loaded.

        The *innermost* project frame — the opposite of RouteProbe.blame_file,
        and deliberately so. A 500 means the caller handed a helper something
        wrong, so the caller is at fault. A failed import means main.py did
        nothing but `from routes import router`; the module that raised is the
        one to repair — a bad response_model on a route decorator, say, which
        fails at import time and takes every endpoint with it.
        """
        frames = _parse_frames(self.error)
        return frames[-1]["file"] if frames else ""

    def summary(self) -> str:
        if not self.ran:
            return f"smoke test did not run ({self.error or 'no entry point'})"
        if not self.app_loaded:
            return f"app failed to load: {self.error}"
        if not self.probes:
            return "app loaded but declares no routes"
        return f"{self.passed}/{self.total} routes responded without a server error"


def fatal_reason(smoke: SmokeResult, web_expected: bool) -> str | None:
    """
    Why this probe result means the web app does not run at all, or None.

    The ONE place that decision is made (Phase 32). It used to live inline in
    five branches of `Pipeline._smoke_test_runtime`, which meant a second
    verifier — the zero-token re-verification a remix gets — could only agree
    with the pipeline by copying it, and a copy is a second answer waiting to
    drift. `web_expected` is whether the shape detector found a web app: a
    probe with no entry point is fatal for a web build and says nothing about
    a CLI.

    "Some routes fail" is NOT fatal; "every route fails" is. The first is a
    build with broken endpoints, the second one that does not work.

    A sandbox failure is never fatal: it says nothing about the app.
    """
    if smoke.harness_error:
        return None
    if not smoke.ran or not smoke.entry:
        return "the web app could not be started at all" if web_expected else None
    if smoke.timed_out:
        return "the application did not respond within the probe budget"
    if not smoke.app_loaded:
        return "the application does not start"
    if not smoke.probes:
        return "the application declares no routes"
    if smoke.failures and smoke.passed == 0:
        return "every endpoint returns a server error"
    return None


# The probe script runs INSIDE the generated project. Keep it dependency-free
# beyond fastapi itself, and never let it raise out of main().
_PROBE_SRC = r'''
import json, sys, os, warnings
warnings.filterwarnings("ignore")

result = {"app_loaded": False, "probes": [], "error": ""}

# Substituted by the caller, the way __ENTRY_MODULE__ is. A switch
# rather than an environment variable because this script runs in a
# sandboxed subprocess whose environment is deliberately controlled.
FULL_PROBE = __FULL_PROBE__

def emit():
    sys.stdout.write("<<<SMOKE_JSON>>>" + json.dumps(result))
    sys.stdout.flush()

def _shape(resp):
    """
    What a 2xx answer CONTAINED, never the answer itself: its kind and size.

    Phase 31.10. A refine that turns a working `GET /items` into
    `return []` still answers 200, so every status-based check stays
    verified. The regression gate compares these shapes between the
    previous version and the new one. The body is not recorded: it could
    hold anything, and the size is all the comparison needs.
    """
    try:
        if not (200 <= resp.status_code < 300):
            return {}
        raw = resp.content or b""
        if not raw.strip():
            return {"kind": "empty", "n": 0}
        try:
            data = resp.json()
        except Exception:
            return {"kind": "non_json", "n": len(raw)}
        if isinstance(data, list):
            return {"kind": "list", "n": len(data)}
        if isinstance(data, dict):
            return {"kind": "dict", "n": len(data)}
        if data is None or data == "":
            return {"kind": "empty", "n": 0}
        return {"kind": "scalar", "n": 1}
    except Exception:
        return {}

try:
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (here, os.path.dirname(here)):
        if p not in sys.path:
            sys.path.insert(0, p)

    project_root = os.path.dirname(here)

    def describe(exc):
        """
        Type, message, and every frame inside the generated project.

        The chain matters, not just its end. A handler that passes the wrong
        object to a helper blows up *in the helper*, so recording only the last
        frame sent the repair to the file that raised rather than the file that
        was wrong — and a "fix" there means teaching the helper to accept bad
        input. The caller is the first project frame; both are reported, in
        call order, so the repair can be aimed and given its context.
        """
        import traceback
        label = "{}: {}".format(type(exc).__name__, str(exc)[:200])
        try:
            frames = traceback.extract_tb(exc.__traceback__)
            chain = []
            for fr in frames:
                if fr.filename.startswith("<"):
                    continue        # <frozen importlib._bootstrap>, <string>, ...
                fn = os.path.abspath(fr.filename)
                if not fn.startswith(project_root) or "site-packages" in fn:
                    continue
                # This probe is written into the project directory, so it is a
                # "project frame" too — and it is always the outermost one.
                # Leaving it in makes it the blamed file for every failure.
                if os.path.basename(fn) == "_smoke_probe.py":
                    continue
                rel = os.path.relpath(fn, project_root).replace("\\", "/")
                chain.append("{}:{} in {}".format(rel, fr.lineno, fr.name))
            if chain:
                return "{} (at {})".format(label, " -> ".join(chain[-4:]))
        except Exception:
            pass
        return label

    import importlib
    module = importlib.import_module("__ENTRY_MODULE__")
    app = getattr(module, "app", None)
    if app is None:
        result["error"] = "module defines no `app` object"
        emit(); raise SystemExit(0)

    from fastapi.testclient import TestClient
    result["app_loaded"] = True

    # Enumerate declared routes, skipping FastAPI's own docs endpoints.
    #
    # FastAPI 0.141 stopped flattening `include_router` into `app.routes`: an
    # included router is now ONE `_IncludedRouter` entry with no path and no
    # methods, and walking `app.routes` found nothing — every modular app read
    # "declares no routes". Found when the docker sandbox installed the newest
    # FastAPI a project's `fastapi>=0.111.0` allowed. `iter_route_contexts` is
    # the supported walk there and yields each route's EFFECTIVE path (router
    # prefix included); older FastAPI has no such function and flat routes.
    SKIP = {"/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect"}

    def _declared(app):
        try:
            from fastapi.routing import iter_route_contexts
        except ImportError:
            iter_route_contexts = None
        if iter_route_contexts is not None:
            for ctx in iter_route_contexts(getattr(app, "routes", [])):
                yield (getattr(ctx, "path", None), getattr(ctx, "methods", None),
                       getattr(ctx, "route", ctx))
        else:
            for r in getattr(app, "routes", []):
                yield getattr(r, "path", None), getattr(r, "methods", None), r

    routes = []
    for path, methods, r in _declared(app):
        if not path or not methods or path in SKIP:
            continue
        for m in methods:
            if m in ("HEAD", "OPTIONS"):
                continue
            routes.append((path, m, r))

    # ---- Synthesised request bodies -------------------------------------
    # Sending `json={}` makes every POST/PUT fail validation and return 422,
    # which `RouteProbe.ok` counts as a pass -- so the handler body never runs
    # and a write path is scored green without executing a single line of it.
    # Row 3 on 2026-08-30 shipped `16/16` while every POST /suppliers/ raised
    # AttributeError, because routes.py read `sup.contact` and schemas.py
    # declared `contact_email`. Build a minimal body that satisfies the route's
    # own request model so the handler actually executes.
    #
    # Precision over recall (as in tools/sql_schema_check): when a field cannot
    # be synthesised confidently we fall back to `{}` and accept the old 422
    # rather than invent a value that could fail validation for our reasons.
    import datetime as _dt, enum as _enum, typing as _t, uuid as _uuid

    def _example_value(ann, depth=0, full=False):
        if ann is None or depth > 3:
            return None
        try:
            origin = _t.get_origin(ann)
            args = _t.get_args(ann)
        except Exception:
            origin, args = None, ()
        if origin is not None:
            is_union = origin is _t.Union
            if not is_union:
                try:
                    import types as _types
                    is_union = origin is getattr(_types, "UnionType", None)
                except Exception:
                    pass
            if is_union:
                for a in args:
                    if a is type(None):
                        continue
                    return _example_value(a, depth + 1, full)
                return None
            if origin in (list, set, tuple, frozenset):
                # `[]` satisfies validation and reaches nothing. A handler
                # guarded by `if payload.tags:` treats an empty list exactly as
                # it treats a missing one, so the branch that does the work --
                # and the branch that breaks -- is never entered. Under the
                # full probe, put ONE element of the declared item type in it.
                if not full:
                    return []
                item = _example_value(args[0], depth + 1, full) if args else None
                return [] if item is None else [item]
            if origin is dict:
                return {}
        try:
            if isinstance(ann, type):
                if issubclass(ann, _enum.Enum):
                    vals = list(ann)
                    return vals[0].value if vals else None
                # bool before int, datetime before date: each is a subclass of
                # the next and would otherwise be answered by the wrong branch.
                if issubclass(ann, bool):
                    return True
                if issubclass(ann, int):
                    return 1
                if issubclass(ann, float):
                    return 1.0
                if issubclass(ann, _dt.datetime):
                    return "2024-01-01T00:00:00"
                if issubclass(ann, _dt.date):
                    return "2024-01-01"
                if issubclass(ann, _uuid.UUID):
                    return "00000000-0000-0000-0000-000000000000"
                if issubclass(ann, (str, bytes)):
                    return "test"
                if getattr(ann, "model_fields", None) is not None:
                    return _example_model(ann, depth + 1, full)
                if getattr(ann, "__fields__", None) is not None:
                    return _example_model(ann, depth + 1, full)
        except Exception:
            return None
        return None

    def _example_model(model, depth=0, full=False):
        """The smallest body the model will accept -- or, with `full`, the
        largest one it declares.

        Required-only is the honest default: every value is invented, and a
        field the model marks optional is one the caller may legitimately omit.
        But "optional" is where handlers keep their branches. `if payload.tags:`
        is false for a missing field AND for `[]`, so the code that reads the
        tags never ran and a route full of them scored green. The full body is
        the other half of the question: not "does the route accept the least I
        can send" but "does it survive everything it says it takes".

        A field that cannot be synthesised is skipped rather than failing the
        whole body -- unlike the required path, where a missing value means the
        request would be rejected and the handler never reached. Here an
        un-synthesisable optional costs only that one field.
        """
        out = {}
        mf = getattr(model, "model_fields", None)
        if mf is not None:                                   # pydantic v2
            for name, f in mf.items():
                try:
                    required = f.is_required()
                except Exception:
                    continue
                if not required and not full:
                    continue
                v = _example_value(getattr(f, "annotation", None), depth, full)
                if v is None:
                    if required:
                        return None
                    continue
                out[getattr(f, "alias", None) or name] = v
            return out
        for name, f in (getattr(model, "__fields__", None) or {}).items():
            required = getattr(f, "required", False)
            if not required and not full:
                continue
            ann = getattr(f, "outer_type_", None) or getattr(f, "type_", None)
            v = _example_value(ann, depth, full)
            if v is None:
                if required:
                    return None
                continue
            out[getattr(f, "alias", None) or name] = v
        return out

    def _synth_body(route, full=False):
        bf = getattr(route, "body_field", None)
        if bf is None:
            return {}
        ann = getattr(bf, "type_", None)
        if ann is None:
            ann = getattr(getattr(bf, "field_info", None), "annotation", None)
        v = _example_value(ann, 0, full)
        return v if isinstance(v, (dict, list)) else {}

    def _route_models(route):
        """Every pydantic model name this route's signature exposes.

        Phase 26.2 needs it. A field repair edits a MODEL, and the only honest
        way to ask whether that repair worked is to re-run the routes that
        actually take or return that model -- judging it on the whole app would
        revert a correct repair whenever anything else in the build was broken,
        and judging it on nothing but the source is what let
        `tags: List[TagRead]` be accepted while the handler 500s on it.

        Body field and response model, plus one level of nesting, which is
        where list element types live (`tags: List[TagRead]`). Names only: the
        caller is outside the sandbox and cannot see these classes.
        """
        names = []

        def add(ann, depth=0):
            if ann is None or depth > 1:
                return
            origin = getattr(ann, "__origin__", None)
            if origin is not None:
                for arg in getattr(ann, "__args__", ()) or ():
                    add(arg, depth)
                return
            name = getattr(ann, "__name__", None)
            if not name or not hasattr(ann, "model_fields") and not hasattr(
                    ann, "__fields__"):
                return
            if name not in names:
                names.append(name)
            fields = getattr(ann, "model_fields", None) or getattr(
                ann, "__fields__", None) or {}
            for f in fields.values():
                sub = getattr(f, "annotation", None)
                if sub is None:
                    sub = getattr(f, "type_", None)
                add(sub, depth + 1)

        try:
            bf = getattr(route, "body_field", None)
            if bf is not None:
                ann = getattr(bf, "type_", None)
                if ann is None:
                    ann = getattr(getattr(bf, "field_info", None),
                                  "annotation", None)
                add(ann)
            add(getattr(route, "response_model", None))
        except Exception:
            pass
        return names

    def _synth_query(route):
        """Optional query parameters the route declares, with invented values.

        GET and DELETE are sent bare today, so a filter branch is never
        exercised: `GET /bookmarks?tag=` in row 2 reaches a broken tag query
        that no probe has ever run, and the route scores green because the
        unfiltered list works. FastAPI has already parsed these into
        `dependant.query_params`; read them from there rather than re-deriving
        a signature. Required query params are supplied by the ordinary probe
        path, so this fills in the optional ones.
        """
        out = {}
        dep = getattr(route, "dependant", None)
        for p in (getattr(dep, "query_params", None) or []):
            name = getattr(p, "name", None)
            if not name:
                continue
            ann = getattr(p, "type_", None)
            if ann is None:
                ann = getattr(getattr(p, "field_info", None), "annotation", None)
            v = _example_value(ann, 0, True)
            # A list query parameter is repeated, not sent as JSON.
            if isinstance(v, (dict,)):
                continue
            if v is not None:
                out[name] = v
        return out

    def _is_constraint(text):
        """
        A database constraint rejecting OUR invented row is not a code defect.

        The body above is synthetic: supplier_id=1 need not exist, and "test"
        may already be taken. Blaming the handler for that would spend an LLM
        call editing correct code -- the false positive sql_schema_check was
        built to avoid.

        A NOT NULL violation is deliberately NOT excused. The body carries every
        field the request model declares, so a column that arrives NULL was made
        NULL by the handler -- which is exactly what a repair does when it
        silences an AttributeError as `data.get("sku")`. Excusing it scored that
        corrupted code 16/16 on 2026-08-30, higher than the correct fix.
        """
        t = (text or "").lower()
        if "not null" in t:
            return False
        return any(s in t for s in (
            "unique constraint", "foreign key constraint", "check constraint",
            "duplicate key", "unique failed", "foreign key failed",
        ))

    # Messages only the interpreter or the database driver produce. No handler
    # validating its input writes "object has no attribute" on purpose; a
    # handler forwarding str(exc) of an exception it did not expect does.
    # Constraint violations ("UNIQUE constraint failed") are deliberately
    # absent: a 400 for a duplicate the probe invented is a correct answer.
    _SWALLOWED = (
        r"sqlite objects created in a thread",
        r"no such (table|column)",
        r"cannot operate on a closed (database|cursor)",
        r"'\w+' object has no attribute '\w+'",
        r"module '[\w.]+' has no attribute '\w+'",
        r"name '\w+' is not defined",
        r"got an unexpected keyword argument",
        r"missing \d+ required (positional|keyword-only) argument",
        r"takes \d+ positional arguments? but \d+ (was|were) given",
        r"'\w+' object is not (subscriptable|callable|iterable)",
        r"unhashable type",
        r"cannot unpack non-iterable",
        r"unsupported operand type",
        r"not supported between instances of",
        r"incorrect number of bindings supplied",
        # sqlite3's InterfaceError for a value it cannot store. Row 2
        # `01cde425` (2026-09-10) passed `List[Tag]` models where the service
        # wanted strings, caught this, and answered POST with a 400.
        r"error binding parameter \d+",
    )

    def _swallowed(text):
        import re as _re
        t = (text or "").lower()
        return any(_re.search(p, t) for p in _SWALLOWED)

    def _handler_frame(route_obj):
        """`rel.py:line in name` for the route's own handler, or "".

        A caught exception leaves no traceback; the handler is the file that
        caught it, and where a repair has to look first.
        """
        try:
            code = getattr(route_obj, "endpoint").__code__
            fn = os.path.abspath(code.co_filename)
            if not fn.startswith(project_root):
                return ""
            rel = os.path.relpath(fn, project_root).replace("\\", "/")
            return "{}:{} in {}".format(rel, code.co_firstlineno, code.co_name)
        except Exception:
            return ""

    # raise_server_exceptions=True so the real exception reaches us. A bare
    # "500 Internal Server Error" tells the user nothing they can act on; the
    # AttributeError and the generated line that raised it tell them exactly
    # what to fix.
    #
    # The `with` is load-bearing. Starlette runs lifespan/startup ONLY when the
    # TestClient is entered as a context manager. Without it, a correct app that
    # creates its tables in an asynccontextmanager lifespan -- which is exactly
    # what prompts/backend_developer.txt tells the generator to write -- is
    # probed against a database with no tables, and every data route answers
    # "no such table". Twelve of row 3's nineteen, twice, blamed on generated
    # code that was right. Worse, the debugger then "fixed" it by creating
    # tables at module import, the one pattern the prompt forbids.
    client_cm = TestClient(app, raise_server_exceptions=True)
    try:
        client = client_cm.__enter__()
        lifespan_ran = True
    except BaseException as e:
        # Startup itself failed. That is a real defect and the app is genuinely
        # broken, but it must be reported as one error rather than as N route
        # failures that all say the same thing.
        result["error"] = "lifespan/startup failed: " + describe(e)
        client = TestClient(app, raise_server_exceptions=True)
        lifespan_ran = False

    def _probe_full(client, concrete, path, method, route_obj):
        """The same route, asked for everything it declares.

        Recorded as its own entry with `full: True` so a corpus diff can tell
        the two probes apart. Sending more than the minimum can fail for
        reasons that are the PROBE's fault rather than the build's -- an
        invented value a validator rejects, say -- so anything short of a 5xx
        is left to the ordinary judgement in RouteProbe.ok, and a request that
        cannot even be built is dropped rather than recorded as a defect.
        """
        try:
            body = _synth_body(route_obj, True)
            query = _synth_query(route_obj)
        except Exception:
            return
        try:
            minimal = _synth_body(route_obj, False)
        except Exception:
            minimal = {}
        # Nothing more to ask: the full request IS the minimal one, and a
        # duplicate entry would double every finding for no new evidence.
        if body == minimal and not query:
            return

        fn = getattr(client, method.lower(), None)
        if fn is None:
            return
        entry = {"path": path, "method": method, "status": None, "error": "",
                 "constraint": False, "full": True,
                 "models": _route_models(route_obj)}
        try:
            if method in ("GET", "DELETE"):
                resp = fn(concrete, params=query) if query else fn(concrete)
            else:
                resp = (fn(concrete, json=body, params=query) if query
                        else fn(concrete, json=body))
            entry["status"] = resp.status_code
            entry["shape"] = _shape(resp)
            if resp.status_code >= 500:
                try:
                    entry["error"] = resp.text[:300]
                except Exception:
                    pass
                entry["constraint"] = _is_constraint(entry["error"])
            elif 400 <= resp.status_code < 500 and resp.status_code != 422:
                try:
                    text = resp.text[:300]
                except Exception:
                    text = ""
                if _swallowed(text):
                    entry["swallowed"] = True
                    where = _handler_frame(route_obj)
                    entry["error"] = (
                        "the handler caught a server-side exception and "
                        "returned it as HTTP {}: {}".format(resp.status_code, text)
                        + (" (at {})".format(where) if where else ""))
        except Exception as e:
            entry["status"] = 500
            entry["error"] = describe(e)
            entry["constraint"] = _is_constraint(entry["error"])
        result["probes"].append(entry)

    def _concrete(path):
        """Fill path params with a benign value so the URL is requestable."""
        out = path
        while "{" in out and "}" in out:
            start = out.index("{")
            end = out.index("}", start)
            name = out[start + 1:end]
            filler = "1" if ("id" in name.lower() or "num" in name.lower()) else "test"
            out = out[:start] + filler + out[end + 1:]
        return out

    for path, method, route_obj in routes[:25]:
        concrete = _concrete(path)

        entry = {"path": path, "method": method, "status": None, "error": "",
                 "constraint": False, "models": _route_models(route_obj)}
        try:
            fn = getattr(client, method.lower(), None)
            if fn is None:
                continue
            if method in ("GET", "DELETE"):
                resp = fn(concrete)
            else:
                try:
                    body = _synth_body(route_obj)
                except Exception:
                    body = {}
                resp = fn(concrete, json=body)
            entry["status"] = resp.status_code
            entry["shape"] = _shape(resp)
            if resp.status_code >= 500:
                try:
                    entry["error"] = resp.text[:300]
                except Exception:
                    pass
                entry["constraint"] = _is_constraint(entry["error"])
            elif 400 <= resp.status_code < 500 and resp.status_code != 422:
                # A 4xx whose body is an interpreter or database-driver error
                # is a 500 the handler caught and relabelled -- `except
                # Exception as e: raise HTTPException(400, str(e))`. Row 2 on
                # 2026-09-10 answered POST /bookmarks/ with 400 "SQLite objects
                # created in a thread can only be used in that same thread",
                # and it was scored as a route that works. 422 is excluded:
                # that is FastAPI's own validation answer, never the handler's.
                try:
                    text = resp.text[:300]
                except Exception:
                    text = ""
                if _swallowed(text):
                    entry["swallowed"] = True
                    where = _handler_frame(route_obj)
                    entry["error"] = (
                        "the handler caught a server-side exception and "
                        "returned it as HTTP {}: {}".format(resp.status_code, text)
                        + (" (at {})".format(where) if where else ""))
        except Exception as e:
            # An unhandled exception in a handler IS a 500 — record it as one,
            # with the detail the HTTP response would have thrown away.
            entry["status"] = 500
            entry["error"] = describe(e)
            entry["constraint"] = _is_constraint(entry["error"])
        result["probes"].append(entry)

    # Then ask the other question, in a SECOND PASS over the same routes.
    #
    # Not interleaved, which is how it was written first: the full `POST
    # /suppliers/` landed between the minimal POST and the minimal `PUT
    # /suppliers/{id}`, and the row it wrote changed what that PUT did.
    # `inventory_system_c2d4a4d4` gained a 500 on a route the probe had not
    # changed how it asked about -- the experiment moving its own control.
    # Running every minimal request first leaves that sequence exactly as it
    # was, so the minimal entries stay comparable to the baseline.
    if FULL_PROBE:
        for path, method, route_obj in routes[:25]:
            _probe_full(client, _concrete(path), path, method, route_obj)

    # Shutdown, so anything the lifespan opened is closed before we report.
    if lifespan_ran:
        try:
            client_cm.__exit__(None, None, None)
        except BaseException:
            pass

except SystemExit:
    raise
except BaseException as e:
    try:
        result["error"] = describe(e)
    except BaseException:
        result["error"] = "{}: {}".format(type(e).__name__, str(e)[:400])

emit()
'''


def _find_entry(project_dir: Path) -> Path | None:
    """
    Locate the module that builds the web application.

    This used to search exactly three directories -- `backend/`, the project
    root and `src/` -- for one of four filenames containing the literal string
    `"FastAPI("`. Matrix row 4's architect put its app in
    `bulk_file_renamer/main.py`, so the search found nothing, the pipeline
    logged "Runtime smoke test skipped (no FastAPI entry point)", and a web
    application shipped without a single request ever being sent to it.

    `tools.build_shape` walks the whole project and understands Flask as well as
    FastAPI, and an app built by a `create_app()` factory as well as one bound
    at module level. The three named directories survive only as a tie-break:
    `backend/main.py` should still win over a helper that also constructs an app.
    """
    shapes = detect_shapes(project_dir, rel_to=project_dir.parent)
    entry = shapes.primary_web_entry
    if entry is None or not entry.path:
        return None
    candidate = project_dir.parent / entry.path
    return candidate if candidate.is_file() else None


def find_web_entry(project_dir: Path):
    """The detected entry itself (framework, app name, factory), or None."""
    shapes = detect_shapes(project_dir, rel_to=project_dir.parent)
    return shapes.primary_web_entry


_RELATIVE_IMPORT_RE = re.compile(r"^\s*from\s+\.", re.MULTILINE)


def _module_name_for(entry: Path) -> tuple[str, Path]:
    """
    The dotted module name for `entry`, and the directory to import it from.

    The discriminator is what the file actually does, not whether an
    `__init__.py` happens to sit beside it. This project's generated backends
    are flat siblings by instruction -- `prompts/backend_developer.txt` says
    "All backend/ files are siblings: from routes import router" -- and they
    often carry an empty `backend/__init__.py` anyway. Importing those
    package-qualified breaks the sibling imports that were correct.

    A module using an explicit relative import (`from .routes import router`) is
    the opposite case: it can ONLY be imported package-qualified. That is row
    4's app, and importing it bare raised "attempted relative import with no
    known parent package" -- which looks exactly like a broken build and is not
    one.

    So: walk up to a package root only when the entry uses relative imports.
    """
    try:
        text = entry.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        text = ""

    if not _RELATIVE_IMPORT_RE.search(text):
        return entry.stem, entry.parent

    parts = [entry.stem]
    directory = entry.parent
    while (directory / "__init__.py").is_file() and directory.parent != directory:
        parts.insert(0, directory.name)
        directory = directory.parent
    return ".".join(parts), directory


def _mark_redundant(probes: list[RouteProbe]) -> None:
    """Flag every full probe that repeats what the minimal probe already said.

    The corpus is what made this necessary. Turning the full probe on added 32
    findings across the 67 saved builds and **30 of them were echoes** -- the
    same route, already failing the minimal request, failing the full one with
    the same status. The two entries were meant to read as two facts; in
    practice the second one only ever restated the first, and the reader of a
    broken build would have seen every one of its routes listed twice.

    Same method, same path, same status is the test. A DIFFERENT status is kept
    on purpose: minimal 400 and full 500 on one route are two distinct failures
    of that route, and so is a route the minimal probe passed. Only the exact
    repeat is dropped, and it is dropped from the findings, not from `probes`
    -- the request was really sent, `total` still counts it, and Phase 26.2's
    repair check still has the entry to read.
    """
    failed_minimal = {
        (p.method, p.path, p.status)
        for p in probes if p.full is False and not p.ok
    }
    for p in probes:
        if p.full and not p.ok and (p.method, p.path, p.status) in failed_minimal:
            p.redundant = True


def smoke_test_app(root: str, timeout: int = SMOKE_TIMEOUT,
                   full_probe: bool = FULL_PROBE_DEFAULT) -> SmokeResult:
    """
    Boot the generated app and probe every declared route.

    `root` is the project folder name under OUTPUT_DIR. Never raises.
    """
    result = SmokeResult()

    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        result.error = f"cannot resolve project dir: {e}"
        return result

    if not project_dir.is_dir():
        result.error = "project directory does not exist"
        return result

    entry = _find_entry(project_dir)
    if entry is None:
        # This used to say "no FastAPI entry point found", which named a
        # narrower search than the one performed: `detect_shapes` understands
        # Flask as well as FastAPI, and a `create_app()` factory as well as a
        # module-level binding. A skip message that misdescribes the search is
        # how a miss gets read as a legitimate skip — which is exactly what
        # happened to row 4.
        result.error = (
            "no web application found to probe: no FastAPI or Flask app, and "
            "no create_app() factory, anywhere in the project"
        )
        return result

    result.entry = str(entry.relative_to(project_dir)).replace("\\", "/")

    # Import the entry the way a user would run it.
    #
    # The probe used to import `entry.stem` from `entry.parent`, which is right
    # for a flat `backend/main.py` and wrong for a module inside a package. Row
    # 4's app is `bulk_file_renamer/main.py` beside an `__init__.py`, so its
    # `from .routes import router` is CORRECT -- a user runs
    # `uvicorn bulk_file_renamer.main:app` -- and importing it bare raises
    # "attempted relative import with no known parent package". That is the
    # probe being wrong about the app, not the app being broken, and reporting
    # it as a generated-code defect would have sent a repair at working code.
    module_name, run_dir = _module_name_for(entry)
    probe_src  = _PROBE_SRC.replace("__ENTRY_MODULE__", module_name)
    probe_src  = probe_src.replace("__FULL_PROBE__",
                                   "True" if full_probe else "False")
    probe_path = run_dir / "_smoke_probe.py"

    try:
        write_text_nofollow(probe_path, probe_src)
    except Exception as e:
        result.error = f"could not write probe: {e}"
        return result

    # A timeout gets ONE second chance before it is reported as anything.
    #
    # Phase 26.0 recorded the corpus four times over. Three runs probed
    # `inventory_system_90ee973f` and found its four real 500s; the fourth —
    # taken while the machine was busy with other corpus runs and test suites —
    # timed out, and the baseline recorded "the application does not start"
    # about an app that starts perfectly well. That is a checker reporting the
    # load on the machine as a defect in the build, and it is the reading a
    # repair channel would have been pointed at.
    #
    # Retrying is the cheap half of the fix: a build that only ran out of time
    # answers the second time and its real findings survive, while a build that
    # genuinely hangs on startup — an import that loops, a blocking call at
    # module scope — times out twice and is still reported. The retry costs its
    # 120s only in the rare case that already cost 120s.
    try:
        for attempt in (1, 2):
            try:
                # Phase 25: this passed no `env=` at all, so the booted app
                # inherited the platform's whole environment — every Groq key
                # included.
                proc = sandbox.run(
                    [sys.executable, str(probe_path)],
                    capture_output=True, text=True, timeout=timeout,
                    cwd=str(run_dir),
                )
                result.ran = True
                result.timed_out = False
                raw = proc.stdout or ""
                marker = "<<<SMOKE_JSON>>>"
                if marker in raw:
                    payload = json.loads(raw.split(marker, 1)[1])
                    result.app_loaded = payload.get("app_loaded", False)
                    result.error      = payload.get("error", "")
                    for p in payload.get("probes", []):
                        result.probes.append(RouteProbe(
                            path=p.get("path", ""), method=p.get("method", ""),
                            status=p.get("status"), error=p.get("error", ""),
                            constraint=bool(p.get("constraint", False)),
                            swallowed=bool(p.get("swallowed", False)),
                            full=bool(p.get("full", False)),
                            models=list(p.get("models", []) or []),
                            shape=dict(p.get("shape") or {}),
                        ))
                    _mark_redundant(result.probes)
                else:
                    err = (proc.stderr or "").strip()
                    result.error = err[-400:] if err else "probe produced no output"
                break
            except subprocess.TimeoutExpired:
                result.ran = True
                result.timed_out = True
                # Say how many times, and say what was actually observed. The
                # old wording — "the application does not start" — is a claim
                # about the build that a timeout does not establish.
                result.error = (
                    f"did not respond within {timeout}s"
                    + (" (probed twice)" if attempt == 2 else "")
                )
                if attempt == 1:
                    logger.info("runtime_smoke: %s timed out after %ss — "
                                "probing once more before recording it",
                                root, timeout)
            except Exception as e:
                # The SANDBOX failed, not the app: see `harness_error`.
                result.error = f"{type(e).__name__}: {e}"
                result.harness_error = result.error
                break
    finally:
        try:
            probe_path.unlink()
        except Exception:
            pass

    return result
