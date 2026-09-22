"""
tools/call_arity_check.py — a call that cannot match the definition
==================================================================

The other half of row 6, and the gap §0.-2 named and did not close.

`module_ref` asks whether a name exists. It does not ask whether the CALL works,
and §0.-2 recorded exactly that after a probe added all 23 missing names and the
endpoints still 500'd: *"the name existing is not the call working"*. Row 6 is
what it costs.

    main.py      conn = services.get_connection(DB_PATH)
    services.py  def get_connection() -> sqlite3.Connection:

One argument, zero parameters. It raises inside the lifespan, so `init_db(conn)`
on the next line never runs, no table is ever created, and every database
endpoint answers `OperationalError: no such table: supplier`. `module_ref`
verified the build: `get_connection` exists. `sql_schema` verified it: four
tables are created — in code that never executes.

Measured on that build, and the numbers are the argument for this module:

    as shipped                    3/22 endpoints
    fixing the awaits only        3/22
    fixing this one call only     3/22
    fixing BOTH                  17/22

Two independent defects, each individually fatal, one of them a single
argument. See `tools/await_sync_check.py` for the other.

The same module answers a second question, added after live row 5 (27.10):
**does the call's RESULT match what the caller takes out of it?**

    analysis.py  def calculate_stats(df) -> Dict[str, float]:
                     return {"total_sales": total, "average_sales": average}
    app.py       total_sales, avg_sales = calculate_stats(filtered_df)

Unpacking a dict yields its KEYS. Two keys, two names, so nothing raises:
`total_sales` becomes the string `"total_sales"`, `float()` of it throws, the
app's own `except` turns that into `0.0`, and a dashboard over $181,400 of
sales renders `$0.00` for every figure. No exception, no `st.error`, eleven
verifiers green. A wrong number is not an error message, and this is the
cheapest place to see it: the two files are in the same build and the claim
needs no execution.

Precision over recall, the same stance as the other static checks:

  * the callee must resolve to a plain function in a project module this scan
    read — a third-party name is never judged;
  * a definition taking `*args`/`**kwargs` accepts anything, so it is skipped;
  * a DECORATED definition is skipped: a decorator may return something with a
    different signature, and FastAPI's `Depends`/route decorators do exactly
    that;
  * a method call is skipped — `self` binding is not modelled here;
  * a module using `import *`, `__getattr__` or `globals()` is skipped;
  * a name bound more than once in the reading module is skipped;
  * a call using `*x` or `**y` at the call site is skipped, since the count is
    not knowable by reading;
  * for the unpack question, the callee must return a dict on EVERY path it
    can return on — one `return None`, one tuple, one `yield`, one `{**other}`
    and the function is not judged. `a, *rest = f()` accepts any width and is
    skipped too.

Deterministic and free: no LLM, no tokens.
"""

from __future__ import annotations

import ast
import logging
from dataclasses import dataclass, field
from pathlib import Path

import config
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

_OPEN_MARKERS = ("__getattr__", "globals()", "setattr(")


@dataclass
class ArityIssue:
    file: str
    line: int
    callee: str        # as written
    given: int         # positional arguments at the call site
    lo: int            # required positional parameters
    hi: int            # accepted positional parameters
    defined_in: str
    signature: str
    keyword: str = ""   # set when the mismatch is a keyword, not a count
    duplicate: bool = False

    def __str__(self) -> str:
        want = (f"{self.lo}" if self.lo == self.hi
                else f"{self.lo} to {self.hi}")
        if self.keyword:
            what = ("a value for `{k}` both positionally and by keyword"
                    if self.duplicate else
                    "the keyword argument `{k}=`, which the definition does "
                    "not accept").format(k=self.keyword)
            return (
                f"`{self.callee}(...)` at {self.file}:{self.line} passes "
                f"{what} — `{self.signature}` in {self.defined_in}. The call "
                f"raises TypeError every time it runs. Fix the CALL to match "
                f"the definition, or the definition to match its callers."
            )
        return (
            f"`{self.callee}(...)` at {self.file}:{self.line} passes "
            f"{self.given} positional argument(s) to a function that takes "
            f"{want} — `{self.signature}` in {self.defined_in}. The call raises "
            f"TypeError every time it runs. Fix the CALL to match the "
            f"definition, or the definition to match its callers."
        )


