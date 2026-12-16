"""
agents/pipeline.py  v2.2.1  (Phase 20 — Build Isolation + Authentic Scores)
=============================================================================
Changes vs v2.2.0:

BUG FIX — Gap A: path comparison bug in _purge_forbidden_files()
  In v2.2.0 the purged-path filter used:
      purged_set = {str(Path(root) / d) for d in deleted}
  On Windows, Path() uses backslashes; the backend_files list uses forward
  slashes.  The set membership check silently fails → purged files remain
  in result.backend_files → Debugger and Tester try to import deleted files
  → build fails with FileNotFoundError after the backend step.

  Fix: normalise both sides to forward-slash strings before comparison.
      purged_set = {f"{root}/{d}".replace("\\", "/") for d in deleted}
      result.backend_files = [
          f for f in result.backend_files
          if f.replace("\\", "/") not in purged_set
      ]

All v2.2.0 features retained unchanged:
  Phase 20.1 — Build isolation (unique root dir per build via build_id)
  Phase 20.2 — Authentic test scores (debug_results flows to tester)
  Phase 20.3 — Forbidden file active deletion after backend generation
  Phase 19.3 — TypeScript validation (FrontendDebugger)
  Phase 19.1 — requirements.txt auto-validation (BackendDeveloper)
  Phase 17   — per-step token tracking
  Cooperative cancellation (cancel_check before each step)
"""
import difflib
from tools.build_files import copy_nofollow, write_text_nofollow
import logging
import os
import re
import traceback
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path
from uuid import uuid4
from datetime import datetime
from dataclasses import dataclass, field
from typing import Optional, Callable, Dict, Any, List

from agents.intent_analyzer import IntentAnalyzer
from agents.planner import Planner
from agents.architect import Architect, FORBIDDEN_FILES
from agents.backend_developer import BackendDeveloper
from agents.frontend_generator import FrontendGenerator
from agents.frontend_debugger import FrontendDebugger, TsDebugResult
from agents.debugger import Debugger, FileDebugResult
from agents.reviewer import Reviewer, ReviewResult
from agents.tester import Tester, TestResult
from agents.documenter import Documenter, DocResult

try:
    from llm_client import GroqDailyQuotaError
except Exception:  # pragma: no cover — llm_client is always importable in practice
    class GroqDailyQuotaError(RuntimeError):  # type: ignore[no-redef]
        """Fallback stub so the pipeline imports even if llm_client is missing."""

logger = logging.getLogger(__name__)

STEP_TIMEOUT_SECONDS: int = int(os.getenv("STEP_TIMEOUT_SECONDS", "900"))
STEP_MAX_RETRIES:     int = 1

# Phase 21: how many LLM-backed repair passes _refine_and_remediate may run.
REMEDIATION_MAX_PASSES: int = int(os.getenv("REMEDIATION_MAX_PASSES", "2"))

# Phase 27.4: why a refine does not repair the test suite the app ships. One
# string, so the log, `_shipped_test_skip_reason` and the report agree.
REFINE_SKIPS_SHIPPED_TESTS: str = (
    "this is a refine, and refines do not rewrite the app's own test suite "
    "(it is left as manual testing; a full rebuild still repairs it)")


class PipelineCancelledError(Exception):
    """Raised when cancel_check() returns True between steps."""


class PipelineVerificationError(Exception):
    """
    Phase 21: no longer raised by the pipeline.

    The deployability gate that used to raise this now runs
    _refine_and_remediate() instead, which repairs what it can and reports what
    it cannot rather than discarding the build. Kept for import compatibility
    with anything that still catches it.
    """


@dataclass
class RemediationReport:
    """Outcome of the self-healing refinement passes. Never an exception."""
    ran:            bool = False
    passes:         int  = 0
    llm_used:       bool = False
    repaired_files: list = field(default_factory=list)
    unresolved:     list = field(default_factory=list)   # human-readable issues
    # Real findings that do NOT mean the build is broken: the artifact was
    # executed and works, but something about it could not be verified
    # automatically and is worth a human's attention. A failing generated test
    # suite is the case this exists for — the app serves 7/7 routes, and its
    # shipped tests do not run. Reporting that as a build defect would call a
    # working build degraded; dropping it would hide a real problem. It is
    # handed to the user as manual testing instead.
    manual_checks:  list = field(default_factory=list)
    degraded:       bool = False   # True ⇒ build finishes as done_with_context

    def summary(self) -> str:
        if not self.ran:
            return "no remediation needed"
        mode = "LLM+structural" if self.llm_used else "structural only"
        return (
            f"{self.passes} pass(es), {mode}, "
            f"{len(self.repaired_files)} file(s) repaired, "
            f"{len(self.unresolved)} issue(s) unresolved"
        )


@dataclass
class BuildResult:
    user_prompt:              str
    build_id:                 str   = field(default_factory=lambda: str(uuid4())[:8])
    intent:                   dict  = field(default_factory=dict)
    steps:                    list  = field(default_factory=list)
    architecture:             dict  = field(default_factory=dict)
    #: Phase 27.2: the report's sentence when the IntentAnalyzer read the idea
    #: differently from the pre-build label; None when they agree.
    preflight_disagreement:   str   = None
    backend_files:            list  = field(default_factory=list)
    frontend_files:           list  = field(default_factory=list)
    frontend_debug_results:   list  = field(default_factory=list)
    debug_results:            list  = field(default_factory=list)
    review_results:           list  = field(default_factory=list)
    test_results:             list  = field(default_factory=list)
    doc_result:               Optional[DocResult] = None
    success:                  bool  = False
    error:                    str   = ""
    cancelled:                bool  = False
    started_at:               datetime = field(default_factory=datetime.now)
    completed_at:             Optional[datetime] = None
    current_step:             int   = 0

    # ── Phase 21: resilient completion metadata ───────────────────────────────
    quota_paused:             bool  = False   # build stopped on LLM daily quota
    degraded:                 bool  = False   # completed, but with known issues
    completion_reason:        str   = ""      # human-readable, shown in the UI
    progress_percent:         float = 0.0
    session_context_path:     str   = ""
    remediation:              Optional[RemediationReport] = None
    quota_details:            dict  = field(default_factory=dict)
    completed_steps:          list  = field(default_factory=list)
    pending_steps:            list  = field(default_factory=list)

    # ── Phase 22: runtime verification ────────────────────────────────────────
    smoke_summary:            str   = ""   # "N/M routes responded without a 5xx"

    # What every shape verifier actually did, as VerificationOutcome dicts.
    # `smoke_summary` was set here and read only by main.py's CLI table — it
    # never reached the database or any API route, which is why the matrix
    # driver has to grep server.log and has never been able to evaluate the
    # second half of its own pass criterion ("0 5xx from the smoke test").
    verification_outcomes:    list  = field(default_factory=list)
    build_shape:              str   = ""   # "web_api+cli", from tools/build_shape

    # The artifact does not run at all — see Pipeline._functional_verdict.
    # Distinct from `degraded`, which means "usable, but read the notes".
    unusable:                 bool  = False
    unusable_reasons:         list  = field(default_factory=list)

    # ── Phase 31: this build is a refine of an earlier version ────────────────
    #
    # `refine_of` being set is what makes every other field here meaningful;
    # on a from-scratch build they are all empty and nothing reads them.
    refine_of:                str   = ""      # the parent build_id
    change_plan:              Any   = None    # agents.change_planner.ChangePlan
    refine_edits:             Any   = None    # agents.refine_generator.RefineResult
    gate_result:              Any   = None    # tools.regression_gate.GateResult
    #: Applied edits nothing in the artifact reaches. A change landed in code
    #: the entry point never runs cannot have done what was asked, and the
    #: regression gate cannot see that: nothing broke.
    unreached_edits:          list  = field(default_factory=list)
    #: Planned `modify` targets the entry point did not reach, judged BEFORE a
    #: token was spent splicing them. The planner was shown the label; this
    #: records whether it chose dead code anyway. Report only, never a gate.
    planned_unreached:        list  = field(default_factory=list)
    #: A repair rebuild (tools/failure_brief.py): what the previous build got
    #: wrong, as the planner was given it. None on an ordinary refine.
    repair_brief:             Any   = None
    #: What a repair left wrong (failing checks, contract breaks), one line
    #: each. Non-empty makes the repair `done_with_context`. Empty otherwise.
    repair_still_open:        list  = field(default_factory=list)

    #: True when the regression gate found a check that was VERIFIED on the
    #: parent and is not VERIFIED here. The build still SUCCEEDS — the version
    #: is kept so the change can be read — but the lineage stays on the parent.
    #: Distinct from `degraded`: a regressed refine can be a perfectly healthy
    #: build of a change that broke something.
    regressed:                bool  = False

    @property
    def is_refine(self) -> bool:
        return bool(self.refine_of)

    @property
    def all_files(self):
        return self.backend_files + self.frontend_files

    @property
    def duration_seconds(self) -> float:
        if not self.completed_at:
            return (datetime.now() - self.started_at).total_seconds()
        return (self.completed_at - self.started_at).total_seconds()

    def complete(self, success: bool):
        self.success      = success
        self.completed_at = datetime.now()

    def summary(self) -> str:
        debug_passed = sum(1 for r in self.debug_results if r.success)
        scores       = [r.score for r in self.review_results if r.score]
        avg_score    = sum(scores) / len(scores) if scores else 0
        total_tests  = sum(r.tests_generated for r in self.test_results)
        tests_passed = sum(r.passed for r in self.test_results)
        doc_status   = str(self.doc_result) if self.doc_result else "not run"
        ts_fixed     = sum(1 for r in self.frontend_debug_results if r.success and not r.skipped)

        if self.cancelled:
            verdict = "🚫 CANCELLED"
        elif self.quota_paused:
            verdict = "🔑 PAUSED — QUOTA EXHAUSTED (files packaged)"
        elif self.success and self.degraded:
            verdict = "⚠️  DONE WITH CONTEXT (degraded)"
        elif self.success:
            verdict = "✅ SUCCESS"
        else:
            verdict = "❌ FAILED"

        lines = [
            f"\n{'='*50}",
            f"  BUILD RESULT: {verdict}",
            f"{'='*50}",
            f"  Build ID:      {self.build_id}",
            f"  Root folder:   {self.architecture.get('root_folder', '?')}",
            f"  App:           {self.intent.get('app_name', '?')}",
            f"  Type:          {self.intent.get('app_type', '?')}",
            f"  Complexity:    {self.intent.get('complexity', '?')}",
            f"  Files:         {len(self.all_files)}",
            f"  TS fixed:      {ts_fixed}/{len(self.frontend_debug_results)} files",
            f"  Debug:         {debug_passed}/{len(self.debug_results)} passing",
            f"  Review:        {avg_score:.1f}/10 avg score",
            f"  Tests:         {tests_passed}/{total_tests} passing",
            f"  Docs:          {doc_status}",
            f"  Duration:      {self.duration_seconds:.1f}s",
        ]
        if self.remediation and self.remediation.ran:
            lines.append(f"  Remediation:   {self.remediation.summary()}")
        if self.session_context_path:
            lines.append(f"  Handoff doc:   {self.session_context_path}")
        if self.completion_reason:
            lines.append(f"  Reason:        {self.completion_reason}")
        lines.append(f"{'='*50}")

        if self.error:
            lines.append(f"\n  ❌ Error: {self.error}")
        lines.append(f"{'='*50}\n")
        return "\n".join(lines)


