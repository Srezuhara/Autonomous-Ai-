"""
tools/failure_brief.py — what a failed build got wrong, for the rebuild that fixes it

Why this exists
---------------
A rebuild used to start from nothing: the same prompt, all nine agents, a fresh
60-80K tokens, and a new roll of the same dice. The failed build's code was
thrown away together with the evidence of exactly what was wrong with it, which
is the most useful thing the platform knew about the project.

A *repair rebuild* keeps both. It is a refine (Phase 31) of the failed build:
the code is copied, the change request is THIS brief, and the whole project is
verified and gated afterwards. Only the files involved are touched, so it costs
a fraction of a fresh build, and everything that already passed has to keep
passing.

What this module does, and does not do
--------------------------------------
Zero tokens, no LLM, no subprocess. It reads:

  * the failed build's stored verification record — every failing check with
    its findings, and every check that passed (which must KEEP passing);
  * optionally, a fresh runtime probe of a copy of the failed build, which the
    refine path takes anyway as its route baseline. The record says "every
    endpoint returns a server error"; the probe says WHY:
    `OperationalError: no such table: tasks (at backend/main.py:30 in ...)`.

A cause is only ever named when an error the app actually raised names it. A
static rule ("declares a SQLAlchemy Base and never calls create_all") was
measured on the corpus on 2026-12-12 before this was written: it fired on 10
of 21 builds and at least 2 of those create their tables another way
(`Task.__table__.create(...)`, raw `CREATE TABLE`). So the static scan here
only LOCATES the code an observed error points at, and says "likely".

`assess` decides whether a repair is possible at all. When it is not — no code
on disk, a build that stopped half way, a record that cannot be read, nothing
failed — it says why, and the caller falls back to a fresh build.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

#: Statuses a repair can start from. `done` passed its checks: changing it is a
#: refine, not a repair. `cancelled` was stopped by its owner, and `queued` /
#: `running` are not finished.
REPAIRABLE_STATUSES = ("unusable", "done_with_context", "failed")

#: How much of the brief the planner sees. The planner's prompt also carries
#: the symbol inventory and the retrieved code, and the code is what makes a
#: plan correct, so the brief is kept to about the size of the code budget.
RENDER_BUDGET = 3500

_MAX_FINDINGS_PER_CHECK = 4
_MAX_RUNTIME_ERRORS = 6
_MAX_LINE = 300

_SKIP_DIRS = {"node_modules", "venv", ".venv", "__pycache__", ".git", "dist",
              "build", ".pytest_cache"}

#: Errors that name their own cause. Each pattern's group 1 is the table or
#: column the message is about.
_NO_TABLE = (
    re.compile(r"no such table: ([\w.]+)", re.IGNORECASE),
    re.compile(r'relation "([\w.]+)" does not exist', re.IGNORECASE),
    re.compile(r"Table '[\w]*\.?([\w]+)' doesn't exist", re.IGNORECASE),
)
_NO_COLUMN = (
    re.compile(r"no such column: ([\w.]+)", re.IGNORECASE),
    re.compile(r"has no column named (\w+)", re.IGNORECASE),
    re.compile(r'column "?([\w.]+)"? does not exist', re.IGNORECASE),
)

#: Code that creates tables, in the ways generated projects have actually done
#: it (measured on the corpus, 2026-12-12).
_CREATES_TABLES = re.compile(
    r"create_all\s*\(|__table__\.create\s*\(|CREATE\s+TABLE", re.IGNORECASE)


# ── Data ─────────────────────────────────────────────────────────────────────

@dataclass
class Problem:
    """One check that failed on the previous build."""
    check: str
    detail: str = ""
    findings: list = field(default_factory=list)
    files: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"check": self.check, "detail": self.detail,
                "findings": list(self.findings), "files": list(self.files)}


@dataclass
class Cause:
    """A likely root cause, inferred from an error the app really raised."""
    summary: str
    evidence: str = ""
    files: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"summary": self.summary, "evidence": self.evidence,
                "files": list(self.files)}


@dataclass
class FailureBrief:
    parent_build_id: str = ""
    status: str = ""
    #: True when a repair can start from this build. When False, `reason`
    #: says why, in a sentence a person can read in the rebuild dialog.
    eligible: bool = False
    reason: str = ""
    problems: list = field(default_factory=list)       # [Problem]
    #: Checks that passed on the previous build. The regression gate enforces
    #: them; the planner is told them so it does not plan to break one.
    kept: list = field(default_factory=list)
    completion_reason: str = ""
    #: From the fresh probe of the copy: what the app says when it runs.
    runtime_errors: list = field(default_factory=list)
    causes: list = field(default_factory=list)          # [Cause]
    #: `(path, symbol)` pairs the errors point at, for the planner to be shown.
    focus: list = field(default_factory=list)
    #: The user's own words, when they gave any alongside the repair.
    notes: str = ""
    #: Breaks of the frontend/backend contract read from the source (zero
    #: tokens, `tools.api_contract`): a response with no `id` the page needs,
    #: a request missing a field the backend requires. The app can START and
    #: answer every probe and still have these, so they are NOT in the
    #: parent's record when its app failed to start (`7162cc4d`, 2026-12-12).
    contract: list = field(default_factory=list)

    # ── for the row, the planner and the API ────────────────────────────────

    def headline(self) -> str:
        """The change request stored on the new build's row: short and human."""
        checks = ", ".join(p.check for p in self.problems[:5]) or "its checks"
        text = (f"Fix what the previous build got wrong "
                f"({len(self.problems)} failing check(s): {checks})")
        if self.notes:
            text += f". Also: {self.notes}"
        return text[:2000]

    def search_text(self) -> str:
        """A compact query for code retrieval: errors, files, failing details."""
        parts = []
        parts += [c.summary for c in self.causes]
        parts += self.runtime_errors[:4]
        parts += self.contract[:3]
        for p in self.problems:
            parts.append(p.detail)
            parts += p.findings[:2]
            parts += p.files
        parts += [f"{path} {symbol}" for path, symbol in self.focus]
        if self.notes:
            parts.append(self.notes)
        return "\n".join(x for x in parts if x)[:1500]

    def render(self, budget: int = RENDER_BUDGET) -> str:
        """
        The change request the planner reads.

        Built to the budget by dropping detail from the bottom of each list,
        never by cutting mid-way through a line: a planner that reads half an
        error message plans against the half it read.
        """
        def build(max_findings: int, max_errors: int) -> str:
            out = ["REPAIR THE PREVIOUS VERSION. It was generated and verified, "
                   "and it FAILED. Fix what is listed below. Do not add "
                   "features and do not restyle working code."]
            if self.completion_reason:
                out += ["", "HOW THE PREVIOUS BUILD ENDED",
                        _clip(self.completion_reason, 400)]
            out += ["", "WHAT FAILED (from the previous build's verification)"]
            for p in self.problems:
                out.append(f"- {p.check}: {_clip(p.detail, 200)}")
                for f in p.findings[:max_findings]:
                    out.append(f"    · {_clip(f, _MAX_LINE)}")
                if p.files:
                    out.append(f"    files: {', '.join(p.files[:6])}")
            if self.runtime_errors:
                out += ["", "WHAT THE APP SAYS WHEN IT RUNS (probed again just now)"]
                out += [f"- {_clip(e, _MAX_LINE)}"
                        for e in self.runtime_errors[:max_errors]]
            if self.causes:
                out += ["", "LIKELY CAUSE (inferred from the errors above)"]
                for c in self.causes:
                    out.append(f"- {c.summary}")
                    if c.files:
                        out.append(f"    look at: {', '.join(c.files[:6])}")
            if self.contract:
                out += ["", "DEFECTS READ FROM THE SOURCE (the probe cannot see "
                        "these; they break the app even once it runs)"]
                out += [f"- {_clip(c, _MAX_LINE)}"
                        for c in self.contract[:max(1, max_errors)]]
            if self.kept:
                out += ["", "ALREADY WORKING — these checks passed and must "
                        "keep passing: " + ", ".join(self.kept)]
            if self.notes:
                out += ["", "THE USER ALSO ASKS", _clip(self.notes, 600)]
            return "\n".join(out)

        for max_findings, max_errors in ((4, 6), (2, 4), (1, 3), (0, 2), (0, 1)):
            text = build(max_findings, max_errors)
            if len(text) <= budget:
                return text
        return text[:budget]

    def as_dict(self) -> dict:
        return {
            "parent_build_id": self.parent_build_id,
            "status": self.status,
            "eligible": self.eligible,
            "reason": self.reason,
            "problems": [p.as_dict() for p in self.problems],
            "kept": list(self.kept),
            "runtime_errors": list(self.runtime_errors),
            "causes": [c.as_dict() for c in self.causes],
            "contract": list(self.contract),
        }


