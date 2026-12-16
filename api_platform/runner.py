"""
api_platform/runner.py  v2.6.1  (Phase 20 — Authentic Test Scores + review_score fix)
=======================================================================================
Changes vs v2.6.0:

BUG FIX — review_score was always None in the database.

  Root cause in v2.6.0 (introduced during the Issue 11 refactor):
    The code extracted debug_results_list from result.debug_results but
    FORGOT to extract review_results_list from result.review_results.
    Then it called:
        review_score = _safe_review_score(debug_results_list, build_id)
    passing debug results (FileDebugResult objects, which have no .score
    attribute) to a function that looks for .score.  The function found
    no scores in any item and returned None every time.

  Fix (two lines added around line 445):
        review_results_list = (
            result.review_results
            if hasattr(result, "review_results") else []
        )
        review_score = _safe_review_score(review_results_list, build_id)  # ← was debug_results_list

  This restores the review_score field that has been silently NULL in the
  database for any build run with v2.6.0.

All v2.6.0 features retained unchanged:
  - Issue 11: _safe_test_score() cross-validates against debug_results
    (mock-only passes from debug-failed files excluded from numerator)
  - Cooperative cancellation
  - Token usage stored on cancel/fail/success
  - _safe_review_score / _safe_debug_score helpers
"""

import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from api_platform.database import (
    add_build_step,
    create_project,
    get_project,
    update_project,
    add_project_file,
)

logger = logging.getLogger(__name__)


def _stack_profile_of(build_id: str) -> str:
    """
    The stack profile recorded on a build's row (Phase 27.1). The ROW is the
    one source: the pipeline, a refine of it and a remix of it all read it
    here, so none of them can disagree with what the build says it is. A row
    from before 0007, or a missing one, is `default`, which is what every such
    build was generated with.
    """
    row = get_project(build_id) or {}
    return row.get("stack_profile") or "default"


def _preflight_of(build_id: str) -> dict | None:
    """The pre-build label recorded on a build's row (27.2), or None."""
    import json
    try:
        value = json.loads((get_project(build_id) or {}).get("preflight") or "null")
        return value if isinstance(value, dict) else None
    except Exception:
        return None

# ── Phase 21: build status vocabulary ─────────────────────────────────────────
# done               — every verification gate clean
# done_with_context  — usable code exists but the build was degraded or paused
# unusable           — the build finished and the code is downloadable, but the
#                      artifact does not run at all (no routes, CLI dies on
#                      --help, nothing generated). Distinct from `failed`,
#                      which means the pipeline itself crashed.
#                      by quota; SESSION_CONTEXT.md explains what to do next.
#                      Downloadable, exactly like `done`.
# failed             — crashed before producing any usable code
# cancelled          — user cancelled
# `unusable` is downloadable on purpose. The contract has always been that no
# generated code is discarded — the verdict tells the user the thing does not
# run, it does not withhold the code they can fix.
DOWNLOADABLE_STATUSES = ("done", "done_with_context", "unusable")
TERMINAL_STATUSES     = ("done", "done_with_context", "unusable",
                         "failed", "cancelled")


def terminal_status(*, cancelled: bool, unusable: bool, degraded: bool,
                    success: bool) -> str:
    """
    The four-way terminal status, in precedence order (Phase 21).

    Extracted in Phase 32 so a remix's zero-token re-verification derives its
    status by exactly this rule rather than by a copy of it. `unusable` is a
    floor beneath `done_with_context`, not a replacement for `failed`: the
    pipeline finished and the code is downloadable, and it does not run.
    """
    if cancelled:
        return "cancelled"
    if unusable:
        return "unusable"
    if degraded:
        return "done_with_context"
    if success:
        return "done"
    return "failed"