class Pipeline:
    def __init__(
        self,
        build_id:          str      = None,
        progress_callback: Callable = None,
        cancel_check:      Callable[[], bool] = None,
        stack_profile:     str      = "default",
        preflight:         dict     = None,
    ):
        self.build_id          = build_id or str(uuid4())[:8]
        self.progress_callback = progress_callback
        self._cancel_check     = cancel_check or (lambda: False)

        self.intent_analyzer    = IntentAnalyzer()
        self.planner            = Planner()
        self.architect          = Architect()
        self.backend_developer  = BackendDeveloper()
        self.frontend_generator = FrontendGenerator()
        self.frontend_debugger  = FrontendDebugger()
        self.debugger           = Debugger()
        self.reviewer           = Reviewer()
        self.tester             = Tester()
        self.documenter         = Documenter()

        # Phase 27.1: the per-build stack profile. Under `default` this
        # touches no agent — every prompt stays the file on disk, byte for
        # byte (test_phase27 §P). An unknown or not-yet-enabled profile raises
        # here, before any token is spent, rather than running on prompts the
        # record would misdescribe.
        from tools import stack_profile as _stack_profile
        # Phase 27.2: the pre-build label, only ever written into the report.
        self.preflight = dict(preflight) if isinstance(preflight, dict) else None
        self.stack_profile = _stack_profile.normalize(stack_profile)
        self.profile_prompts = _stack_profile.apply({
            "intent_analyzer": self.intent_analyzer, "planner": self.planner,
            "architect": self.architect,
            "backend_developer": self.backend_developer,
            "frontend_generator": self.frontend_generator,
            "frontend_debugger": self.frontend_debugger,
            "debugger": self.debugger, "reviewer": self.reviewer,
            "tester": self.tester, "documenter": self.documenter,
        }, self.stack_profile)

    # ── Token tracking: propagate build_id into sub-threads ───────────────────

    def _make_tracked_fn(self, fn: Callable) -> Callable:
        build_id = self.build_id
        # Phase 29: whose Groq key this build spends. Each step runs in a fresh
        # thread, and a new thread starts with an EMPTY context — without this
        # the step would make its calls with no key context (which the server
        # refuses) instead of the build owner's key. Captured here, in the
        # builder thread, where the runner set it.
        import llm_client
        key_ctx = llm_client.current_key_context()

        def _tracked():
            try:
                llm_client.set_current_build_id(build_id)
            except Exception:
                pass
            token = llm_client.use_key_context(key_ctx)
            try:
                return fn()
            finally:
                llm_client.reset_key_context(token)

        return _tracked

    # ── Step runner with timeout + retry ──────────────────────────────────────

    def _run_step_with_timeout(
        self,
        step_num:  int,
        step_name: str,
        fn:        Callable,
        timeout:   int = STEP_TIMEOUT_SECONDS,
        retries:   int = STEP_MAX_RETRIES,
    ) -> Any:
        last_exc: Optional[Exception] = None
        total_attempts = retries + 1

        for attempt in range(1, total_attempts + 1):
            logger.info(
                f"  ⏱️  [{step_name}] Starting "
                f"(attempt {attempt}/{total_attempts}, timeout={timeout}s)"
            )
            tracked_fn = self._make_tracked_fn(fn)

            with ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix=f"step_{step_name}",
            ) as executor:
                future = executor.submit(tracked_fn)
                try:
                    result = future.result(timeout=timeout)
                    if attempt > 1:
                        logger.info(f"  ✅ [{step_name}] Succeeded on attempt {attempt}")
                    return result

                except FuturesTimeoutError:
                    future.cancel()
                    last_exc = TimeoutError(
                        f"Step '{step_name}' timed out after {timeout}s."
                    )
                    logger.warning(f"  ⏰ [{step_name}] Timed out (attempt {attempt})")

                # Phase 21: a dead daily quota cannot be retried into working.
                # Retrying just burns another full step timeout and produces a
                # misleading "attempt 2/2" in the logs — fail fast so run() can
                # intercept and write the handoff document while there is still
                # time on the clock.
                except GroqDailyQuotaError:
                    logger.error(
                        f"  🔑 [{step_name}] LLM daily quota exhausted — "
                        "not retrying, handing off to quota interception."
                    )
                    raise

                except Exception as exc:
                    last_exc = exc
                    logger.warning(
                        f"  ❌ [{step_name}] Failed (attempt {attempt}): "
                        f"{type(exc).__name__}: {exc}"
                    )

            if attempt < total_attempts:
                logger.info(f"  🔁 [{step_name}] Retrying…")

        raise last_exc  # type: ignore[misc]

    # ── Progress emitter ──────────────────────────────────────────────────────

    def _emit_progress(self, step: int, step_name: str, status: str, data: Dict = None):
        if self.progress_callback:
            self.progress_callback({
                "build_id":  self.build_id,
                "step":      step,
                "step_name": step_name,
                "status":    status,
                "timestamp": datetime.now().isoformat(),
                "data":      data or {},
            })

    # ── Phase 20.3: Delete forbidden files after backend generation ───────────

    def _purge_forbidden_files(self, root_folder: str) -> list[str]:
        """
        Actively delete any forbidden files (setup.py, manage.py, etc.) from the
        output directory, even if the LLM regenerated them despite prompt restrictions.
        Returns list of relative paths (forward-slash) for logging and set comparison.

        BUG FIX v2.2.1 (Gap A): returned paths now always use forward slashes so
        the set-membership check in run() works correctly on Windows too.
        """
        import config
        deleted = []
        project_dir = Path(config.OUTPUT_DIR) / root_folder
        if not project_dir.exists():
            return deleted

        for forbidden_name in FORBIDDEN_FILES:
            for match in project_dir.rglob(forbidden_name):
                try:
                    match.unlink()
                    # Always use forward slashes for cross-platform consistency
                    rel = str(match.relative_to(project_dir)).replace("\\", "/")
                    deleted.append(rel)
                    logger.warning(
                        f"🗑️  Deleted forbidden file: {rel} "
                        f"(LLM generated it despite prompt restrictions)"
                    )
                except Exception as e:
                    logger.warning(f"⚠️  Could not delete {match}: {e}")
        return deleted

    # ── Per-step success data builders ────────────────────────────────────────

    def _build_step_data(self, step_name: str, val: Any) -> dict:
        try:
            if step_name == "intent_analyzer" and isinstance(val, dict):
                return {
                    "intent":     val,
                    "app_name":   val.get("app_name"),
                    "app_type":   val.get("app_type"),
                    "complexity": val.get("complexity"),
                }
            if step_name == "planner" and isinstance(val, list):
                return {"steps_count": len(val)}
            if step_name == "architect" and isinstance(val, dict):
                return {
                    "files_count": len(val.get("files", [])),
                    "root_folder": val.get("root_folder"),
                }
            if step_name in ("backend_developer", "frontend_generator") and isinstance(val, list):
                return {"files_generated": len(val)}
            if step_name == "frontend_debugger" and isinstance(val, list):
                fixed   = sum(1 for r in val if r.success and not r.skipped)
                skipped = sum(1 for r in val if r.skipped)
                return {
                    "ts_files_checked": len(val),
                    "ts_files_fixed":   fixed,
                    "ts_files_skipped": skipped,
                }
            if step_name == "debugger" and isinstance(val, list):
                passed = sum(1 for r in val if r.success)
                return {"passed": passed, "total": len(val)}
            if step_name == "reviewer" and isinstance(val, list):
                scores = [r.score for r in val if r.score]
                avg    = round(sum(scores) / len(scores), 2) if scores else 0
                return {"avg_score": avg, "files_reviewed": len(val)}
            if step_name == "tester" and isinstance(val, list):
                passed        = sum(r.passed for r in val)
                total         = sum(r.tests_generated for r in val)
                skipped_count = sum(1 for r in val if r.skipped)
                return {
                    "passed":  passed,
                    "total":   total,
                    "skipped": skipped_count,
                }
            if step_name == "documenter" and val is not None:
                return {"readme_path": getattr(val, "readme_path", None)}
        except Exception:
            pass
        return {}

    # ── Main pipeline ─────────────────────────────────────────────────────────

    # ── Phase 21: diagnosis + self-healing refinement (replaces the hard gate) ─

    def _diagnose(self, result: BuildResult) -> tuple[list[str], list[str]]:
        """
        Inspect the build for deployability problems.

        Returns (issues, failed_backend_paths, advisory):
          issues              — problems a repair pass can actually act on
          failed_backend_paths — the files to aim those repairs at
          advisory            — problems that are real but that no repair pass
                                in this pipeline can fix

        The third element exists because the split was wrong. Three of the four
        problems this used to return as "repairable" contributed no paths, so
        remediation announced a repair, found nothing to repair, logged "made no
        progress", and degraded the build. Saying a thing is repairable and then
        not repairing it is worse than calling it advisory: it costs a pass and
        it misleads the reader.

        These are exactly the checks the old _assert_deployable() gate used —
        the difference is that finding a problem now starts a repair pass
        instead of throwing the whole build away.
        """
        issues:      list[str] = []
        failed_paths: list[str] = []
        advisory:    list[str] = []

        # Findings that are about the suite the build SHIPS rather than about
        # the application it built. They are produced here, and they are still
        # returned as ordinary issues, so the tester keeps driving repair — a
        # failing test is often the only sign that the code under test is
        # wrong, and that is worth the tokens.
        #
        # What changes is the ENDING. If, after the whole build has been
        # verified, the suite still does not run, that is not a defect in a
        # working application; it is something the user should check by hand.
        # The final re-audit routes these accordingly.
        self._test_suite_issues = []

        failed_debug = [
            r for r in result.debug_results
            if not getattr(r, "success", False)
        ]
        if failed_debug:
            failed_paths = [
                getattr(r, "file_path", "") for r in failed_debug
                if getattr(r, "file_path", "")
            ]
            preview = ", ".join(getattr(r, "file_path", "?") for r in failed_debug[:5])
            issues.append(
                f"{len(failed_debug)}/{len(result.debug_results)} backend file(s) "
                f"fail import/debug verification: {preview}"
            )

        # What self-verification tried to repair and could not. It named the
        # file, held the defect list, and threw both away into a counter — so
        # the build shipped defects that a pass had already identified, and
        # remediation never heard about them. This IS repairable: the file is
        # right there.
        # Re-check against disk before reporting. These were recorded during
        # generation and the debugger runs after; row 2 shipped a checklist
        # telling the user to fix `bookmark.description` that the debugger had
        # already fixed, while `schema_attr` verified the same build clean.
        # `_diagnose` runs again in the final re-audit, so this is also what
        # keeps the shipped SESSION_CONTEXT.md honest.
        bd = getattr(self, "backend_developer", None)
        if bd is not None and getattr(bd, "unrepaired_defects", None):
            try:
                bd.rescan_unrepaired_defects(
                    result.architecture or {},
                    (result.architecture or {}).get("root_folder", ""),
                    list(result.backend_files or []),
                )
            except Exception as e:
                logger.warning(f"  ⚠️  unrepaired-defect re-scan skipped: {e}")

        unrepaired = dict(
            getattr(bd, "unrepaired_defects", {}) or {}
        )
        if unrepaired:
            failed_paths.extend(p for p in unrepaired if p not in failed_paths)
            preview = "; ".join(
                f"{path} ({defects[0][:80]})" if defects else path
                for path, defects in list(unrepaired.items())[:3]
            )
            issues.append(
                f"self-verification could not repair {len(unrepaired)} "
                f"file(s): {preview}"
            )

        # Frontend/TypeScript failures are NOT repairable here and never were.
        # They were announced as repairable, contributed nothing to
        # `failed_paths`, and so drove a remediation pass that found nothing to
        # do and then degraded the build — the commonest route to
        # done_with_context. The Python debugger cannot fix a .tsx file, and
        # agents/frontend_debugger.py has already spent its own attempts on it.
        # Reporting it honestly as advisory costs a user nothing and saves a
        # wasted pass.
        frontend_failures = [
            r for r in result.frontend_debug_results
            if not getattr(r, "success", True) and not getattr(r, "skipped", False)
        ]
        if frontend_failures:
            preview = ", ".join(getattr(r, "file_path", "?") for r in frontend_failures[:5])
            advisory.append(
                f"Frontend/TypeScript validation failed for "
                f"{len(frontend_failures)} file(s), and no later pass can repair "
                f"them: {preview}"
            )

        executable_tests = [
            r for r in result.test_results
            if not getattr(r, "skipped", False) and getattr(r, "tests_generated", 0) > 0
        ]
        failed_tests = [
            r for r in executable_tests
            if getattr(r, "passed", 0) < getattr(r, "tests_generated", 0)
        ]
        # Also advisory: no repair pass generates tests, so announcing this as
        # repairable guaranteed a pass that could do nothing about it.
        if not executable_tests and result.backend_files:
            _no_tests = (
                "No executable backend tests were generated, so the code is "
                "unverified by tests."
            )
            advisory.append(_no_tests)
            self._test_suite_issues.append(_no_tests)

        # This one IS repairable, and was the only one of the three that had a
        # file to aim at — it just never supplied it. A failing test usually
        # means the code under test is wrong, and `TestResult.file_path` names
        # that file, so hand it to the debugger instead of reporting the
        # failure and stopping.
        if failed_tests:
            preview = ", ".join(
                f"{getattr(r, 'file_path', '?')} "
                f"({getattr(r, 'passed', 0)}/{getattr(r, 'tests_generated', 0)})"
                for r in failed_tests[:5]
            )
            _test_issue = (
                f"Generated tests fail for {len(failed_tests)} file(s): {preview}"
            )
            issues.append(_test_issue)
            self._test_suite_issues.append(_test_issue)
            for r in failed_tests:
                fp = getattr(r, "file_path", "")
                if not fp or fp in failed_paths:
                    continue
                # `file_path` is the SOURCE file the test covers, and handing it
                # to the debugger is only useful if the source is what broke.
                # When every failure was raised inside the test itself — a
                # fixture calling .close() on the None that init_db() returned —
                # there is nothing in the source to repair, and the pass would
                # rewrite a file that was never wrong.
                #
                # Anything ambiguous (an assertion, or output that could not be
                # parsed) leaves this False and the file is repaired as before.
                if getattr(r, "all_test_defects", False):
                    logger.info(
                        f"  🧭 {fp}: not repairing — {getattr(r, 'blame_summary', '')} "
                        f"(the defect is in the test, which the tester repairs)"
                    )
                    continue
                failed_paths.append(fp)

        return issues, failed_paths, advisory

    # ── Phase 21.1: deterministic output audit (no LLM, no quota cost) ────────
    #
    # The import/debug gate runs each file with `python <file>`, which only
    # executes MODULE-LEVEL code. Three whole classes of defect sail past it:
    #
    #   1. Imports inside function bodies — a route handler doing
    #      `from weather import get_weather` never executes at import time, so
    #      the file "passes" debug and then 500s on the first request.
    #   2. Architect placeholder files that no generator ever filled in; they
    #      keep their "will be generated by the code generation agents" stub.
    #   3. Frontend relative imports (./TodoList) pointing at files that were
    #      never generated. Plain-JS projects get NO tsc validation at all, so
    #      nothing else in the pipeline looks at them.
    #
    # These are reported as advisory issues: they mark the build degraded and
    # are listed in SESSION_CONTEXT.md, but they do NOT drive extra LLM repair
    # passes, because re-running the debugger cannot fix them.

    _PLACEHOLDER_MARKER = "will be generated by the code generation agents"
    _TODO_MARKERS       = ("TODO:", "TO DO:", "TODO ", "TO DO ")
    _JS_EXTS            = (".js", ".jsx", ".ts", ".tsx", ".mjs")

    def _audit_generated_output(self, result: BuildResult) -> list[str]:
        """Static audit of what was actually written to disk. Never raises."""
        issues: list[str] = []
        root = result.architecture.get("root_folder", "")
        if not root:
            return issues

        try:
            import config
            project_dir = Path(config.OUTPUT_DIR) / root
            if not project_dir.exists():
                return issues
        except Exception:
            return issues

        try:
            issues.extend(self._audit_placeholders(project_dir))
        except Exception as e:
            logger.warning(f"  ⚠️  Placeholder audit failed: {e}")
        try:
            issues.extend(self._audit_python_imports(project_dir))
        except Exception as e:
            logger.warning(f"  ⚠️  Python import audit failed: {e}")
        try:
            issues.extend(self._audit_js_imports(project_dir))
        except Exception as e:
            logger.warning(f"  ⚠️  Frontend import audit failed: {e}")
        try:
            issues.extend(self._audit_stub_functions(project_dir))
        except Exception as e:
            logger.warning(f"  ⚠️  Stub-function audit failed: {e}")
        try:
            issues.extend(self._audit_api_contract(project_dir))
        except Exception as e:
            logger.warning(f"  ⚠️  API contract audit failed: {e}")
        try:
            issues.extend(self._audit_requested_fields(project_dir, result.user_prompt))
        except Exception as e:
            logger.warning(f"  ⚠️  Requested-fields audit failed: {e}")

        return issues

    def _audit_requested_fields(self, project_dir: Path, prompt: str) -> list[str]:
        """
        Fields the prompt lists explicitly that the API does not deliver as
        asked (`tools.requested_fields`). Row 1 (`c9a8e33f`, `f9c3acf2`) asked
        for `done` and `created_at`; the API returned neither and accepted
        `completed` in no request, so a task could never be marked done, and
        the handoff said nothing. Measured on the corpus before wiring: 28
        findings in 17 of the 25 builds whose prompt carries a list, every one
        true, none false; silent when the contract cannot be read whole.
        """
        from tools.requested_fields import find_field_gaps
        gaps = find_field_gaps(project_dir, prompt or "")["findings"]
        if not gaps:
            return []
        return [
            f"{len(gaps)} field(s) the prompt asked for are not delivered as asked: "
            + "; ".join(gaps[:6])
        ]

    def _audit_api_contract(self, project_dir: Path) -> list[str]:
        """
        Frontend requests whose body sends a key the backend's model does not
        declare (`tools.api_contract`). Row 7 (`ededed9e`) sent `{done}` to a
        `TaskUpdate {completed}`: every "mark done" answered 422, and a check
        that clicked one button verified the page. Measured on the corpus
        before wiring: 3 findings, all true (ededed9e, 1b0561ac,
        llm_api_key_dashboard), none false. The frontend generator rewrites
        these; one still here survived that, and the handoff must say so.
        """
        from tools.api_contract import (
            find_body_key_mismatches, describe,
            find_missing_required, describe_missing,
            find_unaddressable_items, describe_unaddressable)
        issues = []
        found = find_body_key_mismatches(project_dir)
        if found:
            issues.append(
                f"{len(found)} frontend request(s) send fields the backend does not "
                f"declare, so it ignores them or answers 422: "
                + "; ".join(describe(m) for m in found[:4]))
        # 2026-12-12, from the live repairs of `7162cc4d`: the two halves this
        # check did not ask. Measured on the corpus before wiring (117 builds):
        # 6 no-id findings and 5 missing-required, every one true in the
        # source, none on a hand-fixed control. 2 of the 5 were renames the
        # check above already reports, so they are left to it: 3 are new.
        missing = find_missing_required(project_dir)
        if missing:
            issues.append(
                f"{len(missing)} frontend request(s) omit a field the backend "
                f"requires, so every one answers 422: "
                + "; ".join(describe_missing(m) for m in missing[:4]))
        no_id = find_unaddressable_items(project_dir)
        if no_id:
            issues.append(
                f"{len(no_id)} collection(s) never return the key their item "
                f"routes need: "
                + "; ".join(describe_unaddressable(m) for m in no_id[:4]))
        return issues

    def _iter_project_files(self, project_dir: Path, suffixes: tuple):
        SKIP = {"__pycache__", "node_modules", ".git", "venv", ".venv",
                "dist", ".pytest_cache", "tests"}
        for p in project_dir.rglob("*"):
            if not p.is_file() or p.suffix not in suffixes:
                continue
            if any(part in SKIP for part in p.parts):
                continue
            yield p

    # Files a LATER step owns. This audit runs during remediation (step 8) and
    # the documenter does not write until step 9, so flagging these is auditing
    # the future: the claim is guaranteed true here and guaranteed false by the
    # time SESSION_CONTEXT.md states it. Row 3 was degraded to
    # done_with_context over a README the documenter then filled in with 46
    # lines, and told the user to "Implement README.md". A documenter that
    # genuinely fails is already propagated as a build failure, so nothing is
    # hidden by waiting for it.
    _WRITTEN_BY_A_LATER_STEP = {"README.md", "SETUP.md"}

    @staticmethod
    def _has_substance(text: str) -> bool:
        """Is there anything in this file besides blank lines and comments?

        The direct test for "did a generator fill this in", replacing the proxy
        that the scaffold marker was. Measured on the corpus: 42 files carried
        the marker and **14 of them were fully written** — every one a
        `requirements.txt` that `requirements_builder` had appended real
        packages to while leaving the scaffold comment on the first line. Those
        14 spanned 14 projects, most of which had no other placeholder finding,
        so a complete file was the whole reason they could not reach a plain
        `done`.
        """
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#") or stripped.startswith("//"):
                continue
            return True
        return False

    def _audit_placeholders(self, project_dir: Path) -> list[str]:
        """Architect scaffold files that no generator ever filled in."""
        stubs = []
        # `.csv`/`.yaml`/`.yml` joined the list in 27.6, found by live row 5: the
        # architect planned `sample_sales.csv`, no generator writes data files
        # (the developer writes .py, the frontend generator web files), and the
        # app shipped with a CSV holding only the scaffold comment. Its loader
        # then refused its own sample data, and the page showed an error.
        for p in self._iter_project_files(
                project_dir, (".py", ".sql", ".txt", ".md", ".json",
                              ".csv", ".yaml", ".yml")):
            rel = str(p.relative_to(project_dir)).replace("\\", "/")
            if rel in self._WRITTEN_BY_A_LATER_STEP:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            # The marker alone is not the question. A file that carries it AND
            # has real content was filled in; the marker is just a comment
            # nobody cleared. Reporting it blocks `done` on a complete file,
            # which is the single commonest way a build failed that gate.
            if self._PLACEHOLDER_MARKER in text and not self._has_substance(text):
                stubs.append(rel)
        if not stubs:
            return []
        return [
            f"{len(stubs)} planned file(s) were never filled in and still contain "
            f"the scaffold placeholder: {', '.join(sorted(stubs)[:6])}"
        ]

    def _audit_python_imports(self, project_dir: Path) -> list[str]:
        """
        Imports of modules that are neither local files, stdlib, nor installed.
        Catches function-body imports the module-level import check cannot see.
        """
        import ast
        import importlib.util
        import sys as _sys

        py_files = list(self._iter_project_files(project_dir, (".py",)))
        if not py_files:
            return []

        # Every module name that resolves locally (file stems + package dirs)
        local: set[str] = set()
        for p in project_dir.rglob("*.py"):
            local.add(p.stem)
        for p in project_dir.rglob("*"):
            if p.is_dir():
                local.add(p.name)

        stdlib = getattr(_sys, "stdlib_module_names", frozenset())
        phantom: dict[str, str] = {}

        for p in py_files:
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            rel = str(p.relative_to(project_dir)).replace("\\", "/")

            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:      # relative import — different failure mode
                        continue
                    if node.module:
                        names = [node.module.split(".")[0]]

                for name in names:
                    if not name or name in local or name in stdlib:
                        continue
                    if name in phantom:
                        continue
                    try:
                        if importlib.util.find_spec(name) is not None:
                            continue        # genuinely installed
                    except Exception:
                        pass                # unresolvable → treat as phantom
                    phantom[name] = rel

        if not phantom:
            return []
        preview = ", ".join(f"`{m}` (in {f})" for m, f in sorted(phantom.items())[:5])
        # Say WHY the import gate missed it, without asserting a mechanism that
        # may be wrong. Row 3's five were inside a module-level try/except that
        # swallowed the ImportError, and this message told the reader they were
        # inside function bodies — sending anyone who followed it to the wrong
        # place in the file.
        return [
            f"{len(phantom)} import(s) reference modules that do not exist locally "
            f"and are not installed: {preview}. The import check only reports what "
            f"raises at module level, so an import inside a function body — or one "
            f"wrapped in a try/except that swallows ImportError — passes it and "
            f"then fails, or silently does nothing, at request time."
        ]

    def _audit_js_imports(self, project_dir: Path) -> list[str]:
        """Relative frontend imports pointing at files that were never generated."""
        import re as _re

        pattern = _re.compile(
            r"""(?:from\s+|require\(\s*)['"](\.{1,2}/[^'"]+)['"]"""
        )
        missing: list[str] = []

        for p in self._iter_project_files(project_dir, self._JS_EXTS):
            try:
                text = p.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel_file = str(p.relative_to(project_dir)).replace("\\", "/")

            for spec in pattern.findall(text):
                target = (p.parent / spec).resolve()
                if target.exists() and target.is_file():
                    continue
                found = False
                for ext in self._JS_EXTS:
                    if target.with_suffix(ext).exists():
                        found = True
                        break
                    if (target / f"index{ext}").exists():
                        found = True
                        break
                if not found:
                    missing.append(f"`{spec}` (in {rel_file})")

        if not missing:
            return []
        return [
            f"{len(missing)} frontend import(s) point at files that were never "
            f"generated: {', '.join(sorted(set(missing))[:5])}. The frontend will "
            f"not build until these exist."
        ]

    def _audit_stub_functions(self, project_dir: Path) -> list[str]:
        """Route/service functions whose body is still a TODO placeholder."""
        import ast

        stubs: list[str] = []
        for p in self._iter_project_files(project_dir, (".py",)):
            try:
                source = p.read_text(encoding="utf-8", errors="ignore")
                tree   = ast.parse(source)
            except Exception:
                continue
            rel = str(p.relative_to(project_dir)).replace("\\", "/")

            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                try:
                    segment = ast.get_source_segment(source, node) or ""
                except Exception:
                    continue
                if any(m in segment for m in self._TODO_MARKERS):
                    stubs.append(f"{rel}:{node.name}()")

        if not stubs:
            return []
        return [
            f"{len(stubs)} function(s) are unimplemented TODO stubs: "
            f"{', '.join(sorted(stubs)[:6])}"
        ]

    #: See `tools.verification.UNUSABLE_MARKERS`, which is where the list and
    #: the verdict live since Phase 32. Kept as a class attribute because tests
    #: and mutations reach it here.
    from tools.verification import UNUSABLE_MARKERS as _UNUSABLE_MARKERS

    def _functional_verdict(self, result: "BuildResult") -> tuple[bool, list[str]]:
        """
        (is_usable, reasons). False means the thing does not run at all.

        The decision is `tools.verification.functional_verdict` (extracted in
        Phase 32, so a remix's re-verification reaches the same verdict from
        the same record). This gathers the build's inputs and logs.
        """
        from tools.verification import functional_verdict

        report = getattr(result, "remediation", None)
        usable, reasons, text_only = functional_verdict(
            getattr(result, "verification_outcomes", None) or [],
            list(getattr(report, "unresolved", []) or []),
            has_source_files=bool(result.backend_files or result.frontend_files),
            markers=self._UNUSABLE_MARKERS,
        )
        if text_only:
            logger.info(
                "  🧾 `unusable` decided on finding text alone — no verifier "
                "marked its outcome fatal. If that is a check's omission rather "
                "than a path with no outcome, the flag is the thing to fix."
            )
        return usable, reasons

    def _verify_other_shapes(self, result: "BuildResult") -> list[str]:
        """
        Run the verifiers for every shape that is not a web API.

        Each returns a VerificationOutcome rather than a bare list, so a check
        that could not run says so instead of looking identical to one that
        passed. `collect_findings` turns a NOT_RUN into an explicit
        "this build is unverified" line.

        Outcomes are recorded on the build so the terminal status, the API and
        SESSION_CONTEXT.md can all state what was actually checked. Never raises.
        """
        # Cleared before any early return, not after the verifiers run: this
        # method returns early on three paths (no root, no directory, verifiers
        # unimportable), and a value left over from an earlier build would then
        # be handed to the repair passes as if it described this one.
        self._module_ref_targets = {}
        self._schema_attr_targets = {}
        self._sql_schema_targets = {}
        self._dead_event_targets = {}
        self._route_targets = {}
        self._call_targets = {}
        self._await_targets = {}
        self._cli_targets = {}
        # Phase 27.6: Streamlit and Dash, one channel (both are "the UI raised
        # while being used", repaired where the traceback points).
        self._ui_targets = {}
        self._shipped_test_targets = {}
        self._shipped_test_output = ""
        self._shipped_test_source_defect = False

        root = result.architecture.get("root_folder", "")
        if not root:
            return []

        # A project directory that does not exist is a build-level problem, and
        # `_functional_verdict` reports it once. Asking each shape verifier
        # about it would file the same fact twice under two different check
        # names, which is how a clean build acquires phantom findings — the
        # other static audits skip a missing directory for the same reason.
        try:
            import config
            if not (Path(config.OUTPUT_DIR) / root).is_dir():
                return []
        except Exception:
            return []

        try:
            from tools.cli_smoke import smoke_test_cli
            from tools.web_asset_check import check_web_assets
            from tools.feature_coverage import check_feature_coverage
            from tools.package_smoke import smoke_test_package
            from tools.schema_attr_check import check_schema_attributes
            from tools.module_ref_check import check_module_refs
            from tools.sql_schema_check import check_sql_schema
            from tools.dead_event_check import check_dead_events
            from tools.route_presence_check import check_route_presence
            from tools.call_arity_check import check_call_arity
            from tools.await_sync_check import check_await_sync
            from tools.invented_column_check import check_invented_columns
            from tools.removed_api_check import check_removed_api
            from tools.generated_tests import run_generated_tests
            from tools.static_smoke import smoke_test_static
            from tools.streamlit_smoke import smoke_test_streamlit
            from tools.dash_smoke import smoke_test_dash
            from tools.spa_smoke import smoke_test_spa
            from tools.verification import collect_findings
        except Exception as e:
            logger.warning(f"  ⚠️  Shape verifiers unavailable: {e}")
            return []

        intent = getattr(result, "intent", None) or {}

        # Record what this project actually is, so the status and the API can
        # say which shapes were verified rather than leaving the reader to infer
        # it from which checks happened to be silent.
        try:
            shapes = self._detect_shapes(root)
            if shapes is not None:
                result.build_shape = shapes.describe()
        except Exception:
            pass

        outcomes = []
        for name, fn in (
            ("cli_smoke", smoke_test_cli),
            ("web_assets", check_web_assets),
            # web_assets READS the page; this one SERVES it and fetches what it
            # asks for. Without it a project that is only a static page has no
            # check that executes anything, so since §4.31 it could never show
            # evidence of working at all.
            ("static_smoke", smoke_test_static),
            # Phase 27.5: the two dashboard shapes, each RUN the way its
            # framework runs it (Streamlit's AppTest; a browser's first load
            # of a Dash app). Until these, both were shape `unknown`.
            ("streamlit_smoke", smoke_test_streamlit),
            ("dash_smoke", smoke_test_dash),
            # Phase 27.9: `npm ci && vite build`, then the page in a real
            # browser. The only check that runs in the browser image.
            ("spa_smoke", smoke_test_spa),
            # Only fires for a project that is neither run nor served — the
            # product IS the importable API. Worth having now that the architect
            # no longer bolts a FastAPI app onto every request.
            ("package_smoke", smoke_test_package),
            # "It works" and "it is what you asked for" are different questions,
            # and only the first was ever asked. intent["features"] reached
            # exactly one place before this: the README.
            ("feature_coverage", lambda r: check_feature_coverage(r, intent)),
            # A field read that no model declares. Deterministic, and it sees
            # the write paths the runtime probe cannot reach — the ones whose
            # request body it could not synthesise, and the nullable column a
            # silenced repair writes NULL into without ever raising.
            ("schema_attr", check_schema_attributes),
            # One level up from `schema_attr`: that one checks the *fields* of a
            # class both files agree exists, this one checks that the name
            # exists at all. Row 3 died on `models.SupplierCreate`, which
            # `models.py` never defined — and `schema_attr` reported
            # `not_applicable`, because the models whose fields it would have
            # checked were the very thing that was missing.
            ("module_ref", check_module_refs),
            # Never ran during a build until 2026-09-03 — it existed only in
            # `tools/verify_corpus.py`, over projects that had already shipped.
            # A query and a schema that disagree is a request-time failure the
            # import check cannot see, and the row that exposed this had 8 of
            # its 9 failing endpoints raising `no such table`.
            ("sql_schema", check_sql_schema),
            # A startup handler the framework never calls. Row 3's third run
            # built `FastAPI(lifespan=...)` and registered every router inside
            # an `@app.on_event("startup")`, which a supplied lifespan disables:
            # the app booted clean, declared 0 routes and shipped `unusable`
            # while `feature_coverage` read verified 6/6 against it. Static and
            # certain, so it runs before a token is spent rather than after.
            ("dead_events", check_dead_events),
            # The symptom `dead_events` catches one cause of. Two consecutive
            # rows shipped zero routes from causes with nothing in common, and
            # the check written from the first correctly stayed silent on the
            # second. This asks the question directly: a web_api that declares
            # no route serves nothing, whatever the reason. Three corpus builds
            # fail it, and `runtime_smoke` independently fails all three.
            ("route_presence", check_route_presence),
            # The two halves of row 6, which shipped every static check
            # verified and 19 of 22 endpoints returning 500. Neither is
            # visible at import time and neither alone explains the
            # failure: fixing either one left the build at 3/22, and
            # fixing both took it to 17/22.
            #
            # `call_arity` is the gap §0.-2 named and did not close —
            # `module_ref` asks whether a name exists, not whether the
            # call works. `services.get_connection(DB_PATH)` against
            # `def get_connection()` raised inside the lifespan, so
            # `init_db` never ran and every endpoint answered
            # "no such table".
            ("call_arity", check_call_arity),
            # `await_sync`: 21 handlers awaited a service layer with no
            # async function in it. Raises only once a request arrives.
            ("await_sync", check_await_sync),
            # `invented_column` (27.10): live row 5's third build answered a
            # column-name disagreement with `df["sales"] = 0` and charted the
            # zeros beside correct metrics. Nothing raised.
            ("invented_column", check_invented_columns),
            # `removed_api` (27.10): two live builds called
            # `st.experimental_rerun()`, removed from Streamlit, and crashed on
            # every click. The second was generated AFTER the profile prompt
            # was given three lines forbidding that exact name.
            ("removed_api", check_removed_api),
            # The suite the build ships. Row 2 shipped one in which every test
            # errored at fixture setup and was still recorded `verified: yes`,
            # because no other check executes the tests — a suite that cannot
            # collect looked exactly like one that passed.
            ("generated_tests", run_generated_tests),
        ):
            try:
                outcomes.append(fn(root))
            except Exception as e:
                # A verifier that crashes must not be read as a pass.
                from tools.verification import VerificationOutcome
                logger.warning(f"  ⚠️  {name} raised: {e}")
                outcomes.append(VerificationOutcome.not_run(
                    name, detail=f"the check itself raised {type(e).__name__}: {e}"
                ))

        # `undeclared_route` reads `generated_tests`' result, so it runs after
        # it. Row 3 (2026-09-23) planned four entities, tested four, built one,
        # and shipped `verified`: `generated_tests` saw `assert 404 == 201` and
        # is not allowed to decide a row. This is the narrow part of that
        # signal that is — a failing test whose path the app never declared.
        try:
            from tools.undeclared_route_check import check_undeclared_routes
            tests_outcome = next(
                (o for o in outcomes if o.check == "generated_tests"), None)
            outcomes.append(check_undeclared_routes(root, tests_outcome))
        except Exception as e:
            from tools.verification import VerificationOutcome
            logger.warning(f"  ⚠️  undeclared_route raised: {e}")
            outcomes.append(VerificationOutcome.not_run(
                "undeclared_route",
                detail=f"the check itself raised {type(e).__name__}: {e}"))

        # The one check that localises a defect to a file OTHER than the one it
        # is reported in. `module_ref` says `backend.services` is missing
        # `get_suppliers`; the 500 that results names `backend/routes.py`,
        # because that is where the call is written. Recorded here so
        # `_refine_and_remediate` can repair the file that must GAIN the name —
        # on 2026-09-02 these findings were advisory text, both repair passes
        # rewrote the correct file, and the build shipped 21 of 22 endpoints
        # returning 500 with the fix named in every finding.
        for outcome in outcomes:
            if outcome.check == "module_ref":
                self._module_ref_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check == "sql_schema":
                self._sql_schema_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check == "call_arity":
                self._call_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check == "cli_smoke":
                # A CLI that crashes when actually invoked. It published no
                # target at all until 2026-09-10, so row 4 shipped a renamer
                # that raised on every rename with nothing to repair it — and
                # before that the check never ran a subcommand, so there was
                # not even a finding to carry.
                self._cli_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check in ("streamlit_smoke", "dash_smoke"):
                # Their targets are PROJECT-relative (`helpers.py`); every
                # repair path here is OUTPUT_DIR-relative (`proj/helpers.py`),
                # and the debugger given a bare name opens nothing.
                for rel, notes in (outcome.evidence.get("repair_targets") or {}).items():
                    key = f"{root}/{rel}"
                    self._ui_targets.setdefault(key, []).extend(notes or [])
            elif outcome.check == "generated_tests":
                # Phase 26.5. The most-failing check in the corpus — 58 of 70
                # builds — and the only failing check with no repair channel at
                # all. `_retest_files` regenerates `tests/test_<stem>.py` for a
                # repaired SOURCE file, so a build's own `test_api.py` or
                # `conftest.py` was unreachable however it failed.
                #
                # The targets arrive pre-filtered: empty whenever anything in
                # the run was raised inside the product.
                self._shipped_test_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
                self._shipped_test_output = outcome.evidence.get("stdout") or ""
                # Carried so the channel can say WHY it repaired nothing. Live
                # row 4 refused correctly and silently, and a silent refusal
                # reads like a block that never ran.
                self._shipped_test_source_defect = bool(
                    outcome.evidence.get("source_defect"))
            elif outcome.check == "await_sync":
                self._await_targets = dict(
                    outcome.evidence.get("await_targets") or {})
            elif outcome.check == "removed_api":
                # Only the names with an exact drop-in are worth a repair
                # channel; the rest are reported and left for a person.
                self._removed_api_targets = (
                    dict(outcome.evidence.get("repair_targets") or {})
                    if outcome.evidence.get("repairable") else {})
            elif outcome.check == "route_presence":
                self._route_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check == "dead_events":
                # The only one of the four whose target is the file the finding
                # is reported in — and it was still missed, because nothing
                # published it. `main.py` WAS repaired during that build, for an
                # unrelated import error, and the repair left the dead handler
                # alone because no channel carried it.
                self._dead_event_targets = dict(
                    outcome.evidence.get("repair_targets") or {})
            elif outcome.check == "schema_attr":
                # One level in from `module_ref`: that one asks whether the name
                # exists, this one whether the model declares the field. Both
                # name a file that is not the file the traceback names.
                self._schema_attr_targets = dict(
                    outcome.evidence.get("repair_targets") or {})

        for outcome in outcomes:
            logger.info(f"  🧾 {outcome.summary()}")
            for finding in outcome.findings:
                logger.warning(f"     🚨 {finding}")

        # The web probe ran before this and reported its findings itself, so it
        # is recorded but NOT re-collected — the same defect must not be filed
        # twice under two check names. Recording it here rather than appending
        # from there preserves the replace-not-append rule: this list describes
        # the last run, and a reader can tell which run they are looking at.
        recorded = list(outcomes)
        smoke_outcome = getattr(self, "_smoke_outcome", None)
        if smoke_outcome is not None:
            recorded.insert(0, smoke_outcome)

        # Findings that describe the artifact not working stay advisory and
        # degrade the build. Findings from `generated_tests` are different in
        # kind: the suite is something the build *ships*, not something the
        # build *is*, and when another check has executed the artifact and found
        # it sound, a broken suite does not make the product broken.
        #
        # So when there is positive evidence the thing runs, those findings are
        # routed to the user as manual testing rather than counted against the
        # build. With no such evidence they stay advisory, because then they are
        # corroborating what the other checks already suspect.
        works = any(o.is_evidence_of_working for o in recorded)
        # Read by the final re-audit, which decides whether a test-suite finding
        # is a defect in this build or something to hand over for manual
        # testing. Recorded rather than recomputed so both decisions are made
        # from the same evidence.
        self._artifact_verified_working = works
        manual: list[str] = []
        counted = []
        #: check name -> the outcome as it reads AFTER routing. Only a check
        #: whose findings were *partly* routed appears here; see below for why
        #: a wholly-routed one must not.
        rewritten: dict = {}
        for outcome in outcomes:
            if works and outcome.check in self._MANUAL_WHEN_WORKING:
                manual.extend(outcome.findings)
                continue
            # A check can also route *some* of its findings, when only part of
            # what it reports is about the shipped suite rather than the
            # product. `module_ref` is the case: an undefined name in
            # `backend/routes.py` stops the application, and the identical
            # defect in `tests/test_routes.py` stops only that test. Whole-check
            # routing cannot express the difference, and getting it wrong either
            # way is a real cost — hiding the first, or degrading a working
            # build for the second.
            partial = outcome.evidence.get("manual_findings") or []
            if works and partial:
                routed = [f for f in outcome.findings if f in set(partial)]
                if routed:
                    manual.extend(routed)
                    kept = [f for f in outcome.findings if f not in set(partial)]
                    from tools.verification import Status, VerificationOutcome
                    if not kept:
                        # Nothing left that counts against the build: the check
                        # passes, and its findings live on as manual testing.
                        outcome = VerificationOutcome.verified(
                            outcome.check, detail=outcome.detail,
                            shape=outcome.shape,
                            evidence=dict(outcome.evidence),
                        )
                    else:
                        outcome = VerificationOutcome(
                            check=outcome.check, status=Status.FAILED,
                            shape=outcome.shape, detail=outcome.detail,
                            findings=kept, evidence=dict(outcome.evidence),
                        )
                    rewritten[outcome.check] = outcome
            counted.append(outcome)

        self._manual_checks = manual
        if manual:
            logger.info(
                f"  🧑‍🔬 {len(manual)} finding(s) do not affect a build that "
                "has been shown to work — handing them to the user as manual "
                "testing rather than marking the build degraded"
            )

        try:
            # Replace, do not append. This runs twice — once before remediation
            # and once in the final re-audit — and appending listed every check
            # twice, leaving a reader unable to tell which run they were looking
            # at or whether a repair had changed anything. The last run is the
            # one that describes the shipped artifact.
            #
            # Written AFTER routing, and this ordering is load-bearing. It used
            # to be written before, so a check whose findings were all handed to
            # manual testing was still recorded `failed` — and the record is
            # what `GET /jobs/{id}/status` serves and what
            # `run_live_matrix.verification_verdict` judges a matrix row on.
            # A build that works and ships one test file with a bad import
            # therefore failed its row, which is §4.26's decision undone by the
            # driver rather than by the pipeline.
            #
            # Only a *partly* routed check is rewritten. A wholly routed one
            # (`generated_tests`) stays `failed` on purpose: the driver excludes
            # it by name and prints "for manual testing: generated_tests", which
            # is the shape a passing row takes when its suite is broken. Calling
            # it `verified` here would delete that signal.
            result.verification_outcomes = [
                rewritten.get(o.check, o).to_dict() for o in recorded
            ]
        except Exception:
            pass

        return collect_findings(counted)

    #: Checks whose failure is not a verdict on the artifact itself, provided
    #: something else executed the artifact and found it sound.
    #:
    #: `feature_coverage` joined this list on 2026-09-01, measured rather than
    #: assumed. It is a static word-match: it asks whether any meaningful word
    #: of a requested feature appears in a name the artifact exposes. Run across
    #: 39 corpus projects instead of the 5 it had been tuned on, **roughly two
    #: thirds of its findings were false** — "read CSV/Excel data" reported
    #: missing from a project calling `pd.read_csv`, "drag-and-drop boards"
    #: reported missing from a React app that implements them in JSX. Widening
    #: the vocabulary was measured too (module stems, called attributes, JS
    #: declarations) and fixed only 6 of 34, so this is not a tuning problem.
    #:
    #: Those findings used to reach the remediation advisory, which drives an
    #: LLM — spending real tokens telling the repairer to build what already
    #: exists, the same misdirection §0.-5.2 fixed in `module_ref`. Routed here,
    #: they become a note to the reader whenever something actually executed the
    #: artifact and found it sound.
    #:
    #: When nothing executed it, they still count, and they should: an empty
    #: build of architect stubs (`bookmark_manager_de756d20`) has no working
    #: evidence, and a static check is then the only signal there is.
    _MANUAL_WHEN_WORKING = ("generated_tests", "feature_coverage")

    def _hand_over_test_suite_findings(
        self, issues: list, advisory: list
    ) -> tuple:
        """
        Move test-suite findings to manual testing once the build is verified.

        Called only at the end, after the tester has run and repair has had
        every pass it was going to get. Until then these are ordinary issues
        and they drive repair, because a failing test is often the only sign
        that the code under test is wrong.

        What this decides is the ending. If the suite still does not run and
        something has executed the application and found it sound, the two
        facts are independent: the product works, and the tests shipped beside
        it do not. That goes to the user as manual testing. With no evidence
        the artifact works it stays outstanding, because then it corroborates
        what the other checks already suspect.
        """
        findings = list(getattr(self, "_test_suite_issues", []) or [])
        if not findings or not getattr(self, "_artifact_verified_working", False):
            return issues, advisory

        issues   = [i for i in issues if i not in findings]
        advisory = [a for a in advisory if a not in findings]

        already = list(getattr(self, "_manual_checks", []) or [])
        handed_over = [f for f in findings if f not in already]
        self._manual_checks = already + handed_over

        logger.info(
            f"  🧑‍🔬 The application was verified; {len(handed_over)} "
            "test-suite finding(s) go to the user for manual testing rather "
            "than counting against the build"
        )
        return issues, advisory

    def _detect_shapes(self, root: str):
        """Every shape this project contains, or None if it cannot be read."""
        try:
            import config
            from tools.build_shape import detect_shapes
            project_dir = Path(config.OUTPUT_DIR) / root
            if not project_dir.is_dir():
                return None
            return detect_shapes(project_dir, rel_to=config.OUTPUT_DIR)
        except Exception as e:
            logger.warning(f"  ⚠️  Shape detection failed: {e}")
            return None

    def _route_definition_file(self, root: str) -> str:
        """
        The generated file a "no routes at all" repair should be aimed at.

        Prefer the file that already defines a router, since that is where the
        handlers belong; fall back to the entry point, which is where a missing
        `include_router` lives. Returns an OUTPUT_DIR-relative path, the way the
        rest of the pipeline spells them, or "" when neither can be found.
        """
        try:
            import config
            project_dir = Path(config.OUTPUT_DIR) / root
            if not project_dir.exists():
                return ""
        except Exception:
            return ""

        entry = ""
        for path in sorted(project_dir.rglob("*.py")):
            if "__pycache__" in str(path):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            rel = str(path.relative_to(Path(config.OUTPUT_DIR))).replace("\\", "/")
            if "APIRouter(" in text:
                return rel
            if "FastAPI(" in text and not entry:
                entry = rel
        return entry

    # ── Phase 22: runtime smoke test (no LLM, no quota cost) ──────────────────

    def _smoke_test_runtime(self, result: BuildResult) -> list[str]:
        """
        Boot the generated app and call every route it declares.

        This is the first check in the pipeline that asks the user's question —
        "does the app respond?" — rather than "does the file import?". The
        todo_app build passed debug 3/3 with an endpoint that raised on every
        request, because the offending import sat inside a handler body and
        nothing ever sent a request.

        Findings used to be advisory only — "issues the repair passes cannot
        fix". That was true of the summary string and false of the failure
        behind it: a handler raising on every request is exactly what an LLM
        repair pass can fix, given the traceback. `self._smoke_runtime_errors`
        is set here so remediation can aim one.

        Never raises.
        """
        from tools.verification import VerificationOutcome

        self._smoke_runtime_errors = {}
        # The web probe is the most important check in the pipeline and the only
        # one that never said what it did. It returned a bare list, so its
        # result lived in the server log and nowhere else — which is why
        # run_live_matrix.py has to tell an operator to grep for it, and why the
        # matrix has never been able to evaluate the second half of its own pass
        # criterion. `_verify_other_shapes` records this alongside the rest.
        self._smoke_outcome = None
        # 31.10: the probes themselves, kept so a refine's regression gate can
        # compare route CONTENT, which the outcome above does not carry. This
        # is reset per call, so after remediation it holds the final run.
        self._last_smoke = None
        root = result.architecture.get("root_folder", "")
        if not root:
            return []

        try:
            from tools.runtime_smoke import fatal_reason, smoke_test_app
            smoke = smoke_test_app(root)
            self._last_smoke = smoke
        except Exception as e:
            logger.warning(f"  ⚠️  Runtime smoke test failed to run: {e}")
            self._smoke_outcome = VerificationOutcome.not_run(
                "runtime_smoke",
                detail=f"the probe itself raised {type(e).__name__}: {e}",
            )
            return []

        # Record it on the build so the documenter and API can report it.
        try:
            result.smoke_summary = smoke.summary()
        except Exception:
            pass

        if not smoke.ran or not smoke.entry:
            # "No web entry point" is two different answers wearing one log line.
            #
            # For a CLI tool or a library it is correct and complete: there is no
            # web app, so the web probe has nothing to say. For a project that
            # DOES contain a web app the probe could not find, it means the build
            # went unverified — and that is what shipped on row 4, where the app
            # sat in `bulk_file_renamer/` while the search looked in `backend/`,
            # `src/` and the root. Both returned `[]`, which the pipeline reads
            # as "clean".
            #
            # Ask the shape detector which one this is and say so.
            shapes = self._detect_shapes(root)
            if shapes is not None and shapes.is_web and smoke.harness_error:
                # The sandbox failed, not the app. Unverified — degraded — but
                # never fatal, and worded to match no UNUSABLE_MARKERS phrase:
                # the old finding below does, so the text fallback would have
                # called a working app `unusable` from a Docker error.
                entry = shapes.primary_web_entry
                where = entry.path if entry else "unknown"
                logger.warning(f"  🚨 The sandbox failed while probing {where}: "
                               f"{smoke.harness_error[:160]} — UNVERIFIED")
                finding = (
                    f"the verification sandbox failed before it could probe the "
                    f"web application at {where} ({smoke.harness_error[:160]}), "
                    f"so none of its endpoints have been checked"
                )
                self._smoke_outcome = VerificationOutcome.not_run(
                    "runtime_smoke", shape=shapes.describe(),
                    detail=f"the sandbox failed while probing {where}",
                    findings=[finding],
                )
                return [finding]
            if shapes is not None and shapes.is_web:
                entry = shapes.primary_web_entry
                where = entry.path if entry else "unknown"
                logger.warning(
                    f"  🚨 A web app was found at {where} but the probe could not "
                    f"boot it — this build is UNVERIFIED"
                )
                finding = (
                    f"a web application exists at {where} but could not be "
                    f"started for verification, so none of its endpoints have "
                    f"been checked"
                )
                self._smoke_outcome = VerificationOutcome.not_run(
                    "runtime_smoke", shape=shapes.describe(),
                    detail=f"a web app was found at {where} and the probe "
                           f"could not boot it",
                    findings=[finding],
                ).mark_fatal(fatal_reason(smoke, web_expected=True))
                return [finding]
            what = shapes.describe() if shapes is not None else "unknown"
            logger.info(
                f"  ℹ️  No web entry point, and none expected for this build "
                f"({what}) — the web probe does not apply"
            )
            # Say that plainly in the stored summary too. SmokeResult's own text
            # is "smoke test did not run (no FastAPI entry point found)", which
            # is accurate about the probe and misleading about the build: for a
            # CLI it reads as a failure when the answer is "does not apply".
            try:
                result.smoke_summary = (
                    f"not applicable — this build is {what}, with no web app to probe"
                )
            except Exception:
                pass
            self._smoke_outcome = VerificationOutcome.not_applicable(
                "runtime_smoke", shape=what,
                detail="this build ships no web application to probe",
            )
            return []

        if smoke.timed_out:
            # Already probed twice (tools/runtime_smoke.py). Still fatal — an
            # app nobody can wait for is an app nobody can use — but no repair
            # is aimed anywhere: a timeout produces no traceback, so there is no
            # frame to blame, and guessing one would point a repair channel at a
            # file whose only evidence is that the machine was busy.
            logger.warning(f"  🚨 App {smoke.error[:200]}")
            finding = (
                f"the application {smoke.error[:200]}. Every endpoint is "
                f"unreachable."
            )
            self._smoke_outcome = VerificationOutcome.failed(
                "runtime_smoke", [finding], shape="web_api",
                detail=f"the app at {smoke.entry} did not answer in time",
                evidence={"entry": smoke.entry},
            ).mark_fatal(fatal_reason(smoke, web_expected=True))
            return [finding]

        if not smoke.app_loaded:
            logger.warning(f"  🚨 App failed to boot: {smoke.error[:200]}")
            # A build whose app never loads is the worst outcome there is, and
            # it used to be the one nothing tried to fix: the finding went into
            # the advisory list while a single broken route — strictly less
            # damage — was repaired. When the traceback names a generated file,
            # aim a repair at it exactly as a 5xx does.
            blame = smoke.blame_file
            if blame:
                blame, note = self._redirect_blame_to_definition(
                    root, blame, smoke.error
                )
                if note:
                    logger.info(f"  \U0001f9ed {note}")
                path = f"{root}/{blame}" if not blame.startswith(root) else blame
                self._smoke_runtime_errors[path] = (
                    f"the app does not start — importing it raises: "
                    f"{self._trim_keeping_frames(smoke.error)}"
                )
            finding = (
                f"the application does not start: {smoke.error[:200]}. "
                f"Every endpoint is unreachable."
            )
            self._smoke_outcome = VerificationOutcome.failed(
                "runtime_smoke", [finding], shape="web_api",
                detail=f"the app at {smoke.entry} raises while being imported",
                evidence={"entry": smoke.entry},
            ).mark_fatal(fatal_reason(smoke, web_expected=True))
            return [finding]

        if not smoke.probes:
            # An app that boots and declares NO routes used to return `[]` here
            # — no issue, no advisory, not even the summary line below — and was
            # therefore indistinguishable from a clean run. This is the literal
            # empty build: §4.20 shipped exactly it, a routes.py of five
            # try/except ImportError blocks that left the router with nothing on
            # it, and every gate went green.
            #
            # A web app with no endpoints has not been verified; it has been
            # found empty. Say so, and aim a repair at the file that should have
            # defined them.
            logger.warning("  🚨 App boots but declares NO routes — nothing to serve")
            routes_file = self._route_definition_file(root)
            if routes_file:
                self._smoke_runtime_errors[routes_file] = (
                    "the application starts but exposes no HTTP routes at all. "
                    "Either no route handler is defined, or the router is never "
                    "included on the app with app.include_router(...)."
                )
            finding = (
                "the application starts but declares no routes, so it serves "
                "nothing. Every requested endpoint is missing."
            )
            self._smoke_outcome = VerificationOutcome.failed(
                "runtime_smoke", [finding], shape="web_api",
                detail=f"the app at {smoke.entry} boots and declares 0 routes",
                evidence={"entry": smoke.entry, "routes_total": 0},
            ).mark_fatal(fatal_reason(smoke, web_expected=True))
            return [finding]

        logger.info(f"  🔥 Runtime smoke test: {smoke.summary()}")
        for probe in smoke.probes:
            mark = "✅" if probe.ok else "🚨"
            logger.info(f"     {mark} {probe.method:6} {probe.path} → {probe.status}")

        failures = smoke.failures
        evidence = {
            "entry": smoke.entry,
            "routes_ok": smoke.passed,
            "routes_total": smoke.total,
        }
        if not failures:
            # Positive evidence, and the first time it has been recorded
            # anywhere but the log: this app was booted and every route it
            # declares answered without a server error.
            self._smoke_outcome = VerificationOutcome.verified(
                "runtime_smoke", shape="web_api",
                detail=smoke.summary(), evidence=evidence,
            )
            return []

        # Aim a repair: the outermost project frame is the handler that was
        # called, which is where the mistake lives even when the exception
        # surfaces deeper in. Files are keyed the way the rest of the pipeline
        # spells them — relative to OUTPUT_DIR, root folder included.
        for probe in failures:
            blame = probe.blame_file
            if not blame:
                continue
            blame, note = self._redirect_missing_field_to_definition(
                root, blame, probe.error
            )
            if note:
                logger.info(f"  \U0001f9ed {note}")
            path = f"{root}/{blame}" if not blame.startswith(root) else blame
            existing = self._smoke_runtime_errors.get(path, "")
            entry = (
                f"{probe.method} {probe.path}"
                f"{' (all fields)' if probe.full else ''} → "
                f"{probe.status or 'no response'}: "
                f"{self._trim_keeping_frames(probe.error)}"
            )
            self._smoke_runtime_errors[path] = (
                f"{existing}\n{entry}" if existing else entry
            )
        # A failure no project frame names aimed nowhere, and "every endpoint
        # 500s" became "documented, not retried". When EVERY route fails with
        # ONE identical error and no probe names a project file, the fault is
        # in how the app is assembled, which lives in the entry module. Row 7
        # `7162cc4d` (2026-09-29) passed `app.add_middleware(` a STRING, so
        # every request raised `'str' object is not callable` inside Starlette
        # and both remediation passes repaired nothing. Measured before wiring:
        # of the 4 corpus builds whose every route fails, it fires on that one
        # only; the other three already blame a handler.
        app_wide = self._app_wide_failure(smoke)
        if app_wide and smoke.entry:
            path = (f"{root}/{smoke.entry}"
                    if not smoke.entry.startswith(root) else smoke.entry)
            self._smoke_runtime_errors.setdefault(path, (
                f"EVERY route ({smoke.total} probed) fails with the same error "
                f"and the traceback names no project file, so it is raised by "
                f"the framework while running the app as {smoke.entry} "
                f"assembles it (middleware, exception handlers, startup/"
                f"lifespan, mounts), not by any route handler: {app_wide}"
            ))
            logger.info(f"  \U0001f9ed every route fails the same way with no "
                        f"project frame; aiming the repair at {smoke.entry}")

        # Label the full probe here too. verify_corpus.py did it from the
        # start and this line did not, so a route that failed both ways read as
        # the same endpoint printed twice — "POST /products/ → 500, POST
        # /products/ → 500" — in the report the user actually receives.
        # `failures` now drops the exact repeats, but a route that fails the
        # two requests DIFFERENTLY still produces two entries, and the reader
        # has to be able to tell which request each one describes.
        detail = ", ".join(
            f"{p.method} {p.path}{' (all fields)' if p.full else ''} → "
            f"{p.status or 'no response'}" for p in failures[:5]
        )
        finding = (
            f"{len(failures)} of {smoke.total} endpoint(s) return a server error when "
            f"called: {detail}. These fail at request time, which the import check "
            f"cannot see."
        )
        outcome = VerificationOutcome.failed(
            "runtime_smoke", [finding], shape="web_api",
            detail=smoke.summary(), evidence=evidence,
        )
        # Some routes answering is a build with broken endpoints; none answering
        # is a build that does not work. Only the second is `unusable`.
        reason = fatal_reason(smoke, web_expected=True)
        if reason:
            outcome.mark_fatal(reason)
        self._smoke_outcome = outcome
        return [finding]

    @staticmethod
    def _app_wide_failure(smoke) -> str:
        """The shared error when the whole app, not a handler, is broken.

        Non-empty only when every probe failed, they all failed with one
        identical error, and none of them names a project file. Anything less
        is a handler's fault, and the per-route blame above owns it.
        """
        failures = list(getattr(smoke, "failures", None) or [])
        if not failures or getattr(smoke, "passed", 1) != 0:
            return ""
        if any(p.blame_file for p in failures):
            return ""
        errors = {(p.error or "").strip() for p in failures}
        if len(errors) != 1:
            return ""
        return next(iter(errors))

    @staticmethod
    def _defer_to_definitions(runtime_errors: dict,
                              missing_definitions: dict) -> tuple:
        """`(runtime_errors without superseded lines, lines deferred)`.

        A line is superseded when its error is a missing attribute or import
        of a name `module_ref` has already filed against the same module --
        the definition channel adds it, and the runtime channel acting too
        rewrites the caller around a name about to exist.
        """
        pending = set()
        for findings in (missing_definitions or {}).values():
            for f in findings:
                m = re.search(r"`([\w.]+)\.(\w+)` is read", str(f))
                if m:
                    pending.add((m.group(1).split(".")[-1], m.group(2)))
        if not pending:
            return dict(runtime_errors or {}), 0
        kept, deferred = {}, 0
        for path, text in (runtime_errors or {}).items():
            lines = []
            for line in str(text).split("\n"):
                hit = re.search(
                    r"module '([\w.]+)' has no attribute '(\w+)'"
                    r"|cannot import name '(\w+)' from '([\w.]+)'", line)
                if hit:
                    mod = (hit.group(1) or hit.group(4)).split(".")[-1]
                    name = hit.group(2) or hit.group(3)
                    if (mod, name) in pending:
                        deferred += 1
                        continue
                lines.append(line)
            if any(ln.strip() for ln in lines):
                kept[path] = "\n".join(lines)
        return kept, deferred

    def _redirect_blame_to_definition(
        self, root: str, blame: str, error: str
    ) -> tuple:
        """
        A boot failure about an imported name belongs to the file that defines it.

        The three blame rules that existed all point at a frame. This one cannot:
        matrix row 2's `routes.py` does

            from services import BookmarkOut          # a PLAIN class
            @router.get(..., response_model=List[BookmarkOut])

        and FastAPI raises while importing routes.py, so every frame names
        routes.py. But routes.py is right — `BookmarkOut` simply is not a Pydantic
        model, and the fix is in services.py. Aiming the repair at routes.py and
        telling it "the bug is in THIS file, do not make the other module
        tolerate it" instructs the model away from the only fix that works, which
        is exactly what was observed: both models produced something the guards
        rejected.

        So: if the blamed file merely IMPORTS a name the error complains about,
        and that name comes from another generated module, repair that module.

        Returns `(path, note)` — the original blame unchanged when no such name
        is found, so a genuine in-file bug keeps the frame-based rule.
        """
        try:
            import config
            from tools.code_patcher import imported_symbols

            project_dir = Path(config.OUTPUT_DIR) / root
            blamed = project_dir / blame
            if not blamed.is_file():
                return blame, ""
            symbols = imported_symbols(blamed.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            return blame, ""

        for symbol, module in symbols.items():
            if symbol not in error:
                continue
            # `services` -> backend/services.py, next to the file that imports it,
            # or anywhere in the project. Only generated modules qualify: a
            # complaint naming `List` must not send a repair into typing.
            leaf = module.split(".")[-1] + ".py"
            for candidate in (blamed.parent / leaf, project_dir / leaf):
                if not candidate.is_file() or candidate == blamed:
                    continue
                rel = str(candidate.relative_to(project_dir)).replace(chr(92), "/")
                return rel, (
                    f"{blame} only imports `{symbol}` from `{module}`; "
                    f"repairing {rel}, which defines it"
                )
        return blame, ""

    # An AttributeError names the class and the attribute, and nothing else.
    _ATTR_ERROR = re.compile(
        r"['\"]?(\w+)['\"]? object has no attribute ['\"](\w+)['\"]"
    )

    # How alike two field names have to be before one is read as a misspelling
    # of the other. Judgment, not measurement — but calibrated against the three
    # live cases it has to separate, and asserted in the suite so a change to it
    # has to face them: contact/contact_email is 0.70, sku against ProductBase's
    # closest field is 0.29, direction against StockMovementBase's is 0.53.
    _RENAME_SIMILARITY = 0.6

    def _redirect_missing_field_to_definition(
        self, root: str, blame: str, error: str
    ) -> tuple:
        """
        The fourth blame rule, applied to a request-time failure.

        `_redirect_blame_to_definition` handles this for a boot failure. A 500
        never reached it, so an `AttributeError` naming a class defined in
        `schemas.py` sent the repair to `routes.py` — which can rename the read
        or silence it, and can never add the field that is missing. That is what
        the live measurement caught the debugger doing: `prod.sku` became
        `data.get("sku")`, a silent None into a NOT NULL column, and it scored
        HIGHER than the correct repair.

        The two cases need opposite targets, and the model itself separates
        them:

          * `sup.contact` where the model declares `contact_email` — a
            misspelling. Repair it where it is read; §0.7 proved the model does
            this correctly once it can see the definition.
          * `prod.sku` where the model declares nothing like it — the field is
            genuinely absent, and no edit to `routes.py` can invent it. Repair
            the file that defines the class.

        Returns `(path, note)`, the blame unchanged when nothing applies — so a
        failure that is not this shape keeps the frame-based rule.
        """
        try:
            match = self._ATTR_ERROR.search(error or "")
            if not match:
                return blame, ""
            class_name, attr = match.group(1), match.group(2)

            from tools.schema_attr_check import find_model_definition
            defining_file, fields = find_model_definition(root, class_name)
            if not defining_file:
                return blame, ""

            rel = defining_file
            if rel.startswith(f"{root}/"):
                rel = rel[len(root) + 1:]
            if rel == blame:
                return blame, ""              # already aimed at the definition

            if attr in fields:
                return blame, ""              # the field exists; not this rule

            close = difflib.get_close_matches(
                attr, list(fields), n=1, cutoff=self._RENAME_SIMILARITY
            )
            if close:
                return blame, ""              # a misspelling, repairable in place

            return rel, (
                f"`{class_name}` declares no `{attr}` and nothing like it "
                f"({', '.join(fields) or 'no fields'}); repairing {rel}, which "
                f"defines it, rather than {blame}, which only reads it"
            )
        except Exception:
            return blame, ""

    _RUNTIME_ERROR_CHARS = 400

    @classmethod
    def _trim_keeping_frames(cls, error: str) -> str:
        """
        Trim a probe error without losing the `(at file:line in func)` suffix.

        `error[:400]` cut from the head, which is where the exception message is
        — and left the frame chain, which is at the tail, to be dropped first.
        That chain is what `_generate_targeted_runtime_fix` parses to decide
        which block to repair, so cutting it silently downgrades every long
        error to a whole-file rewrite. Keep both ends and drop the middle.
        """
        text = (error or "").strip()
        if len(text) <= cls._RUNTIME_ERROR_CHARS:
            return text

        match = re.search(r"\s*\(at [^)]+\)\s*$", text)
        if not match:
            return text[:cls._RUNTIME_ERROR_CHARS]

        frames = match.group(0).strip()
        head_room = cls._RUNTIME_ERROR_CHARS - len(frames) - 3
        if head_room < 80:
            # A frame chain that long IS the useful part; keep it and a stub of
            # the message rather than dropping the anchor to fit the message.
            return text[:80] + " … " + frames
        return text[:head_room] + " … " + frames

    def _quota_available(self) -> bool:
        """True when at least one Groq model still has usable daily quota."""
        try:
            import llm_client
            return not llm_client.is_quota_exhausted()
        except Exception:
            return True   # can't tell → assume yes, the call itself will decide

    def _retest_files(self, result: BuildResult, paths: list[str]) -> None:
        """
        Re-run the tester over `paths` only, merging the fresh TestResults into
        result.test_results by file_path.

        Scoping the re-test to repaired files is what keeps remediation
        affordable: the tester spends up to MAX_TEST_FIXES LLM calls per file,
        so re-testing untouched files reproduces known failures at full cost.
        Results for untouched files are preserved so the aggregate test score
        still reflects the entire project.
        """
        fresh = self.tester.run(
            paths,
            result.architecture,
            debug_results=result.debug_results,
        )

        by_path = {
            getattr(r, "file_path", ""): r
            for r in result.test_results
        }
        for r in fresh:
            key = getattr(r, "file_path", "")
            # The tester appends a synthetic "frontend/" entry for Vitest runs.
            # Keep whichever entry we already had unless this pass produced a
            # real result for the same key.
            if key:
                by_path[key] = r
        result.test_results = list(by_path.values())

    #: Phase 26.5. How many shipped test files get a repair attempt in one pass,
    #: one LLM call each. A shipped suite is normally one or two files; the cap
    #: exists so a project shipping twenty cannot turn a single pass into twenty
    #: calls on a check whose findings do not count against the build anyway.
    _MAX_SHIPPED_TEST_FILES = 3

    def _repair_shipped_tests(self, result: BuildResult) -> list[str]:
        """
        Repair the test files the build SHIPS, when the suite is what is broken.

        `generated_tests` fails on 58 of the 70 corpus builds and was the only
        failing check with nowhere to send the failure. `_retest_files` looks
        like the channel and is not: it re-runs the TESTER over repaired SOURCE
        files, which regenerates `tests/test_<stem>.py`. A suite the architect
        wrote — `tests/test_api.py`, `conftest.py` — is reached by neither, so
        however it failed, nothing ever tried to fix it.

        Two rules, both load-bearing:

        * **Only test-attributed failures.** The targets arrive empty whenever
          any failure in the run was raised inside the product
          (`tools/generated_tests._classify`). Rewriting a test to agree with a
          real bug removes the only signal the bug exists, and that is worse
          than leaving the suite red — `tools/test_blame.py` exists for exactly
          this decision, and the tester's own loop makes it the same way.
        * **Proven by execution** (26.2's rule, and for the same reason). The
          repair is kept only if re-running the very check that reported the
          failure shows fewer failures and no fewer passes. A rewrite that
          parses, satisfies `accept_test_reply` and still leaves the suite red
          has proven nothing, and one that makes it redder is a regression.
          Measured before and after by the same call, because a "before" read a
          different way is how 26.2 first scored a broken repair as proven.

        The verdict is untouched: `generated_tests` stays in
        `_MANUAL_WHEN_WORKING`, so a suite this fails to fix still reaches the
        user as manual testing rather than as a failed build.
        """
        def skip(reason: str, say: bool = True) -> list:
            """
            Record WHY nothing was repaired, and say so out loud.

            Live row 4 is why this exists. The channel behaved perfectly — both
            failures were `AttributeError` raised in `main.py`, so it refused to
            touch the tests — and it logged NOTHING, which is indistinguishable
            in the log from the block never running or throwing. That is the
            §0.7 shape in code written to avoid it: an empty result meaning
            several different things. `_shipped_test_skip_reason` is the
            machine-readable half so a test can tell those cases apart too.
            """
            self._shipped_test_skip_reason = reason
            if say:
                logger.info(f"  🧪 Not repairing the shipped test suite: {reason}")
            return []

        self._shipped_test_skip_reason = ""
        targets = dict(getattr(self, "_shipped_test_targets", {}) or {})
        if not targets:
            # A suite that PASSED is not news, so that one stays quiet. A suite
            # that failed and offered nothing to repair is exactly what a reader
            # needs told, and the two used to look identical.
            if not getattr(self, "_shipped_test_output", ""):
                return skip("the suite did not fail", say=False)
            if getattr(self, "_shipped_test_source_defect", False):
                return skip(
                    "its failures were raised inside the product, not in the "
                    "tests — the debugger repairs that, and rewriting a test "
                    "here could only teach it to accept the bug")
            return skip(
                "no failure was attributed to a file this build ships "
                "(assertions are ambiguous by design and are never targeted)")

        # Phase 27.4 (user decision, 2026-09-19). Placed AFTER the checks
        # above, so every earlier reason still means what it meant; only the
        # part that spends tokens is off. The live refine of 2026-09-19 spent
        # ~13K of its 17.5K tokens here and both attempts were reverted. A
        # refine is a small, targeted change; the suite it inherited stays
        # manual testing, as on any build whose app ran clean.
        if getattr(result, "is_refine", False):
            return skip(REFINE_SKIPS_SHIPPED_TESTS)

        root = result.architecture.get("root_folder", "")
        if not root:
            return skip("the build records no root folder")

        if not self._quota_available():
            return skip(
                "there is no quota left to repair it — handing it over as "
                "manual testing")

        try:
            from tools.file_writer import read_file, create_file
            from tools.generated_tests import run_generated_tests
            from tools.repair_guard import accept_test_reply
        except Exception as e:
            return skip(f"its repair tools are unavailable ({e})")

        def score(outcome):
            """`(failures, passes)` as the check measured them, or None."""
            counts = (getattr(outcome, "evidence", None) or {}).get("counts")
            if not counts:
                return None
            return (
                int(counts.get("failed", 0)) + int(counts.get("error", 0)),
                int(counts.get("passed", 0)),
            )

        before = score(run_generated_tests(root))
        if before is None:
            return skip(
                "it reports no tally to compare against, so nothing could "
                "prove a repair worked")
        if before[0] == 0:
            return skip("it passes now — an earlier repair already fixed it")

        # The same two contexts the tester gives its own repairs: without the
        # real endpoint paths a rewritten test invents them.
        routes_context = ""
        try:
            routes_context = (
                "\nROUTES (exact endpoint paths + function names):\n"
                + read_file(f"{root}/backend/routes.py")[:1200])
        except Exception:
            pass
        main_context = ""
        try:
            main_context = (
                "\nMAIN.PY:\n" + read_file(f"{root}/backend/main.py")[:600])
        except Exception:
            pass

        failure_output = (getattr(self, "_shipped_test_output", "") or "")[-4000:]
        repaired: list[str] = []

        for rel in sorted(targets)[:self._MAX_SHIPPED_TEST_FILES]:
            path = f"{root}/{rel}"
            try:
                current = read_file(path)
            except Exception:
                continue

            reasons = "; ".join(targets[rel][:3])
            logger.info(f"  🧪 [{rel}] Repairing the shipped test file — {reasons}")

            try:
                fixed = self.tester._fix_tests(
                    path, current, failure_output, routes_context, main_context)
            except GroqDailyQuotaError:
                raise
            except Exception as e:
                logger.warning(f"  ⚠️  [{rel}] test repair call failed: {e}")
                continue

            if not fixed:
                continue
            ok, why = accept_test_reply(current, fixed)
            if not ok:
                logger.warning(f"  ⚠️  [{rel}] rejecting the repair: {why}")
                continue

            create_file(path, fixed)
            after = score(run_generated_tests(root))
            if after is None:
                logger.warning(
                    f"  ↩️  [{rel}] reverting: re-running the suite produced no "
                    f"tally, so the repair is NOT proven by execution")
                create_file(path, current)
                continue
            if after[0] >= before[0] or after[1] < before[1]:
                logger.warning(
                    f"  ↩️  [{rel}] reverting: {before[0]} failing/{before[1]} "
                    f"passing before, {after[0]}/{after[1]} after — the repair "
                    f"is not proven by execution")
                create_file(path, current)
                continue

            logger.info(
                f"  ✅ [{rel}] Repaired and proven: {before[0]} failing/"
                f"{before[1]} passing → {after[0]}/{after[1]}")
            # The OUTPUT_DIR-relative form, which is what every other channel
            # puts in `repaired_files` and what the reader of the report sees.
            repaired.append(path)
            before = after
            if before[0] == 0:
                break

        return repaired

    def _refine_and_remediate(self, result: BuildResult) -> RemediationReport:
        """
        `_remediate`, then the Phase 27.0 rule: no executing evidence, no `done`.

        Applied here rather than inside `_remediate` because that has four
        exits. The one that mattered is "Verification clean — no remediation
        needed": a Streamlit app, which no verifier can run, has no findings,
        so it left there as `done`. Added after repair on purpose, so the
        finding never reaches an LLM pass. There is nothing to repair: it is a
        statement about the evidence, not about the code.
        """
        report = self._remediate(result)
        self._require_executing_evidence(result, report)
        return report

    def _recheck_ui(self, result: "BuildResult") -> dict:
        """
        Re-run streamlit_smoke and dash_smoke after a repair pass (27.6) and
        return the targets still failing, OUTPUT_DIR-relative. Zero tokens:
        it is the only thing that can say whether the repair worked.
        """
        from tools.dash_smoke import smoke_test_dash
        from tools.streamlit_smoke import smoke_test_streamlit
        root = result.architecture.get("root_folder", "")
        targets: dict = {}
        if root:
            for check in (smoke_test_streamlit, smoke_test_dash):
                outcome = check(root)
                for rel, notes in (outcome.evidence.get("repair_targets") or {}).items():
                    targets.setdefault(f"{root}/{rel}", []).extend(notes or [])
        self._ui_targets = dict(targets)
        return targets

    def _require_executing_evidence(self, result: BuildResult,
                                    report: RemediationReport) -> None:
        """Degrade the build if nothing that executes it passed. Never raises."""
        from tools.verification import (
            EXECUTING_CHECKS, NO_EXECUTION_FINDING, has_executing_evidence)
        recorded = list(getattr(result, "verification_outcomes", None) or [])
        try:
            # The RECORD, not `_artifact_verified_working`: the record is what
            # `/jobs/{id}/status`, the gallery and the matrix read, and a
            # record that failed to be written is no evidence either.
            if has_executing_evidence(recorded):
                return
        except Exception:
            pass
        # Something DID run it and it failed: that failure is already the
        # finding, and "nothing ran this build" would be false.
        ran_and_failed = any(
            isinstance(o, dict) and o.get("check") in EXECUTING_CHECKS
            and o.get("status") == "failed" for o in recorded)
        if not ran_and_failed and NO_EXECUTION_FINDING not in report.unresolved:
            report.unresolved = list(report.unresolved) + [NO_EXECUTION_FINDING]
        report.degraded = True
        logger.warning(
            "  🕳️  No check that executes the app passed — this build cannot be "
            "`done`; it finishes with context saying nothing ran it")

    def _remediate(self, result: BuildResult) -> RemediationReport:
        """
        Self-healing refinement pass. Replaces the old _assert_deployable() gate.

        NEVER raises (except GroqDailyQuotaError, which run() intercepts) — a
        build that produced code always proceeds to documentation and packaging.

        Strategy:
          1. Diagnose (repairable) + audit (advisory, static). Both clean →
             return immediately, the build stays `done`.
          2. Deterministic repair (free, no LLM): structural import surgery.
          3. Quota gate: if the daily quota is dead, stop here — spending the
             last tokens on repair would starve the handoff document.
          4. Up to REMEDIATION_MAX_PASSES LLM-backed passes: re-debug the failed
             files, then re-test ONLY those files so scores stay honest without
             paying to reproduce known failures.
          5. Report whatever is still broken.
        """
        report = RemediationReport()

        issues, failed_paths, diag_advisory = self._diagnose(result)

        # Static audit runs even when verification is clean: the todo_app build
        # scored debug 3/3 while shipping a function-body import of a module
        # that was never generated, placeholder files, and dangling frontend
        # imports. None of that is visible to the import/test gates.
        advisory = list(diag_advisory) + self._audit_generated_output(result)

        # Phase 22: actually run the app. Static analysis cannot tell a handler
        # that works from one that raises the moment a request arrives.
        smoke_advisory = self._smoke_test_runtime(result)
        advisory = advisory + smoke_advisory

        # …and run every OTHER shape this project contains. The web probe was
        # the only executing check in the pipeline, so a CLI tool was verified
        # by "the files import" — which by definition never runs what is under
        # `if __name__ == "__main__"` — and a static page by one regex.
        shape_advisory = self._verify_other_shapes(result)
        advisory = advisory + shape_advisory

        # Phase 23: a 5xx whose traceback names a generated file is repairable,
        # and used to be filed under "cannot be fixed" purely because the smoke
        # test ran after the diagnosis that decides what gets repaired. A build
        # shipped with three of five routes returning 500 while remediation
        # reported "no files were repaired this pass".
        runtime_errors = dict(getattr(self, "_smoke_runtime_errors", {}) or {})
        for path in runtime_errors:
            if path not in failed_paths:
                failed_paths.append(path)
        if runtime_errors:
            issues = list(issues) + [
                f"{len(runtime_errors)} file(s) raise at request time: "
                f"{', '.join(sorted(runtime_errors)[:4])}"
            ]

        # A name another module reads and this one does not define is repairable
        # for the same reason a 5xx is: the file is right there and the finding
        # already says what to add. It reaches the debugger through its own
        # channel because the file IMPORTS CLEANLY — every gate in `_debug_file`
        # passes it, so without this it is never looked at.
        missing_definitions = dict(getattr(self, "_module_ref_targets", {}) or {})
        for path in missing_definitions:
            if path not in failed_paths:
                failed_paths.append(path)
        if missing_definitions:
            issues = list(issues) + [
                f"{sum(len(v) for v in missing_definitions.values())} name(s) "
                f"other modules read are not defined in "
                f"{', '.join(sorted(missing_definitions)[:4])}"
            ]
        # A request-time failure that is ONLY "module X has no attribute N",
        # where N is a name the definition channel is about to add to X, is
        # that channel's to fix. Both used to act in the same pass: row 2 on
        # 2026-09-10 had its runtime repair rewrite `routes.get_db` to call
        # `main.get_connection()` (no `check_same_thread=False`) 41 seconds
        # before `module_ref` added the correct `crud.get_connection()`, and
        # five routes died on sqlite3's thread check. Deferred, not dropped:
        # the app is re-run after the pass, and a name the definition repair
        # failed to add comes back to the runtime channel then.
        runtime_raw = bool(runtime_errors)
        runtime_errors, deferred = self._defer_to_definitions(
            runtime_errors, missing_definitions)
        if deferred:
            logger.info(
                f"  \U0001f9ed {deferred} request-time failure(s) are missing "
                f"names the definition repair adds — deferred to it this pass")

        # And the same for a field the model does not declare. Row 3 on
        # 2026-09-03 failed on `product.price` with the finding naming both the
        # model and the fix, in a list that drives nothing.
        missing_fields = dict(getattr(self, "_schema_attr_targets", {}) or {})
        for path in missing_fields:
            if path not in failed_paths:
                failed_paths.append(path)
        if missing_fields:
            issues = list(issues) + [
                f"{sum(len(v) for v in missing_fields.values())} field(s) other "
                f"modules read are not declared in "
                f"{', '.join(sorted(missing_fields)[:4])}"
            ]

        # And a table the code queries that nothing creates. Repaired where the
        # other CREATE TABLEs are — never where the traceback points, which is
        # wherever the query happens to run.
        missing_tables = dict(getattr(self, "_sql_schema_targets", {}) or {})
        for path in missing_tables:
            if path not in failed_paths:
                failed_paths.append(path)
        if missing_tables:
            issues = list(issues) + [
                f"{sum(len(v) for v in missing_tables.values())} table(s) the "
                f"code queries are never created in "
                f"{', '.join(sorted(missing_tables)[:4])}"
            ]

        # And a startup handler the framework never calls. The only one of these
        # four whose file is the file the finding names — and the one that most
        # needs the channel anyway, because such a file imports cleanly, runs
        # cleanly, and passes every check that reads the source.
        dead_events = dict(getattr(self, "_dead_event_targets", {}) or {})
        for path in dead_events:
            if path not in failed_paths:
                failed_paths.append(path)
        if dead_events:
            issues = list(issues) + [
                f"{sum(len(v) for v in dead_events.values())} startup handler(s) "
                f"the supplied lifespan makes unreachable in "
                f"{', '.join(sorted(dead_events)[:4])}"
            ]

        # And an application that declares no routes at all. The file that must
        # gain the handlers is the one holding a bare router, which no traceback
        # names — such a file imports perfectly.
        missing_routes = dict(getattr(self, "_route_targets", {}) or {})
        for path in missing_routes:
            if path not in failed_paths:
                failed_paths.append(path)
        if missing_routes:
            issues = list(issues) + [
                f"the application declares no routes; "
                f"{', '.join(sorted(missing_routes)[:4])} must gain them"
            ]

        # An `await` on a plain `def` is repaired by deleting the word, so it
        # runs HERE rather than being sent to a model: deterministic, free, and
        # verified by re-running the check afterwards.
        await_targets = dict(getattr(self, "_await_targets", {}) or {})
        if await_targets:
            fixed_files = 0
            try:
                from tools.await_sync_check import repair_await, check_await_sync
                from tools.file_writer import read_file, create_file
                for path, callees in await_targets.items():
                    try:
                        before = read_file(path)
                    except Exception:
                        continue
                    after, n = repair_await(before, set(callees))
                    if n and after != before:
                        create_file(path, after)
                        fixed_files += 1
                        logger.info(
                            f"  ⏳ [{path}] Removed {n} await(s) on functions "
                            f"that are not async")
                root_now = result.architecture.get("root_folder", "")
                again = check_await_sync(root_now) if root_now else None
                if again is not None and again.ok:
                    self._await_targets = {}
                    logger.info("  ✅ Nothing awaits a non-async function now")
            except Exception as e:
                logger.warning(f"  ⚠️  await repair skipped: {e}")
        # A call to an API that no longer exists is a RENAME, so it runs here
        # too. `st.experimental_rerun()` -> `st.rerun()`: the arguments and the
        # return are the same, no model is needed to decide it, and asking the
        # prompt not to emit it did not work twice.
        removed_targets = dict(getattr(self, "_removed_api_targets", {}) or {})
        if removed_targets:
            try:
                from tools.removed_api_check import (
                    repair_removed_api, check_removed_api)
                from tools.file_writer import read_file, create_file
                renamed = 0
                for path in removed_targets:
                    try:
                        before = read_file(path)
                    except Exception:
                        continue
                    after, n = repair_removed_api(before)
                    if n and after != before:
                        create_file(path, after)
                        renamed += n
                        report.repaired_files.append(path)
                        logger.info(f"  🗑️  [{path}] Renamed {n} call(s) to an "
                                    f"API that no longer exists")
                root_now = result.architecture.get("root_folder", "")
                again = check_removed_api(root_now) if root_now else None
                if renamed and again is not None and again.ok:
                    self._removed_api_targets = {}
                    report.ran = True
                    logger.info("  ✅ Nothing calls a removed Streamlit API now")
            except Exception as e:
                logger.warning(f"  ⚠️  removed-API repair skipped: {e}")
        # The suite the build ships, which until 26.5 had no repair channel at
        # all. It runs HERE, before the `issues`-empty early return below: a
        # broken suite is routed to manual testing rather than counted against
        # the build, so on the common build — the app works, the suite does not
        # — `issues` is empty and remediation would end without one attempt.
        # Its findings stay out of `issues` either way; this is a repair with no
        # verdict attached to it.
        try:
            repaired_tests = self._repair_shipped_tests(result)
            if repaired_tests:
                report.repaired_files.extend(
                    p for p in repaired_tests if p not in report.repaired_files)
                report.ran = True
        except GroqDailyQuotaError:
            raise
        except Exception as e:
            logger.warning(f"  ⚠️  Shipped-test repair skipped: {e}")

        # A call that cannot match its definition. The CALLER is what must
        # change, which for once is the file a traceback would name — but the
        # call raises only when it runs, so no traceback exists yet.
        bad_calls = dict(getattr(self, "_call_targets", {}) or {})
        for path in bad_calls:
            if path not in failed_paths:
                failed_paths.append(path)
        if bad_calls:
            issues = list(issues) + [
                f"{sum(len(v) for v in bad_calls.values())} call(s) cannot "
                f"match the definition they name in "
                f"{', '.join(sorted(bad_calls)[:4])}"
            ]
        # A command-line tool that builds its help text and then raises when
        # it is asked to do its job. The file to repair is the one the
        # traceback blames, which `cli_smoke` resolves for us.
        crashing_cli = dict(getattr(self, "_cli_targets", {}) or {})
        for path in crashing_cli:
            if path not in failed_paths:
                failed_paths.append(path)
        if crashing_cli:
            issues = list(issues) + [
                f"the command-line tool raises when it is run: "
                f"{', '.join(sorted(crashing_cli)[:4])}"
            ]
        # Phase 27.6: a Streamlit page or Dash callback that raises when used.
        # Same shape as a crashing CLI (the running program raised, and the
        # traceback names the file), so it rides the same runtime channel.
        crashing_ui = dict(getattr(self, "_ui_targets", {}) or {})
        for path in crashing_ui:
            if path not in failed_paths:
                failed_paths.append(path)
        if crashing_ui:
            issues = list(issues) + [
                f"the app raises when it is used: "
                f"{', '.join(sorted(crashing_ui)[:4])}"
            ]

        if not issues and not advisory:
            logger.info("✅ Verification clean — no remediation needed")
            report.manual_checks = list(getattr(self, "_manual_checks", []) or [])
            if report.manual_checks:
                logger.info(
                    f"  🧑‍🔬 {len(report.manual_checks)} item(s) recorded for "
                    "manual testing; the build itself verified clean"
                )
            return report

        report.ran = True
        if issues:
            logger.warning(
                f"🩺 Verification found {len(issues)} repairable issue(s) — starting "
                f"self-healing refinement instead of failing the build:"
            )
            for issue in issues:
                logger.warning(f"    • {issue}")
        if advisory:
            logger.warning(
                f"🔍 Static audit found {len(advisory)} issue(s) the repair passes "
                f"cannot fix (they will be documented, not retried):"
            )
            for issue in advisory:
                logger.warning(f"    • {issue}")

        self._emit_progress(8, "remediation", "running", {
            "issues":       issues,
            "advisory":     advisory,
            "failed_files": failed_paths,
        })

        # Advisory-only: nothing an LLM repair pass can act on. Mark the build
        # degraded so the handoff document is written, and spend zero tokens.
        if not issues:
            # Nothing here can be repaired, so this is the end of the road for
            # this build — which makes it the point where a test-suite finding
            # stops being an outstanding issue and becomes a manual check.
            _, advisory = self._hand_over_test_suite_findings([], advisory)
            report.unresolved    = advisory
            report.manual_checks = list(getattr(self, "_manual_checks", []) or [])
            report.degraded      = bool(advisory)
            logger.warning(
                "  📋 No repairable verification failures — recording the static "
                "audit findings and skipping LLM repair entirely (0 tokens spent)"
            )
            self._emit_progress(8, "remediation", "done", {
                "passes":     0,
                "llm_used":   False,
                "degraded":   True,
                "unresolved": report.unresolved,
                "reason":     "advisory_only",
            })
            return report

        # ── Step 2: deterministic structural repair (always, costs nothing) ───
        if failed_paths:
            try:
                # Must be given the WHOLE file set, not just the failing ones:
                # the repair derives "which module names are local" from the
                # paths it receives. Passing only failed_paths made it blind to
                # sibling modules, so it silently repaired nothing.
                repairs = self.debugger._apply_structural_import_repairs(
                    result.backend_files or failed_paths
                )
                if repairs:
                    report.repaired_files.extend(failed_paths)
                    logger.info(
                        f"  🔧 Structural repair applied {len(repairs)} fix(es) "
                        f"across {len(failed_paths)} file(s)"
                    )
            except Exception as e:
                logger.warning(f"  ⚠️  Structural repair pass failed (non-fatal): {e}")

        # Forbidden files can reappear if a repair rewrote a file wholesale.
        root = result.architecture.get("root_folder", "project")
        try:
            purged = self._purge_forbidden_files(root)
            if purged:
                logger.warning(f"  🗑️  Purged {len(purged)} forbidden file(s) during remediation")
        except Exception as e:
            logger.warning(f"  ⚠️  Forbidden-file purge during remediation failed: {e}")

        # ── Step 3: quota gate ────────────────────────────────────────────────
        if not self._quota_available():
            report.unresolved = list(issues) + list(advisory)
            report.degraded   = True
            logger.warning(
                "  🔑 LLM quota exhausted — skipping LLM repair passes. "
                "Structural repairs applied; remaining issues documented."
            )
            self._emit_progress(8, "remediation", "done", {
                "passes":     report.passes,
                "llm_used":   False,
                "degraded":   True,
                "unresolved": report.unresolved,
                "reason":     "quota_exhausted",
            })
            return report

        # ── Step 4: LLM-backed repair passes ──────────────────────────────────
        #
        # COST NOTE (Phase 21.1): this loop used to re-run the tester over EVERY
        # backend file on every pass. Because the tester regenerates each test
        # file from scratch and allows MAX_TEST_FIXES LLM retries per file, a
        # 3-file backend cost up to ~27 extra LLM round-trips per pass — twice.
        # That is how a single build could drain a day of free-tier quota while
        # fixing nothing, since the failures were structural (bad mock patterns)
        # rather than something more retries could resolve.
        #
        # We now re-test ONLY the files this pass actually repaired, and merge
        # those results into the existing set so the overall score still covers
        # the whole project.
        for attempt in range(1, REMEDIATION_MAX_PASSES + 1):
            report.passes  = attempt
            report.llm_used = True
            logger.info(f"  🔁 Remediation pass {attempt}/{REMEDIATION_MAX_PASSES}")

            repaired_this_pass: list[str] = []

            try:
                if failed_paths:
                    # A crashing CLI rides the runtime-error channel rather
                    # than getting one of its own. That channel exists for "a
                    # failure the RUNNING program produced, with its
                    # traceback", repairs the file the traceback names, and is
                    # already proven — which is exactly the shape of a CLI that
                    # imports cleanly and then raises when invoked. A file that
                    # somehow has both keeps both, concatenated, because
                    # dropping either would repair half a defect.
                    repair_errors = dict(runtime_errors)
                    for path, notes in list(crashing_cli.items()) + list(crashing_ui.items()):
                        text = "\n".join(str(n) for n in notes)
                        repair_errors[path] = (
                            f"{repair_errors[path]}\n{text}"
                            if repair_errors.get(path) else text
                        )
                    fresh = self.debugger.run(
                        failed_paths,
                        runtime_errors=repair_errors,
                        missing_definitions=missing_definitions,
                        missing_fields=missing_fields,
                        missing_tables=missing_tables,
                        dead_events=dead_events,
                        missing_routes=missing_routes,
                        bad_calls=bad_calls,
                    )
                    # Merge the fresh results over the stale ones so the DB
                    # scores reflect the repaired state, not the pre-repair one.
                    by_path = {
                        getattr(r, "file_path", ""): r
                        for r in result.debug_results
                    }
                    for r in fresh:
                        by_path[getattr(r, "file_path", "")] = r
                        if getattr(r, "success", False):
                            fp = getattr(r, "file_path", "")
                            if fp:
                                repaired_this_pass.append(fp)
                                if fp not in report.repaired_files:
                                    report.repaired_files.append(fp)
                    result.debug_results = list(by_path.values())

                # Only re-test what changed. If the debugger repaired nothing,
                # re-testing would produce identical failures at full token cost.
                if repaired_this_pass:
                    self._retest_files(result, repaired_this_pass)
                else:
                    logger.info(
                        "  ⏭️  No files were repaired this pass — skipping re-test "
                        "(re-running it would spend tokens to reproduce the same failures)"
                    )
            except GroqDailyQuotaError:
                # Quota died mid-repair. Let run() intercept it and write the
                # handoff document — the partial repairs above are kept.
                raise
            except Exception as e:
                logger.warning(f"  ⚠️  Remediation pass {attempt} failed (non-fatal): {e}")
                break

            # Nothing improved and nothing to re-test → further passes are a
            # guaranteed no-op. Stop rather than burning the remaining budget.
            if not repaired_this_pass:
                logger.warning(
                    "  🛑 Remediation made no progress this pass — stopping early "
                    "instead of repeating identical LLM work"
                )
                break

            issues, failed_paths, diag_advisory = self._diagnose(result)

            # Re-ask which names are still missing. Free (static), and without
            # it a second pass would re-send definitions the first pass already
            # added — paying to re-write a file that is now correct, which is
            # the loop that cost 222,068 tokens on 2026-09-01.
            if missing_definitions:
                try:
                    from tools.module_ref_check import check_module_refs
                    root = result.architecture.get("root_folder", "")
                    refreshed = check_module_refs(root) if root else None
                    missing_definitions = dict(
                        (refreshed.evidence.get("repair_targets") or {})
                        if refreshed is not None else {}
                    )
                    self._module_ref_targets = dict(missing_definitions)
                    if not missing_definitions:
                        logger.info(
                            "  ✅ Every name other modules read is now defined")
                    else:
                        for path in missing_definitions:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            f"{sum(len(v) for v in missing_definitions.values())} "
                            f"name(s) other modules read are still not defined"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  module_ref re-check skipped: {e}")

            if missing_fields:
                try:
                    from tools.schema_attr_check import check_schema_attributes
                    root = result.architecture.get("root_folder", "")
                    again = check_schema_attributes(root) if root else None
                    missing_fields = dict(
                        (again.evidence.get("repair_targets") or {})
                        if again is not None else {}
                    )
                    self._schema_attr_targets = dict(missing_fields)
                    if not missing_fields:
                        logger.info(
                            "  ✅ Every field other modules read is now declared")
                    else:
                        for path in missing_fields:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            f"{sum(len(v) for v in missing_fields.values())} "
                            f"field(s) other modules read are still not declared"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  schema_attr re-check skipped: {e}")

            if missing_tables:
                try:
                    from tools.sql_schema_check import check_sql_schema
                    root = result.architecture.get("root_folder", "")
                    sql_again = check_sql_schema(root) if root else None
                    missing_tables = dict(
                        (sql_again.evidence.get("repair_targets") or {})
                        if sql_again is not None else {}
                    )
                    self._sql_schema_targets = dict(missing_tables)
                    # The message must follow the CHECK's verdict, not the
                    # emptiness of its repair-target list. Keying off targets
                    # meant a FAILED check that published nothing printed as a
                    # pass — which is what row 2's `464da0fb` did at 12:29:48,
                    # two minutes before failing on the table it had just
                    # declared present. A defect with no repair channel has to
                    # be visible; silence is not a pass.
                    # not_applicable is a complete answer; not_run and failed
                    # are not, and neither may print as a pass.
                    _sql_ok = (sql_again is None
                               or getattr(sql_again.status, "value", "")
                               in ("verified", "not_applicable"))
                    if not missing_tables and _sql_ok:
                        logger.info("  ✅ Every table the code queries now exists")
                    elif not missing_tables:
                        logger.warning(
                            "  ⚠️  sql_schema still reports a problem but published "
                            "no repair target — it will be documented, not retried")
                    else:
                        for path in missing_tables:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            f"{sum(len(v) for v in missing_tables.values())} "
                            f"table(s) the code queries are still never created"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  sql_schema re-check skipped: {e}")

            if dead_events:
                try:
                    from tools.dead_event_check import check_dead_events
                    root = result.architecture.get("root_folder", "")
                    ev_again = check_dead_events(root) if root else None
                    dead_events = dict(
                        (ev_again.evidence.get("repair_targets") or {})
                        if ev_again is not None else {}
                    )
                    self._dead_event_targets = dict(dead_events)
                    if not dead_events:
                        logger.info(
                            "  ✅ Every startup handler is somewhere the "
                            "framework will run it")
                    else:
                        for path in dead_events:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            f"{sum(len(v) for v in dead_events.values())} "
                            f"startup handler(s) are still unreachable"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  dead_events re-check skipped: {e}")

            if missing_routes:
                try:
                    from tools.route_presence_check import check_route_presence
                    root = result.architecture.get("root_folder", "")
                    rp_again = check_route_presence(root) if root else None
                    missing_routes = dict(
                        (rp_again.evidence.get("repair_targets") or {})
                        if rp_again is not None else {}
                    )
                    self._route_targets = dict(missing_routes)
                    if not missing_routes:
                        logger.info("  ✅ The application declares routes now")
                    else:
                        for path in missing_routes:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            "the application still declares no routes"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  route_presence re-check skipped: {e}")

            # Re-checked after EVERY pass, not only when it failed before: a
            # repair can introduce the mismatch. `bulk_file_renamer_15bd514f`
            # (2026-09-10) had `from main import run` fixed in pass 1 into
            # `rename_files(...)` with 7 arguments for a 4-parameter function.
            # call_arity had passed, so it was not asked again; pass 2 got only
            # the runtime error text, without the definition this channel
            # shows the LLM, and shipped the same broken call. Static, so free.
            if result.architecture.get("root_folder"):
                try:
                    from tools.call_arity_check import check_call_arity
                    root = result.architecture.get("root_folder", "")
                    ca_again = check_call_arity(root) if root else None
                    bad_calls = dict(
                        (ca_again.evidence.get("repair_targets") or {})
                        if ca_again is not None else {}
                    )
                    self._call_targets = dict(bad_calls)
                    if not bad_calls:
                        logger.info("  ✅ Every call matches its definition now")
                    else:
                        for path in bad_calls:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            f"{sum(len(v) for v in bad_calls.values())} call(s) "
                            f"still cannot match their definition"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  call_arity re-check skipped: {e}")

            if crashing_cli:
                try:
                    from tools.cli_smoke import smoke_test_cli
                    root = result.architecture.get("root_folder", "")
                    cli_again = smoke_test_cli(root) if root else None
                    crashing_cli = dict(
                        (cli_again.evidence.get("repair_targets") or {})
                        if cli_again is not None else {}
                    )
                    self._cli_targets = dict(crashing_cli)
                    if not crashing_cli:
                        logger.info("  ✅ The command-line tool runs now")
                    else:
                        for path in crashing_cli:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            "the command-line tool still raises when it is run"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  cli_smoke re-check skipped: {e}")

            if crashing_ui:
                try:
                    crashing_ui = self._recheck_ui(result)
                    if not crashing_ui:
                        logger.info("  ✅ The app runs without raising now")
                    else:
                        for path in crashing_ui:
                            if path not in failed_paths:
                                failed_paths.append(path)
                        issues = list(issues) + [
                            "the app still raises when it is used"
                        ]
                except Exception as e:
                    logger.warning(f"  ⚠️  Streamlit/Dash re-check skipped: {e}")

            # Re-run the app. It costs no tokens and it is the only thing that
            # can say whether a request-time repair actually worked — the
            # import check passed before the repair too.
            # `runtime_raw`, not `runtime_errors`: a pass whose every runtime
            # failure was deferred to the definition channel must still re-run
            # the app, or a definition repair that did not land goes unseen.
            if runtime_errors or runtime_raw:
                smoke_advisory = self._smoke_test_runtime(result)
                runtime_errors = dict(getattr(self, "_smoke_runtime_errors", {}) or {})
                runtime_raw = bool(runtime_errors)
                runtime_errors, _ = self._defer_to_definitions(
                    runtime_errors, missing_definitions)
                if runtime_errors:
                    for path in runtime_errors:
                        if path not in failed_paths:
                            failed_paths.append(path)
                    issues = list(issues) + [
                        f"{len(runtime_errors)} file(s) still raise at request time: "
                        f"{', '.join(sorted(runtime_errors)[:4])}"
                    ]
                else:
                    logger.info("  ✅ Every endpoint now responds without a server error")

            if not issues:
                logger.info(f"  ✅ Remediation resolved all issues on pass {attempt}")
                break

            if not self._quota_available():
                logger.warning("  🔑 Quota exhausted mid-remediation — stopping repair passes")
                break

        # Re-run the whole diagnosis, not just the static audit. `issues` and
        # `diag_advisory` came from the pass BEFORE remediation, so reusing them
        # shipped a checklist describing a state that no longer existed — row 2
        # told its reader to fix `bookmark.description` after the debugger had
        # already fixed it. Everything the shipped document says must describe
        # what is on disk now. It is a static re-scan and costs no tokens.
        issues, failed_paths, diag_advisory = self._diagnose(result)

        # `smoke_advisory` is whatever the last run of the app said, so a repair
        # that worked is not reported as an outstanding failure.
        advisory = (
            list(diag_advisory)
            + self._audit_generated_output(result)
            + list(smoke_advisory)
            + self._verify_other_shapes(result)
        )

        # The request-time failures are already stated by `smoke_advisory`, in
        # the form that names the endpoints. Keeping the synthetic issue
        # string too would print the same fact twice in SESSION_CONTEXT.md.
        issues = [i for i in issues if "raise at request time" not in i]

        # The tester has run, and repair has had every pass it was going to get.
        # If the suite still does not run and the application itself has been
        # executed and found sound, the two facts are independent: the product
        # works, and the tests that ship beside it do not. Handing that to the
        # user as manual testing is honest; calling the build degraded for it is
        # not. With no evidence the artifact works, it stays an outstanding
        # issue, because then it corroborates what the other checks suspect.
        issues, advisory = self._hand_over_test_suite_findings(issues, advisory)

        report.unresolved    = list(issues) + list(advisory)
        report.manual_checks = list(getattr(self, "_manual_checks", []) or [])
        report.degraded      = bool(report.unresolved)

        if report.manual_checks and not report.unresolved:
            logger.info(
                "  ✅ Nothing is outstanding against this build; "
                f"{len(report.manual_checks)} item(s) are recorded for manual "
                "testing and do not degrade it"
            )

        # Separate "has problems" from "does not run". Both were
        # done_with_context, so the status could not distinguish a flaky test
        # from an application that serves nothing.
        result.remediation = report
        usable, why_not = self._functional_verdict(result)
        result.unusable  = not usable
        result.unusable_reasons = why_not
        if not usable:
            logger.error(
                "  ⛔ This build does not function: "
                + "; ".join(w[:120] for w in why_not[:3])
            )

        if report.unresolved:
            logger.warning(
                f"  ⚠️  {len(report.unresolved)} issue(s) remain after remediation — "
                "build will complete with a diagnostic context file "
                "(no code is discarded)"
            )
        self._emit_progress(8, "remediation", "done", {
            "passes":         report.passes,
            "llm_used":       report.llm_used,
            "degraded":       report.degraded,
            "repaired_files": report.repaired_files,
            "unresolved":     report.unresolved,
        })
        return report

    # ── Phase 31: refine mode ─────────────────────────────────────────────────

    #: How much of the parent's code a change plan gets to see. The prompt wall
    #: is the reason `tools/project_memory` exists; this is where the wall is.
    REFINE_CHAR_BUDGET = int(os.getenv("REFINE_CHAR_BUDGET", "2500"))

    def _run_refine(self, change_request: str, base) -> BuildResult:
        """
        Build the next version of an existing project.

        The order matters and is not arbitrary:

          1. **Copy the parent first.** Before a token is spent, before a plan
             exists. Everything after this point writes only to the copy, and
             the parent — the version somebody is using, and the baseline the
             regression gate measures against — is never reachable for writing.
          2. Retrieve, then plan, then splice. Each step is cheap to refuse.
          3. Verify the WHOLE project, not the changed files. A change that
             breaks a file it did not touch is the thing the gate is for, and
             it cannot see what was not run.
          4. Gate against the parent. This is the only step that can decide the
             version is not fit to be current.

        Never raises for anything but a cancellation: a refine that cannot
        proceed still produces a BuildResult saying why, because the runner has
        to write a row either way.
        """
        from tools import refine_base

        try:
            import llm_client
            llm_client.set_current_build_id(self.build_id)
        except Exception:
            pass

        result = BuildResult(user_prompt=change_request, build_id=self.build_id)
        result.refine_of = base.build_id
        # Reset BEFORE the intent is derived: `_refine_intent` is what may set it.
        self._uncomparable_checks = {}
        result.intent = self._refine_intent(base)

        logger.info(
            f"♻️  Refining {base.build_id[:8]} (version {base.version}) — "
            f"{change_request[:120]}")

        # ── 1. The copy ──────────────────────────────────────────────────────
        self._emit_progress(1, "clone_parent", "running",
                            {"parent": base.build_id, "version": base.version})
        try:
            child_root = refine_base.clone_parent(base, self.build_id)
        except Exception as e:
            logger.error(f"❌ Refine cannot start: {e}")
            self._emit_progress(1, "clone_parent", "failed", {"error": str(e)})
            result.error = str(e)
            result.completion_reason = (
                f"The previous version could not be copied, so there was "
                f"nothing to build on: {e}")
            result.complete(success=False)
            return result

        root_folder = child_root.name
        result.architecture = {
            "root_folder": root_folder,
            "app_name": base.app_name or root_folder,
            "app_type": base.app_type or "",
            "refined_from": base.build_id,
        }

        # ── 1b. What the unchanged version's routes contain (31.10) ──────────
        self._parent_smoke = None
        self._route_baseline, self._route_note = self._probe_route_baseline(base)
        self._collect_refine_files(result, child_root, root_folder)
        self._emit_progress(1, "clone_parent", "done", {
            "root_folder": root_folder,
            "files": len(result.all_files),
        })

        # ── 1c. A repair rebuild: what the previous version got wrong ────────
        #
        # The change request IS the failure: the parent's failing checks, the
        # errors its app raises when run (the probe above, zero tokens), and a
        # cause where an error names one. The row keeps the short headline.
        repair = getattr(base, "repair", None)
        search_text = change_request
        if repair is not None:
            from tools import failure_brief
            failure_brief.add_runtime_evidence(
                repair, getattr(self, "_parent_smoke", None), child_root)
            # What the probe cannot see while the app does not start (or that
            # answers every probe without a 500): the page and the API
            # disagreeing. `7162cc4d`'s missing `id` and its PATCH that
            # required `title` were invisible behind its startup crash.
            failure_brief.add_contract_evidence(repair, child_root)
            change_request = repair.render()
            search_text = repair.search_text() or change_request
            result.repair_brief = repair.as_dict()
            # The copy must not inherit the failed build's runtime database:
            # its schema can be older than the code (see `stale_databases`).
            removed = []
            for stale in failure_brief.stale_databases(child_root):
                try:
                    rel = stale.relative_to(child_root).as_posix()
                    stale.unlink()
                    removed.append(rel)
                except OSError as e:
                    logger.warning(f"🩹 Could not remove {stale}: {e}")
            if removed:
                logger.info("🩹 Removed the previous build's runtime "
                            f"database(s), which the app recreates: {removed}")
            result.repair_brief["removed_state"] = removed
            before_digest = self._tree_digest(child_root)
            logger.info(
                f"🩹 Repair rebuild: {len(repair.problems)} failing check(s), "
                f"{len(repair.runtime_errors)} runtime error(s), "
                f"{len(repair.causes)} likely cause(s), "
                f"{len(repair.contract)} contract break(s)")

        # ── 2. Retrieve ──────────────────────────────────────────────────────
        retrieval = self._retrieve_for_refine(base, search_text)

        # ── 3. Plan ──────────────────────────────────────────────────────────
        self._emit_progress(2, "change_planner", "running", {} if repair is None else {
            "repair": True,
            "problems": [p.check for p in repair.problems],
            "causes": [c.summary for c in repair.causes],
        })
        plan = self._plan_change(base, change_request, retrieval, child_root,
                                 repair=repair)
        result.change_plan = plan
        result.planned_unreached = self._planned_unreached(plan, child_root)
        self._emit_progress(2, "change_planner", "done", {
            "summary": plan.summary,
            "changes": [c.describe() for c in plan.changes],
            "rejected": plan.rejected,
            "retrieval_mode": retrieval.mode,
            "planned_unreached": [f"{c.path}::{c.symbol}"
                                  for c in result.planned_unreached],
        })

        if plan.empty and repair is not None:
            # A repair still verifies and runs the repair channels. The copy is
            # the FAILED version: finishing it unverified as "nothing changed"
            # would hand the user back a broken build labelled as a no-op, and
            # the repair channels get another, differently-seeded attempt.
            why = "; ".join(plan.missing_context + plan.rejected) \
                or "the planner proposed no changes"
            logger.warning(f"🩹 The repair plan is empty ({why}); verifying "
                           "and repairing the copy anyway")
        elif plan.empty:
            # A refine that changes nothing is a real outcome and is reported
            # as one. It is NOT a failed build: the copy is a valid, working
            # version of the project. It is also not a success to be quiet
            # about — the lineage must not advance onto a version identical to
            # its parent without the user being told why.
            why = "; ".join(plan.missing_context + plan.rejected) \
                or "the planner proposed no changes"
            logger.warning(f"♻️  Nothing to do: {why}")
            # The splice step never runs; say so rather than leave its row
            # pending on a finished build.
            self._emit_progress(3, "refine_generator", "skipped",
                                {"reason": "the change plan was empty"})
            result.completion_reason = (
                f"No change was made. {why}")
            result.degraded = True
            return self._finish_refine(result, base, changed_anything=False)

        # ── 4. Splice ────────────────────────────────────────────────────────
        self._emit_progress(3, "refine_generator", "running",
                            {"files": plan.paths})
        edits = self._apply_change_plan(plan, child_root,
                                        repair=repair is not None) \
            if not plan.empty else self._empty_refine_result()
        result.refine_edits = edits
        self._emit_progress(3, "refine_generator",
                            "done" if edits.applied else "failed", {
                                "applied": edits.applied,
                                "refused": [o.describe() for o in edits.refused],
                                "changed_paths": edits.changed_paths,
                            })

        # The file list can have moved: an `add` created one, a `delete`
        # removed one. Re-reading is cheaper than tracking it, and a stale list
        # means a verifier never looks at the file the refine just wrote.
        self._collect_refine_files(result, child_root, root_folder)

        if edits.nothing_changed and repair is None:
            result.completion_reason = (
                "No change was made: every planned edit was refused. "
                + "; ".join(o.describe() for o in edits.refused))
            result.degraded = True
            return self._finish_refine(result, base, changed_anything=False)

        # ── 5. Verify the whole project ──────────────────────────────────────
        try:
            result.remediation = self._refine_and_remediate(result)
            if result.remediation.degraded:
                result.degraded = True
        except PipelineCancelledError:
            raise
        except Exception as e:
            # Verification failing to RUN is not verification passing. The gate
            # below reads `verification_outcomes`, and an empty list against a
            # parent that verified things is a regression — which is the
            # correct answer here, and it arrives without a special case.
            logger.error(f"❌ Verification failed to run on the refine: {e}",
                         exc_info=True)
            result.degraded = True

        # ── 6. The gate ──────────────────────────────────────────────────────
        if repair is not None:
            # Whether anything changed is measured on disk, not inferred from
            # the plan: on a repair the remediation channels edit files too.
            changed = self._tree_digest(child_root) != before_digest
            if not changed and not result.completion_reason:
                result.completion_reason = (
                    "The repair changed nothing: no planned edit applied and "
                    "the repair passes found nothing they could fix. The "
                    "problems below are the previous build's, re-checked.")
            return self._finish_refine(result, base, changed_anything=changed)
        return self._finish_refine(result, base, changed_anything=True)

    @staticmethod
    def _empty_refine_result():
        from agents.refine_generator import RefineResult
        return RefineResult()

    @staticmethod
    def _tree_digest(root) -> str:
        """A digest of every source file under `root`. Never raises."""
        import hashlib
        h = hashlib.sha256()
        skip = {"__pycache__", "node_modules", ".pytest_cache", ".git",
                "venv", ".venv", "dist"}
        try:
            for path in sorted(Path(root).rglob("*")):
                rel = path.relative_to(root)
                if any(part in skip for part in rel.parts) or not path.is_file():
                    continue
                if path.suffix.lower() in (".db", ".sqlite", ".sqlite3", ".log", ".pyc"):
                    continue
                h.update(rel.as_posix().encode())
                h.update(path.read_bytes())
        except OSError:
            pass
        return h.hexdigest()

    def _refine_intent(self, base) -> dict:
        """
        The project's intent, reconstructed for the child.

        **`features` cannot be left empty, and it cannot be invented.** An
        earlier version of this passed `features: []` on the reasoning that
        making a list up would have `feature_coverage` report on a requirement
        nobody made. That was half right and produced a worse bug: with no
        features the check returns NOT_APPLICABLE, so a parent whose
        `feature_coverage` was VERIFIED regressed on a clone that had changed
        nothing at all — every refine of such a project would be rejected by
        the gate and the user's change would never become current.

        A pre-flight on an unchanged clone caught it before a token was spent
        on a live refine.

        The parent's own feature strings are not recoverable: the record says
        "4/4 requested feature(s)" without naming them, and there is no stored
        intent. So they are re-derived from the parent's PROMPT — the same step
        a from-scratch build runs on the same text, and the lineage's prompt is
        deliberately not rewritten by a refine.

        **Measured before shipping, because a derived list is a hypothesis.**
        Running `feature_coverage` against the PARENT'S OWN directory with the
        derived list reproduced its stored outcome exactly — 4/4, the same
        detail string. Had it not, the fix would have failed children for
        features the parent never had, which is worse than the bug.

        The CHANGE REQUEST's own new features are deliberately excluded. The
        gate compares the child against the parent, so the comparison has to be
        like with like; that the change itself landed is what the diff summary
        and the other checks report.
        """
        intent = {
            "app_name": base.app_name or "project",
            "app_type": base.app_type or "",
            "features": [],
            "complexity": "refine",
        }
        if not (base.prompt or "").strip():
            logger.warning(
                "♻️  the parent has no prompt to derive features from; "
                "feature_coverage will not apply to this version")
            return intent

        try:
            derived = self.intent_analyzer.run(base.prompt) or {}
        except GroqDailyQuotaError:
            raise
        except Exception as e:
            # Degrade, and say so. `feature_coverage` will report
            # NOT_APPLICABLE and the gate will call that a regression against a
            # parent that had it verified — which is the correct answer: the
            # check could not be run, and a hole in the evidence is not a pass.
            logger.warning(
                f"♻️  could not re-derive the project's features ({e}); "
                "feature_coverage cannot be compared for this version")
            return intent

        features = [f for f in (derived.get("features") or []) if str(f).strip()]
        intent["app_name"] = base.app_name or derived.get("app_name") or "project"
        intent["app_type"] = base.app_type or derived.get("app_type") or ""
        if not features:
            return intent

        # ── The derived list is a hypothesis, so it is CHECKED ───────────────
        #
        # The IntentAnalyzer is not deterministic: two runs on this same prompt
        # produced `['bulk file renaming', 'pattern matching', 'dry-run flag',
        # 'undo log']` and `['bulk_rename', 'dry_run', 'undo_log']`. Both
        # happened to describe the build, but nothing guarantees the next one
        # will — and a list naming something the PARENT never implemented would
        # fail the child for a feature it was never supposed to have. That is a
        # false regression, and it is worse than the bug this fix closes.
        #
        # So the list is validated against the parent, which is known to pass:
        # free, deterministic, no tokens. If the parent does not verify on the
        # derived list, the derivation is wrong and the check is left
        # inapplicable rather than applied wrongly.
        if not self._features_fit_parent(base, features):
            logger.warning(
                f"♻️  the re-derived features {features} do not verify against "
                f"the parent itself; leaving feature_coverage inapplicable "
                f"rather than judging this version on a list the previous one "
                f"would have failed")
            # A REPAIR's parent is the build that failed. Its not fitting the
            # project's own features is expected (`inventory_system_9733027d`
            # declared no routes at all), so the gate is told this check could
            # not be compared like with like, rather than reading the
            # deliberate "inapplicable" as a regression. An ordinary refine's
            # parent is known good, so there the old answer stands.
            if getattr(base, "repair", None) is not None:
                self._uncomparable_checks = {
                    "feature_coverage": (
                        "the project's features, re-derived from its original "
                        "prompt, do not verify against the previous version "
                        "either (it was the failed build being repaired), so "
                        "there is no like-for-like comparison")}
            return intent

        intent["features"] = features
        logger.info(
            f"♻️  the project's features, re-derived from its prompt and "
            f"confirmed against the parent: {features}")
        return intent

    def _features_fit_parent(self, base, features: list) -> bool:
        """
        Does the PARENT verify on this feature list? Free and deterministic.

        Never raises: a validation that cannot run answers "no", which leaves
        `feature_coverage` inapplicable — a hole in the evidence rather than a
        wrong verdict.
        """
        try:
            from tools.feature_coverage import check_feature_coverage
            from tools.verification import Status

            root = Path(base.output_path).name
            outcome = check_feature_coverage(root, {"features": features})
            return outcome.status is Status.VERIFIED
        except Exception as e:
            logger.warning(
                f"♻️  could not check the derived features against the "
                f"parent ({e})")
            return False

    def _collect_refine_files(self, result: BuildResult, child_root, root_folder):
        """
        Fill `backend_files` / `frontend_files` from the cloned tree.

        Paths are written the way every verifier in this pipeline expects them:
        OUTPUT_DIR-relative, forward slashes, `root_folder/` first. This
        project has two path conventions and a bare `open()` against the wrong
        one reads nothing while reporting no error.
        """
        from tools.refine_base import _SKIP_FILES, _SKIP_NAMES

        backend, frontend = [], []
        for dirpath, dirnames, filenames in os.walk(child_root):
            dirnames[:] = [d for d in dirnames if d not in _SKIP_NAMES]
            for name in sorted(filenames):
                if name in _SKIP_FILES:
                    continue
                full = Path(dirpath) / name
                try:
                    rel = full.relative_to(child_root).as_posix()
                except ValueError:
                    continue
                path = f"{root_folder}/{rel}"
                suffix = full.suffix.lower()
                if suffix in {".js", ".jsx", ".ts", ".tsx", ".css", ".html"}:
                    frontend.append(path)
                elif suffix in {".py", ".sql", ".txt", ".ini", ".toml",
                                ".cfg", ".json", ".md"}:
                    backend.append(path)
        result.backend_files = backend
        result.frontend_files = frontend

    def _retrieve_for_refine(self, base, change_request):
        """
        The slice of the parent's code a plan gets to see.

        Indexes the parent first. Indexing is idempotent (an upsert), so a
        version that was indexed when it was built costs nothing here, and one
        that was not — every build made before this phase — is picked up
        instead of silently retrieving nothing.

        Never raises: `tools/project_memory` degrades to a file list, and a
        worse plan is better than no build.
        """
        from tools.project_memory import Retrieval, index_version, retrieve

        try:
            indexed = index_version(
                base.build_id,
                output_path=base.output_path,
                project_id=base.project_id,
                owner_id=base.owner_id,
                version=base.version,
                verification=base.verification,
            )
            if indexed.degraded:
                logger.info(
                    f"♻️  The parent could not be indexed ({indexed.reason}); "
                    "planning from the file list instead")
        except Exception as e:
            logger.warning(f"♻️  Indexing the parent failed: {e}")

        try:
            got = retrieve(
                base.project_id, change_request,
                char_budget=self.REFINE_CHAR_BUDGET,
                owner_id=base.owner_id,
                build_id=base.build_id,
                output_path=base.output_path,
                verification=base.verification,
                version=base.version,
            )
        except Exception as e:
            logger.warning(f"♻️  Retrieval failed ({e}); planning blind")
            return Retrieval(mode="empty", reason=str(e))

        logger.info(
            f"♻️  Retrieved {len(got.chunks)} chunk(s) via {got.mode}"
            + (f" — {got.reason}" if got.reason else ""))
        return got

    def _plan_change(self, base, change_request, retrieval, child_root,
                     repair=None):
        """The change plan, or an empty one that says why there is not one."""
        from agents.change_planner import ChangePlan, ChangePlanner

        try:
            # An ordinary refine calls the planner exactly as it always has;
            # only a repair adds the repair prompt and the error-named code.
            if repair is None:
                planner, extra = ChangePlanner(), {}
            else:
                planner = ChangePlanner(repair=True)
                extra = {"focus": list(getattr(repair, "focus", []) or [])}
            return planner.run(
                change_request=change_request,
                project_summary=base.summary(),
                retrieved=retrieval.render(),
                project_root=child_root,
                known_paths=base.files,
                **extra,
            )
        except GroqDailyQuotaError:
            raise
        except Exception as e:
            logger.error(f"♻️  The change planner failed: {e}", exc_info=True)
            return ChangePlan(
                missing_context=[f"the change planner failed: {e}"])

    def _apply_change_plan(self, plan, child_root, repair: bool = False):
        """Carry out the plan against the clone."""
        from agents.refine_generator import RefineGenerator, RefineResult

        try:
            generator = RefineGenerator()
            if repair:
                # A repair may need a module-level edit; see
                # `RefineGenerator._rewrite_python_file`.
                generator.allow_python_file_rewrite = True
            return generator.apply_plan(plan, child_root)
        except GroqDailyQuotaError:
            raise
        except Exception as e:
            logger.error(f"♻️  Applying the change plan failed: {e}",
                         exc_info=True)
            return RefineResult()

    #: How many times the UNCHANGED version is probed for the route baseline.
    #: Two, so a route whose content depends on state or request order shows
    #: itself by disagreeing, and is left uncompared rather than judged.
    ROUTE_BASELINE_RUNS = 2

    def _probe_route_baseline(self, base) -> tuple:
        """
        `(runs, note)`: the unchanged version's route probes, or None and why.

        Each run boots its own throwaway copy of the parent (`probe_copy`),
        which is deleted afterwards. Never the parent itself, which must stay
        byte-identical, and never the child's clone, which would then be
        verified on top of the database this probe wrote. Zero tokens; about
        the cost of one smoke run per copy, and only for a web app.

        Never raises. A baseline that cannot be taken is `None` with a reason,
        and the gate reports route content as NOT compared, never as fine.
        """
        import shutil

        from tools import refine_base
        from tools.runtime_smoke import smoke_test_app

        runs = []
        for attempt in range(self.ROUTE_BASELINE_RUNS):
            copy = None
            try:
                copy = refine_base.probe_copy(base)
                smoke = smoke_test_app(copy.name)
                # A repair rebuild reads WHY the previous version failed from
                # this same probe, rather than paying for a second one.
                self._parent_smoke = smoke
            except Exception as e:
                return None, f"the previous version could not be probed ({e})"
            finally:
                if copy is not None:
                    shutil.rmtree(copy, ignore_errors=True)
                    # The copy's Docker environment is keyed by its path, which
                    # is never used again. Found in Phase 32: without this every
                    # refine left ROUTE_BASELINE_RUNS volumes behind.
                    try:
                        from tools import sandbox
                        sandbox.drop_env(copy)
                    except Exception:
                        pass
            if not smoke.entry:
                return None, "this project has no web app to probe"
            if not smoke.probes:
                return None, ("the previous version's routes could not be "
                              f"probed: {smoke.error or 'no routes answered'}")
            runs.append(list(smoke.probes))
        logger.info(
            f"♻️  route baseline: {len(runs[0])} probe(s) of the unchanged "
            f"version, taken {len(runs)} times")
        return runs, ""

    def _planned_unreached(self, plan, child_root) -> list:
        """
        The plan's `modify` targets that the entry point does not reach, on
        the untouched clone. Never raises; a blind analysis returns `[]`.
        """
        targets = [c for c in getattr(plan, "changes", []) or []
                   if getattr(c, "action", "") == "modify"]
        if not targets:
            return []
        try:
            from tools.reachability import unreached_edits
            found = unreached_edits(child_root, targets)
        except Exception as e:
            logger.warning(f"♻️  could not check the plan's reachability: {e}")
            return []
        if found:
            logger.warning(
                "♻️  the plan targets code the app does not run: "
                + ", ".join(f"{c.path}::{c.symbol}" for c in found))
        return found

    def _drop_runtime_state(self, result: BuildResult) -> list:
        """
        Remove the SQLite files verification wrote into the build folder, when
        the project's own code recreates them on startup. Returns the removed
        paths (relative). Never raises.

        The shipped tests and the route probe run the app in place, so the
        delivered folder held an `app.db` full of their rows: the second live
        repair of `7162cc4d` (2026-12-12) opened its board on three tasks
        called "test" instead of "No tasks yet", and the first repair's copy
        inherited an older schema from such a file. Same guard as the repair's
        clone (`failure_brief.stale_databases`): a project that ships a
        database and never creates its tables keeps it (3 corpus builds).
        """
        removed: list = []
        try:
            import config
            from tools import failure_brief
            root = Path(config.OUTPUT_DIR) / result.architecture.get(
                "root_folder", "")
            if not result.architecture.get("root_folder") or not root.is_dir():
                return removed
            for p in failure_brief.stale_databases(root):
                try:
                    p.unlink()
                    removed.append(p.relative_to(root).as_posix())
                except OSError as e:
                    logger.warning(f"🧹 could not remove {p}: {e}")
            if removed:
                logger.info("🧹 Removed runtime database(s) written while "
                            f"verifying; the app recreates them: {removed}")
        except Exception as e:
            logger.warning(f"🧹 runtime-state cleanup skipped: {e}")
        return removed

    def _repair_still_open(self, result: BuildResult) -> list:
        """
        What is still wrong after a repair, each as one line a person reads:
        every check that failed on THIS version (with its first finding, which
        names the error), every frontend/backend contract break still in its
        source, and what the fresh build's static audit would say (placeholder
        files, stubs, missing imports). Zero tokens. Never raises.

        The multi-app repair runs of 2026-12-12 showed both halves were
        needed: a CLI repair said only "cli_smoke still fails: ran 1 CLI
        entry point(s)" while its finding named the TypeError and the call;
        and a Streamlit repair said nothing was open while its sample data
        file was still the architect's placeholder, so the page read "No data
        available." Refines never ran the static audit a fresh build runs.
        """
        out: list = []
        try:
            from tools import failure_brief
            record = failure_brief.parse_record(
                getattr(result, "verification_outcomes", None)) or []
            for o in record:
                if o.get("status") == "failed":
                    findings = [str(f).strip() for f in (o.get("findings") or [])
                                if str(f).strip()]
                    said = findings[0] if findings else str(o.get("detail") or "").strip()
                    said = " ".join(said.split())
                    out.append(f"{o['check']} still fails"
                               + (f": {said[:300]}" if said else ""))
            # The record keeps only route COUNTS ("3 of 29 endpoints return a
            # server error"); the probe this version was just verified with
            # still holds each route's exception and where it was raised.
            last_smoke = getattr(self, "_last_smoke", None)
            if last_smoke is not None and getattr(last_smoke, "failures", None):
                probe = failure_brief.FailureBrief()
                failure_brief.add_runtime_evidence(probe, last_smoke)
                routes = [f"  {' '.join(e.split())[:300]}" for e in probe.runtime_errors]
                at = next((i + 1 for i, s in enumerate(out)
                           if s.startswith("runtime_smoke still fails")), len(out))
                out[at:at] = [e for e in routes if e not in out]
            import config
            root = Path(config.OUTPUT_DIR) / result.architecture.get(
                "root_folder", "project")
            if root.is_dir():
                probe = failure_brief.FailureBrief()
                failure_brief.add_contract_evidence(probe, root)
                out += probe.contract
                for audit in (self._audit_placeholders, self._audit_stub_functions,
                              self._audit_python_imports, self._audit_js_imports):
                    try:
                        out += [i for i in audit(root) if i not in out]
                    except Exception as e:
                        logger.warning(f"🩹 {audit.__name__} skipped: {e}")
        except Exception as e:
            logger.warning(f"🩹 could not list what a repair left open: {e}")
        return out

    def _unreached_edits(self, result: BuildResult) -> list:
        """
        Applied edits that nothing in the artifact reaches. Never raises.

        Only APPLIED edits are considered: a refused edit is already reported
        as refused, and calling it unreachable as well would be two complaints
        about one thing.
        """
        edits = getattr(result, "refine_edits", None)
        applied = [o for o in getattr(edits, "outcomes", []) or [] if o.applied]
        if not applied:
            return []
        try:
            import config
            from tools.reachability import unreached_edits

            root = Path(config.OUTPUT_DIR) / result.architecture.get(
                "root_folder", "project")
            return unreached_edits(root, applied)
        except Exception as e:
            logger.warning(f"♻️  could not check reachability: {e}")
            return []

    def _finish_refine(self, result: BuildResult, base,
                       changed_anything: bool) -> BuildResult:
        """
        Run the regression gate and finish the build.

        The gate's answer decides ONE thing: whether this version may become
        the lineage's current one. It never fails the build. A refine that
        regressed still produced files, a report and a verification record, and
        the user needs all three to see what the change did.
        """
        from tools import regression_gate

        # ── Did the change reach code the artifact runs? ─────────────────────
        #
        # The gate answers "did anything break?". It cannot answer "did what
        # you asked for happen?", and on the first live refine those two came
        # apart: the planner edited `renamer.preview_renames`, which looks
        # exactly like the right function and which the CLI never calls. The
        # edit applied cleanly, every check still passed, and the build
        # reported `done`. The bug was untouched.
        #
        # Reported, never gated — see `tools/reachability` for why an
        # unreachable verdict is evidence rather than proof.
        result.unreached_edits = self._unreached_edits(result)

        last_smoke = getattr(self, "_last_smoke", None)
        if not changed_anything:
            # No edit applied: the child IS the parent, copied, and it was not
            # verified. Comparing its empty record with the parent's reads as
            # every check lost — which is how an untouched copy came to be
            # marked `regressed` on 2026-09-19. There is nothing to compare.
            gate = regression_gate.GateResult(
                verdict=regression_gate.UNCHANGED,
                reason=result.completion_reason or "no edit was applied")
        else:
            # Repairs only, and only for a check `_refine_intent` left
            # inapplicable on purpose. Passed ONLY when there is one, so every
            # other refine calls the gate exactly as it always has.
            extra = {}
            uncomparable = getattr(self, "_uncomparable_checks", None) or {}
            if uncomparable and getattr(base, "repair", None) is not None:
                extra["not_compared_checks"] = dict(uncomparable)
            gate = regression_gate.compare(
                base.verification,
                getattr(result, "verification_outcomes", None),
                route_baseline=getattr(self, "_route_baseline", None),
                child_routes=(list(last_smoke.probes) if last_smoke is not None
                              and last_smoke.probes else None),
                route_note=getattr(self, "_route_note", "")
                or ("this version's routes were not probed"
                    if last_smoke is None else ""),
                **extra,
            )
        result.gate_result = gate
        result.regressed = gate.verdict == regression_gate.REGRESSED

        # ── A repair says what it did NOT fix ────────────────────────────────
        #
        # The gate asks "did anything that passed stop passing?". A repair's
        # question is the other one: is what was wrong still wrong? The second
        # live repair of `7162cc4d` (2026-12-12) was marked `done` while its
        # page could not mark a task done or delete one, and its report listed
        # only what had started passing. A repair with anything still open is
        # `done_with_context`, and the report names every item.
        self._drop_runtime_state(result)

        result.repair_still_open = []
        if getattr(result, "repair_brief", None) is not None and changed_anything:
            result.repair_still_open = self._repair_still_open(result)
            if result.repair_still_open:
                result.degraded = True

        self._emit_progress(8, "regression_gate", "done", {
            "verdict": gate.verdict,
            "baseline": gate.baseline,
            "regressions": [r.describe() for r in gate.regressions],
            "new_passes": gate.new_passes,
            "routes_compared": gate.routes_compared,
            "routes_not_compared": gate.routes_not_compared[:12],
            "checks_not_compared": list(getattr(gate, "checks_not_compared", []) or []),
        })

        if gate.verdict == regression_gate.NO_BASELINE:
            # Not a pass and not a failure. The previous version's record could
            # not be read, so this build cannot be compared with it — and
            # saying "no regressions" here would be a false all-clear made of
            # missing evidence, inherited by every later refine of the lineage.
            logger.warning(f"♻️  {gate.summary()}")
            result.degraded = True
        elif result.regressed:
            logger.warning(f"♻️  {gate.summary()}")
        else:
            logger.info(f"♻️  {gate.summary()}")

        try:
            self._write_refine_report(result, base, gate)
        except Exception as e:
            logger.warning(f"♻️  Could not write the refine report: {e}")

        if not result.completion_reason:
            result.completion_reason = self._refine_reason(result, gate)
        still = getattr(result, "repair_still_open", None) or []
        if still:
            result.completion_reason += (
                f" Still open after this repair ({len(still)}): "
                + "; ".join(s[:160] for s in still[:3])
                + (" …" if len(still) > 3 else "")
                + " See BUILD_REPORT.md.")

        result.completed_steps = ["1. clone_parent", "2. change_planner",
                                  "3. refine_generator", "8. verification",
                                  "8. regression_gate"]
        result.pending_steps = []
        result.progress_percent = 100.0
        result.complete(success=True)
        logger.info(result.summary())
        return result

    def _refine_reason(self, result: BuildResult, gate) -> str:
        from tools import regression_gate

        edits = result.refine_edits
        made = (f"{edits.applied} edit(s) across "
                f"{len(edits.changed_paths)} file(s)") if edits else "no edits"
        if gate.verdict == regression_gate.NO_BASELINE:
            return (f"Applied {made}. The previous version's verification "
                    f"record could not be read, so this version could not be "
                    f"compared with it — it is not known whether anything "
                    f"regressed.")
        if result.regressed:
            # A stubbed route is not a failed check — runtime_smoke still
            # passes, which is the whole point of 31.10 — so it is counted and
            # named separately rather than folded into "checks that fail".
            stubbed = [r for r in gate.regressions
                       if r.kind == regression_gate.STUBBED_ROUTE]
            removed = [r for r in gate.regressions
                       if r.kind == regression_gate.REMOVED_ROUTE]
            failing = len(gate.regressions) - len(stubbed) - len(removed)
            parts = []
            if failing:
                parts.append(f"{failing} check(s) that passed on the previous "
                             f"version do not pass here")
            if stubbed:
                parts.append(f"{len(stubbed)} route(s) that answered with "
                             f"content on the previous version now answer "
                             f"with nothing")
            if removed:
                parts.append(f"{len(removed)} route(s) that answered on the "
                             f"previous version no longer exist")
            return (f"Applied {made}, but {' and '.join(parts)}. The previous "
                    f"version is still the current one.")
        gained = (f", and {len(gate.new_passes)} new check(s) now pass"
                  if gate.new_passes else "")
        uncompared = list(getattr(gate, "checks_not_compared", []) or [])
        if uncompared:
            names = ", ".join(c.split(":", 1)[0] for c in uncompared)
            clean = (f"Applied {made}. Every check that passed on the previous "
                     f"version and could be compared still passes{gained}; "
                     f"not compared: {names} (see BUILD_REPORT.md).")
        else:
            clean = (f"Applied {made}. Every check that passed on the previous "
                     f"version still passes{gained}.")

        unreached = getattr(result, "unreached_edits", []) or []
        applied = [o for o in getattr(result.refine_edits, "outcomes", []) or []
                   if o.applied]
        if unreached and len(unreached) == len(applied):
            # The loud case, and it belongs in the REASON rather than only in
            # the report: every edit landed somewhere the artifact never runs,
            # so the change cannot have taken effect. Saying "every check still
            # passes" and stopping there would read as success.
            where = ", ".join(f"{o.path}::{o.symbol}" if o.symbol else o.path
                              for o in unreached)
            return (f"{clean} BUT every edit is in code the app does not "
                    f"reach ({where}), so the change may have had no effect "
                    f"on what the app does.")
        if unreached:
            where = ", ".join(f"{o.path}::{o.symbol}" if o.symbol else o.path
                              for o in unreached)
            return (f"{clean} Note: {len(unreached)} of {len(applied)} edit(s) "
                    f"are in code the app does not reach ({where}).")
        return clean

    def _write_refine_report(self, result: BuildResult, base, gate) -> None:
        """
        `BUILD_REPORT.md`: what changed, and how it compares.

        The comparison section is rendered by the gate itself
        (`regression_gate.report_section`) so that what the gate DECIDED and
        what the report SAYS cannot drift apart — they are the same object.
        """
        import config
        from tools import regression_gate

        root = Path(config.OUTPUT_DIR) / result.architecture.get(
            "root_folder", "project")
        if not root.is_dir():
            return

        parts = [
            f"# {result.architecture.get('app_name', 'Project')} — "
            f"version {getattr(base, 'version', 1) + 1}",
            "",
            f"Refined from build `{base.build_id}` (version {base.version}).",
            "",
            "**The change requested**",
            "",
            f"> {result.user_prompt}",
            "",
        ]

        brief = getattr(result, "repair_brief", None)
        if brief:
            parts += ["## What the previous build got wrong", "",
                      "This version is a repair: it started from the previous "
                      "build's code and was aimed at these failures.", ""]
            for p in brief.get("problems", []):
                parts.append(f"- **{p.get('check')}**: {p.get('detail', '')}")
            if brief.get("runtime_errors"):
                parts += ["", "When the previous build was run again:", ""]
                parts += [f"- `{e[:300]}`" for e in brief["runtime_errors"]]
            if brief.get("causes"):
                parts += ["", "Likely cause, as the errors name it:", ""]
                parts += [f"- {c.get('summary', '')}" for c in brief["causes"]]
            if brief.get("contract"):
                parts += ["", "Defects read from the source (the page and the "
                          "API disagreeing, or a table defined twice):", ""]
                parts += [f"- {c[:300]}" for c in brief["contract"]]
            if brief.get("removed_state"):
                parts += ["", "Not carried over from the previous build (runtime "
                          "databases the app recreates on startup, so an old "
                          "schema cannot outlive the code):", ""]
                parts += [f"- `{r}`" for r in brief["removed_state"]]
            still = getattr(result, "repair_still_open", None) or []
            parts += ["", "## Still open after this repair", ""]
            if still:
                parts += ["This repair did not fix everything. Still wrong in "
                          "this version:", ""]
                parts += [f"- {s[:400]}" for s in still]
            else:
                parts.append("Nothing this version's checks or its contract "
                             "reading can see. That is not proof the app does "
                             "everything asked: run it.")
            parts.append("")

        plan = result.change_plan
        if plan is not None and plan.summary:
            parts += [f"_{plan.summary}_", ""]

        # The `else` belongs HERE. It once hung off `if unreached:` below, so
        # every refine whose edits were all reachable -- the happy path -- got
        # a second "## What changed / Nothing was changed." under the real diff.
        if result.refine_edits is not None:
            parts += [result.refine_edits.diff_summary(), ""]
        else:
            parts += ["## What changed", "", "Nothing was changed.", ""]

        planned_dead = getattr(result, "planned_unreached", []) or []
        if planned_dead:
            parts += [
                "**Planned in code the app does not run.** Before any edit "
                "was made, these targets were already not reached from the "
                "entry point (the planner sees that label on any of them it "
                "was shown):",
                "",
            ]
            parts += [f"- `{c.path}` — `{c.symbol}`" if c.symbol
                      else f"- `{c.path}`" for c in planned_dead]
            parts.append("")

        unreached = getattr(result, "unreached_edits", []) or []
        if unreached:
            parts += [
                "> **Some of this change is in code the app does not run.**",
                ">",
                "> Starting from this project's entry point and following its "
                "imports, nothing reaches:",
                ">",
            ]
            for outcome in unreached:
                where = (f"`{outcome.path}` — `{outcome.symbol}`"
                         if outcome.symbol else f"`{outcome.path}`")
                parts.append(f"> - {where}")
            parts += [
                ">",
                "> The checks below all still pass, because nothing broke. "
                "But an edit the app never reaches cannot change what the app "
                "does, so the change you asked for may not have taken effect. "
                "This is a static reading of the imports and it can be wrong "
                "about code loaded dynamically.",
                "",
            ]

        if plan is not None and plan.assumptions:
            parts += ["**Assumptions made:**", ""]
            parts += [f"- {a}" for a in plan.assumptions]
            parts.append("")
        if plan is not None and plan.missing_context:
            parts += ["**The planner could not see:**", ""]
            parts += [f"- {m}" for m in plan.missing_context]
            parts.append("")

        parts += [regression_gate.report_section(gate), ""]

        # 27.4: say it when the inherited suite was failing and was left
        # alone on purpose, so "the tests still fail" is not read as the
        # refine having tried and failed.
        if getattr(self, "_shipped_test_skip_reason", "") == REFINE_SKIPS_SHIPPED_TESTS:
            parts += ["**The app's own test suite still fails.** "
                      + REFINE_SKIPS_SHIPPED_TESTS[0].upper()
                      + REFINE_SKIPS_SHIPPED_TESTS[1:] + ".", ""]

        write_text_nofollow(root / "BUILD_REPORT.md", "\n".join(parts))
        logger.info(f"📄 Refine report written: {root / 'BUILD_REPORT.md'}")

    def run(self, user_prompt: str, base=None) -> BuildResult:
        """
        Build a project from scratch, or — with `base` — refine one.

        `base` is a `tools.refine_base.ParentSnapshot`. The two paths share
        every verifier and the whole remediation machinery; what differs is the
        first half. A from-scratch build asks "what should exist?" and writes
        it. A refine already HAS a working project and asks "what has to be
        different, and what must not be disturbed?", which is a change plan and
        a set of symbol-level splices rather than nine generation steps.
        """
        if base is not None:
            return self._run_refine(user_prompt, base)

        try:
            import llm_client
            llm_client.set_current_build_id(self.build_id)
        except Exception:
            pass

        result = BuildResult(user_prompt=user_prompt, build_id=self.build_id)

        # ── Step definitions ──────────────────────────────────────────────────
        steps_def = [
            (1, "intent_analyzer",
             lambda: self.intent_analyzer.run(user_prompt)),

            (2, "planner",
             lambda: self.planner.run(result.intent)),

            (3, "architect",
             # Phase 20.1: pass build_id for isolated output directory
             lambda: self.architect.run(result.intent, result.steps, build_id=self.build_id)),

            (4, "backend_developer",
             lambda: self.backend_developer.run(result.intent, result.architecture)),

            (5, "frontend_generator",
             lambda: self.frontend_generator.run(result.intent, result.architecture)),

            # Phase 19.3: TypeScript validation step (internal substep at slot 5)
            (5, "frontend_debugger",
             lambda: self.frontend_debugger.run(
                 result.architecture.get("root_folder", "project"),
                 result.frontend_files,
             )),

            (6, "debugger",
             lambda: self.debugger.run(result.backend_files)),

            (7, "reviewer",
             lambda: self.reviewer.run(result.backend_files)),

            (8, "tester",
             # Phase 20.2: pass ALL debug_results (not just passed files)
             lambda: self.tester.run(
                 result.backend_files,
                 result.architecture,
                 debug_results=result.debug_results,
             )),

            (9, "documenter",
             lambda: self.documenter.run(
                 result.intent,
                 result.architecture,
                 result.backend_files,
                 review_results=result.review_results,
             )),
        ]

        result_attr_map = {
            (1, "intent_analyzer"):    "intent",
            (2, "planner"):            "steps",
            (3, "architect"):          "architecture",
            (4, "backend_developer"):  "backend_files",
            (5, "frontend_generator"): "frontend_files",
            (5, "frontend_debugger"):  "frontend_debug_results",
            (6, "debugger"):           "debug_results",
            (7, "reviewer"):           "review_results",
            (8, "tester"):             "test_results",
            (9, "documenter"):         "doc_result",
        }

        # Phase 21: human-readable step labels for the handoff document.
        step_labels = [f"{num}. {name}" for (num, name, _) in steps_def]
        completed_labels: list[str] = []

        # Set when the loop stops early but usable code exists. Both cases end
        # as a packaged build with a SESSION_CONTEXT.md rather than a bare failure.
        quota_stop: Optional[GroqDailyQuotaError] = None
        failure_stop: Optional[Exception]         = None

        try:
            # The log's `[i/N]` is the loop position, not the stored slot:
            # slots 5, 8 and 9 carry two agents, so `[5/9]` named two different
            # steps and `/9` was false once frontend_debugger had its own row.
            n_steps = len(steps_def)
            for pos, (step_num, step_name, fn) in enumerate(steps_def, start=1):

                # ── Cooperative cancellation ──────────────────────────────────
                if self._cancel_check():
                    logger.info(
                        f"🚫 Build {self.build_id[:8]} cancelled before "
                        f"step {step_num} ({step_name})"
                    )
                    raise PipelineCancelledError(
                        f"Cancelled before step {step_num} ({step_name})"
                    )

                result.current_step = step_num
                step_start          = datetime.now()

                self._emit_progress(step_num, step_name, "running")
                logger.info(f"🔄 [{pos}/{n_steps}] {step_name}…")

                try:
                    val = self._run_step_with_timeout(step_num, step_name, fn)

                    attr = result_attr_map.get((step_num, step_name))
                    if attr:
                        setattr(result, attr, val)

                    # Phase 27.8: a React build gets its Vite scaffold before
                    # any code is written, so the generator only writes src/.
                    if step_name == "architect":
                        self._install_react_scaffold(result)

                    # Phase 20.3: purge forbidden files after backend generation
                    if step_name == "backend_developer":
                        root = result.architecture.get("root_folder", "project")
                        deleted = self._purge_forbidden_files(root)
                        if deleted:
                            logger.warning(
                                f"🗑️  Purged {len(deleted)} forbidden file(s) "
                                f"after backend generation: {deleted}"
                            )
                            # BUG FIX v2.2.1 (Gap A): use forward-slash normalised
                            # strings for comparison so this works on Windows too.
                            # Old code:  str(Path(root) / d)  → uses OS separator
                            # New code:  f"{root}/{d}".replace("\\", "/")  → always /
                            if result.backend_files:
                                purged_set = {
                                    f"{root}/{d}".replace("\\", "/")
                                    for d in deleted
                                }
                                result.backend_files = [
                                    f for f in result.backend_files
                                    if f.replace("\\", "/") not in purged_set
                                ]

                    elapsed   = round((datetime.now() - step_start).total_seconds(), 1)
                    step_data = self._build_step_data(step_name, val)
                    step_data["elapsed_seconds"] = elapsed

                    # A step that had nothing to do says so. It still counts
                    # as completed below: it finished, and the handoff must
                    # not list it as pending work.
                    skip_reason = (
                        getattr(self.frontend_debugger, "skip_reason", "")
                        if step_name == "frontend_debugger" else ""
                    )
                    if skip_reason:
                        step_data["reason"] = skip_reason
                        self._emit_progress(step_num, step_name, "skipped", step_data)
                        logger.info(f"⏭️  [{pos}/{n_steps}] {step_name} skipped: {skip_reason}")
                    else:
                        self._emit_progress(step_num, step_name, "done", step_data)
                        logger.info(f"✅ [{pos}/{n_steps}] {step_name} done in {elapsed}s")

                    completed_labels.append(f"{step_num}. {step_name}")

                    # Phase 21: the old hard gate lived here and raised
                    # PipelineVerificationError, aborting the build before the
                    # documenter ever ran. It now repairs what it can and
                    # records what it cannot.
                    if step_name == "tester":
                        result.remediation = self._refine_and_remediate(result)
                        if result.remediation.degraded:
                            result.degraded = True
                        else:
                            logger.info(
                                "Deployable-build check passed: imports/debug/tests verified"
                            )

                except PipelineCancelledError:
                    raise

                # ── Phase 21: quota interception ──────────────────────────────
                except GroqDailyQuotaError as quota_exc:
                    elapsed = round((datetime.now() - step_start).total_seconds(), 1)
                    self._emit_progress(step_num, step_name, "failed", {
                        "error":           str(quota_exc),
                        "error_type":      "GroqDailyQuotaError",
                        "quota_exhausted": True,
                        "elapsed_seconds": elapsed,
                    })
                    logger.error(
                        f"🔑 [{pos}/{n_steps}] {step_name} stopped after {elapsed}s: "
                        f"LLM daily quota exhausted. Packaging work-in-progress "
                        f"with a handoff document instead of failing the build."
                    )
                    quota_stop = quota_exc
                    break

                except Exception as exc:
                    elapsed = round((datetime.now() - step_start).total_seconds(), 1)
                    tb      = traceback.format_exc()

                    self._emit_progress(step_num, step_name, "failed", {
                        "error":           str(exc),
                        "error_type":      type(exc).__name__,
                        "traceback":       tb[-1000:],
                        "elapsed_seconds": elapsed,
                        "timed_out":       isinstance(exc, TimeoutError),
                    })
                    logger.error(
                        f"💥 [{pos}/{n_steps}] {step_name} failed after {elapsed}s: {exc}"
                    )

                    # Phase 19.3: frontend_debugger failure is non-fatal
                    if step_name == "frontend_debugger":
                        logger.warning(
                            "⚠️  FrontendDebugger failed — continuing without TS fixes"
                        )
                        continue

                    # Phase 21: if real code already exists on disk, a later-step
                    # crash must not discard it. Package it with a diagnostic
                    # document instead. Only a failure before any code was
                    # generated is a genuine `failed` build.
                    if result.backend_files:
                        failure_stop = exc
                        break

                    raise

            # ── Verification must happen, even when a step did not ────────────
            #
            # `_refine_and_remediate` is called from inside the per-step `try`,
            # right after the tester returns. So when the tester raised — or
            # timed out twice at 900s — the loop broke and NOTHING ran: no
            # static audit, no SQL check, no runtime smoke test, no shape
            # verifiers. The build was then packaged and shipped, and its report
            # was indistinguishable from a build that had passed every one of
            # them. That is the same "silence reads as clean" defect the
            # VerificationOutcome states exist to remove, one level up.
            #
            # A quota stop is the exception: `_refine_and_remediate` has its own
            # quota gate and would produce a degraded report without spending
            # tokens, but running it here would also re-enter the debugger for a
            # build we already know is paused. The handoff document covers that
            # case and says plainly that verification did not run.
            if result.remediation is None and quota_stop is None and (
                result.backend_files or result.frontend_files
            ):
                logger.warning(
                    "  🧾 Verification never ran (the pipeline stopped before the "
                    "tester) — running it now so this build is not reported as "
                    "clean by default"
                )
                try:
                    result.remediation = self._refine_and_remediate(result)
                    if result.remediation.degraded:
                        result.degraded = True
                except Exception as e:
                    logger.warning(f"  ⚠️  Late verification failed: {e}")

            # ── Ship code, not the verifier's leftovers ───────────────────────
            self._drop_runtime_state(result)

            # ── Finalisation ──────────────────────────────────────────────────
            result.completed_steps = completed_labels
            result.pending_steps   = [
                lbl for lbl in step_labels if lbl not in completed_labels
            ]
            result.progress_percent = round(
                100.0 * len(completed_labels) / max(1, len(step_labels)), 1
            )

            if quota_stop is not None:
                self._finalise_with_context(
                    result,
                    reason       = "quota_exhausted",
                    error_detail = str(quota_stop),
                    quota_error  = quota_stop,
                )
                result.quota_paused      = True
                result.degraded          = True
                result.completion_reason = (
                    f"LLM daily quota exhausted during step "
                    f"{result.current_step} ({result.progress_percent:.0f}% complete). "
                    f"Generated files packaged with SESSION_CONTEXT.md."
                )
                result.complete(success=True)

            elif failure_stop is not None:
                self._finalise_with_context(
                    result,
                    reason       = "step_failed",
                    error_detail = f"{type(failure_stop).__name__}: {failure_stop}",
                )
                result.degraded          = True
                result.error             = str(failure_stop)
                result.completion_reason = (
                    f"Step {result.current_step} failed "
                    f"({type(failure_stop).__name__}), but generated code was "
                    f"packaged with SESSION_CONTEXT.md."
                )
                result.complete(success=True)

            elif result.degraded:
                self._finalise_with_context(
                    result,
                    reason       = "remediation_incomplete",
                    error_detail = "",
                )
                unresolved = result.remediation.unresolved if result.remediation else []
                result.completion_reason = (
                    f"Build completed with {len(unresolved)} unresolved "
                    f"verification issue(s) after automatic repair. "
                    f"See SESSION_CONTEXT.md."
                )
                result.complete(success=True)

            else:
                result.completion_reason = ""
                # A clean build owes the reader a report too. Until this, only
                # DEGRADED builds explained themselves: `done` shipped README
                # and SETUP alone, so a build that passed every check while
                # serving a 500 through an optional field said nothing at all.
                # BUILD_REPORT.md states what was checked, what was not, and
                # the known limits of the checks themselves.
                try:
                    result.session_context_path = (
                        self.documenter.generate_build_report(
                            intent                = result.intent,
                            architecture          = result.architecture,
                            backend_files         = result.backend_files,
                            frontend_files        = result.frontend_files,
                            verification_outcomes = getattr(
                                result, "verification_outcomes", []),
                            remediation           = result.remediation,
                        )
                    )
                except Exception as e:
                    logger.warning(f"⚠️  BUILD_REPORT.md skipped: {e}")
                result.complete(success=True)

        except PipelineCancelledError:
            result.cancelled = True
            result.complete(success=False)

        except Exception as e:
            result.error = str(e)
            result.complete(success=False)
            logger.error(
                f"💥 Pipeline failed at step {result.current_step}: {e}",
                exc_info=True,
            )

        self._note_preflight(result)
        return result

    #: Phase 27.8: the files the PLATFORM owns in a React build. The model
    #: never writes them, and a planned file with one of these paths is
    #: dropped: an invented package.json has no lockfile, so `npm ci` cannot
    #: run and the install is neither offline nor reproducible.
    REACT_SCAFFOLD_FILES = ("package.json", "package-lock.json",
                            "vite.config.js", "index.html",
                            "src/main.jsx", "src/api.js", "src/index.css")

    def _install_react_scaffold(self, result: "BuildResult") -> list[str]:
        """
        Copy the pinned Vite + React scaffold into `frontend/` (27.8).

        Only for the `react` profile. The scaffold is a platform template
        (`templates/react_vite`): pinned versions with a real lockfile, so
        `npm ci` is reproducible and can run offline in the sandbox. Returns
        the files written, OUTPUT_DIR-relative. Never raises.
        """
        if getattr(self, "stack_profile", "default") != "react":
            return []
        import shutil

        import config
        try:
            root = result.architecture.get("root_folder", "")
            if not root:
                return []
            source = Path(__file__).resolve().parent.parent / "templates" / "react_vite"
            target = Path(config.OUTPUT_DIR) / root / "frontend"
            target.mkdir(parents=True, exist_ok=True)
            written = []
            for rel in self.REACT_SCAFFOLD_FILES:
                src = source / rel
                if not src.is_file():
                    continue
                dst = target / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                copy_nofollow(src, dst)
                written.append(f"{root}/frontend/{rel}")
            # The architect may have planned its own package.json or entry
            # point; the copies above have just replaced them, and the planned
            # entries must not be generated over the top.
            files = [f for f in (result.architecture.get("files") or [])
                     if not self._is_scaffold_path(f.get("path", ""))]
            result.architecture["files"] = files
            logger.info(f"⚛️  React scaffold installed: {len(written)} file(s) "
                        f"under {root}/frontend/")
            return written
        except Exception as e:
            logger.warning(f"⚠️  Could not install the React scaffold: {e}")
            return []

    @classmethod
    def _is_scaffold_path(cls, path: str) -> bool:
        """Is this planned path one the scaffold owns?"""
        rel = str(path or "").replace("\\", "/").lstrip("./")
        rel = rel[len("frontend/"):] if rel.startswith("frontend/") else rel
        return rel in cls.REACT_SCAFFOLD_FILES

    def _note_preflight(self, result: "BuildResult") -> None:
        """
        Phase 27.2: tell the reader of the build's report what the idea looked
        like before the build, and whether the build's own analysis agreed.

        Appended to whichever report the build shipped (BUILD_REPORT.md for a
        clean build, SESSION_CONTEXT.md otherwise). It is NOT put into
        `result.intent`: every agent reads the intent, and a default build must
        send the model exactly what it sent before 27.2. Never raises; with no
        preflight (a direct `Pipeline().run`) it does nothing.
        """
        label = self.preflight
        if not label:
            return
        try:
            import config
            from tools.idea_shape import cross_check
            root = (result.architecture or {}).get("root_folder")
            if not root:
                return
            out = Path(config.OUTPUT_DIR) / root
            target = next((out / n for n in ("BUILD_REPORT.md", "SESSION_CONTEXT.md")
                           if (out / n).is_file()), None)
            if target is None:
                return
            lines = ["", "## Before the build", "",
                     f"- {label.get('reason') or 'No label was recorded.'}"]
            if label.get("substituted"):
                lines.append(f"- Built as: {label.get('will_build_as')}.")
            disagreement = cross_check(label, (result.intent or {}).get("app_type"))
            if disagreement:
                lines.append(f"- {disagreement}")
            with open(target, "a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            result.preflight_disagreement = disagreement
        except Exception as e:
            logger.warning(f"⚠️  Could not note the preflight label: {e}")

    # ── Phase 21: graceful finalisation ───────────────────────────────────────

    def _finalise_with_context(
        self,
        result:       BuildResult,
        reason:       str,
        error_detail: str = "",
        quota_error:  Optional[Exception] = None,
    ) -> None:
        """
        Package an interrupted or degraded build: purge forbidden files, write
        the normal docs if quota allows, and always write SESSION_CONTEXT.md.

        Never raises — this is the last thing standing between the user and
        losing their generated code.
        """
        root = result.architecture.get("root_folder", "project")

        try:
            purged = self._purge_forbidden_files(root)
            if purged:
                logger.warning(f"🗑️  Purged {len(purged)} forbidden file(s) before packaging")
        except Exception as e:
            logger.warning(f"⚠️  Final forbidden-file purge failed: {e}")

        # Quota snapshot + structured error details for the handoff document.
        quota_snapshot: dict = {}
        try:
            import llm_client
            quota_snapshot = llm_client.get_quota_snapshot()
        except Exception as e:
            logger.warning(f"⚠️  Could not capture quota snapshot: {e}")

        if quota_error is not None and hasattr(quota_error, "details"):
            try:
                result.quota_details = quota_error.details()
            except Exception:
                result.quota_details = {"message": str(quota_error)}

        # README/SETUP need the LLM — only attempt them when quota remains and
        # the documenter step did not already run.
        if result.doc_result is None and self._quota_available():
            try:
                logger.info("📝 Running documenter before packaging the partial build…")
                result.doc_result = self.documenter.run(
                    result.intent,
                    result.architecture,
                    result.backend_files,
                    review_results=result.review_results,
                )
                self._emit_progress(9, "documenter", "done", {"partial": True})
            except Exception as e:
                logger.warning(f"⚠️  Documenter failed during finalisation (non-fatal): {e}")

        # SESSION_CONTEXT.md — the template path makes no LLM calls, so this
        # works even when every key is dead. This is the whole point of Phase 21.
        try:
            self._emit_progress(9, "session_context", "running", {"reason": reason})
            path = self.documenter.generate_session_context(
                intent           = result.intent,
                architecture     = result.architecture,
                backend_files    = result.backend_files,
                frontend_files   = result.frontend_files,
                completed_steps  = result.completed_steps,
                pending_steps    = result.pending_steps,
                reason           = reason,
                quota_snapshot   = quota_snapshot,
                remediation      = result.remediation,
                progress_percent = result.progress_percent,
                debug_results    = result.debug_results,
                review_results   = result.review_results,
                test_results     = result.test_results,
                error_detail     = error_detail,
                verification_outcomes = getattr(result, "verification_outcomes", []),
            )
            result.session_context_path = path
            self._emit_progress(9, "session_context", "done", {
                "path":             path,
                "reason":           reason,
                "progress_percent": result.progress_percent,
            })
            logger.info(f"📄 Handoff document written: {path}")
        except Exception as e:
            logger.error(f"❌ Could not write SESSION_CONTEXT.md: {e}", exc_info=True)
            self._emit_progress(9, "session_context", "failed", {"error": str(e)})


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    def on_progress(progress):
        status  = progress["status"]
        step    = progress["step"]
        name    = progress["step_name"]
        data    = progress.get("data", {})
        elapsed = data.get("elapsed_seconds", "?")
        if status == "failed":
            print(f"  ❌ [slot {step}] {name}: FAILED — {data.get('error', '?')} ({elapsed}s)")
        elif status == "done":
            print(f"  ✅ [slot {step}] {name}: done ({elapsed}s)")
        else:
            print(f"  🔄 [slot {step}] {name}: {status}")

    pipeline = Pipeline(progress_callback=on_progress)
    result   = pipeline.run("Build a weather dashboard")
    print(result.summary())