@dataclass
class TypeIssue:
    """An argument whose declared type cannot be what the parameter declares.

    Separate from `ArityIssue` because it is a different claim and carries a
    different burden of proof: an arity mismatch raises TypeError on every call
    and is certain from the counts alone, while this one is a statement about
    two annotations, either of which the code may lie about. The wording says
    so — "cannot" rather than "raises TypeError every time".
    """
    file: str
    line: int
    callee: str
    param: str
    given_type: str
    declared_type: str
    defined_in: str
    signature: str

    def __str__(self) -> str:
        return (
            f"`{self.callee}(...)` at {self.file}:{self.line} passes a "
            f"`{self.given_type}` as `{self.param}`, which is declared "
            f"`{self.declared_type}` — `{self.signature}` in {self.defined_in}. "
            f"A `{self.given_type}` cannot be used where a "
            f"`{self.declared_type}` is expected. Fix the CALL to pass the "
            f"right type, or the definition to declare the type its callers "
            f"actually pass."
        )


@dataclass
class UnpackIssue:
    """`a, b = f()` where `f` returns a dict.

    Its own class rather than an `ArityIssue` flag because the failure mode is
    the opposite one. An arity mismatch raises, loudly, on the first call. This
    one is SILENT whenever the key count happens to match the number of names:
    the caller gets the keys as strings and carries on. That is why it is worth
    a static check at all — nothing downstream will ever report it.
    """
    file: str
    line: int
    callee: str
    names: list          # the names on the left of the `=`
    keys: list           # the dict's keys, when they can be read
    count: int           # how many keys, -1 when a comprehension builds them
    defined_in: str

    @property
    def silent(self) -> bool:
        """True when the widths match, so the unpack succeeds and lies."""
        return self.count == len(self.names)

    def __str__(self) -> str:
        left = ", ".join(self.names)
        quoted = ", ".join(f"`{k}`" for k in self.keys)
        where = f"`{left} = {self.callee}(...)` at {self.file}:{self.line}"
        got = (f" — the keys are {quoted}" if self.keys else "")
        if self.silent:
            return (
                f"{where} unpacks a function that returns a dict, so the "
                f"names are bound to the dict's KEYS, not its values{got}. "
                f"`{self.callee}` returns a dict in {self.defined_in} and the "
                f"widths match, so NOTHING RAISES: {self.names[0]} holds the "
                f"string \"{self.keys[0] if self.keys else self.names[0]}\" "
                f"and every figure computed from it is wrong. Take the values "
                f"out by key instead."
            )
        if self.count < 0:
            return (
                f"{where} unpacks a function that returns a dict built by a "
                f"comprehension in {self.defined_in}. The names are bound to "
                f"its KEYS when the widths happen to match and it raises "
                f"`ValueError` when they do not. Take the values out by key "
                f"instead."
            )
        return (
            f"{where} takes {len(self.names)} names from a function that "
            f"returns a dict with {self.count} key(s){got} in "
            f"{self.defined_in}. It raises `ValueError` every time it runs. "
            f"Take the values out by key instead."
        )


@dataclass
class ArityReport:
    files: int = 0
    calls: int = 0
    unpacks: int = 0     # `a, b = f()` sites resolved to a project function
    issues: list = field(default_factory=list)
    skipped: list = field(default_factory=list)


#: Phase 26.3. Types that cannot stand in for one another, whatever the code
#: around them does. Deliberately TINY, and everything outside it is "unknown"
#: rather than "incompatible" — the argument for the set is that every pair in
#: it raises, and a set that also held `Iterable` would flag `str` against
#: `Iterable[Path]` even though a str really is iterable.
#:
#: `bulk_file_renamer_bc9d1317` is the build that earned this: `call_arity`
#: reads `verified — 10 call(s) checked` while `main.py:50` hands
#: `pattern: str` to `_iter_files(base: Path)`, whose first act is
#: `base.rglob(...)`.
_SCALARS = {
    "str": "str", "int": "int", "float": "float", "bool": "bool",
    "bytes": "bytes", "complex": "complex",
    "Path": "Path", "PurePath": "Path", "PosixPath": "Path",
    "WindowsPath": "Path",
    "list": "list", "List": "list",
    "dict": "dict", "Dict": "dict",
    "set": "set", "Set": "set", "frozenset": "set",
    "tuple": "tuple", "Tuple": "tuple",
}

