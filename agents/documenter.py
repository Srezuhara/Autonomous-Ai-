"""
agents/documenter.py — Generates README.md + SETUP.md for generated projects.

Changes in this version
────────────────────────
1. Generates TWO files instead of one:
   - README.md  — project overview, features, API reference (as before)
   - SETUP.md   — detailed, step-by-step setup guide written into the project
                  folder so it ends up INSIDE the downloaded ZIP

2. SETUP.md is built from actual project data:
   - Real env vars extracted from services.py / main.py
   - Real Python packages from requirements.txt
   - Real API endpoints from routes.py
   - Whether a frontend folder exists (decides if Node.js section is added)
   - OS-specific notes (Windows / macOS / Linux)

3. DocResult now also stores setup_path for the downloader to reference.
"""
import logging
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from dataclasses import dataclass, field
from agents.base_agent import BaseAgent
from tools.file_writer import read_file, create_file, list_files
from llm_client import GroqDailyQuotaError
import config

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "documenter.txt"


def app_launch(root: str) -> dict | None:
    """
    How to start a Streamlit or Dash app, or None for every other build (27.6).

    Only for a PURE dashboard (not also a web API): every other build's
    documents stay byte for byte what they were. Never raises.
    """
    try:
        from tools.build_shape import detect_shapes
        project = Path(config.OUTPUT_DIR) / root
        shapes = detect_shapes(project, rel_to=project)
        if shapes.is_web:
            return None
        if shapes.is_streamlit:
            from tools.streamlit_smoke import _ordered
            main = _ordered(shapes.streamlit_scripts)[0]
            return {"kind": "Streamlit", "cmd": f"streamlit run {main}",
                    "url": "http://localhost:8501"}
        if shapes.is_dash:
            return {"kind": "Dash", "cmd": f"python {shapes.dash_entries[0]}",
                    "url": "http://localhost:8050"}
    except Exception:
        pass
    return None


def with_launch_instructions(text: str, root: str) -> str:
    """
    Replace the FastAPI run instructions in a document with the Streamlit or
    Dash command (27.6). The templates hard-code `cd backend; uvicorn
    main:app`, which a Streamlit build's README would otherwise tell the user
    to run. A document for any other build is returned unchanged.
    """
    launch = app_launch(root)
    if launch is None:
        return text
    cmd, url, kind = launch["cmd"], launch["url"], launch["kind"]
    swaps = (
        # BUILD_REPORT.md
        ("**2. Start the backend**\n\n```bash\ncd backend\n"
         "uvicorn main:app --reload --port 8000\n```\n\n"
         "Then open **http://localhost:8000/docs**.\n\n"
         "> If this project ships a `frontend/` folder, check whether the backend mounts\n"
         "> it. When it does not, `/` returns 404 and you serve that folder yourself:\n"
         "> `cd frontend && python -m http.server 3000`.",
         f"**2. Start the app**\n\n```bash\n{cmd}\n```\n\n"
         f"Then open **{url}** ({kind} prints the address when it starts)."),
        # SESSION_CONTEXT.md
        ("**4. Run the backend**\n\n```bash\ncd backend\n"
         "uvicorn main:app --reload --host 0.0.0.0 --port 8000\n```\n\n"
         "Then open **http://localhost:8000/docs**.",
         f"**4. Run the app**\n\n```bash\n{cmd}\n```\n\nThen open **{url}**."),
        # The SETUP.md prompt the documenter sends the model.
        ("  e. Start the server: `uvicorn main:app --reload --host 0.0.0.0 --port 8000`\n"
         "  f. Verify: `curl http://localhost:8000/health` or visit http://localhost:8000/docs",
         f"  e. Start the app: `{cmd}` (this is a {kind} app: there is no API\n"
         f"     server, no uvicorn and no /docs page)\n"
         f"  f. Verify: open {url} in a browser"),
        # The fallback SETUP.md.
        ("### d) Start the backend server\n\n```bash\n# Run from the backend/ directory\n"
         "cd backend\nuvicorn main:app --reload --host 0.0.0.0 --port 8000\n```\n\n"
         "### e) Verify it's running\n\nVisit **http://localhost:8000/docs** in your "
         "browser — you should see the interactive API docs.\n\n```bash\n"
         "# Or test via curl\ncurl http://localhost:8000/health\n```",
         f"### d) Start the app\n\n```bash\n{cmd}\n```\n\n"
         f"### e) Verify it's running\n\nOpen **{url}** in your browser."),
    )
    for old, new in swaps:
        text = text.replace(old, new)
    return text


@dataclass
class DocResult:
    app_name:    str
    readme_path: str = ""
    setup_path:  str = ""
    sections:    list = field(default_factory=list)
    error:       str = ""

    def __str__(self):
        if self.error:
            return f"❌ {self.app_name} — {self.error}"
        files = " + ".join(p for p in [self.readme_path, self.setup_path] if p)
        return f"✅ {self.app_name} — wrote {files} ({len(self.sections)} sections)"