def _utcnow() -> datetime:
    """
    Now, in UTC, as this module has always recorded it.

    `_utcnow()` is deprecated from 3.12. Its replacement is aware, and
    an aware `.isoformat()` appends "+00:00" -- which would make new rows sort
    and compare differently from the ~1,000 timestamps already in the database.
    Dropping the tzinfo keeps the stored format byte-identical.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _safe_text(value) -> str | None:
    """A short string for the DB, or None. Never raises."""
    try:
        text = str(value or "").strip()
        return text[:500] or None
    except Exception:
        return None


#: The column budget for a JSON record.
_MAX_JSON_CHARS = 20000


def _safe_json(value) -> str | None:
    """
    JSON for the DB, or None. Never let bookkeeping break a build.

    **Cutting JSON at a character count does not produce a smaller record, it
    produces one that does not parse** — and an unparseable verification column
    does not read as "partial", it reads as *no record at all*:
    `run_live_matrix.verification_verdict` reports "this build is unverified",
    and a row that verified fine fails on the strength of its evidence being too
    long to store. That is the §4.39 shape again, the record and its reader
    disagreeing, except here the record destroys itself.

    It stayed invisible because nothing had ever reached the cap: 30 of the 31
    stored records parse and the largest is 13,708 chars. Phase 26.5 put pytest
    output in `evidence` and the very first live build wrote 20,000 chars cut
    mid-string. The budget was fine; truncation was never a safe way to enforce
    it.

    So shed whole FIELDS, largest first, and keep the result valid JSON:
    evidence goes, then findings, then everything but the verdict itself. What
    survives is always the part a reader needs most — which check, and what it
    decided.
    """
    try:
        if not value:
            return None
        text = json.dumps(value)
        if len(text) <= _MAX_JSON_CHARS:
            return text

        if isinstance(value, list) and all(isinstance(o, dict) for o in value):
            # 1. Drop the bulkiest evidence first, one outcome at a time, so a
            #    record loses only as much as it has to.
            pared = [dict(o) for o in value]
            for o in sorted(
                pared, key=lambda d: len(json.dumps(d.get("evidence") or {})),
                reverse=True,
            ):
                if len(json.dumps(pared)) <= _MAX_JSON_CHARS:
                    break
                if o.get("evidence"):
                    o["evidence"] = {"trimmed": "too large to store"}
            text = json.dumps(pared)
            if len(text) <= _MAX_JSON_CHARS:
                return text

            # 2. Then the findings, which are prose and can be re-derived by
            #    re-running the check. The verdict cannot.
            for o in pared:
                if o.get("findings"):
                    o["findings"] = [
                        f"{len(o['findings'])} finding(s) too large to store"]
            text = json.dumps(pared)
            if len(text) <= _MAX_JSON_CHARS:
                return text

            # 3. The verdict alone. Still a real record, still parses.
            text = json.dumps([
                {k: o.get(k) for k in ("check", "status", "shape")}
                for o in pared
            ])
            if len(text) <= _MAX_JSON_CHARS:
                return text

        # Nothing recognisable to shed. Storing a prefix would be storing
        # garbage, so store nothing and let the reader say "no record" honestly
        # rather than be told one exists and fail to read it.
        logger.warning(
            f"⚠️  A JSON record of {len(text)} chars exceeds the "
            f"{_MAX_JSON_CHARS}-char column budget and could not be pared down; "
            f"storing no record rather than an unparseable one")
        return None
    except Exception:
        return None


# ── Safe score helpers ────────────────────────────────────────────────────────

def _safe_review_score(review_results: list, build_id: str) -> float | None:
    if not review_results:
        logger.warning(f"[{build_id[:8]}] review_results is empty — review_score=None")
        return None
    scores = []
    for r in review_results:
        raw = None
        for attr in ("score", "rating", "value", "review_score"):
            if hasattr(r, attr):
                raw = getattr(r, attr)
                break
        if raw is None and isinstance(r, dict):
            raw = r.get("score") or r.get("rating")
        if raw is None:
            continue
        try:
            val = float(str(raw).split("/")[0].strip())
            if 1.0 <= val <= 10.0:
                scores.append(val)
        except (ValueError, TypeError):
            pass
    if not scores:
        return None
    return round(sum(scores) / len(scores), 2)


def _safe_debug_score(debug_results: list, build_id: str) -> str | None:
    if not debug_results:
        return None
    passed = 0
    for r in debug_results:
        success = None
        for attr in ("success", "passed", "fixed", "ok"):
            if hasattr(r, attr):
                success = bool(getattr(r, attr))
                break
        if success is None and isinstance(r, dict):
            for key in ("success", "passed", "fixed", "ok"):
                if key in r:
                    success = bool(r[key])
                    break
        if success is None:
            success = True
        if success:
            passed += 1
    return f"{passed}/{len(debug_results)}"


def _safe_test_score(
    test_results:  list,
    build_id:      str,
    debug_results: list = None,
) -> str | None:
    """
    Compute the test score string ("passed/total") from test_results.

    Issue 11 FIX: when debug_results is supplied, test passes for files
    whose debug success=False are excluded from the numerator.  The total
    (denominator) still counts all generated tests so the score reflects
    genuine coverage, not inflated mock-only passes.

    Example:
      routes.py   → debug success=False, tests: 2 passed (mock-only)
      services.py → debug success=True,  tests: 3 passed (real)
      Old score: "5/5"  (misleadingly perfect)
      New score: "3/5"  (authentic — only services.py passes count)
    """
    if not test_results:
        return None

    PASSED_ATTRS = ("passed", "passed_count", "num_passed", "tests_passed")
    TOTAL_ATTRS  = ("tests_generated", "total", "num_tests", "tests_total", "count")

    # Build a set of file paths where debug succeeded (for quick lookup)
    debug_passed_files: set[str] | None = None
    if debug_results:
        debug_passed_files = set()
        for r in debug_results:
            success = None
            for attr in ("success", "passed", "fixed", "ok"):
                if hasattr(r, attr):
                    success = bool(getattr(r, attr))
                    break
            if success is None and isinstance(r, dict):
                for key in ("success", "passed", "fixed", "ok"):
                    if key in r:
                        success = bool(r[key])
                        break
            if success:
                fp = (
                    getattr(r, "file_path", None)
                    or (r.get("file_path") if isinstance(r, dict) else None)
                )
                if fp:
                    debug_passed_files.add(fp)

    total_passed  = 0
    total_tests   = 0
    any_attempted = False

    for r in test_results:
        skipped = (
            r.get("skipped", False) if isinstance(r, dict)
            else getattr(r, "skipped", False)
        )
        if not skipped:
            any_attempted = True

        p, t = None, None
        if isinstance(r, dict):
            for a in PASSED_ATTRS:
                if a in r: p = r[a]; break
            for a in TOTAL_ATTRS:
                if a in r: t = r[a]; break
        else:
            for a in PASSED_ATTRS:
                if hasattr(r, a): p = getattr(r, a); break
            for a in TOTAL_ATTRS:
                if hasattr(r, a): t = getattr(r, a); break

        try:
            p_int = int(p or 0)
            t_int = int(t or 0)
        except (TypeError, ValueError):
            p_int = t_int = 0

        total_tests += t_int

        # Issue 11: only count passes for files that also passed debugging
        if debug_passed_files is not None and not skipped:
            fp = (
                getattr(r, "file_path", None)
                or (r.get("file_path") if isinstance(r, dict) else None)
            )
            if fp and fp not in debug_passed_files:
                logger.debug(
                    f"[{build_id[:8]}] Excluding {p_int} mock-only test pass(es) "
                    f"from '{fp}' (debug success=False)"
                )
                continue  # exclude from numerator, already added to total

        total_passed += p_int

    if total_tests == 0:
        return "0/0 (collection errors)" if any_attempted else None
    return f"{total_passed}/{total_tests}"


def _safe_intent(result, build_id: str) -> dict:
    try:
        val = result.intent
        return val if isinstance(val, dict) else {}
    except AttributeError:
        return {}


def _safe_arch(result, build_id: str) -> dict:
    try:
        val = result.architecture
        return val if isinstance(val, dict) else {}
    except AttributeError:
        return {}


# ── JobRunner ─────────────────────────────────────────────────────────────────

# Files a build produced, recorded so `GET /projects/{id}` can list them.
# `add_project_file` has existed since Phase 14 and nothing ever called it: the
# `files` table was empty for all 58 builds in the database, so every project
# detail page reported `file_count: 0` while its ZIP held eighteen files.
_FILES_SKIPPED_DIRS = {"__pycache__", ".git", ".venv", "venv", "node_modules",
                       ".pytest_cache", ".mypy_cache", "dist", "build"}
_FILES_MAX_RECORDED = 500


def _settle_lineage(build_id: str, result) -> None:
    """
    Act on the regression gate's verdict, once the build's row is written.

    This is the only place a version becomes its lineage's current one, and it
    happens AFTER the verification record is stored — the gate's decision and
    the evidence behind it must land together, or a reader can see a promoted
    version whose record has not arrived yet.

    Three outcomes, and the difference between the last two is the point:

    * clean          — the version becomes current.
    * regressed      — it does not, and `regressed` is set so the report and
                       the timeline can both say why. The parent stays current.
    * **no baseline** — it does not become current either, but it is NOT marked
                        regressed, because nothing is known about whether it
                        regressed. Marking it would be asserting a comparison
                        that could not be made; promoting it would be acting on
                        one. It sits as the newest version with a report saying
                        the previous version's record could not be read.

    A from-scratch build (no gate) leaves the lineage alone: `create_project`
    already made it version 1 and current.

    Never raises. A build that finished must not be lost to bookkeeping.
    """
    if not getattr(result, "is_refine", False):
        return
    try:
        from api_platform.database import (
            get_project, mark_regressed, set_current_version,
        )
        from tools import regression_gate

        row = get_project(build_id) or {}
        project_id = row.get("project_id")
        gate = getattr(result, "gate_result", None)
        verdict = getattr(gate, "verdict", None)

        if getattr(result, "regressed", False):
            mark_regressed(build_id, True)
            logger.warning(
                f"♻️  {build_id[:8]} regressed; lineage {(project_id or '?')[:8]} "
                f"stays on the previous version")
            return

        if verdict == regression_gate.UNCHANGED:
            # Nothing changed: the lineage stays where it is, and the version
            # is NOT marked regressed — it lost nothing, it gained nothing.
            logger.info(
                f"♻️  {build_id[:8]}: nothing was changed, so it does not "
                f"become the current version")
            return

        if verdict == regression_gate.NO_BASELINE:
            logger.warning(
                f"♻️  {build_id[:8]}: no baseline to compare against, so it is "
                f"NOT being made the current version. The previous version's "
                f"verification record could not be read.")
            return

        if project_id and set_current_version(project_id, build_id):
            logger.info(
                f"♻️  {build_id[:8]} is now version {row.get('version')} and "
                f"current for lineage {project_id[:8]}")
    except Exception as e:
        logger.warning(f"⚠️  Could not settle the lineage for {build_id[:8]}: {e}")


def _record_project_files(build_id: str, output_path: Optional[str]) -> int:
    """
    Walk a finished build's output directory into the `files` table.

    Best-effort by design: a build that produced real code must not be marked
    failed because listing its files went wrong.
    """
    if not output_path:
        return 0
    root = Path(output_path)
    if not root.is_dir():
        return 0
    recorded = 0
    try:
        for path in sorted(root.rglob("*")):
            if recorded >= _FILES_MAX_RECORDED:
                logger.warning(
                    f"[{build_id[:8]}] More than {_FILES_MAX_RECORDED} files — "
                    f"recording stopped there"
                )
                break
            if not path.is_file():
                continue
            if any(part in _FILES_SKIPPED_DIRS for part in path.parts):
                continue
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                continue
            add_project_file(build_id, relative, path.suffix.lstrip(".") or None)
            recorded += 1
    except Exception as e:
        logger.warning(f"[{build_id[:8]}] Could not record project files: {e}")
    if recorded:
        logger.info(f"[{build_id[:8]}] Recorded {recorded} generated file(s)")
    return recorded



def _record_disk_usage(build_id: str, output_path: Optional[str]) -> int:
    """
    Measure a finished build's directory once, onto its row (Phase 33).

    Measured HERE, at the end of the build, because the per-account quota is
    consulted on the path that queues work — where walking a few dozen
    directories per request is exactly the cost an abuse control is meant to
    avoid. The `files` table cannot stand in for it: it skips `node_modules`
    and stops at 500 entries, so a React build would be recorded as a fraction
    of its real size.

    Best-effort, like `_record_project_files`: a build that produced working
    code is not failed because measuring it went wrong.
    """
    try:
        from api_platform.retention import directory_bytes
        size = directory_bytes(output_path)
        update_project(build_id, disk_bytes=size)
        return size
    except Exception as e:
        logger.warning(f"[{build_id[:8]}] Could not record disk usage: {e}")
        return 0


# ── Admission: how much work one account, and the whole server, may have queued
#
# Phase 33. The rate limits in `ratelimit.py` bound how OFTEN a caller may ask;
# these bound how much can be in flight at once, which is the thing that
# actually costs a worker, a Docker volume and a directory. They live in the
# runner rather than in a route because four routes queue work (build, refine,
# rebuild, remix) and a limit that only three of them apply is not a limit.
#
# Both are counted under the runner's own lock against ONE dict of admitted
# jobs, so two requests that arrive together cannot both see a free slot.

class BuildAdmissionError(RuntimeError):
    """Refused before any row exists. Routes answer with `status_code`."""
    status_code = 503
    detail = "build_refused"
    headers: dict[str, str] = {}


class AlreadyBuilding(BuildAdmissionError):
    """
    This account already has a build in flight.

    409, not 429: it is not "too often", it is a state the caller can see and
    resolve — the build they already have is on their own screen.
    """
    status_code = 409
    detail = "build_in_progress"


class QueueFull(BuildAdmissionError):
    """
    The server as a whole is at its cap. 503 with `Retry-After`: the caller did
    nothing wrong and the condition is temporary.
    """
    status_code = 503
    detail = "queue_full"
    headers = {"Retry-After": "60"}


class OverDiskQuota(BuildAdmissionError):
    """
    This account's builds already fill its share of the disk.

    409, like `AlreadyBuilding`, and for the same reason: it is a state the
    caller can see and fix — by deleting a project — not a wait. Retrying
    changes nothing, so it carries no `Retry-After`.
    """
    status_code = 409
    detail = "disk_quota_exceeded"


def max_builds_per_user() -> int:
    """Read at call time so a test can raise it without re-importing."""
    try:
        return max(1, int(os.getenv("MAX_BUILDS_PER_USER", "1")))
    except ValueError:
        return 1


def build_queue_max() -> int:
    """
    The cap on jobs ADMITTED and not yet finished — running plus waiting, not
    waiting alone. It is the total the server is on the hook for.
    """
    try:
        return max(1, int(os.getenv("BUILD_QUEUE_MAX", "10")))
    except ValueError:
        return 10


class JobRunner:
    def __init__(self, max_workers: int = 3):
        self.max_workers = max_workers
        self._executor:  Optional[ThreadPoolExecutor] = None
        self._futures:   dict[str, Future]  = {}
        self._cancelled: set[str]           = set()
        self._lock       = threading.Lock()
        self._running:   set[str]           = set()
        #: Phase 33 — every admitted job, build_id → owner_id, from the moment
        #: a slot is reserved until the future is done. It is the authority for
        #: admission, not `_futures`: a job is reserved before its future
        #: exists, and the window in between is exactly when two concurrent
        #: requests would otherwise both find a free slot.
        self._inflight:  dict[str, str | None] = {}

    def start(self):
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix="builder",
        )
        logger.info(f"🔧 Worker pool: {self.max_workers} workers ready")

    def shutdown(self, wait: bool = True):
        if self._executor:
            active = len(self._running)
            if active:
                logger.info(f"⏳ Waiting for {active} active job(s) to complete…")
            # Queued builds are cancelled, not started: a shutdown is usually a
            # redeploy, and compose kills the container ten seconds later, so a
            # build starting now only leaves half its files and a container
            # behind. The next boot's sweep settles their rows as `failed`.
            self._executor.shutdown(wait=wait, cancel_futures=True)
            logger.info("✅ JobRunner shutdown complete")

    def _admit(self, build_id: str, owner_id: str | None) -> None:
        """
        Reserve a slot for a job about to be queued, or refuse it.

        Raises BEFORE any row, directory or copy is made, so a refused caller
        costs the server one query and a dictionary lookup. Every caller that
        reserves must release on failure (`_release`); the success path is
        released by `_on_future_done`.
        """
        # Outside the lock: it is a database query, and the lock is held by
        # every start and every completion. The race it allows — two requests
        # from one account both reading "under quota" — is bounded by
        # MAX_BUILDS_PER_USER below, which is not.
        from api_platform.retention import over_quota

        over, used, limit = over_quota(owner_id)
        if over:
            raise OverDiskQuota(
                f"this account's builds occupy {used // (1024 * 1024)} MB of "
                f"its {limit // (1024 * 1024)} MB")

        with self._lock:
            if len(self._inflight) >= build_queue_max():
                raise QueueFull(
                    f"the server is at its limit of {build_queue_max()} "
                    f"builds in flight")
            if owner_id is not None:
                mine = sum(1 for o in self._inflight.values() if o == owner_id)
                if mine >= max_builds_per_user():
                    raise AlreadyBuilding(
                        f"this account already has {mine} build(s) in flight")
            self._inflight[build_id] = owner_id

    def _release(self, build_id: str) -> None:
        with self._lock:
            self._inflight.pop(build_id, None)

    def start_build(self, prompt: str, owner_id: str | None = None,
                    *, stack_profile: str | None = None,
                    preflight: str | None = None) -> str:
        build_id = str(uuid.uuid4())
        self._admit(build_id, owner_id)
        try:
            # Phase 27.2: every new build is labelled HERE, not by the UI, so a
            # rebuild and a direct API call get the same label as the new-build
            # page. The label decides the profile unless a caller chose one.
            if preflight is None:
                import json as _json
                from tools.idea_shape import classify
                label = classify(prompt)
                preflight = _json.dumps(label.as_dict())
                if stack_profile is None:
                    stack_profile = label.profile
            # Phase 28: the owner is recorded at creation, so there is never a
            # moment when a new build is visible to nobody — or to everybody.
            # Phase 27.1: so is the stack profile, which the pipeline reads back
            # from the row (`_stack_profile_of`) rather than being handed it.
            create_project(build_id, prompt, owner_id=owner_id,
                           stack_profile=stack_profile, preflight=preflight)
            update_project(build_id, status="queued")

            if self._executor is None:
                raise RuntimeError("JobRunner not started. Call start() first.")

            future = self._executor.submit(self._run_build, build_id, prompt, owner_id)
            with self._lock:
                self._futures[build_id] = future
            future.add_done_callback(lambda f: self._on_future_done(build_id, f))
            logger.info(f"📋 Queued build {build_id[:8]}… — '{prompt[:60]}'")
        except BaseException:
            # Nothing was queued, so the slot must not stay reserved.
            self._release(build_id)
            raise
        return build_id

    def start_refine(self, parent_build_id: str, change_request: str,
                     owner_id: str | None = None, repair_brief=None) -> str:
        """
        Queue the next version of an existing project (Phase 31).

        The parent is read and validated HERE, synchronously, before a row
        exists. A refine that cannot start must fail as a 4xx the caller can
        read — "the version you asked to refine has no files on disk" — rather
        than as a queued build that fails a minute later in a log.

        The new row carries the parent's LINEAGE, so the version number and the
        timeline are correct from the moment it is queued, before any work is
        done. It does NOT become the lineage's current version: that is the
        regression gate's decision and it has not run yet.

        `repair_brief` (a `tools.failure_brief.FailureBrief`) makes this a
        REPAIR rebuild of a failed build: the pipeline plans against what the
        parent got wrong instead of against `change_request`, which is then
        only the short headline stored on the row.
        """
        build_id = str(uuid.uuid4())
        self._admit(build_id, owner_id)
        try:
            from tools.refine_base import snapshot_from_build  # RefineBaseError → caller

            base = snapshot_from_build(parent_build_id)
            base.repair = repair_brief

            if self._executor is None:
                raise RuntimeError("JobRunner not started. Call start() first.")

            create_project(
                build_id,
                # The lineage's prompt stays the ORIGINAL request. The change
                # request is its own column: a project called "add a tag filter"
                # would be unrecognisable in a list after two refines.
                base.prompt or change_request,
                owner_id=owner_id,
                project_id=base.project_id or None,
                parent_build_id=parent_build_id,
                change_request=change_request,
                # A lineage never changes stack halfway: a refine is generated
                # with the prompts its parent was.
                stack_profile=_stack_profile_of(parent_build_id),
            )
            update_project(build_id, status="queued")

            future = self._executor.submit(
                self._run_build, build_id, change_request, owner_id, base)
            with self._lock:
                self._futures[build_id] = future
            future.add_done_callback(lambda f: self._on_future_done(build_id, f))
            logger.info(
                f"📋 Queued refine {build_id[:8]}… of {parent_build_id[:8]} "
                f"(version {base.version} → {base.version + 1}) — "
                f"'{change_request[:60]}'")
        except BaseException:
            self._release(build_id)
            raise
        return build_id

    def start_remix(self, lineage_id: str, owner_id: str) -> str:
        """
        Copy a published project into the caller's account and queue its
        zero-token re-verification (Phase 32).

        Copies the PINNED build, never the lineage's current one — the remixer
        gets exactly what the gallery showed them. The copy is made HERE,
        synchronously, so a remix that cannot start is a 4xx rather than a
        queued job that fails in a log; only the verification is queued.

        Raises `LookupError` when the lineage is not published, and
        `RefineBaseError` when the pinned build has no files to copy.
        """
        build_id = str(uuid.uuid4())
        self._admit(build_id, owner_id)
        try:
            import config
            from api_platform import remix
            from api_platform.database import get_public
            from tools.refine_base import RefineBaseError, clone_parent, snapshot_from_build

            entry = get_public(lineage_id)
            if not entry:
                raise LookupError(f"lineage {lineage_id} is not published")
            source = snapshot_from_build(entry["published_build_id"])

            if self._executor is None:
                raise RuntimeError("JobRunner not started. Call start() first.")

            create_project(build_id, source.prompt, owner_id=owner_id,
                           remixed_from=source.build_id,
                           stack_profile=_stack_profile_of(source.build_id))
            try:
                dest = clone_parent(source, build_id)
            except RefineBaseError as e:
                update_project(build_id, status="failed",
                               completed_at=_utcnow().isoformat(),
                               completion_reason=f"the remix could not copy the "
                                                 f"project: {e}"[:500])
                raise
            stripped = remix.strip_state(dest)
            if stripped:
                logger.info(f"[{build_id[:8]}] remix: left behind the source's "
                            f"application state: {', '.join(stripped)}")

            update_project(
                build_id, status="queued",
                app_name=source.app_name or None, app_type=source.app_type or None,
                output_path=str(Path(config.OUTPUT_DIR) / dest.name),
                prompt_tokens=0, completion_tokens=0, total_tokens=0,
            )
            meta = {
                "title": entry.get("title") or source.app_name,
                "author": entry.get("display_name") or "Anonymous",
                "source_build_id": source.build_id,
                "source_root": str(source.root),
            }
            future = self._executor.submit(self._run_remix, build_id, dest, meta)
            with self._lock:
                self._futures[build_id] = future
            future.add_done_callback(lambda f: self._on_future_done(build_id, f))
            logger.info(f"📋 Queued remix {build_id[:8]}… of {source.build_id[:8]} "
                        f"(lineage {lineage_id[:8]})")
        except BaseException:
            self._release(build_id)
            raise
        return build_id

    def _run_remix(self, build_id: str, dest: Path, meta: dict) -> None:
        """
        Re-verify a remix on its own directory and record the result.

        No LLM client exists on this path, so no key context is set — there is
        nothing to set it for, and `llm_client` raises on a call without one.
        That is the enforcement of "a remix spends zero tokens", not a comment.
        """
        from api_platform import remix

        with self._lock:
            self._running.add(build_id)
        started = time.time()
        try:
            update_project(build_id, status="running")
            self._progress_callback(build_id, 1, "remix_copy", "done",
                                    {"source_build_id": meta["source_build_id"]})
            self._progress_callback(build_id, 2, "reverify", "running")
            result = remix.reverify(dest, pristine=Path(meta["source_root"]))

            when = _utcnow().replace(microsecond=0).isoformat()
            try:
                # Never through a link the remixed code may have left there.
                from tools.build_files import write_text_nofollow
                write_text_nofollow(
                    Path(dest) / "BUILD_REPORT.md",
                    remix.report(title=meta["title"], author=meta["author"],
                                 source_build_id=meta["source_build_id"],
                                 when=when, verification=result))
            except Exception as e:
                logger.warning(f"[{build_id[:8]}] remix report not written: {e}")

            reason = None
            if result["status"] == "unusable":
                reason = ("The copy was re-verified and does not run: "
                          + "; ".join(result["unusable_reasons"][:3]))
            update_project(
                build_id,
                status=result["status"],
                completed_at=_utcnow().isoformat(),
                duration_seconds=round(time.time() - started, 2),
                verification=_safe_json(result["outcomes"]),
                build_shape=_safe_text(result["shape"]),
                smoke_summary=_safe_text(result["smoke_summary"]),
                completion_reason=(reason or "")[:500] or None,
                progress_percent=100.0,
            )
            _record_project_files(build_id, str(dest))
            _record_disk_usage(build_id, str(dest))
            self._progress_callback(build_id, 2, "reverify", "done",
                                    {"status": result["status"]})
            self._progress_callback(build_id, -1, "complete", result["status"],
                                    {"downloadable": True})
            logger.info(f"✅ Remix {build_id[:8]} → {result['status']} in "
                        f"{time.time() - started:.1f}s (0 tokens)")
        except Exception as e:
            logger.exception(f"❌ Remix {build_id[:8]} failed: {e}")
            update_project(
                build_id, status="failed", completed_at=_utcnow().isoformat(),
                duration_seconds=round(time.time() - started, 2),
                completion_reason=f"re-verifying the remix failed: "
                                  f"{type(e).__name__}: {e}"[:500],
            )
            self._progress_callback(build_id, -1, "error", "failed",
                                    {"error": str(e)})
        finally:
            with self._lock:
                self._running.discard(build_id)

    def cancel_build(self, build_id: str) -> dict:
        project = get_project(build_id)
        if not project:
            return {"success": False, "reason": "not_found"}
        if project["status"] in TERMINAL_STATUSES:
            return {"success": False, "reason": f"already_{project['status']}"}

        with self._lock:
            self._cancelled.add(build_id)
            future = self._futures.get(build_id)

        if future and not future.running():
            cancelled = future.cancel()
            if cancelled:
                update_project(
                    build_id,
                    status       = "cancelled",
                    completed_at = _utcnow().isoformat(),
                )
                logger.info(f"🚫 Cancelled queued build {build_id[:8]}")
                return {"success": True, "reason": "cancelled_from_queue"}

        update_project(build_id, status="cancelled")
        logger.info(f"🚫 Signalled running build {build_id[:8]} to cancel")
        return {"success": True, "reason": "cancel_signal_sent"}

    def is_cancelled(self, build_id: str) -> bool:
        with self._lock:
            return build_id in self._cancelled

    def is_active(self, build_id: str) -> bool:
        """
        True while THIS process's pool is running or queuing the build.

        A build orphaned by a restart is neither, whatever its database row
        says: that is what lets the live socket tell a long step (keep
        streaming) from a build nobody is working on (time out).
        """
        with self._lock:
            if build_id in self._running:
                return True
            future = self._futures.get(build_id)
            return future is not None and not future.done()

    def get_pool_status(self) -> dict:
        with self._lock:
            active = len(self._running)
            queued = sum(
                1 for bid, f in self._futures.items()
                if bid not in self._running and not f.done()
            )
        available   = max(0, self.max_workers - active)
        utilization = round((active / self.max_workers) * 100, 1) if self.max_workers else 0.0
        return {
            "max":                 self.max_workers,
            "active":              active,
            "available":           available,
            "utilization_percent": utilization,
        }

    def get_queue_status(self) -> dict:
        with self._lock:
            running    = list(self._running)
            queued_ids = [
                bid for bid, f in self._futures.items()
                if bid not in self._running and not f.done()
            ]
        return {
            "running": len(running),
            "queued":  len(queued_ids),
            "workers": self.get_pool_status(),
        }

    def get_active_jobs(self) -> dict:
        with self._lock:
            running_ids = list(self._running)
            queued_ids  = [
                bid for bid, f in self._futures.items()
                if bid not in self._running and not f.done()
            ]
        running_jobs = []
        for bid in running_ids:
            p = get_project(bid)
            if p:
                running_jobs.append({
                    "build_id":   bid,
                    "app_name":   p.get("app_name"),
                    "status":     p.get("status"),
                    "created_at": p.get("created_at"),
                })
        queued_jobs = []
        for i, bid in enumerate(queued_ids):
            p = get_project(bid)
            if p:
                queued_jobs.append({
                    "build_id":       bid,
                    "queue_position": i + 1,
                    "status":         p.get("status"),
                    "created_at":     p.get("created_at"),
                })
        return {
            "running":      running_jobs,
            "queued":       queued_jobs,
            "total_active": len(running_jobs) + len(queued_jobs),
        }

    # ── Internal build runner ──────────────────────────────────────────────────

    def _run_build(self, build_id: str, prompt: str, owner_id: str | None = None,
                   base=None):
        """
        Phase 29: run the build spending its OWNER's Groq organisation — the
        operator's pool for an unowned or admin build, otherwise the user's own
        key — and nobody else's.

        The context is set here, in the builder thread, and reset in `finally`:
        builder threads are reused, and a context left behind would carry one
        owner's key into the next build that thread runs. The pipeline carries
        it into its step threads.
        """
        import llm_client
        from api_platform.groq_key import GroqKeyMissing, key_context_for_owner

        try:
            ctx = key_context_for_owner(owner_id)
        except GroqKeyMissing as exc:
            logger.warning(f"🔑 Build {build_id[:8]} not started: {exc}")
            update_project(
                build_id,
                status            = "failed",
                completed_at      = _utcnow().isoformat(),
                completion_reason = f"groq_key_missing: {exc}"[:500],
            )
            return

        token = llm_client.use_key_context(ctx)
        try:
            self._run_build_body(build_id, prompt, base=base)
        finally:
            llm_client.reset_key_context(token)
            rejected = llm_client.rejected_key_ids(ctx)
            if rejected:
                # Groq refused a key mid-build. Stop spending THAT key; once
                # none of the owner's keys is left working, they are back at
                # the key gate rather than letting the next build fail the
                # same way.
                from api_platform.database import mark_groq_key_unverified
                for key_id in rejected:
                    mark_groq_key_unverified(owner_id, key_id)
                    llm_client.forget_key_state(key_id)
                logger.warning(f"🔑 Build {build_id[:8]}: Groq rejected {len(rejected)} of "
                               f"the owner's {len(ctx.chain())} key(s); marked unverified.")

    def _run_build_body(self, build_id: str, prompt: str, base=None):
        if self.is_cancelled(build_id):
            return

        with self._lock:
            self._running.add(build_id)

        update_project(build_id, status="running")
        start_time = _utcnow()
        logger.info(f"▶️  Starting build {build_id[:8]}")

        result         = None
        pipeline_error = None
        quota_error    = None

        try:
            from agents.pipeline import Pipeline, PipelineCancelledError

            try:
                import llm_client
                llm_client.set_current_build_id(build_id)
                logger.info(f"[{build_id[:8]}] Token tracking registered")
            except Exception as tok_exc:
                logger.warning(f"[{build_id[:8]}] Could not register token tracking: {tok_exc}")

            def _on_progress(progress: dict):
                self._progress_callback(
                    build_id  = build_id,
                    step      = progress.get("step", 0),
                    step_name = progress.get("step_name", "unknown"),
                    status    = progress.get("status", "running"),
                    data      = progress.get("data"),
                )

            pipeline = Pipeline(
                build_id          = build_id,
                progress_callback = _on_progress,
                cancel_check      = lambda: self.is_cancelled(build_id),
                stack_profile     = _stack_profile_of(build_id),
                preflight         = _preflight_of(build_id),
            )
            result = pipeline.run(prompt, base=base)

        except Exception as exc:
            # Phase 21: a quota error that escapes the pipeline is NOT a build
            # failure — the pipeline already packaged whatever it generated.
            # Record it separately so the status branch below can mark the build
            # done_with_context instead of discarding it as failed.
            try:
                from llm_client import GroqDailyQuotaError
                is_quota = isinstance(exc, GroqDailyQuotaError)
            except Exception:
                is_quota = False

            if is_quota:
                quota_error = exc
                logger.error(
                    f"🔑 Build {build_id[:8]} stopped on LLM daily quota: {exc}"
                )
            else:
                pipeline_error = exc
                logger.exception(f"❌ Build {build_id[:8]} pipeline failed: {exc}")

        # ── Collect token usage regardless of cancel/fail/success ─────────────
        token_usage: dict = {"prompt_tokens": 0, "completion_tokens": 0,
                             "total_tokens": 0, "by_model": {}}
        tokens_by_model = "{}"
        try:
            import llm_client
            token_usage = llm_client.get_and_reset_token_usage(build_id)
            logger.info(
                f"[{build_id[:8]}] Tokens — "
                f"prompt={token_usage['prompt_tokens']:,}  "
                f"completion={token_usage['completion_tokens']:,}  "
                f"total={token_usage['total_tokens']:,}"
            )
            tokens_by_model = json.dumps(token_usage.get("by_model") or {})
        except Exception as tok_exc:
            logger.warning(f"[{build_id[:8]}] Could not collect token usage: {tok_exc}")

        duration = (_utcnow() - start_time).total_seconds()

        # ── Handle cancellation ───────────────────────────────────────────────
        if self.is_cancelled(build_id):
            update_project(
                build_id,
                status            = "cancelled",
                completed_at      = _utcnow().isoformat(),
                duration_seconds  = round(duration, 2),
                prompt_tokens     = token_usage["prompt_tokens"],
                completion_tokens = token_usage["completion_tokens"],
                total_tokens      = token_usage["total_tokens"],
                tokens_by_model   = tokens_by_model,
            )
            logger.info(
                f"🚫 Build {build_id[:8]} cancelled "
                f"({token_usage['total_tokens']:,} tokens used)"
            )
            with self._lock:
                self._running.discard(build_id)
            return

        # ── Extract scores ────────────────────────────────────────────────────
        review_score = None
        debug_score  = None
        test_score   = None
        intent       = {}
        arch         = {}
        output_path  = None
        # Phase 21: completion metadata persisted for every outcome
        completion_reason = ""
        progress_percent  = None

        if result is not None:
            try:
                intent = _safe_intent(result, build_id)
                arch   = _safe_arch(result, build_id)

                # BUG FIX v2.6.1: extract review_results AND debug_results separately.
                # v2.6.0 accidentally passed debug_results_list to _safe_review_score(),
                # which caused review_score to always be None (debug results have no
                # .score attribute).
                review_results_list = (
                    result.review_results
                    if hasattr(result, "review_results") else []
                )
                debug_results_list = (
                    result.debug_results
                    if hasattr(result, "debug_results") else []
                )
                test_results_list = (
                    result.test_results
                    if hasattr(result, "test_results") else []
                )

                # review_score uses review_results (ReviewResult objects with .score)
                review_score = _safe_review_score(review_results_list, build_id)
                # debug_score uses debug_results (FileDebugResult objects with .success)
                debug_score  = _safe_debug_score(debug_results_list, build_id)
                # Issue 11: pass debug_results to exclude mock-only passes
                test_score   = _safe_test_score(
                    test_results_list,
                    build_id,
                    debug_results=debug_results_list,
                )

                logger.info(
                    f"[{build_id[:8]}] Scores — "
                    f"review={review_score}, debug={debug_score!r}, test={test_score!r}"
                )
            except Exception as score_exc:
                logger.exception(f"[{build_id[:8]}] Score extraction error: {score_exc}")

            # Phase 21: output_path and completion metadata are computed OUTSIDE
            # the score try-block. A done_with_context build must always carry an
            # output_path — the download route refuses without one, which would
            # defeat the entire point of packaging a partial build.
            try:
                import config
                from pathlib import Path
                arch        = arch   or _safe_arch(result, build_id)
                intent      = intent or _safe_intent(result, build_id)
                root_folder = arch.get("root_folder") or intent.get("app_name", "project")
                output_path = str(Path(config.OUTPUT_DIR) / root_folder)
            except Exception as path_exc:
                logger.exception(f"[{build_id[:8]}] Output path resolution failed: {path_exc}")

            completion_reason = getattr(result, "completion_reason", "") or ""
            progress_percent  = getattr(result, "progress_percent", None)

        # ── Write final status to DB ──────────────────────────────────────────
        try:
            if pipeline_error is not None:
                # The folder, if one was written, is recorded and measured: a
                # failed build's files are on the disk and count toward its
                # owner's quota, and retention can only delete what it can find.
                from api_platform.retention import find_build_dir
                failed_path = output_path or find_build_dir(build_id)
                update_project(
                    build_id,
                    status            = "failed",
                    output_path       = failed_path,
                    completed_at      = _utcnow().isoformat(),
                    duration_seconds  = round(duration, 2),
                    prompt_tokens     = token_usage["prompt_tokens"],
                    completion_tokens = token_usage["completion_tokens"],
                    total_tokens      = token_usage["total_tokens"],
                    tokens_by_model   = tokens_by_model,
                    completion_reason = f"{type(pipeline_error).__name__}: {pipeline_error}"[:500],
                )
                _record_disk_usage(build_id, failed_path)
                self._progress_callback(
                    build_id, -1, "error", "failed",
                    {"error": str(pipeline_error)}
                )
            else:
                # ── Phase 21: four-way terminal status ────────────────────────
                # done_with_context means "usable code exists, but read
                # SESSION_CONTEXT.md first" — it is downloadable, unlike failed.
                is_cancelled = getattr(result, "cancelled", False) if result else False
                is_degraded  = bool(
                    result and (
                        getattr(result, "degraded", False)
                        or getattr(result, "quota_paused", False)
                    )
                )

                # `unusable` is a floor beneath done_with_context, not a
                # replacement for `failed`. `failed` means the pipeline crashed
                # and there may be nothing to download; `unusable` means the
                # pipeline finished, the code is here and downloadable, and the
                # thing it built does not run — an app that serves no routes, a
                # CLI that dies on --help, a page with no content.
                #
                # Before this, those shipped as done_with_context, the same
                # status as one flaky generated test, which made the status
                # useless as a signal. Row 4 finished done_with_context with a
                # valid ZIP while its web app served a single /health route and
                # its CLI had never been executed by anything.
                is_unusable = bool(result and getattr(result, "unusable", False))

                final_status = terminal_status(
                    cancelled=is_cancelled, unusable=is_unusable,
                    degraded=is_degraded,
                    success=bool(result and result.success),
                )

                if is_unusable:
                    reasons = list(getattr(result, "unusable_reasons", []) or [])
                    completion_reason = (
                        "The build completed and the code is downloadable, but it "
                        "does not run: " + "; ".join(reasons[:3])
                    ) or completion_reason

                # A quota error that escaped the pipeline entirely (result is
                # None or unmarked) still counts as a context handoff when the
                # pipeline managed to produce an output directory.
                if quota_error is not None and final_status == "failed":
                    final_status      = "done_with_context"
                    completion_reason = completion_reason or (
                        f"LLM daily quota exhausted: {quota_error}"
                    )

                update_project(
                    build_id,
                    status            = final_status,
                    app_name          = intent.get("app_name"),
                    app_type          = intent.get("app_type"),
                    complexity        = intent.get("complexity"),
                    review_score      = review_score,
                    debug_score       = debug_score,
                    test_score        = test_score,
                    output_path       = output_path,
                    completed_at      = _utcnow().isoformat(),
                    duration_seconds  = round(duration, 2),
                    prompt_tokens     = token_usage["prompt_tokens"],
                    completion_tokens = token_usage["completion_tokens"],
                    total_tokens      = token_usage["total_tokens"],
                    tokens_by_model   = tokens_by_model,
                    completion_reason = completion_reason[:500] or None,
                    progress_percent  = progress_percent,
                    # The "does it actually work" signal, persisted so it can be
                    # read without grepping the server log.
                    smoke_summary     = _safe_text(
                        getattr(result, "smoke_summary", "")),
                    verification      = _safe_json(
                        getattr(result, "verification_outcomes", [])),
                    build_shape       = _safe_text(
                        getattr(result, "build_shape", "")),
                )
                _record_project_files(build_id, output_path)
                _record_disk_usage(build_id, output_path)
                _settle_lineage(build_id, result)

                if final_status == "done_with_context":
                    logger.warning(
                        f"⚠️  Build {build_id[:8]} → done_with_context in {duration:.1f}s "
                        f"({progress_percent or 0:.0f}% complete, "
                        f"{token_usage['total_tokens']:,} tokens) — {completion_reason}"
                    )
                    self._progress_callback(
                        build_id, -1, "complete", final_status,
                        {
                            "reason":               completion_reason,
                            "progress_percent":     progress_percent,
                            "session_context_path": getattr(result, "session_context_path", ""),
                            "downloadable":         True,
                        },
                    )
                else:
                    logger.info(
                        f"✅ Build {build_id[:8]} → {final_status} in {duration:.1f}s "
                        f"({token_usage['total_tokens']:,} tokens)"
                    )
        except Exception as db_exc:
            logger.exception(f"[{build_id[:8]}] DB update failed: {db_exc}")
        finally:
            with self._lock:
                self._running.discard(build_id)

    def _progress_callback(self, build_id, step, step_name, status, data=None):
        add_build_step(build_id, step, step_name, status, json.dumps(data) if data else None)
        try:
            from api_platform.routes.websockets import notify_subscribers
            notify_subscribers(build_id, {
                "type":      "progress",
                "build_id":  build_id,
                "step":      step,
                "step_name": step_name,
                "status":    status,
                "timestamp": _utcnow().isoformat(),
                "data":      data,
            })
        except Exception:
            pass

    def _on_future_done(self, build_id: str, future: Future):
        with self._lock:
            self._futures.pop(build_id, None)
            self._running.discard(build_id)
            self._cancelled.discard(build_id)
            # Phase 33: the account's slot comes back here and nowhere else,
            # so it is returned whether the job succeeded, failed or was
            # cancelled from the queue — a cancelled future runs its callbacks
            # too, which is what stops one dead build locking an account out.
            self._inflight.pop(build_id, None)


job_runner = JobRunner(max_workers=3)