#: A value of the first may be passed where the second is declared. Python's
#: numeric tower, and nothing else: `bool` IS an `int`, `int` IS acceptable
#: where `float` is declared (PEP 484 says so explicitly).
_WIDENS = {("bool", "int"), ("bool", "float"), ("bool", "complex"),
           ("int", "float"), ("int", "complex"), ("float", "complex")}

#: Wrappers that say nothing about the value. NOT a guard — `Optional`, `Any`
#: and friends are absent from `_SCALARS`, so they already resolve to "unknown"
#: without being listed anywhere. Kept only as the explicit statement of which
#: names must never be given a meaning in `_SCALARS`; a mutation test proved an
#: earlier version, which checked membership here, could be deleted outright
#: without a single assertion noticing.
_OPEN_ANNOTATIONS = frozenset({"Optional", "Union", "Any", "Annotated",
                               "TypeVar", "Callable", "Iterable", "Sequence",
                               "Mapping", "Iterator", "Generator"})
assert not (_OPEN_ANNOTATIONS & set(_SCALARS)), (
    "an open wrapper was given a concrete meaning in _SCALARS; every call "
    "passing anything else to such a parameter would be reported")


def _annotation_type(annotation) -> str | None:
    """The normalised name of an annotation, or None for "unknown".

    None is the answer for every shape this cannot judge — a project class, a
    protocol, `Optional[...]`, a string forward reference — and the caller
    treats None as compatible with everything. Precision over recall, the same
    stance as the rest of this module.
    """
    if annotation is None:
        return None
    if isinstance(annotation, ast.Subscript):
        outer = _name_of(annotation.value)
        if outer in _OPEN_ANNOTATIONS:
            return None
        return _SCALARS.get(outer or "")
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        # `str | None`, the 3.10 spelling of Optional. Open, like Optional.
        return None
    name = _name_of(annotation)
    if name in _OPEN_ANNOTATIONS:
        return None
    return _SCALARS.get(name or "")


def _name_of(node) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _argument_type(node, scope: dict) -> str | None:
    """The normalised type of one call argument, or None for "unknown".

    Only two things are judged, which is the whole of the plan's rule: a
    LITERAL, whose type is beyond argument, and a NAME bound to an annotated
    parameter of the enclosing function. A loop variable, an attribute, a
    subscript or another call's result is unknown — their types are not in this
    AST, and guessing is how a static checker starts reporting defects that do
    not exist.
    """
    if isinstance(node, ast.Constant):
        v = node.value
        if v is None:
            return None
        return _SCALARS.get(type(v).__name__)
    if isinstance(node, (ast.List, ast.ListComp)):
        return "list"
    if isinstance(node, (ast.Dict, ast.DictComp)):
        return "dict"
    if isinstance(node, (ast.Set, ast.SetComp)):
        return "set"
    if isinstance(node, ast.Tuple):
        return "tuple"
    if isinstance(node, ast.JoinedStr):          # an f-string is always a str
        return "str"
    if isinstance(node, ast.Name):
        return scope.get(node.id)
    return None


def _incompatible(given: str | None, declared: str | None) -> bool:
    """Is passing `given` where `declared` is expected certainly wrong?"""
    if not given or not declared or given == declared:
        return False
    return (given, declared) not in _WIDENS


def _is_test(rel: str) -> bool:
    parts = rel.split("/")
    return (any(p in ("tests", "test") for p in parts[:-1])
            or parts[-1].startswith("test_")
            or parts[-1].endswith("_test.py"))


