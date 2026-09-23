"""
agents/backend_developer.py — Phase 19 update
==============================================
Phase 19.1 — Auto-requirements.txt validation
  After generating all files, calls validate_and_fix_requirements() to ensure
  every 3rd-party import has a corresponding PyPI package in requirements.txt.

Phase 19.2 — Multi-file context in code generation
  Instead of only showing the last 3 written files (truncated to 800 chars),
  we now pass:
    - Full architecture JSON
    - Headers (first 30 lines) of ALL previously written files
    - File role ordering: models → services → routes → main → other
  This dramatically reduces import errors that the Debugger has to fix.

Phase 19.4 — CORS auto-detection
  Detects the frontend port from architecture JSON and injects the correct
  `allow_origins` list into the backend developer prompt.  No more hardcoded
  `["http://localhost:3000"]` — the generated main.py will match the actual
  Vite/React dev server port.
"""
import logging
import json
import os
from pathlib import Path
from agents.base_agent import BaseAgent
from tools.file_writer import create_file, read_file
from tools.code_introspect import analyze_file, find_phantom_imports
from tools.repair_guard import accept_python_reply, accept_rescan

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "backend_developer.txt"
CONTEXT_MAX_CHARS = int(os.getenv("GROQ_CONTEXT_MAX_CHARS", "2500"))
CONTEXT_HEADER_LINES = int(os.getenv("GROQ_CONTEXT_HEADER_LINES", "12"))
CONTEXT_RECENT_FILES = int(os.getenv("GROQ_CONTEXT_RECENT_FILES", "3"))

# File-role ordering for generation — ensures dependencies are generated first
_ROLE_ORDER = {
    "models.py":       0,
    "schemas.py":      1,
    "database.py":     2,
    "db.py":           2,
    "config.py":       3,
    "utils.py":        4,
    "helpers.py":      4,
    "services.py":     5,
    "crud.py":         5,
    "weather_api.py":  5,
    "weather_service.py": 5,
    "auth.py":         6,
    "dependencies.py": 6,
    "routes.py":       7,
    "main.py":         8,
}


#: Who creates the tables when the routes are split per resource, best first.
_SCHEMA_OWNERS = ("database.py", "db.py", "models.py", "main.py")


def schema_owner(architecture: dict) -> str:
    """The planned backend file that must create every table, or ""."""
    paths = [str(f.get("path", "")).replace("\\", "/")
             for f in architecture.get("files", [])]
    for name in _SCHEMA_OWNERS:
        for p in paths:
            if p.startswith("backend/") and Path(p).name.lower() == name:
                return p
    return ""


def _schema_contract(architecture: dict, file_path: str,
                     route_modules: list) -> str:
    """
    One file owns the schema; every route module uses its names.

    Live row 3 (c01cd42d, 2026-09-23) kept its four route modules and shipped
    22 routes — and 17 of them answered 500 `no such table`. `models.py` became
    Pydantic classes, no planned file owned the DDL, and each route module ran
    SQL against a table it assumed someone else created. Only `suppliers.py`
    ever gained a CREATE TABLE, from a repair.

    The names are fixed HERE rather than left for the route modules to read
    from the owner: a later file sees only the first lines of earlier ones, so
    it cannot be relied on to find the owner's CREATE TABLE statements.
    """
    owner = schema_owner(architecture)
    if not owner:
        return ""
    tables = {m: Path(m).stem.lower() for m in route_modules}
    listing = ", ".join(sorted(set(tables.values())))
    here = file_path.replace("\\", "/")
    if here == owner:
        return (f"- SCHEMA OWNER: this file defines `init_db()`, which runs "
                f"`CREATE TABLE IF NOT EXISTS` for EVERY table this project "
                f"uses, named exactly: {listing}. No other file creates tables."
                + (" Call it at startup, before any request is served."
                   if Path(owner).name.lower() in ("main.py", "app.py") else "")
                + "\n")
    if here in tables:
        return (f"- SCHEMA: {owner} creates every table in `init_db()`. This "
                f"file's table is named exactly `{tables[here]}`; do not create "
                f"tables here.\n")
    if Path(here).name.lower() in ("main.py", "app.py"):
        return (f"- SCHEMA: call `init_db()` from {owner} at startup, before "
                f"any request is served.\n")
    return ""