# ── Assessment: can a repair start from this build? ──────────────────────────

def parse_record(raw):
    """
    The verification record as a list of outcome dicts, or None if unreadable.

    None is not the same as `[]`. A record that was never written, or that was
    truncated mid-JSON (it happened: `9e0db56c`'s 20,000-character column),
    says nothing about what failed; an empty list from a build that ran no
    checks says nothing failed. A repair cannot be aimed at either, but the
    reasons a person reads are different.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            raw = json.loads(text)
        except Exception:
            return None
    if not isinstance(raw, list):
        return None
    out = []
    for o in raw:
        if hasattr(o, "to_dict"):
            o = o.to_dict()
        if isinstance(o, dict) and o.get("check"):
            status = o.get("status")
            if hasattr(status, "value"):
                o = {**o, "status": status.value}
            out.append(o)
    return out


def assess(row: dict, root=None) -> FailureBrief:
    """
    Decide whether a repair can start from this build, and gather what failed.

    `row` is the build's `projects` row (a dict); `root` its directory on disk.
    Never raises: anything it cannot read becomes a reason a repair is not
    available, and the caller falls back to a fresh build.
    """
    row = row or {}
    brief = FailureBrief(
        parent_build_id=str(row.get("build_id") or ""),
        status=str(row.get("status") or ""),
        completion_reason=str(row.get("completion_reason") or "").strip(),
    )

    def no(reason: str) -> FailureBrief:
        brief.eligible = False
        brief.reason = reason
        return brief

    status = brief.status
    if status in ("queued", "running"):
        return no("That build is still running. Wait for it to finish.")
    if status == "cancelled":
        return no("That build was cancelled before it finished, so there is "
                  "no verified result to repair. A fresh build will run.")
    if status == "done":
        return no("That build passed its checks, so there is nothing to "
                  "repair. Use \"Refine\" to change it, or rebuild it fresh.")
    if status not in REPAIRABLE_STATUSES:
        return no(f"A build with status {status or 'unknown'!r} cannot be "
                  "repaired. A fresh build will run.")

    if root is None or not Path(root).is_dir() or not _has_code(Path(root)):
        return no("The previous build left no code on disk to work from. "
                  "A fresh build will run.")

    try:
        progress = float(row.get("progress_percent"))
    except (TypeError, ValueError):
        progress = None
    if progress is not None and progress < 100:
        return no(f"The previous build stopped at {progress:.0f}% before all "
                  "its code was written. A repair cannot finish a half-written "
                  "project, so a fresh build will run.")

    record = parse_record(row.get("verification"))
    if record is None:
        return no("The previous build's verification record cannot be read, "
                  "so there is no list of what failed to aim a repair at. "
                  "A fresh build will run.")

    for o in record:
        st = o.get("status")
        if st == "verified":
            if o["check"] not in brief.kept:
                brief.kept.append(o["check"])
        elif st == "failed":
            brief.problems.append(_problem(o))

    if not brief.problems:
        return no("Nothing in the previous build's verification failed, so "
                  "there is nothing specific to repair. A fresh build will run.")

    brief.eligible = True
    n = len(brief.problems)
    brief.reason = (f"The previous build's code is kept and only what failed is "
                    f"fixed: {n} failing check(s). Everything that passed must "
                    f"keep passing.")
    return brief


def assess_build(build_id: str) -> FailureBrief:
    """`assess` for a build in the database. Never raises."""
    try:
        from api_platform.database import get_project
        from tools.refine_base import _resolve
        row = get_project(build_id) or {}
    except Exception as e:
        return FailureBrief(parent_build_id=build_id, eligible=False,
                            reason=f"The previous build could not be read ({e}).")
    if not row:
        return FailureBrief(parent_build_id=build_id, eligible=False,
                            reason="There is no such build.")
    root = _resolve(row["output_path"]) if row.get("output_path") else None
    return assess(row, root)


def _problem(o: dict) -> Problem:
    findings = [str(f).strip() for f in (o.get("findings") or []) if str(f).strip()]
    evidence = o.get("evidence") if isinstance(o.get("evidence"), dict) else {}
    files: list = []
    entry = evidence.get("entry")
    if isinstance(entry, str) and entry:
        files.append(entry)
    targets = evidence.get("repair_targets")
    if isinstance(targets, dict):
        files += [str(k) for k in targets]
    elif isinstance(targets, list):
        files += [str(t) for t in targets if isinstance(t, str)]
    seen, uniq = set(), []
    for f in files:
        if f not in seen:
            seen.add(f)
            uniq.append(f)
    return Problem(check=str(o.get("check")),
                   detail=str(o.get("detail") or "").strip(),
                   findings=findings[:_MAX_FINDINGS_PER_CHECK],
                   files=uniq[:8])


def _has_code(root: Path) -> bool:
    for p in _project_files(root, (".py", ".js", ".jsx", ".ts", ".tsx", ".html")):
        return True
    return False


# ── Runtime evidence: what the app says when it runs ─────────────────────────

def add_runtime_evidence(brief: FailureBrief, smoke, project_root=None) -> FailureBrief:
    """
    Fold a runtime probe of the failed build into the brief.

    `smoke` is a `tools.runtime_smoke.SmokeResult` (or None, for a project
    with no web app, or when the probe could not run). `project_root` is a
    directory holding the failed build's code; it is only READ, to locate the
    code an error points at.

    Never raises, and never removes anything the record already said.
    """
    if smoke is None:
        return brief
    try:
        errors = []
        if getattr(smoke, "error", "") and not getattr(smoke, "app_loaded", True):
            errors.append(f"the app does not start: {smoke.error}")
        seen = set()
        for p in (getattr(smoke, "failures", None) or []):
            err = (getattr(p, "error", "") or "").strip()
            key = re.sub(r"\(at [^)]*\)\s*$", "", err).strip() or \
                f"{p.method} {p.status}"
            if key in seen:
                continue
            seen.add(key)
            line = f"{p.method} {p.path} → {p.status}"
            errors.append(f"{line}: {err}" if err else line)
            for frame in (getattr(p, "frames", None) or [])[:2]:
                pair = (frame.get("file", ""), frame.get("function", ""))
                if pair[0] and pair[1] and pair not in brief.focus:
                    brief.focus.append(pair)
        brief.runtime_errors = errors[:_MAX_RUNTIME_ERRORS]
        brief.causes = infer_causes(errors, project_root)
        for c in brief.causes:
            for f in c.files:
                if "::" in f:
                    path, symbol = f.split("::", 1)
                    if (path, symbol) not in brief.focus:
                        brief.focus.append((path, symbol))
    except Exception:
        pass
    return brief


def add_contract_evidence(brief: FailureBrief, project_root) -> FailureBrief:
    """
    Fold the static contract findings of `project_root` into the brief.

    Zero tokens. Measured on the corpus before wiring (2026-12-12): 6
    no-id and 5 missing-required findings in 117 builds, all true, none on a
    hand-fixed control (2 of the 5 are renames, now left to the
    body-key check so one defect is one line). The
    files involved join `focus`, so the planner is shown the response model
    and the handler, not only the file the runtime error named.

    Never raises, and never removes anything the brief already holds.
    """
    if project_root is None:
        return brief
    try:
        from tools.api_contract import (
            find_body_key_mismatches, describe,
            find_missing_required, describe_missing,
            find_unaddressable_items, describe_unaddressable)
        routes_by_path = {}
        try:
            from tools.api_contract import extract_contract
            for r in extract_contract(project_root):
                routes_by_path.setdefault(r["path"], []).append(r)
        except Exception:
            pass
        lines, files = [], []

        def handler_files(path):
            for r in routes_by_path.get(path, []):
                files.append((r["file"], r["function"]))

        for m in find_unaddressable_items(project_root):
            lines.append(describe_unaddressable(m))
            handler_files(m["collection"])
            handler_files(m["collection"] + "/")
        for m in find_missing_required(project_root):
            lines.append(describe_missing(m))
            handler_files(m["route"])
        for m in find_body_key_mismatches(project_root):
            lines.append(describe(m))
            handler_files(m["route"])
        lines += schema_conflicts(project_root)
        for line in lines:
            if line not in brief.contract:
                brief.contract.append(line)
        for pair in files:
            if pair not in brief.focus:
                brief.focus.append(pair)
    except Exception:
        pass
    return brief


_CREATE_TABLE_SQL = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`\"']?(\w+)[`\"']?\s*\((.*?)\)\s*[\"';]",
    re.IGNORECASE | re.DOTALL)
_NOT_COLUMNS = {"PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"}


def _sql_columns(body: str) -> tuple:
    parts, depth, cur = [], 0, ""
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
            continue
        cur += ch
    parts.append(cur)
    names = []
    for p in parts:
        words = p.strip().split()
        if words and words[0].upper() not in _NOT_COLUMNS:
            names.append(words[0].strip("`\"'").lower())
    return tuple(sorted(names))


def schema_conflicts(project_root) -> list:
    """
    Tables the product code creates in more than one place with DIFFERENT
    columns, one line each. Never raises.

    `CREATE TABLE IF NOT EXISTS` never replaces a table, so whichever runs
    first decides the schema, and that depends on what was imported first.
    `7162cc4d`: `backend/database.py` (description, done) and
    `backend/models.py` (completed); the shipped tests ran the second, and the
    file they left behind is how the first repair inherited a schema the app
    did not write. Measured 2026-12-12: 9 conflicts in 117 builds, every one
    a real disagreement in the source. Used as REPAIR evidence only: whether
    one fails at runtime depends on import order, which is not read here.
    """
    try:
        root = Path(project_root)
        defs: dict = {}
        for p in _project_files(root, (".py",)):
            rel = p.relative_to(root).as_posix()
            if _is_test(rel) or p.name == "conftest.py":
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            for m in _CREATE_TABLE_SQL.finditer(text):
                cols = _sql_columns(m.group(2))
                if cols:
                    defs.setdefault(m.group(1).lower(), {}).setdefault(
                        cols, []).append(rel)
        out = []
        for table, variants in sorted(defs.items()):
            if len(variants) < 2:
                continue
            shown = "; ".join(
                f"{', '.join(sorted(set(files)))} ({', '.join(cols)})"
                for cols, files in variants.items())
            out.append(
                f"The table `{table}` is created in more than one place with "
                f"different columns: {shown}. Whichever runs first decides the "
                f"schema; keep ONE definition that matches what the code reads "
                f"and writes.")
        return out
    except Exception:
        return []


def infer_causes(errors, project_root=None) -> list:
    """
    Causes named by the errors themselves, located in the code when possible.

    Only errors whose own text names the cause are interpreted ("no such table:
    tasks" is unambiguous). Everything else is passed to the planner as the
    raw error, which is better evidence than a guess about it.
    """
    text = "\n".join(errors or [])
    causes: list = []

    tables = _first_groups(_NO_TABLE, text)
    if tables:
        causes.append(_missing_table_cause(tables, text, project_root))

    columns = _first_groups(_NO_COLUMN, text)
    if columns:
        cols = ", ".join(f"`{c}`" for c in columns[:4])
        causes.append(Cause(
            summary=(f"The database has no column {cols}, which the code reads "
                     "or writes. The table definition (model or CREATE TABLE) "
                     "and the queries disagree; make them name the same "
                     "columns."),
            evidence=_matching_line(text, _NO_COLUMN),
        ))

    named = _string_callable_cause(errors or [], project_root)
    if named is not None:
        causes.append(named)
    return causes


#: Framework calls whose argument at that position is called later, by the
#: framework: a string there raises "'str' object is not callable" on the first
#: request, inside the framework, with no frame in the project.
_CALLABLE_POSITIONS = {
    "add_middleware": 0, "include_router": 0, "Depends": 0, "Security": 0,
    "add_exception_handler": 1, "add_api_route": 1, "mount": 1,
    "add_event_handler": 1,
}
_STR_NOT_CALLABLE = re.compile(r"'str' object is not callable")


def _string_callable_cause(errors, project_root):
    """
    A string literal passed where the framework expects a callable, when an
    error says "'str' object is not callable" WITHOUT naming a project frame.

    `7162cc4d` (2026-12-12): `app.add_middleware("fastapi...CORSMiddleware")`.
    Starlette builds the middleware stack on the first request, so every
    route answered 500 with a traceback entirely inside the framework, and
    the planner, given only the bare error, invented a cause (`get_db` "was a
    string") and edited code the app never runs. Measured on the corpus
    before writing: one build of 117 has a string literal in any of these
    positions, and it is this one. Only ever a LOCATOR for an observed error.
    """
    if project_root is None:
        return None
    frameless = [e for e in errors if _STR_NOT_CALLABLE.search(e or "")
                 and "(at " not in (e or "")]
    if not frameless:
        return None
    sites = []
    root = Path(project_root)
    try:
        for p in _project_files(root, (".py",)):
            rel = p.relative_to(root).as_posix()
            if _is_test(rel):
                continue
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            for n in ast.walk(tree):
                if not isinstance(n, ast.Call):
                    continue
                f = n.func
                name = f.attr if isinstance(f, ast.Attribute) else (
                    f.id if isinstance(f, ast.Name) else "")
                i = _CALLABLE_POSITIONS.get(name)
                if i is None or len(n.args) <= i:
                    continue
                arg = n.args[i]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    sites.append((rel, n.lineno, name, arg.value))
    except Exception:
        return None
    if not sites:
        return None
    where = "; ".join(f"`{rel}:{line}` {name}({value!r})"
                      for rel, line, name, value in sites[:3])
    return Cause(
        summary=(f"A string is passed where the framework expects a class or "
                 f"function, and the framework calls it on the first request: "
                 f"{where}. Import the object the string names and pass the "
                 f"object itself. The error has no frame in the project "
                 f"because the call happens inside the framework."),
        evidence=_clip(frameless[0], _MAX_LINE),
        files=[rel for rel, _l, _n, _v in sites[:3]],
    )


def _missing_table_cause(tables, text, project_root) -> Cause:
    names = ", ".join(f"`{t}`" for t in tables[:4])
    evidence = _matching_line(text, _NO_TABLE)
    creators = _table_creators(project_root) if project_root else []
    uncalled = [c for c in creators if not c["called"] and c["symbol"]]
    module_level = [c for c in creators if not c["symbol"]]
    called = [c for c in creators if c["called"] and c["symbol"]]

    if uncalled:
        where = ", ".join(f"`{_where(c)}`" for c in uncalled[:3])
        return Cause(
            summary=(f"The table {names} is never created before requests "
                     f"arrive. {where} creates tables, but nothing in the "
                     "project calls it. Call it when the app starts (from an "
                     "existing startup/lifespan handler, or from the function "
                     "that opens the database connection or session)."),
            evidence=evidence,
            files=[_focus(c) for c in uncalled[:3]],
        )
    if module_level or called:
        found = module_level + called
        where = ", ".join(f"`{_where(c)}`" for c in found[:3])
        return Cause(
            summary=(f"The table {names} is missing when requests arrive, "
                     f"although {where} creates tables. Likely the creation "
                     "and the requests use different database files/URLs, or "
                     f"the model for {names} is not imported before the tables "
                     "are created."),
            evidence=evidence,
            files=[_focus(c) for c in found[:3]],
        )
    return Cause(
        summary=(f"The table {names} is never created: nothing in the project "
                 "creates tables (no `create_all`, `__table__.create` or "
                 "`CREATE TABLE`). The app must create them before it serves "
                 "requests, for example in an existing startup/lifespan "
                 "handler or in the function that opens the database session."),
        evidence=evidence,
    )


def _table_creators(project_root) -> list:
    """
    Where the project creates tables, and whether each place is ever called.

    `[{path, symbol, called}]`; `symbol` is "" for module-level code, which
    runs on import and so counts as called. Static and cheap, and only ever
    used to LOCATE code an observed "no such table" error points at.
    """
    root = Path(project_root)
    files = {}
    for p in _project_files(root, (".py",)):
        rel = p.relative_to(root).as_posix()
        if _is_test(rel):
            continue
        try:
            files[rel] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    trees = {}
    for rel, src in files.items():
        try:
            trees[rel] = ast.parse(src)
        except SyntaxError:
            continue

    creators = []
    for rel, tree in trees.items():
        src = files[rel]
        if not _CREATES_TABLES.search(src):
            continue
        lines = src.splitlines()
        inside = set()
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = "\n".join(lines[node.lineno - 1:node.end_lineno])
                inside.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
                if _CREATES_TABLES.search(body):
                    creators.append({"path": rel, "symbol": node.name,
                                     # `@app.on_event("startup")` and friends:
                                     # the decorator registers it, so the
                                     # framework calls it with no reference.
                                     "decorated": bool(node.decorator_list)})
            elif isinstance(node, ast.ClassDef):
                inside.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
                # A method that creates tables (`Database.create_table`):
                # found on the corpus, where 2 of 5 projects keep their
                # schema in a class. The CLASS is what a repair can name.
                for m in node.body:
                    if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        continue
                    body = "\n".join(lines[m.lineno - 1:m.end_lineno])
                    if _CREATES_TABLES.search(body):
                        creators.append({"path": rel, "symbol": node.name,
                                         "method": m.name,
                                         "decorated": bool(m.decorator_list)})
        for i, line in enumerate(lines, start=1):
            if i not in inside and _CREATES_TABLES.search(line) \
                    and not line.lstrip().startswith("#"):
                creators.append({"path": rel, "symbol": "", "decorated": False})
                break

    for c in creators:
        decorated = c.pop("decorated", False)
        if not c["symbol"] or decorated:
            c["called"] = True
            continue
        # A reference in CODE, not a mention: a comment saying "we cannot
        # import init_db" is not a call (inventory_system_7f65f1b2).
        name = c.get("method") or c["symbol"]
        c["called"] = any(_references(tree, name, own=(rel == c["path"]))
                          for rel, tree in trees.items())
    return creators


def _where(c: dict) -> str:
    """`path::symbol` (or `path::Class.method`) for a person to read."""
    if not c["symbol"]:
        return c["path"]
    name = f"{c['symbol']}.{c['method']}" if c.get("method") else c["symbol"]
    return f"{c['path']}::{name}"


def _focus(c: dict) -> str:
    """The top-level unit an edit can name: never a method."""
    return f"{c['path']}::{c['symbol']}" if c["symbol"] else c["path"]


def _references(tree, name: str, own: bool) -> bool:
    """True when `tree` uses `name` outside the definition of `name` itself."""
    skip = set()
    if own:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                    and node.name == name:
                skip.update(id(n) for n in ast.walk(node))
    for node in ast.walk(tree):
        if id(node) in skip:
            continue
        if isinstance(node, ast.Name) and node.id == name:
            return True
        if isinstance(node, ast.Attribute) and node.attr == name:
            return True
    return False


# ── Stale runtime state ──────────────────────────────────────────────────────

#: SQLite files and their sidecars. Runtime state, not source.
_SQLITE_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def stale_databases(project_root) -> list:
    """
    SQLite files a repair should NOT inherit, as paths under `project_root`.

    Found live on 2026-12-12 (`7162cc4d` -> `8c145e2d`): the failed build's
    folder held an `app.db` created by an earlier run with a DIFFERENT schema
    (`completed`, where the code now creates `description` and `done`).
    `CREATE TABLE IF NOT EXISTS` never replaces a table, so once the repair
    fixed the real bug every query failed on the old file, and the repair pass
    then "fixed" the code to match the stale file by deleting a column.

    Only when the project's own code creates its tables, so the app rebuilds
    the file on startup. A project that ships a database and never creates
    one keeps it. Never raises.
    """
    try:
        root = Path(project_root)
        if not _table_creators(root):
            return []
        found = []
        for p in _project_files(root, _SQLITE_SUFFIXES):
            found.append(p)
            for side in _SQLITE_SIDECARS:
                extra = p.with_name(p.name + side)
                if extra.is_file():
                    found.append(extra)
        return found
    except Exception:
        return []


# ── helpers ──────────────────────────────────────────────────────────────────

def _project_files(root: Path, suffixes):
    try:
        for p in sorted(root.rglob("*")):
            if any(part in _SKIP_DIRS for part in p.relative_to(root).parts):
                continue
            if p.is_file() and p.suffix.lower() in suffixes and not p.is_symlink():
                yield p
    except OSError:
        return


def _is_test(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return ("tests" in parts[:-1] or "test" in parts[:-1]
            or name.startswith("test_") or name.endswith("_test.py")
            or name == "conftest.py")


def _first_groups(patterns, text) -> list:
    found = []
    for pat in patterns:
        for m in pat.finditer(text or ""):
            name = m.group(1).split(".")[-1] if pat is not _NO_COLUMN[0] else m.group(1)
            if name and name not in found:
                found.append(name)
    return found


def _matching_line(text, patterns) -> str:
    for line in (text or "").splitlines():
        if any(p.search(line) for p in patterns):
            return _clip(line, _MAX_LINE)
    return ""


def _clip(text, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"