def _signature(node) -> tuple | None:
    """`(lo, hi, names, keywords, text)` for a definition whose arity can be
    judged; `keywords` is every name a keyword argument may use.

    `None` when it cannot be: varargs, kwargs, or any decorator.
    """
    if node.decorator_list:
        return None
    a = node.args
    if a.vararg is not None or a.kwarg is not None:
        return None
    positional = list(a.posonlyargs) + list(a.args)
    names = [p.arg for p in positional]
    hi = len(positional)
    lo = hi - len(a.defaults)
    keywords = {p.arg for p in a.args} | {p.arg for p in a.kwonlyargs}
    try:
        text = f"def {node.name}({ast.unparse(a)})"
    except Exception:
        text = f"def {node.name}(...)"
    # Phase 26.3: the declared type of each positional parameter, in order,
    # None where it cannot be judged. Kept alongside the counts rather than in
    # a parallel structure so a signature can never be half-updated.
    types = [_annotation_type(p.annotation) for p in positional]
    return lo, hi, names, keywords, text, types


def _call_scopes(tree: ast.AST) -> dict:
    """`{id(Call node): {name: normalised type}}` for every call in the module.

    The scope is the annotated parameters of the function the call sits in,
    innermost first — a nested `def` shadows its parent's names, so it must
    win. `ast.walk` cannot answer this: it flattens the tree and loses the
    question "which function is this call inside", which is the only reason
    the caller's types are knowable at all.
    """
    out: dict = {}

    def descend(node, scope: dict) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                a = child.args
                inner = dict(scope)
                for p in (list(a.posonlyargs) + list(a.args)
                          + list(a.kwonlyargs)):
                    # A parameter with no annotation SHADOWS an outer name of
                    # the same type; recording None keeps it unknown rather
                    # than letting the enclosing function's annotation leak in.
                    inner[p.arg] = _annotation_type(p.annotation)
                descend(child, inner)
                continue
            if isinstance(child, (ast.Lambda, ast.ClassDef)):
                descend(child, dict(scope))
                continue
            if isinstance(child, ast.Call):
                out[id(child)] = scope
            descend(child, scope)

    descend(tree, {})
    return out


def _module_signatures(tree: ast.AST) -> dict:
    out: dict = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            sig = _signature(node)
            if sig is not None:
                out[node.name] = sig
    return out


def _own_nodes(fn):
    """Every node in `fn`'s own body.

    Not `ast.walk`: a nested `def` is a different function, and its `return`
    says nothing about what this one returns.
    """
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        stack.extend(ast.iter_child_nodes(node))


def _dict_return(fn) -> tuple | None:
    """`(count, keys)` when this function returns a dict on every path it
    returns on at all; `None` when it cannot be said by reading.

    `count` is the number of keys, `-1` when a comprehension builds them.
    `keys` is their names, empty unless every return agrees on constant
    strings. The ANNOTATION is deliberately not consulted: `-> Dict[str, float]`
    is a claim the body can contradict, and a finding worded "raises" must not
    rest on one.
    """
    count: int | None = None
    keys: list[str] = []
    for node in _own_nodes(fn):
        if isinstance(node, (ast.Yield, ast.YieldFrom)):
            return None          # a generator hands over its items, not a dict
        if not isinstance(node, ast.Return):
            continue
        value = node.value
        if isinstance(value, ast.Dict):
            if any(k is None for k in value.keys):
                return None      # `{**other}`: the width is not in this file
            n = len(value.keys)
            names = [k.value for k in value.keys
                     if isinstance(k, ast.Constant) and isinstance(k.value, str)]
            if len(names) != n:
                names = []
        elif isinstance(value, ast.DictComp):
            n, names = -1, []
        else:
            # A bare `return`, a tuple, a name, another call — anything that is
            # not certainly a dict makes the whole function unjudgeable.
            return None
        if count is not None and (n != count or names != keys):
            return None          # two returns that do not agree
        count, keys = n, names
    if count is None:
        return None              # falls off the end: returns None, not a dict
    return count, keys


def _return_shapes(tree: ast.AST) -> dict:
    """`{name: (count, keys)}` for module-level functions that always return a
    dict. Decorated definitions are skipped, as in `_signature`: a decorator
    may return something else entirely."""
    out: dict = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.decorator_list:
                continue
            shape = _dict_return(node)
            if shape is not None:
                out[node.name] = shape
    return out