def _role_priority(file_info: dict) -> int:
    name = Path(file_info.get("path", "")).name.lower()
    return _ROLE_ORDER.get(name, 5)  # unknown files default to middle priority


class BackendDeveloper(BaseAgent):
    def __init__(self):
        system_prompt = PROMPT_FILE.read_text(encoding="utf-8")
        super().__init__("BackendDeveloper", system_prompt)
        # What self-verification could not fix, per file. This used to be a
        # `failed` counter that was logged and discarded, so a build shipped
        # known defects with nothing downstream able to see them.
        self.unrepaired_defects: dict[str, list[str]] = {}

    def run(self, intent: dict, architecture: dict) -> list[str]:
        """
        Generate backend code for all Python files in the architecture.

        Phase 19.2: files are generated in dependency order (models first, main last).
        Phase 19.4: CORS origins are auto-detected from the architecture.

        Returns list of file paths that were written.
        """
        root = architecture.get("root_folder", "project")
        backend_files = [
            f for f in architecture.get("files", [])
            if f.get("type") == "python"
        ]

        # ── Phase 19.2: sort by role so deps are generated first ──────────────
        backend_files_sorted = sorted(backend_files, key=_role_priority)

        # ── Phase 19.4: detect CORS origins from architecture ─────────────────
        cors_origins = self._detect_cors_origins(architecture)

        logger.info(
            f"⚙️  Generating backend: {len(backend_files_sorted)} files "
            f"(CORS origins: {cors_origins})"
        )
        written = []

        for file_info in backend_files_sorted:
            path        = file_info["path"]
            description = file_info["description"]
            full_path   = f"{root}/{path}"

            # Phase 19.2: rich context (headers of ALL previously written files)
            context = self._gather_full_context(root, written, architecture)

            code = self._generate_file(
                intent=intent,
                architecture=architecture,
                file_path=path,
                description=description,
                context=context,
                cors_origins=cors_origins,
            )

            create_file(full_path, code)
            written.append(full_path)
            logger.info(f"✅ Generated: {full_path}")

        # ── Phase 22: fill SQL schema files nothing else owns ─────────────────
        written.extend(self._generate_sql_files(intent, architecture, root, written))

        # ── Phase 23: pydantic V1 config keys V2 ignores ──────────────────────
        # Zero tokens, and it runs before the defect scan so the LLM is never
        # asked to fix something a rename already handled. `orm_mode` is not an
        # error under V2 — it is ignored, so from_attributes stays unset and
        # every response_model that serializes a row 500s at request time,
        # which the import check cannot see.
        self._fix_pydantic_compat(root, written)

        # ── Phase 22: deterministic defect scan + targeted repair ─────────────
        # Runs before requirements validation so any import the repair pass
        # removes or adds is reflected in requirements.txt.
        self._verify_and_repair(intent, architecture, root, written)

        # ── Phase 19.1: validate and fix requirements.txt ─────────────────────
        self._validate_requirements(root, written)

        return written

    # ── Phase 22: SQL schema generation ───────────────────────────────────────

    def _generate_sql_files(
        self, intent: dict, architecture: dict, root: str, written: list[str]
    ) -> list[str]:
        """
        Fill .sql files planned by the architect.

        No generator owned these: BackendDeveloper filtered on type=="python"
        and FrontendGenerator on the JS/CSS/HTML types, so a planned schema.sql
        kept its scaffold placeholder all the way into the shipped ZIP — while
        SETUP.md told the user to run it.
        """
        sql_files = [
            f for f in architecture.get("files", [])
            if str(f.get("path", "")).lower().endswith(".sql")
        ]
        if not sql_files:
            return []

        # The data layer is the useful context for a schema: models + db access.
        model_context = ""
        for path in written:
            name = Path(path).name.lower()
            if name in ("models.py", "schemas.py", "db.py", "database.py"):
                try:
                    model_context += f"\n--- {name} ---\n{read_file(path)[:1200]}\n"
                except Exception:
                    pass

        created: list[str] = []
        for file_info in sql_files:
            path      = file_info["path"]
            full_path = f"{root}/{path}"
            logger.info(f"🗄️  [Phase 22] Generating SQL schema: {full_path}")

            prompt = f"""Write the complete SQL schema for this file.

FILE: {path}
PURPOSE: {file_info.get('description', 'database schema')}

APP SPEC:
{json.dumps(intent, indent=2)[:900]}

THE PYTHON DATA LAYER THIS SCHEMA MUST MATCH:
{model_context if model_context else "(no models generated)"}

RULES:
- Plain SQLite-compatible SQL. No ORM syntax, no Python.
- Use CREATE TABLE IF NOT EXISTS for every table.
- Column names and types MUST match what the Python data layer reads and writes.
- Include PRIMARY KEY and NOT NULL constraints where appropriate.
- No INSERT statements of fake seed data.
- SQL comments use `--`, never `#`.

Return ONLY raw SQL. No markdown, no explanation."""
            try:
                sql = self.think(prompt)
            except Exception as e:
                logger.warning(f"⚠️  [Phase 22] SQL generation failed for {path}: {e}")
                continue

            if not sql or not sql.strip():
                continue

            create_file(full_path, sql)
            created.append(full_path)
            logger.info(f"✅ [Phase 22] Generated: {full_path}")

        return created

    # ── Phase 22: self-verification ───────────────────────────────────────────

    def _planned_modules(self, architecture: dict) -> set[str]:
        """Module names that the architecture says will exist."""
        modules: set[str] = set()
        for f in architecture.get("files", []):
            path = f.get("path", "")
            if not path:
                continue
            p = Path(path)
            if p.suffix == ".py":
                modules.add(p.stem)
            for part in p.parts[:-1]:
                modules.add(part)
        return modules

    def _scan_defects(
        self, path: str, planned: set[str], ctx_managers: set[str] | None = None
    ) -> list[str]:
        """Deterministic, zero-token defect list for one generated file."""
        facts = analyze_file(path)
        if facts.read_error:
            # Not a defect: nothing an LLM rewrite can do about a file that is
            # not there, and asking it to try costs a call per file and
            # overwrites whatever IS there with the answer.
            logger.warning(
                f"⚠️  [Phase 22] cannot read {path} ({facts.read_error}) — skipping"
            )
            return []
        if facts.parse_error:
            return [f"the file does not parse: {facts.parse_error}"]

        defects: list[str] = []

        # A @contextmanager used as a FastAPI dependency injects the context
        # manager object instead of the yielded value. Every handler that touches
        # it then dies with "'_GeneratorContextManager' object has no attribute
        # ...". The definition and the use are usually in different files, so the
        # set of context managers is collected across the whole project.
        known_ctx = set(ctx_managers or ()) | set(facts.contextmanagers)
        for dep in facts.depends_names:
            wrapped = facts.returns_call_to.get(dep, "")
            if dep in known_ctx:
                culprit, how = dep, f"`{dep}` is decorated with @contextmanager"
            elif wrapped and wrapped in known_ctx:
                culprit, how = wrapped, (
                    f"`{dep}` returns `{wrapped}()`, and `{wrapped}` is decorated "
                    f"with @contextmanager"
                )
            else:
                continue
            defects.append(
                f"{how}, but it is used as a FastAPI dependency via Depends({dep}). "
                f"FastAPI injects the context-manager object rather than the yielded "
                f"value, so every handler using it raises "
                f"\"'_GeneratorContextManager' object has no attribute ...\" at "
                f"request time. Make the dependency a plain generator function that "
                f"yields (drop @contextmanager from `{culprit}`), and have handlers "
                f"depend on it directly."
            )

        stub_handlers = [f for f in facts.stub_functions if f in facts.route_handlers]
        other_stubs   = [f for f in facts.stub_functions if f not in facts.route_handlers]

        if stub_handlers:
            defects.append(
                f"{len(stub_handlers)} route handler(s) are unimplemented stubs "
                f"({', '.join(stub_handlers)}). They return a placeholder instead of "
                f"real data. Implement the actual query/logic for each one."
            )
        if other_stubs:
            defects.append(
                f"{len(other_stubs)} function(s) are unimplemented stubs "
                f"({', '.join(other_stubs)}). Write their real bodies."
            )

        for module, fn_name in find_phantom_imports(facts, planned):
            where = f" inside {fn_name}()" if fn_name else ""
            guarded = module in set(facts.guarded_imports)
            if guarded:
                # The dangerous shape. `try: from x import y / except
                # ImportError: pass` makes an unresolvable import look fixed —
                # the file imports cleanly and every gate goes green — while
                # the feature it guarded silently disappears. Row 3 shipped a
                # routes.py that was nothing but five of these and registered
                # ZERO routes.
                defects.append(
                    f"imports `{module}` inside a try/except that swallows the "
                    f"ImportError, and `{module}` does not exist. The failure is "
                    f"hidden, not handled: the file imports cleanly and whatever "
                    f"the import was for is silently missing. Delete the "
                    f"try/except and implement the behaviour in THIS file, or "
                    f"import a module that actually exists."
                )
            else:
                defects.append(
                    f"imports `{module}`{where}, which is not a planned project file "
                    f"and is not an installed package. Remove it and use a module "
                    f"that exists, or implement the behaviour inline."
                )

        # A router file that defines no routes is an empty app. This is the
        # observable end-state of the failure above, and it is worth stating
        # separately because it is what the user actually experiences.
        if facts.has_router and not facts.route_handlers:
            defects.append(
                "this file creates an APIRouter but defines no route handlers, so "
                "the application exposes no endpoints at all. Define the actual "
                "@router.get/post/put/delete handlers here."
            )

        local_deferred = [
            (m, fn) for m, fn in facts.deferred_imports
            if m.split(".")[0] in planned
        ]
        for module, fn_name in local_deferred:
            defects.append(
                f"imports `{module}` inside {fn_name}() instead of at module level. "
                f"Move it to the top of the file."
            )

        return defects

    def rescan_unrepaired_defects(
        self, architecture: dict, root: str, written: list[str]
    ) -> dict[str, list[str]]:
        """
        Re-check the recorded unrepaired defects against what is on disk now.

        `unrepaired_defects` is a snapshot taken during generation, and the
        debugger runs after it. Row 2 recorded `bookmark.description` as
        unrepairable, the debugger then fixed it in `models.py` — the file that
        *declares* the field — and `schema_attr` verified the build clean, but
        the shipped SESSION_CONTEXT.md still told the user to go and fix it.
        A finding read once and never re-read sends its reader after work that
        is already done.

        Re-runs exactly the scans that produced the entries, so this is a
        comparison rather than a different question. Static and zero-token.
        Never raises: on failure the snapshot stands, which is the safe
        direction — a stale finding costs a reader a minute, a dropped one
        costs them the defect.
        """
        if not self.unrepaired_defects:
            return self.unrepaired_defects

        try:
            planned = self._planned_modules(architecture)

            ctx_managers: set[str] = set()
            for path in written:
                if path.endswith(".py"):
                    try:
                        ctx_managers.update(analyze_file(path).contextmanagers)
                    except Exception:
                        pass

            schema_defects: dict[str, list[str]] = {}
            try:
                from tools.sql_schema_check import check_project_sql
                for issue in check_project_sql(root, written).issues:
                    schema_defects.setdefault(issue.file, []).append(str(issue))
            except Exception:
                pass
            try:
                from tools.schema_attr_check import check_project_attributes
                for issue in check_project_attributes(root).issues:
                    schema_defects.setdefault(issue.file, []).append(str(issue))
            except Exception:
                pass

            still: dict[str, list[str]] = {}
            cleared: list[str] = []
            for path in list(self.unrepaired_defects):
                # A file that cannot be read scans as having no defects, and
                # clearing the finding on that basis would be this codebase's
                # oldest mistake: silence read as a pass. Only a file that is
                # actually there and actually scanned can clear one.
                # OUTPUT_DIR-relative, the same convention `_scan_defects`
                # reads with. Resolving against the CWD instead is the trap
                # that once turned every generated file into "does not parse".
                try:
                    import config as _cfg
                    present = (
                        Path(path).is_file()
                        or (Path(_cfg.OUTPUT_DIR) / path).is_file()
                    )
                except Exception:
                    present = False
                if not present:
                    still[path] = self.unrepaired_defects[path]
                    continue
                try:
                    defects = self._scan_defects(path, planned, ctx_managers)
                except Exception:
                    # Cannot re-check it, so cannot claim it is fixed.
                    still[path] = self.unrepaired_defects[path]
                    continue
                defects = defects + schema_defects.get(
                    str(path).replace("\\", "/"), []
                )
                if defects:
                    still[path] = defects
                else:
                    cleared.append(path)

            for path in cleared:
                logger.info(
                    f"✅ [Phase 23] {path}: the defect(s) recorded during "
                    "generation are gone — a later pass fixed them, so this no "
                    "longer ships as an open issue"
                )

            self.unrepaired_defects = still
        except Exception as e:
            logger.warning(f"⚠️  [Phase 23] could not re-scan unrepaired defects: {e}")

        return self.unrepaired_defects

    def _verify_and_repair(
        self, intent: dict, architecture: dict, root: str, written: list[str]
    ) -> None:
        """
        Scan every generated file for defects the import check cannot see, and
        spend ONE targeted LLM call per offending file to fix them.

        Costs zero tokens on a clean generation. The defects targeted here
        (stub handlers, phantom imports, function-body imports) all pass the
        `python <file>` import gate, so nothing downstream would catch them —
        the todo_app build shipped all three.
        """
        planned = self._planned_modules(architecture)
        self.unrepaired_defects = {}

        # Collect @contextmanager definitions across the whole project first —
        # a dependency is typically defined in main.py and consumed in routes.py.
        ctx_managers: set[str] = set()
        for path in written:
            if path.endswith(".py"):
                try:
                    ctx_managers.update(analyze_file(path).contextmanagers)
                except Exception:
                    pass

        # SQL that reads a column the schema does not define. This is a
        # project-level question, not a per-file one: the CREATE TABLE is in
        # main.py and the SELECT is in routes.py, and neither file is wrong on
        # its own. Both import cleanly, so nothing else catches it — five of
        # row 3's nineteen routes 500'd on `no such column` at request time.
        schema_defects: dict[str, list[str]] = {}
        try:
            from tools.sql_schema_check import check_project_sql
            for issue in check_project_sql(root, written).issues:
                schema_defects.setdefault(issue.file, []).append(str(issue))
        except Exception as e:
            logger.warning(f"⚠️  [Phase 23] SQL schema check failed: {e}")

        # The same drift one layer up: an attribute read on a Pydantic-typed
        # parameter that the model does not declare. `routes.py` reads
        # `prod.sku`; `schemas.py` never declared it. Both import; the SQL check
        # cannot see it because the column DOES exist; and the runtime probe
        # only reaches the handlers whose body it can synthesise — row 3's
        # `mv.direction` is reachable by neither, and shipped.
        try:
            from tools.schema_attr_check import check_project_attributes
            for issue in check_project_attributes(root).issues:
                schema_defects.setdefault(issue.file, []).append(str(issue))
        except Exception as e:
            logger.warning(f"⚠️  [Phase 23] Schema attribute check failed: {e}")

        repaired, failed = 0, 0

        for path in written:
            if not path.endswith(".py"):
                continue
            try:
                defects = self._scan_defects(path, planned, ctx_managers)
            except Exception as e:
                logger.warning(f"⚠️  [Phase 22] defect scan failed for {path}: {e}")
                continue
            defects = defects + schema_defects.get(
                str(path).replace("\\", "/"), []
            )
            if not defects:
                continue

            logger.info(f"🔧 [Phase 22] {path}: {len(defects)} defect(s) — repairing")
            for d in defects:
                logger.info(f"     • {d}")

            try:
                before = read_file(path)
            except Exception:
                before = ""

            try:
                fixed = self._repair_file(intent, architecture, path, defects)
            except Exception as e:
                logger.warning(f"⚠️  [Phase 22] repair call failed for {path}: {e}")
                failed += 1
                continue

            # Until now the only check here was "is the reply non-blank", so a
            # three-line answer could replace a three-hundred-line module — and
            # the re-scan below would then call the result clean, because an
            # empty file has no defects. There is no import re-check and no
            # rollback on this path, so the parse check is not optional either.
            accepted, why = accept_python_reply(before, fixed)
            if not accepted:
                logger.warning(f"⚠️  [Phase 22] {path}: rejecting repair — {why}")
                failed += 1
                continue

            create_file(path, fixed)

            # Re-scan with the SAME inputs the first scan used, or the
            # comparison is not one. The project-level findings are not
            # per-file rescannable, so they stay in the picture as they were.
            remaining = self._scan_defects(path, planned, ctx_managers)
            remaining = remaining + schema_defects.get(
                str(path).replace("\\", "/"), []
            )
            if remaining:
                # The rewrite used to stay on disk here, with the failure
                # recorded in a counter that was logged and then discarded.
                # A rewrite that did not fix what it was called for is not
                # better than the file every other check in this build already
                # ran against — put the original back.
                keep, why = accept_rescan(defects, remaining)
                failed += 1
                if keep:
                    logger.warning(
                        f"⚠️  [Phase 22] {path}: {len(remaining)} of "
                        f"{len(defects)} defect(s) remain, keeping the partial "
                        f"repair"
                    )
                else:
                    if before:
                        create_file(path, before)
                    logger.warning(
                        f"⚠️  [Phase 22] {path}: rolling the repair back — {why}"
                    )
                    remaining = defects
                self.unrepaired_defects[path] = list(remaining)
            else:
                repaired += 1
                logger.info(f"✅ [Phase 22] {path}: clean after repair")

        if repaired or failed:
            logger.info(
                f"🔧 [Phase 22] Self-verification complete: "
                f"{repaired} file(s) repaired, {failed} still degraded"
            )
        else:
            logger.info("✅ [Phase 22] Self-verification: all generated files clean")

    def _repair_file(
        self, intent: dict, architecture: dict, path: str, defects: list[str]
    ) -> str:
        """One targeted repair call. Returns the corrected full file source."""
        try:
            current = read_file(path)
        except Exception:
            return ""

        planned_list = "\n".join(
            f"- {f.get('path')}" for f in architecture.get("files", [])
        )
        defect_list = "\n".join(f"{i}. {d}" for i, d in enumerate(defects, 1))

        prompt = f"""This generated file has defects that must be fixed.

FILE: {path}

DEFECTS FOUND:
{defect_list}

PLANNED PROJECT FILES (the ONLY local modules you may import):
{planned_list}

APP SPEC:
{json.dumps(intent, indent=2)[:1200]}

CURRENT CODE:
{current}

Rewrite the file so every defect above is resolved:
- Replace every stub with a real, working implementation.
- Import only planned project modules or installed third-party packages.
- All imports at the top of the file, never inside a function body.
- Keep the existing public names (router, function names, model classes) so the
  rest of the project still imports correctly.
- Do not add code belonging to any other file.

Return ONLY the complete corrected Python code. No markdown, no explanation."""
        return self.think(prompt)

    # ── Phase 19.4: CORS origin detection ─────────────────────────────────────

    def _detect_cors_origins(self, architecture: dict) -> list[str]:
        """
        Inspect architecture JSON to determine which ports the frontend uses,
        then return a list of allowed origins for the CORS middleware.

        Heuristics:
          1. If architecture has a `frontend_port` field, use it.
          2. If any file has type "html" / "jsx" / "tsx" / "javascript", assume Vite → 5173.
          3. Otherwise default to both 5173 and 3000 for maximum compatibility.
        """
        origins = set()

        # Explicit port field (future-proofing)
        if "frontend_port" in architecture:
            port = architecture["frontend_port"]
            origins.add(f"http://localhost:{port}")

        # Detect frontend type from file list
        frontend_types = {"javascript", "jsx", "typescript", "tsx", "html"}
        has_frontend = any(
            f.get("type") in frontend_types
            for f in architecture.get("files", [])
        )

        if has_frontend:
            # Check for Vite config
            has_vite = any(
                "vite" in f.get("path", "").lower()
                for f in architecture.get("files", [])
            )
            # Default Vite port: 5173; Create React App: 3000
            if has_vite:
                origins.add("http://localhost:5173")
            else:
                origins.add("http://localhost:3000")
                origins.add("http://localhost:5173")  # also add Vite as fallback

        # Always include both common ports as a safe default
        origins.add("http://localhost:5173")
        origins.add("http://localhost:3000")

        return sorted(origins)

    # ── Phase 19.2: rich multi-file context ───────────────────────────────────

    def _gather_full_context(
        self,
        root:             str,
        written_paths:    list[str],
        architecture:     dict,
    ) -> str:
        """
        Return the first 30 lines of each already-written file, labelled by
        their file path. This gives the LLM full import visibility without
        exceeding the token budget.

        Phase 19.2 improvement over old _gather_context():
          - Shows ALL previously written files (not just last 3)
          - Takes 30 lines per file (not a character limit that can cut mid-line)
          - Includes the full architecture file list for structural awareness
        """
        if not written_paths:
            return ""

        summary = [f"Already written ({len(written_paths)} files):"]
        for path in written_paths:
            summary.append(f"- {path}")

        snippets = []
        for path in written_paths[-CONTEXT_RECENT_FILES:]:
            try:
                content = read_file(path)
                lines   = content.splitlines()[:CONTEXT_HEADER_LINES]
                header  = "\n".join(lines)
                snippets.append(f"--- {path} (first {len(lines)} lines) ---\n{header}")
            except Exception:
                pass

        context = "\n".join(summary)
        if snippets:
            context += "\n\nRecent file snippets:\n" + "\n\n".join(snippets)
        if len(context) > CONTEXT_MAX_CHARS:
            return context[:CONTEXT_MAX_CHARS] + "\n... [context truncated]"
        return context

    def _generate_file(
        self,
        intent:       dict,
        architecture: dict,
        file_path:    str,
        description:  str,
        context:      str,
        cors_origins: list[str],
    ) -> str:
        # Build origins string for injection into prompt
        origins_repr = json.dumps(cors_origins)

        # Build concise architecture file list
        arch_files = [
            f"{f.get('path')} ({f.get('type', 'file')})"
            for f in architecture.get("files", [])
        ]
        arch_summary = "\n".join(f"- {path}" for path in arch_files)

        # Per-resource route modules, kept outside the architect's cap since
        # 2026-09-23. The contract below names only `routes.py`, which such a
        # project does not have, and row 3's `main.py` duly imported `routes`.
        # Only emitted when they exist, so every other build's prompt is
        # byte-identical.
        route_contract = ""
        try:
            from agents.architect import _is_route_module
            route_modules = [f.get("path", "") for f in architecture.get("files", [])
                             if str(f.get("path", "")).replace("\\", "/")
                             .startswith("backend/") and _is_route_module(f)]
        except Exception:
            route_modules = []
        if route_modules:
            route_contract = _schema_contract(architecture, file_path,
                                              route_modules) + (
                "- ROUTE MODULES: this project declares its endpoints in "
                + ", ".join(route_modules)
                + ". Each defines its OWN `router = APIRouter()` and the full set "
                "of handlers for its one resource. main.py imports every one of "
                "them and calls app.include_router on each."
                + ("" if any(str(f.get("path", "")).endswith("/routes.py")
                             for f in architecture.get("files", []))
                   else " There is no routes.py — do not import one.")
                + "\n")

        prompt = f"""
Generate the complete Python code for this file.

APP SPEC:
{json.dumps(intent, indent=2)}

FILE TO WRITE:
Path: {file_path}
Purpose: {description}

PROJECT STRUCTURE (all planned files):
{arch_summary}

IMPORT DIRECTION CONTRACT:
- models.py may not import any local project modules.
- services.py may import models.py only; it must not import routes.py, main.py, app.py,
  or sibling feature modules that import services.py.
- routes.py may import services.py and models.py.
- main.py may import routes.py only for the API router.
- Never create circular imports. Never include code for any other file inside this file.
{route_contract}- Do not invent a different domain. If the app is a CSV/PDF report generator, do not
  create weather models, weather routes, or weather services.
- If the user says a UI is optional, choose the planned primary entrypoint and do not
  wire Streamlit and FastAPI together unless both are explicitly required.

ALREADY WRITTEN FILES (import context — use these exact module names):
{context if context else "None yet — this is the first file."}

CORS CONFIGURATION (Phase 19.4 — use these EXACT origins in main.py):
allow_origins = {origins_repr}
Only apply this to main.py. Other files do not need CORS configuration.

Write the complete, working Python code for: {file_path}
"""
        return self.think(prompt)

    # ── Phase 23: pydantic V2 compatibility ───────────────────────────────────

    def _fix_pydantic_compat(self, root: str, written: list[str]) -> None:
        """Rename V1 config keys that V2 silently ignores. Costs no tokens."""
        try:
            from tools.pydantic_compat import fix_pydantic_v1_config
            result = fix_pydantic_v1_config(root, written)
            if result.error:
                logger.warning(f"⚠️  [Phase 23] pydantic compat: {result.error}")
        except Exception as e:
            logger.warning(f"⚠️  [Phase 23] pydantic compat pass failed: {e}")

    # ── Phase 19.1: requirements validation ───────────────────────────────────

    def _validate_requirements(self, root: str, written: list[str]) -> None:
        """
        After all files are generated, ensure requirements.txt has every
        3rd-party package imported by the generated code.
        """
        try:
            from tools.requirements_builder import validate_and_fix_requirements
            result = validate_and_fix_requirements(root, written)
            if result.added:
                logger.info(
                    f"📦 [Phase 19.1] Auto-added to requirements.txt: "
                    + ", ".join(result.added)
                )
            elif result.error:
                logger.warning(f"⚠️  [Phase 19.1] requirements validation error: {result.error}")
            else:
                logger.info("✅ [Phase 19.1] requirements.txt is complete")
            self._register_requirements(result, written)
        except ImportError:
            logger.warning("⚠️  [Phase 19.1] requirements_builder not found — skipping validation")
        except Exception as e:
            logger.warning(f"⚠️  [Phase 19.1] requirements validation failed: {e}")

    @staticmethod
    def _register_requirements(result, written: list[str]) -> None:
        """
        Record requirements.txt as a written file.

        The builder writes it directly to disk rather than through the
        generation loop, so it never reached `written`. Everything downstream
        that asks "was this planned file produced?" reads that list, so a
        complete requirements.txt was still reported as never generated — the
        documenter listed it under "Files in the plan that were never
        generated" and emitted an "Implement requirements.txt" todo on every
        build that had one. Row 2's handoff carried both.

        `written` holds OUTPUT_DIR-relative paths with forward slashes; the
        result carries an absolute one, so convert before appending.
        """
        req_file = getattr(result, "requirements_file", "")
        if not req_file:
            return
        try:
            import config
            req_path = Path(req_file)
            if not req_path.is_file():
                return
            rel = req_path.resolve().relative_to(Path(config.OUTPUT_DIR).resolve())
        except Exception:
            return
        entry = str(rel).replace("\\", "/")
        if entry not in {str(p).replace("\\", "/") for p in written}:
            written.append(entry)


# ── Smoke test ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    from agents.intent_analyzer import IntentAnalyzer
    from agents.planner import Planner
    from agents.architect import Architect

    user_prompt = "Build a weather dashboard that shows temperature, humidity and a 5-day forecast"

    print("Step 1: Analyzing intent...")
    intent = IntentAnalyzer().run(user_prompt)

    print("Step 2: Planning...")
    steps = Planner().run(intent)

    print("Step 3: Architecting...")
    arch = Architect().run(intent, steps)

    print("Step 4: Generating backend code (Phase 19)...")
    written = BackendDeveloper().run(intent, arch)

    print(f"\n=== Backend Generation Complete ===")
    print(f"Files written ({len(written)}):")
    for f in written:
        print(f"  ✅ {f}")