class Documenter(BaseAgent):
    def __init__(self):
        system_prompt = PROMPT_FILE.read_text(encoding="utf-8")
        super().__init__("Documenter", system_prompt)

    def run(
        self,
        intent:         dict,
        architecture:   dict,
        backend_files:  list[str],
        review_results: list = None,
    ) -> DocResult:
        app_name = intent.get("app_name", "project")
        root     = architecture.get("root_folder", app_name)
        logger.info(f"📝 Generating documentation for: {app_name}")

        context = self._gather_context(root, backend_files)

        review_summary = ""
        if review_results:
            scores = [r.score for r in review_results if r.score]
            avg    = sum(scores) / len(scores) if scores else 0
            review_summary = f"\nCode quality avg score: {avg:.1f}/10"

        # ── README.md ──────────────────────────────────────────────────────────
        readme_path  = ""
        setup_path   = ""
        sections     = []
        error        = ""

        try:
            prompt = f"""Generate a README.md for this project.

APP SPEC:
{json.dumps(intent, indent=2)}

PROJECT FILES:
{context}
{review_summary}

Generate the complete README.md following the format in your instructions.
Use the actual endpoint paths, env vars, and file names from the project files above."""

            readme_content = self.think(prompt)
            if readme_content:
                readme_path = f"{root}/README.md"
                create_file(readme_path, readme_content)
                sections = [
                    line.strip() for line in readme_content.splitlines()
                    if line.startswith("## ") or line.startswith("# ")
                ]
                logger.info(f"  📄 README.md written ({len(sections)} sections)")
            else:
                error = "LLM returned empty README"

        # Phase 21 fix: quota death during README generation used to be recorded
        # as a DocResult error nobody inspected, so the build was marked a clean
        # `done` while shipping no README. Propagate instead — the pipeline's
        # finalisation already wraps this call and writes SESSION_CONTEXT.md.
        except GroqDailyQuotaError:
            logger.error("LLM daily quota exhausted during README generation.")
            raise
        except Exception as e:
            error = str(e)
            logger.error(f"README generation failed: {e}")

        # ── SETUP.md ───────────────────────────────────────────────────────────
        try:
            setup_content = self._generate_setup(root, intent, backend_files, architecture)
            setup_path = f"{root}/SETUP.md"
            create_file(setup_path, setup_content)
            logger.info(f"  📄 SETUP.md written")
        except Exception as e:
            logger.warning(f"SETUP.md generation failed (non-fatal): {e}")
            setup_path = ""

        result = DocResult(
            app_name=app_name,
            readme_path=readme_path,
            setup_path=setup_path,
            sections=sections,
            error=error,
        )
        logger.info(str(result))
        return result

    # ── Phase 21: SESSION_CONTEXT.md / BUILD_CONTEXT.md handoff generator ──────

    def generate_session_context(
        self,
        intent:           dict,
        architecture:     dict,
        backend_files:    list[str],
        frontend_files:   list[str]   = None,
        completed_steps:  list[str]   = None,
        pending_steps:    list[str]   = None,
        reason:           str         = "quota_exhausted",
        quota_snapshot:   dict        = None,
        remediation:      Any         = None,
        progress_percent: float       = 0.0,
        debug_results:    list        = None,
        review_results:   list        = None,
        test_results:     list        = None,
        error_detail:     str         = "",
        verification_outcomes: list = None,
    ) -> str:
        """
        Write SESSION_CONTEXT.md (+ BUILD_CONTEXT.md alias) into the project root.

        Called when a build is interrupted by quota exhaustion or completes with
        unresolved remediation issues. The document tells a developer exactly what
        exists, what is missing, and what to do next.

        CRITICAL: this method must never make an LLM call on its primary path —
        the main trigger is quota exhaustion, so the entire document is built
        from local file inspection and the pipeline's own result objects.

        Returns the written path (e.g. "my_app/SESSION_CONTEXT.md"), or "" if the
        write failed. Never raises — a failure here must not sink the build.
        """
        app_name = intent.get("app_name", "project")
        root     = architecture.get("root_folder", app_name)

        backend_files   = backend_files   or []
        frontend_files  = frontend_files  or []
        completed_steps = completed_steps or []
        pending_steps   = pending_steps   or []

        try:
            content = self._build_session_context(
                app_name         = app_name,
                root             = root,
                intent           = intent,
                architecture     = architecture,
                backend_files    = backend_files,
                frontend_files   = frontend_files,
                completed_steps  = completed_steps,
                pending_steps    = pending_steps,
                reason           = reason,
                quota_snapshot   = quota_snapshot or {},
                remediation      = remediation,
                progress_percent = progress_percent,
                debug_results    = debug_results  or [],
                review_results   = review_results or [],
                test_results     = test_results   or [],
                error_detail     = error_detail,
                verification_outcomes = verification_outcomes or [],
            )
            content = with_launch_instructions(content, root)
        except Exception as e:
            logger.error(f"SESSION_CONTEXT.md build failed: {e}", exc_info=True)
            return ""

        written = ""
        # The plan document names both filenames; BUILD_CONTEXT.md is an alias so
        # either name a developer looks for is present in the ZIP.
        for filename in ("SESSION_CONTEXT.md", "BUILD_CONTEXT.md"):
            path = f"{root}/{filename}"
            try:
                create_file(path, content)
                written = written or path
                logger.info(f"  📄 {filename} written ({len(content)} chars)")
            except Exception as e:
                logger.warning(f"Could not write {filename}: {e}")

        return written

    # ── A clean build owes the reader a report too ────────────────────────────

    def generate_build_report(
        self,
        intent:                dict,
        architecture:          dict,
        backend_files:         list,
        frontend_files:        list = None,
        verification_outcomes: list = None,
        remediation:           Any  = None,
    ) -> str:
        """
        Write BUILD_REPORT.md for a build that finished CLEAN (`done`).

        SESSION_CONTEXT.md exists for builds that admit they are degraded, and
        every word of it is framed that way — "this build did not finish
        cleanly", "Stopped because", "How to Finish This Build". A `done` build
        used to get no document at all, which left the honesty machinery
        inverted: the builds that FAILED explained themselves, and the build
        that passed every check while serving a 500 said nothing.

        `3aea19e3` is the case this exists for. Status `done`, 11/11 routes,
        every check verified — and by hand, `POST /bookmarks/` returned 500
        whenever the optional `tags` field was supplied, the frontend was not
        served at all, and 4 of its 9 shipped tests failed. None of that reached
        the user, because a clean build shipped only README.md and SETUP.md.

        This is deliberately NOT SESSION_CONTEXT.md: telling someone their
        working build "did not finish cleanly" would be a new lie in the other
        direction. It answers a different question — what was checked, what was
        NOT, and what is worth a look by hand.

        Never raises; never makes an LLM call.
        """
        app_name = intent.get("app_name", "project")
        root     = architecture.get("root_folder", app_name)
        try:
            content = self._build_build_report(
                app_name              = app_name,
                root                  = root,
                intent                = intent,
                backend_files         = backend_files or [],
                frontend_files        = frontend_files or [],
                verification_outcomes = verification_outcomes or [],
                remediation           = remediation,
            )
            content = with_launch_instructions(content, root)
        except Exception as e:
            logger.error(f"BUILD_REPORT.md build failed: {e}", exc_info=True)
            return ""

        path = f"{root}/BUILD_REPORT.md"
        try:
            create_file(path, content)
            logger.info(f"  📄 BUILD_REPORT.md written ({len(content)} chars)")
            return path
        except Exception as e:
            logger.warning(f"Could not write BUILD_REPORT.md: {e}")
            return ""

    def _build_build_report(
        self,
        app_name:              str,
        root:                  str,
        intent:                dict,
        backend_files:         list,
        frontend_files:        list,
        verification_outcomes: list,
        remediation:           Any,
    ) -> str:
        """Pure string building for BUILD_REPORT.md. No LLM, never raises."""
        stamp     = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        endpoints = self._extract_endpoints(root, backend_files)
        packages  = self._extract_requirements(root)
        has_tests = self._has_tests(root)
        tree      = self._build_file_tree(root)

        # Only checks that EXECUTED the artifact go under "verified".
        # not_applicable and not_run are reported separately and deliberately:
        # a check that did not look at something is not evidence that the
        # something works, and collapsing the two is how a hole reads as a pass.
        checked, not_checked = [], []
        for o in (verification_outcomes or []):
            try:
                status = (o.get("status") or "").lower()
                name   = o.get("check")
                detail = (o.get("detail") or "").strip()
                if status == "verified" and detail:
                    checked.append(f"- **`{name}`** — {detail}")
                elif status in ("not_applicable", "not_run"):
                    why = "did not apply" if status == "not_applicable" else "DID NOT RUN"
                    not_checked.append(f"- **`{name}`** — {why}: {detail}")
            except Exception:
                continue

        checked_block = "\n".join(checked) if checked else (
            "_No check reported executing this build. Treat everything below "
            "as unverified._")
        not_checked_block = "\n".join(not_checked) if not_checked else (
            "_Every check had something to say about this build._")

        manual = []
        if remediation is not None:
            try:
                manual = self._drop_stale_issues(
                    getattr(remediation, "manual_checks", []) or [], root)
            except Exception:
                manual = []
        manual_block = (
            "\n".join(f"- [ ] {m}" for m in manual) if manual else
            "_Nothing was routed to manual testing._")

        test_line = ("```bash\npytest tests/ -v\n```" if has_tests
                     else "_No test suite was generated._")
        endpoint_block = (f"```\n{endpoints}\n```" if endpoints
                          else "_No HTTP endpoints detected._")
        packages_block = (f"```\n{packages.strip()}\n```" if packages
                          else "_No requirements.txt found._")

        return f"""# ✅ Build Report — {app_name}

> This build completed and passed its automated checks. That is not the same as
> "finished". This document says what was checked, what was **not**, and what is
> worth a few minutes of your own time before you trust it.

| | |
|---|---|
| **Project** | {app_name} |
| **Type** | {intent.get('app_type', '—')} |
| **Files** | {len(backend_files)} backend, {len(frontend_files)} frontend |
| **Generated** | {stamp} |

---

## ✅ What was verified

These checks executed this build and passed.

{checked_block}

---

## ⚪ What was NOT checked

This is not a defect list. These checks had nothing to say — which is not the
same as a pass. Anything here is unverified, and yours to confirm.

{not_checked_block}

---

## 🧑‍🔬 Worth checking by hand

{manual_block}

---

## ⚠️ Known limits of these checks

Read this before treating a green report as a guarantee. These are **structural
gaps in the checker**, not findings about your code:

- **Endpoints are probed with invented values.** Each route is sent twice —
  once with only its required fields, once with every optional field and query
  parameter filled in — but the values are synthesised from the declared types,
  never real data. A bug that needs a *particular* value (an id that exists, a
  string in a specific format) is still invisible, and lists are sent with a
  single element, so is a bug that needs two. An optional whose type cannot be
  synthesised is skipped silently.
- **A command-line tool that exits 0 is assumed to have worked.** Nothing
  checks that it changed anything, so a run that silently does nothing looks
  identical to a successful one. Run it once on throwaway files and confirm
  the result yourself.
- **Frontend JavaScript is never executed.** Pages are served and assets are
  fetched, but no script runs. A broken `app.js` looks identical to a working one
  here.
- **A passing check means "it did not error", not "it did what you asked."**
  Nothing compares the delivered behaviour against your original prompt.
- **The generated test suite is not a reliable signal** and does not decide this
  report either way. Run it, but read its failures before believing them.

---

## 📁 Project structure

```
{tree}
```

---

## 🚀 Running it

**1. Install**

{packages_block}

```bash
python -m venv venv
# Windows: venv\\Scripts\\Activate.ps1    macOS/Linux: source venv/bin/activate
pip install -r requirements.txt
```

**2. Start the backend**

```bash
cd backend
uvicorn main:app --reload --port 8000
```

Then open **http://localhost:8000/docs**.

> If this project ships a `frontend/` folder, check whether the backend mounts
> it. When it does not, `/` returns 404 and you serve that folder yourself:
> `cd frontend && python -m http.server 3000`.

**3. Endpoints detected**

{endpoint_block}

**4. Tests**

{test_line}

---

*Generated by AI App Builder · build report · {stamp}*
"""


    def _build_session_context(
        self,
        app_name:         str,
        root:             str,
        intent:           dict,
        architecture:     dict,
        backend_files:    list[str],
        frontend_files:   list[str],
        completed_steps:  list[str],
        pending_steps:    list[str],
        reason:           str,
        quota_snapshot:   dict,
        remediation:      Any,
        progress_percent: float,
        debug_results:    list,
        review_results:   list,
        test_results:     list,
        error_detail:     str,
        verification_outcomes: list = None,
    ) -> str:
        """Assemble the markdown body. Pure string building — no LLM, no raising."""
        all_files = list(backend_files) + list(frontend_files)
        loc       = self._count_lines(all_files)
        tree      = self._build_file_tree(root)
        env_vars  = self._extract_env_vars(root, backend_files)
        packages  = self._extract_requirements(root)
        endpoints = self._extract_endpoints(root, backend_files)
        has_tests = self._has_tests(root)
        stamp     = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        reason_title, reason_body = self._explain_reason(
            reason, quota_snapshot, error_detail
        )

        # ── 📊 Progress ───────────────────────────────────────────────────────
        step_lines = [f"- [x] {s}" for s in completed_steps]
        step_lines += [f"- [ ] {s}" for s in pending_steps]
        steps_block = "\n".join(step_lines) or "_No step information recorded._"

        quota_block = self._format_quota_block(quota_snapshot)

        # ── 📁 Artifact inventory ─────────────────────────────────────────────
        health_rows = self._file_health_rows(
            all_files, debug_results, review_results, test_results
        )
        missing = self._missing_files(architecture, all_files, root)
        missing_block = (
            "\n".join(f"- `{p}` — {d}" for p, d in missing)
            if missing else
            "_Every file in the architecture was generated._"
        )

        # ── 🛠️ Remaining work ─────────────────────────────────────────────────
        todos: list[str] = []
        unresolved: list[str] = []
        if remediation is not None:
            unresolved = self._drop_stale_issues(
                getattr(remediation, "unresolved", []) or [], root
            )
            for item in unresolved:
                todos.append(f"- [ ] {item}")
        # Every check that EXECUTED or read the artifact and failed. Row 3
        # (7f65f1b2, 2026-09-24) stopped on quota four minutes after
        # verification found writes answering `no such table`, and this list
        # said "No outstanding issues were recorded": the outcomes were passed
        # in and only the passing ones were rendered. Manual-only checks
        # (the shipped test suite, feature_coverage) go under "Worth checking
        # by hand" instead: they never decide whether the build is done.
        try:
            from agents.pipeline import Pipeline
            manual_only = set(Pipeline._MANUAL_WHEN_WORKING)
        except Exception:
            manual_only = {"generated_tests", "feature_coverage"}
        seen_findings: set = set(unresolved)
        verification_manual: list[str] = []
        deciding_failed = False
        for outcome in (verification_outcomes or []):
            try:
                status = (outcome.get("status") or "").lower()
                check = outcome.get("check") or "check"
                if status not in ("failed", "not_run"):
                    continue
                findings = [str(f).strip() for f in (outcome.get("findings") or [])
                            if str(f).strip()]
                if status == "not_run":
                    findings = [f"could not be checked automatically: "
                                f"{(outcome.get('detail') or '').strip()}"]
                elif not findings:
                    findings = [(outcome.get("detail") or "failed").strip()]
                target = verification_manual if check in manual_only else todos
                if target is todos and status == "failed":
                    deciding_failed = True
                for f in findings[:6]:
                    if f in seen_findings:
                        continue
                    seen_findings.add(f)
                    target.append(f"- [ ] **`{check}`** — {f}")
            except Exception:
                continue
        for path, desc in missing:
            todos.append(f"- [ ] Implement `{path}` — {desc}")
        if not has_tests and backend_files:
            todos.append("- [ ] Add a pytest suite under `tests/` — none was generated")
        todos_block = "\n".join(todos) or "_No outstanding issues were recorded._"

        # ── What already works ──────────────────────────────────────
        # A handoff that lists only defects cannot tell the reader whether the
        # thing runs at all. Row 2 shipped with all five CRUD endpoints serving
        # correctly and a document that mentioned none of it, so the only
        # readable conclusion was "broken". These lines come from the checks
        # that ACTUALLY EXECUTED the artifact and passed, so this is a record
        # of what was observed, never a claim about code that merely parses.
        # not_applicable and not_run are both excluded: a check that did not
        # look at something is not evidence that the something works.
        works: list[str] = []
        for outcome in (verification_outcomes or []):
            try:
                if (outcome.get("status") or "").lower() != "verified":
                    continue
                detail = (outcome.get("detail") or "").strip()
                if detail:
                    works.append(f"- **`{outcome.get('check')}`** — {detail}")
            except Exception:
                continue
        works_block = (
            "These were checked against the running artifact and passed. Use "
            "them as your starting point — they are the parts you can build "
            "on right now.\n\n" + "\n".join(works)
            if works else ""
        )
        works_section = (
            f"\n---\n\n## ✅ What Already Works\n\n{works_block}\n"
            if works_block else ""
        )


        # ── 🧑\u200d🔬 Worth checking by hand ──────────────────────────────────
        # Real findings that are NOT defects in the delivered application: the
        # artifact was executed and works, but something it ships could not be
        # verified automatically. A generated test suite that does not run is
        # the case this exists for. Listing it under "Remaining work" would say
        # the build is broken when it demonstrably is not; leaving it out
        # entirely would hide something the user should know before trusting
        # `pytest` in this project.
        manual_items = []
        if remediation is not None:
            manual_items = self._drop_stale_issues(
                getattr(remediation, "manual_checks", []) or [], root
            )
        manual_items = list(manual_items) + [
            i[len("- [ ] "):] for i in verification_manual
            if i[len("- [ ] "):] not in manual_items]
        if manual_items:
            # The preamble has to match what actually happened. It used to claim
            # "executed and verified" unconditionally, so an `unusable` build
            # whose every endpoint returned 500 shipped a document asserting the
            # app ran — two inches below a Remaining Work list saying it did not.
            # `unresolved` is the pipeline's own signal that the artifact carries
            # defects it could not repair. Missing tests are deliberately NOT
            # part of this condition: a build can be verified working and still
            # ship no suite, and that must not read as "the app is broken".
            if unresolved or deciding_failed:
                manual_preamble = (
                    "**The application has unresolved issues — see Remaining "
                    "Work above, and start there.** The items below are "
                    "separate: things the automated checks could not confirm "
                    "either way, and which are worth a few minutes by hand "
                    "once the app runs."
                )
            else:
                manual_preamble = (
                    "The application itself was executed and verified — "
                    "these are things the automated checks could not confirm "
                    "for you, and which are worth a few minutes by hand."
                )
            manual_block = (
                manual_preamble + "\n\n"
                + "\n".join(f"- [ ] {item}" for item in manual_items)
            )
        else:
            manual_block = ""

        manual_section = (
            f"\n## 🧑\u200d🔬 Worth Checking By Hand\n\n{manual_block}\n"
            if manual_block else ""
        )

        remediation_block = self._format_remediation_block(remediation)

        env_template = (
            f"```env\n{env_vars.strip()}\n```"
            if env_vars else
            "_No environment variables were detected in the generated code._"
        )
        endpoint_block = (
            f"```\n{endpoints}\n```"
            if endpoints else
            "_No route decorators were found in the backend files._"
        )
        packages_block = (
            f"```\n{packages.strip()}\n```"
            if packages else
            "_No requirements.txt found — install FastAPI and Uvicorn manually._"
        )

        return f"""# 🧩 Session Context — {app_name}

> **This build did not finish cleanly.** Everything generated so far is intact and
> included in this folder. This document tells you exactly where the build stopped
> and what to do next.

| | |
|---|---|
| **Project** | {app_name} |
| **Type** | {intent.get('app_type', '—')} |
| **Complexity** | {intent.get('complexity', '—')} |
| **Stopped because** | {reason_title} |
| **Progress** | **{progress_percent:.0f}% complete** |
| **Files generated** | {len(all_files)} ({len(backend_files)} backend, {len(frontend_files)} frontend) |
| **Lines of code** | ~{loc:,} |
| **Generated at** | {stamp} |

---

## 📊 Progress

{reason_body}

### Pipeline steps

{steps_block}

{quota_block}

---

## 📁 Artifact Inventory

### Project tree

```
{tree}
```

### File health

{health_rows}

### Files in the plan that were never generated

{missing_block}

{works_section}
---

## 🛠️ Remaining Work

{todos_block}
{manual_section}
{remediation_block}

---

## 🚀 How to Finish This Build

### Option A — Resume the automated build (recommended)

{self._resume_instructions(reason, quota_snapshot)}

The builder is idempotent per build: re-running the same prompt produces a fresh
project folder, so nothing in this folder is overwritten.

### Option B — Finish it by hand

**1. Set up the environment**

```bash
# Windows (PowerShell)
python -m venv venv
.\\venv\\Scripts\\Activate.ps1

# macOS / Linux
python3 -m venv venv
source venv/bin/activate
```

**2. Install dependencies**

{packages_block}

```bash
pip install -r requirements.txt
```

**3. Configure environment variables**

{env_template}

**4. Run the backend**

```bash
cd backend
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

Then open **http://localhost:8000/docs**.

**5. Endpoints detected so far**

{endpoint_block}

**6. Run the tests**

```bash
{"pytest tests/ -v" if has_tests else "# No test suite was generated — see Remaining Work above."}
```

**7. Work through the Remaining Work checklist above**, starting with any file
listed as `import failed` in the File health table — a broken import blocks
everything downstream of it.

---

*Generated by AI App Builder · Phase 21 session handoff · {stamp}*
"""

    # ── Session-context helpers ───────────────────────────────────────────────

    def _explain_reason(
        self, reason: str, quota_snapshot: dict, error_detail: str
    ) -> tuple[str, str]:
        """Return (short title, markdown paragraph) explaining why the build stopped."""
        detail = f"\n\n> Details: `{error_detail}`" if error_detail else ""

        if reason == "quota_exhausted":
            model = quota_snapshot.get("heavy_model") or "the configured model"
            return (
                "🔑 LLM daily quota exhausted",
                "The build stopped because every available Groq API key hit its daily "
                f"quota (model `{model}`). This is an organization-level limit, so "
                "rotating keys does not help — the quota has to reset, or new keys have "
                "to be added. **No work was lost**: every file generated before the "
                "limit was hit is in this folder." + detail,
            )
        if reason == "remediation_incomplete":
            return (
                "🛠️ Automatic repair could not fix everything",
                "The build completed all nine pipeline steps, but verification found "
                "issues the automatic repair passes could not resolve. The code is "
                "packaged and downloadable — the checklist below lists exactly what "
                "still needs attention." + detail,
            )
        if reason == "step_failed":
            return (
                "💥 A pipeline step failed",
                "A build step failed outright, but usable code had already been "
                "generated, so the build was packaged instead of discarded." + detail,
            )
        return (
            "⚠️ Build ended early",
            "The build ended before completing normally. Everything generated so far "
            "is preserved in this folder." + detail,
        )

    def _resume_instructions(self, reason: str, quota_snapshot: dict) -> str:
        if reason == "quota_exhausted":
            # Measured 2026-08-28: Groq's daily budget is a leaky bucket, not a
            # calendar day. Its own 429 says "try again in 47.52s" for a 110-token
            # shortfall, which is exactly 110 / (200000/86400). Telling a user to
            # come back after midnight sent them away for a day when the wait was
            # a few hours.
            hint = quota_snapshot.get("reset_hint") or (
                "Groq's free-tier budget refills continuously at about 8,333 "
                "tokens per hour per model — there is no daily reset to wait for."
            )
            if quota_snapshot.get("key_scope") == "user":
                # Phase 29: a build on the user's OWN key. They cannot edit this
                # server's .env or call an admin endpoint, which was all the
                # operator text below offers.
                return (
                    f"{hint}\n\n"
                    "Once your key has budget again, submit the **same prompt** "
                    "from the dashboard to rebuild it with full quota. If Groq "
                    "refused your key, add a working one in **Account** first."
                )
            return (
                f"{hint}\n\n"
                "Once quota is available again, either:\n\n"
                "- add fresh `GROQ_API_KEY` values to `.env`, restart the server, and "
                "call `POST /admin/reset-keys`; **or**\n"
                "- wait for the daily reset,\n\n"
                "then submit the **same prompt** again from the dashboard (or "
                "`POST /projects`) to rebuild from scratch with full quota."
            )
        return (
            "Submit the same prompt again from the dashboard (or `POST /projects`). "
            "The builder will regenerate the project into a fresh folder; use the "
            "checklist above to confirm the new run resolved these issues."
        )

    def _format_quota_block(self, snapshot: dict) -> str:
        if not snapshot:
            return ""
        # Quotas are per key AND per model, so a key can be spent on one model
        # and fine on the other. This table used to report that as
        # "Keys still usable | 8" beside "Keys exhausted (any model) | 8" —
        # both true, and unreadable. Every row now names its model.
        heavy = snapshot.get("heavy_model", "—")
        fast = snapshot.get("fast_model", "—")
        lines = [
            "### 🔑 API key status at the time of the interruption",
            "",
            "Groq counts quota **per key and per model**, so a key spent on "
            "one model is still usable on the other.",
            "",
            "| Metric | Value |",
            "|--------|-------|",
            f"| Total keys | {snapshot.get('total_keys', '—')} |",
            f"| Keys with at least one model left | {snapshot.get('available_keys', '—')} |",
            f"| Keys with no model left | {snapshot.get('fully_exhausted', '—')} |",
            f"| Keys spent on `{heavy}` | {snapshot.get('exhausted_heavy', '—')} |",
            f"| Keys spent on `{fast}` | {snapshot.get('exhausted_fast', '—')} |",
            f"| Heavy model (`{heavy}`) | "
            f"{'no keys left' if snapshot.get('heavy_exhausted') else 'available'} |",
            f"| Fast model (`{fast}`) | "
            f"{'no keys left' if snapshot.get('fast_exhausted') else 'available'} |",
        ]
        lines += self._format_daily_usage_rows(snapshot.get("daily_usage") or {})
        if snapshot.get("reset_hint"):
            lines += ["", f"> {snapshot['reset_hint']}"]
        return "\n".join(lines)

    def _format_daily_usage_rows(self, daily: dict) -> list:
        """
        The daily token budget, which is what actually ran out.

        Key counts say nothing about it: all keys share one per-model daily
        pool, so "8 keys available" and "no budget left" are true at once.
        """
        models = daily.get("models") or {}
        if not models:
            return []
        per_hour = 0
        for rec in models.values():
            per_hour = rec.get("refill_tokens_per_hour") or 0
            if per_hour:
                break
        refill = f", refilling ~{per_hour:,} tokens/hour" if per_hour else ""
        rows = [
            "",
            f"**Daily token budget** (per model{refill}):",
            "",
            "| Model | Used | Limit | Left | Full again in |",
            "|-------|------|-------|------|---------------|",
        ]
        for model, rec in sorted(models.items()):
            resets = rec.get("window_resets_in_seconds")
            if resets is None:
                when = "—"
            elif resets >= 3600:
                when = f"{int(resets) // 3600}h {(int(resets) % 3600) // 60}m"
            else:
                when = f"{int(resets) // 60} min"
            estimated = " *(part estimated)*" if rec.get("seeded_tokens") else ""
            rows.append(
                f"| `{model}` | {rec.get('tokens_used', 0):,}"
                f" ({rec.get('percent_used', 0)}%){estimated}"
                f" | {rec.get('limit', 0):,} | {rec.get('tokens_remaining', 0):,}"
                f" | {when} |"
            )
        return rows

    def _format_remediation_block(self, remediation: Any) -> str:
        if remediation is None or not getattr(remediation, "ran", False):
            return ""
        repaired = getattr(remediation, "repaired_files", []) or []
        lines = [
            "### 🔧 What the automatic repair already tried",
            "",
            f"- Repair passes run: **{getattr(remediation, 'passes', 0)}**",
            f"- LLM-backed repair: **{'yes' if getattr(remediation, 'llm_used', False) else 'no (quota unavailable — structural repairs only)'}**",
        ]
        if repaired:
            lines.append(f"- Files repaired: {', '.join(f'`{p}`' for p in repaired[:10])}")
        return "\n".join(lines)

    def _count_lines(self, file_paths: list[str]) -> int:
        total = 0
        for fp in file_paths:
            try:
                total += len(read_file(fp).splitlines())
            except Exception:
                pass
        return total

    def _file_health_rows(
        self,
        all_files:      list[str],
        debug_results:  list,
        review_results: list,
        test_results:   list,
    ) -> str:
        """Markdown table of per-file debug / review / test status."""
        if not all_files:
            return "_No files were generated._"

        def _index(results: list) -> dict:
            out = {}
            for r in results or []:
                fp = getattr(r, "file_path", None) or (
                    r.get("file_path") if isinstance(r, dict) else None
                )
                if fp:
                    out[str(fp).replace("\\", "/")] = r
            return out

        dbg, rev, tst = _index(debug_results), _index(review_results), _index(test_results)

        rows = [
            "| File | Imports | Review | Tests |",
            "|------|---------|--------|-------|",
        ]
        for fp in all_files:
            key = str(fp).replace("\\", "/")

            d = dbg.get(key)
            debug_cell = "—" if d is None else (
                "✅ ok" if getattr(d, "success", False) else "❌ import failed"
            )

            r = rev.get(key)
            score = getattr(r, "score", None) if r is not None else None
            review_cell = f"{score}/10" if score else "—"

            t = tst.get(key)
            if t is None:
                test_cell = "—"
            elif getattr(t, "skipped", False):
                test_cell = f"skipped ({getattr(t, 'skip_reason', 'no reason')})"
            else:
                test_cell = f"{getattr(t, 'passed', 0)}/{getattr(t, 'tests_generated', 0)} passing"

            rows.append(f"| `{key}` | {debug_cell} | {review_cell} | {test_cell} |")
        return "\n".join(rows)

    def _missing_files(
        self, architecture: dict, all_files: list[str], root: str
    ) -> list[tuple[str, str]]:
        """Architecture files that were planned but never written to disk.

        The disk is the authority, not `all_files`. Several files are written
        outside the generation loop and so never enter that list — README.md
        and SETUP.md by this agent, requirements.txt by requirements_builder —
        and every one of them was being reported as never generated, with an
        "Implement `README.md`" todo raised against a finished 46-line file.
        """
        try:
            import config
            base = Path(config.OUTPUT_DIR)
        except Exception:
            base = None

        written = {str(f).replace("\\", "/") for f in all_files}
        missing = []
        for spec in architecture.get("files", []) or []:
            path = spec.get("path")
            if not path:
                continue
            full = f"{root}/{path}".replace("\\", "/")
            if full in written:
                continue
            if base is not None and (base / root / path).is_file():
                continue
            missing.append((path, spec.get("description", "no description")))
        return missing

    _PLACEHOLDER_ITEM = "still contain the scaffold placeholder"
    _PLACEHOLDER_MARKER = "will be generated by the code generation agents"

    def _drop_stale_issues(self, items: list, root: str) -> list:
        """Drop remediation issues that the disk no longer supports.

        The placeholder audit runs at verification time, which is BEFORE the
        documenter writes README.md. Row 3 was degraded to done_with_context
        over a README that this agent had already filled in by the time the
        message was composed — the audit's verdict outlived the condition.
        """
        try:
            import config
            project = Path(config.OUTPUT_DIR) / root
        except Exception:
            return list(items)

        kept = []
        for item in items:
            text = str(item)
            if self._PLACEHOLDER_ITEM not in text:
                kept.append(item)
                continue
            named = [n.strip() for n in text.rsplit(":", 1)[-1].split(",") if n.strip()]
            still = []
            for rel in named:
                target = project / rel
                try:
                    if target.is_file() and self._PLACEHOLDER_MARKER in target.read_text(
                        encoding="utf-8", errors="ignore"
                    ):
                        still.append(rel)
                except Exception:
                    still.append(rel)          # unreadable: do not silently clear it
            if not still:
                logger.info(
                    f"  ✅ Placeholder issue cleared before reporting: {', '.join(named)}"
                )
                continue
            kept.append(
                f"{len(still)} planned file(s) were never filled in and still "
                f"contain the scaffold placeholder: {', '.join(still)}"
                if len(still) != len(named) else item
            )
        return kept

    # ── SETUP.md builder ───────────────────────────────────────────────────────

    def _generate_setup(
        self,
        root:          str,
        intent:        dict,
        backend_files: list[str],
        architecture:  dict,
    ) -> str:
        """
        Build a detailed SETUP.md by inspecting actual project files.
        Falls back to a templated version if the LLM call fails.
        """
        app_name    = intent.get("app_name", "project")
        description = intent.get("description", "")
        features    = intent.get("features", [])

        # Inspect actual project structure
        env_vars       = self._extract_env_vars(root, backend_files)
        py_packages    = self._extract_requirements(root)
        endpoints      = self._extract_endpoints(root, backend_files)
        has_frontend   = self._has_frontend(root, architecture)
        has_tests      = self._has_tests(root)
        project_tree   = self._build_file_tree(root)

        # Ask LLM to write the SETUP.md using real data as context
        prompt = f"""Write a detailed SETUP.md for a developer who just downloaded this project as a ZIP.

PROJECT: {app_name}
DESCRIPTION: {description}
FEATURES: {', '.join(features) if features else 'See README'}

ACTUAL DATA EXTRACTED FROM PROJECT FILES:
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Python packages (from requirements.txt):
{py_packages or '  fastapi, uvicorn, python-dotenv (inferred)'}

Environment variables (from source code):
{env_vars or '  No env vars detected'}

API endpoints (from routes.py):
{endpoints or '  See README for endpoint list'}

Has frontend directory: {has_frontend}
Has test suite: {has_tests}

Project file tree:
{project_tree}
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Write SETUP.md with these sections IN ORDER:

# Setup Guide — {app_name}

## Prerequisites
List exact version requirements (Python 3.10+, Node.js 18+ if frontend exists, pip, git).

## 1. Extract the ZIP
Show the unzip command and what the resulting folder looks like.

## 2. Backend Setup
Step-by-step with REAL package names from the requirements list above.
Include:
  a. Create virtual environment (show both Windows and macOS/Linux commands)
  b. Activate it (both OS variants)
  c. Install dependencies: `pip install -r requirements.txt`
  d. Create .env file with REAL env var names from above (show a template)
  e. Start the server: `uvicorn main:app --reload --host 0.0.0.0 --port 8000`
  f. Verify: `curl http://localhost:8000/health` or visit http://localhost:8000/docs

## 3. Frontend Setup  (ONLY include this section if has_frontend is True)
  a. `cd frontend`
  b. `npm install`
  c. `npm run dev`
  d. Visit http://localhost:5173

## 4. API Reference
Small table of REAL endpoints from above. Columns: Method | Path | What it does.

## 5. Running Tests  (ONLY include this section if has_tests is True)
  `cd tests && pytest -v`

## 6. Troubleshooting
5-6 most common errors with exact fix commands:
  - ModuleNotFoundError → pip install command
  - Port already in use → how to kill or change port
  - CORS errors → where to change origins in main.py
  - Missing .env → which vars are required
  - npm install fails → delete node_modules and retry

## 7. Project Structure
Paste the file tree from above with one-line comment per important file.

Rules:
- Use ONLY the real data provided above (real package names, real env vars, real endpoints)
- Show BOTH Windows and Unix commands wherever they differ
- Every code block must have a language tag (bash, python, env, etc.)
- Be specific — no "replace with your value" without saying WHICH value
- Return ONLY the markdown. No explanation outside the document."""

        # 27.6: a Streamlit or Dash build must not be told to start uvicorn.
        prompt = with_launch_instructions(prompt, root)
        try:
            content = self.think(prompt)
            if content and len(content.strip()) > 200:
                return content
        # Phase 21 fix: propagate quota death rather than silently downgrading to
        # the template. SETUP.md still gets written by the fallback path in
        # _finalise_with_context / the downloads route, so nothing is lost — but
        # the build now correctly reports WHY it degraded.
        except GroqDailyQuotaError:
            logger.error("LLM daily quota exhausted during SETUP.md generation.")
            raise
        except Exception as e:
            logger.warning(f"LLM SETUP.md generation failed, using template: {e}")

        # Fallback: build template from real data without LLM
        return with_launch_instructions(self._build_fallback_setup(
            app_name, py_packages, env_vars, endpoints,
            has_frontend, has_tests, project_tree
        ), root)

    # ── Project inspection helpers ─────────────────────────────────────────────

    def _extract_env_vars(self, root: str, backend_files: list[str]) -> str:
        """Extract os.getenv / environ calls from source files."""
        vars_found = set()
        patterns   = [
            re.compile(r'os\.getenv\(["\']([A-Z_][A-Z0-9_]+)["\']'),
            re.compile(r'os\.environ\[["\']([A-Z_][A-Z0-9_]+)["\']'),
            re.compile(r'os\.environ\.get\(["\']([A-Z_][A-Z0-9_]+)["\']'),
            re.compile(r'environ\.get\(["\']([A-Z_][A-Z0-9_]+)["\']'),
        ]

        priority = ["services.py", "main.py", "config.py", "weather_api.py",
                    "weather_service.py", "routes.py"]

        for filename in priority:
            for fp in backend_files:
                if Path(fp).name == filename:
                    try:
                        src = read_file(fp)
                        for pat in patterns:
                            vars_found.update(pat.findall(src))
                    except Exception:
                        pass

        if not vars_found:
            return ""
        lines = [f"  {v}=" for v in sorted(vars_found)]
        return "\n".join(lines)

    def _extract_requirements(self, root: str) -> str:
        """Read requirements.txt and return the content."""
        for candidate in [
            f"{root}/requirements.txt",
            f"{root}/backend/requirements.txt",
        ]:
            try:
                content = read_file(candidate)
                # Return only real package lines (skip comments and blanks)
                lines = [
                    l.strip() for l in content.splitlines()
                    if l.strip() and not l.strip().startswith("#")
                ]
                return "\n".join(f"  {l}" for l in lines[:20])
            except Exception:
                pass
        return ""

    def _extract_endpoints(self, root: str, backend_files: list[str]) -> str:
        """Route decorators across EVERY backend file, grouped by file.

        It used to read `routes.py` only, so row 3's 22 routes in
        `routers/*.py` were reported as "No routes.py endpoints detected yet".
        Decorators may span lines (`@router.get(\\n    "/low", ...)`). A
        router mounted with `include_router(..., prefix=...)` is served under
        that prefix; the listing says so rather than guessing the final path.
        """
        pattern = re.compile(
            r'@\w+\.(get|post|put|patch|delete)\(\s*["\']([^"\']*)["\']'
        )
        prefix_of = re.compile(
            r'APIRouter\([^)]*prefix\s*=\s*["\']([^"\']+)["\']')
        blocks: list[str] = []
        for fp in backend_files:
            if not str(fp).endswith(".py"):
                continue
            try:
                src = read_file(fp)
            except Exception:
                continue
            found = pattern.findall(src)
            if not found:
                continue
            own = prefix_of.search(src)
            rel = str(fp).replace("\\", "/")
            rel = rel[len(root) + 1:] if rel.startswith(root + "/") else rel
            head = f"# {rel}" + (f"  (router prefix {own.group(1)})" if own else "")
            lines = [f"  {m.upper():8} {(own.group(1) if own else '')}{p or '/'}"
                     for m, p in found]
            blocks.append("\n".join([head] + lines))
        if not blocks:
            return ""
        note = ("# A router mounted with include_router(..., prefix=...) is served "
                "under that prefix too; /docs shows the final paths.")
        return "\n\n".join([note] + blocks)

    def _has_frontend(self, root: str, architecture: dict) -> bool:
        """True if project has a frontend directory with an index file."""
        project_dir = Path(config.OUTPUT_DIR) / root
        for candidate in ["frontend", "src", "public"]:
            d = project_dir / candidate
            if d.exists() and d.is_dir():
                # Must have at least one HTML or JS file
                if any(d.rglob("*.html")) or any(d.rglob("*.js")) or any(d.rglob("*.tsx")):
                    return True
        # Also check architecture
        files = architecture.get("files", [])
        frontend_types = {"javascript", "jsx", "typescript", "tsx", "html", "css"}
        return any(f.get("type") in frontend_types for f in files)

    def _has_tests(self, root: str) -> bool:
        """True if project has a tests/ directory with test files."""
        tests_dir = Path(config.OUTPUT_DIR) / root / "tests"
        if tests_dir.exists():
            return any(tests_dir.glob("test_*.py"))
        return False

    def _build_file_tree(self, root: str) -> str:
        """Build a concise file tree of the project (max 25 lines)."""
        project_dir = Path(config.OUTPUT_DIR) / root
        if not project_dir.exists():
            return f"{root}/"

        SKIP = {"__pycache__", "node_modules", ".git", "venv", ".venv",
                "env", "dist", ".pytest_cache", "*.pyc"}

        lines = [f"{root}/"]
        try:
            for path in sorted(project_dir.rglob("*")):
                rel = path.relative_to(project_dir)
                parts = rel.parts
                # Skip hidden / build dirs
                if any(p.startswith(".") or p in SKIP for p in parts):
                    continue
                if path.is_dir():
                    indent = "  " * (len(parts) - 1)
                    lines.append(f"{indent}├── {parts[-1]}/")
                else:
                    indent = "  " * (len(parts) - 1)
                    lines.append(f"{indent}│   {parts[-1]}")
                if len(lines) > 25:
                    lines.append("  ... (truncated)")
                    break
        except Exception:
            pass
        return "\n".join(lines)

    # ── Fallback SETUP.md (no LLM) ─────────────────────────────────────────────

    def _build_fallback_setup(
        self,
        app_name:     str,
        py_packages:  str,
        env_vars:     str,
        endpoints:    str,
        has_frontend: bool,
        has_tests:    bool,
        project_tree: str,
    ) -> str:
        env_template = ""
        if env_vars:
            env_template = f"\nCreate a `.env` file in the `backend/` folder:\n\n```env\n{env_vars}\n```\n"

        frontend_section = ""
        if has_frontend:
            frontend_section = """
## 3. Frontend Setup

```bash
# Navigate to frontend directory
cd frontend

# Install Node.js dependencies
npm install

# Start development server (visit http://localhost:5173)
npm run dev
```

> **Note:** The backend must be running on port 8000 before starting the frontend.
"""

        test_section = ""
        if has_tests:
            test_section = """
## 5. Running Tests

```bash
# From the project root
pytest tests/ -v
```
"""

        endpoint_table = ""
        if endpoints:
            endpoint_table = (
                "\n| Method | Path | Description |\n"
                "|--------|------|-------------|\n"
            )
            for line in endpoints.strip().splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2:
                    method, path = parts
                    endpoint_table += f"| `{method}` | `{path}` | — |\n"

        packages_install = (
            "```bash\npip install -r requirements.txt\n```"
            if py_packages else
            "```bash\npip install fastapi uvicorn python-dotenv httpx\n```"
        )

        return f"""# Setup Guide — {app_name}

Generated by **AI App Builder**. Follow the steps below to run this project locally.

---

## Prerequisites

| Tool | Minimum Version | Download |
|------|----------------|----------|
| Python | 3.10+ | https://python.org/downloads |
| pip | 23+ | bundled with Python |
{"| Node.js | 18+ | https://nodejs.org |" if has_frontend else ""}
| Git | any | https://git-scm.com |

---

## 1. Extract the ZIP

```bash
# The ZIP extracts into a folder named after the project
unzip {app_name}_*.zip
cd {app_name}
```

---

## 2. Backend Setup

### a) Create a virtual environment

**Windows (PowerShell):**
```powershell
python -m venv venv
.\\venv\\Scripts\\Activate.ps1
```

**macOS / Linux:**
```bash
python3 -m venv venv
source venv/bin/activate
```

### b) Install dependencies

{packages_install}

### c) Configure environment variables
{env_template if env_template else "No environment variables required for this project."}

### d) Start the backend server

```bash
# Run from the backend/ directory
cd backend
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

### e) Verify it's running

Visit **http://localhost:8000/docs** in your browser — you should see the interactive API docs.

```bash
# Or test via curl
curl http://localhost:8000/health
```

---
{frontend_section}
## {'4' if has_frontend else '3'}. API Reference
{endpoint_table if endpoint_table else "_See README.md for the full endpoint list._"}

---
{test_section}
## {'6' if has_frontend and has_tests else '4' if has_frontend or has_tests else '4'}. Troubleshooting

| Problem | Fix |
|---------|-----|
| `ModuleNotFoundError` | Run `pip install -r requirements.txt` inside the venv |
| Port 8000 already in use | `lsof -i :8000` then `kill <PID>`, or use `--port 8001` |
| Port 5173 already in use | Pass `--port 5174` to `npm run dev` |
| CORS errors in browser | Add your frontend URL to `allow_origins` in `backend/main.py` |
| `.env` not found | Create `.env` in `backend/` with the variables listed in section 2c |
| `npm install` fails | Delete `node_modules/` and `package-lock.json`, then retry |
| Tests fail with `ImportError` | Activate venv first, then `pip install -r requirements.txt` |

---

## {'7' if has_frontend and has_tests else '5'}. Project Structure

```
{project_tree}
```

---

*Generated by AI App Builder · {app_name}*
"""

    # ── Context gatherer (for README) ─────────────────────────────────────────

    def _gather_context(self, root: str, backend_files: list[str]) -> str:
        """Read key files to give the LLM accurate content for README."""
        snippets = []
        priority = ["main.py", "routes.py", "services.py", "weather_api.py", "models.py"]

        for filename in priority:
            for fp in backend_files:
                if Path(fp).name == filename:
                    try:
                        content   = read_file(fp)
                        lines     = content.splitlines()
                        key_lines = [
                            l for l in lines
                            if (l.startswith("import ") or
                                l.startswith("from ") or
                                l.startswith("@app.") or
                                l.startswith("@router.") or
                                l.startswith("async def ") or
                                l.startswith("def ") or
                                "APIRouter" in l or
                                "FastAPI" in l or
                                "os.getenv" in l or
                                "environ" in l)
                        ]
                        snippet = "\n".join(key_lines[:20])
                        snippets.append(f"--- {fp} ---\n{snippet}")
                    except Exception:
                        pass
                    break

        return "\n\n".join(snippets) if snippets else "No backend files available."


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    documenter = Documenter()
    intent = {
        "app_name": "weather_dashboard",
        "app_type": "dashboard",
        "description": "Weather dashboard showing temperature, humidity and 5-day forecast",
        "features": ["current weather", "5-day forecast", "humidity tracking"],
        "tech_stack": {"backend": "FastAPI", "frontend": "React + Tailwind", "other": ["OpenWeatherMap API"]},
    }
    arch = {"root_folder": "weather_dashboard", "files": [
        {"path": "frontend/src/App.js", "type": "javascript"}
    ]}
    result = documenter.run(intent, arch, ["weather_dashboard/backend/main.py"])
    print(result)