def _resolve_callee(fn, direct: dict, stem: str, counts: dict,
                    known: dict, open_modules: set) -> tuple | None:
    """`(module, name, as written)` for a call this scan can judge, else None.

    The rules are the module's, stated once: a bare name must have been
    imported from a project module, a dotted one must name a project module,
    neither may come from a module that opens itself with `import *` or
    `globals()`, and a module name bound more than once in the reading file is
    not a module reference this can trust.
    """
    if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
        mod, name, written = fn.value.id, fn.attr, f"{fn.value.id}.{fn.attr}"
    elif isinstance(fn, ast.Name):
        mod, name, written = direct.get(fn.id, ""), fn.id, fn.id
    else:
        return None
    if not mod or mod not in known or mod in open_modules:
        return None
    if mod != stem and counts.get(mod, 0) > 1:
        return None
    return mod, name, written


def _binding_counts(tree: ast.AST) -> dict:
    counts: dict = {}

    def bump(name: str) -> None:
        counts[name] = counts.get(name, 0) + 1

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    bump(t.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bump(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bump((alias.asname or alias.name).split(".")[0])
    return counts


def check_project_arity(root: str) -> ArityReport:
    """Every call that cannot match its definition. Never raises."""
    report = ArityReport()
    try:
        base = Path(config.OUTPUT_DIR)
        project = base / root
        if not project.is_dir():
            return report
        paths = [p for p in sorted(project.rglob("*.py"))
                 if "__pycache__" not in p.parts]
    except Exception:
        return report

    trees: dict = {}
    sigs: dict = {}
    shapes: dict = {}
    open_modules: set = set()

    for path in paths:
        rel = str(path.relative_to(project)).replace("\\", "/")
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except Exception:
            report.skipped.append((rel, "does not parse"))
            continue
        trees[path.stem] = tree
        sigs[path.stem] = _module_signatures(tree)
        shapes[path.stem] = _return_shapes(tree)
        if any(m in source for m in _OPEN_MARKERS) or "import *" in source:
            open_modules.add(path.stem)

    for path in paths:
        rel = str(path.relative_to(project)).replace("\\", "/")
        stem = path.stem
        if stem not in trees or _is_test(rel):
            continue
        report.files += 1
        tree = trees[stem]
        counts = _binding_counts(tree)

        scopes = _call_scopes(tree)

        direct: dict = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module.split(".")[-1]
                if mod in sigs:
                    for alias in node.names:
                        if alias.name != "*":
                            direct[alias.asname or alias.name] = mod

        # `a, b = f()` where `f` returns a dict. Walked separately from the
        # calls because the question is about the ASSIGNMENT, which a walk over
        # Call nodes cannot see: the same call written `stats = f()` is right.
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or len(node.targets) != 1:
                continue
            target = node.targets[0]
            if not isinstance(target, (ast.Tuple, ast.List)):
                continue
            if len(target.elts) < 2:
                continue
            if any(isinstance(e, ast.Starred) for e in target.elts):
                continue          # `a, *rest = f()` accepts any width
            if not all(isinstance(e, ast.Name) for e in target.elts):
                continue          # an attribute or a subscript target: not ours
            if not isinstance(node.value, ast.Call):
                continue
            resolved = _resolve_callee(node.value.func, direct, stem, counts,
                                       shapes, open_modules)
            if resolved is None:
                continue
            mod, name, written = resolved
            if name not in sigs[mod] and name not in shapes[mod]:
                continue          # not a function this scan read
            report.unpacks += 1
            shape = shapes[mod].get(name)
            if shape is None:
                continue          # it does not certainly return a dict
            count, keys = shape
            report.issues.append(UnpackIssue(
                file=rel, line=getattr(node, "lineno", 0), callee=written,
                names=[e.id for e in target.elts], keys=list(keys),
                count=count, defined_in=f"{mod}.py"))

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            resolved = _resolve_callee(node.func, direct, stem, counts, sigs,
                                       open_modules)
            if resolved is None:
                continue
            mod, name, written = resolved
            sig = sigs[mod].get(name)
            if sig is None:
                continue
            # A call that unpacks cannot be counted by reading.
            if any(isinstance(a, ast.Starred) for a in node.args):
                continue
            if any(k.arg is None for k in node.keywords):
                continue

            report.calls += 1
            lo, hi, names, keywords, text, ptypes = sig
            given = len(node.args)
            kw = {k.arg for k in node.keywords}
            # A keyword may satisfy a positional parameter.
            supplied = given + len({n for n in names[given:]} & kw)
            issue = dict(file=rel, line=getattr(node, "lineno", 0),
                         callee=written, given=given, lo=lo, hi=hi,
                         defined_in=f"{mod}.py", signature=text)
            if given > hi or supplied < lo:
                report.issues.append(ArityIssue(**issue))
                continue
            # A keyword the definition has no parameter for, or one naming a
            # parameter already filled positionally. Both raise TypeError on
            # every call, and counting positionals alone passed them: row 2's
            # `crud.list_bookmarks(db, tag_name=tag)` against
            # `def list_bookmarks(conn)` was recorded verified (2026-09-10)
            # while GET /bookmarks/ answered 500 on every request.
            unexpected = sorted(kw - keywords)
            dup = sorted(set(names[:given]) & kw)
            if unexpected or dup:
                report.issues.append(ArityIssue(
                    **issue, keyword=(unexpected or dup)[0],
                    duplicate=not unexpected))
                continue

            # Phase 26.3. The counts match; do the TYPES? Only positional
            # arguments, and only where both sides are known — one unknown
            # side means no finding, never a guess.
            scope = scopes.get(id(node), {})
            for i, arg in enumerate(node.args):
                if i >= len(ptypes):
                    break
                declared = ptypes[i]
                supplied_type = _argument_type(arg, scope)
                if _incompatible(supplied_type, declared):
                    report.issues.append(TypeIssue(
                        file=rel, line=getattr(node, "lineno", 0),
                        callee=written, param=names[i],
                        given_type=supplied_type, declared_type=declared,
                        defined_in=f"{mod}.py", signature=text))

    if report.issues:
        logger.info(
            "🔢 Call arity check: {n} call(s) that cannot match — {w}".format(
                n=len(report.issues),
                w="; ".join(f"{i.file}:{i.line}" for i in report.issues[:5])))
    return report


def _repair_targets(root: str, report: ArityReport) -> dict:
    """`{file: [finding, ...]}` for the CALLER, which is what must change.

    The opposite of `module_ref`, deliberately. There the finding named a file
    that must gain a definition; here the definition is right and the call is
    wrong, so the file to repair is the one the traceback would name for once.
    """
    targets: dict = {}
    for issue in report.issues:
        targets.setdefault(f"{root}/{issue.file}", []).append(str(issue))
    return targets


def check_call_arity(root: str) -> VerificationOutcome:
    """The same check as a VerificationOutcome, for the verification surface."""
    report = check_project_arity(root)

    if not report.calls and not report.unpacks:
        return VerificationOutcome.not_applicable(
            "call_arity",
            detail=("no call in this project resolves to a project function "
                    "whose signature can be checked"))

    detail = f"{report.calls} call(s) checked against their definitions"
    if report.unpacks:
        # Said only when there were any, so a build with none reads exactly as
        # it did before this check existed and the corpus baseline does not
        # churn on 81 projects that have nothing to unpack.
        detail += f"; {report.unpacks} unpacked result(s) checked"
    if not report.issues:
        return VerificationOutcome.verified("call_arity", detail=detail)

    return VerificationOutcome.failed(
        "call_arity", [str(i) for i in report.issues], detail=detail,
        evidence={
            # Only arity issues carry counts. A TypeIssue has no `given`/`lo`
            # and would raise here, which would turn the whole check NOT_RUN —
            # a hole in the evidence rather than a finding.
            "mismatched": [f"{i.callee} ({i.given} given, {i.lo}-{i.hi} taken)"
                           for i in report.issues
                           if isinstance(i, ArityIssue)],
            "type_mismatched": [
                f"{i.callee}: {i.given_type} as {i.param}, declared "
                f"{i.declared_type}"
                for i in report.issues if isinstance(i, TypeIssue)],
            "unpacked_dicts": [
                f"{i.callee} -> dict, unpacked into {len(i.names)} name(s)"
                + (" silently" if i.silent else " (raises ValueError)")
                for i in report.issues if isinstance(i, UnpackIssue)],
            "repair_targets": _repair_targets(root, report),
        },
    )
