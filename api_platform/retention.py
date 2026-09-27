"""
api_platform/retention.py — what is kept, and for how long (Phase 33)
=====================================================================

Two things that bound how much of a machine this platform can be made to
occupy, and one that is about a person rather than a resource.

**The sweep.** Builds older than `RETENTION_DAYS` are deleted, with their
directories and their sandbox volumes. It is the same logic the admin route
`DELETE /projects/cleanup` has always run — literally the same function now,
rather than a copy that drifts — and it keeps the same two exemptions:

  * a lineage's CURRENT version never expires. A project someone actually uses
    is exactly the build most likely to be old: it is old BECAUSE it works and
    has never needed refining. Without this, an age-based sweep deletes working
    projects in preference to broken ones.
  * a published entry's pinned build never expires, because deleting it
    unpublishes the entry and would quietly empty the gallery of its oldest and
    most-remixed projects.

**The quota.** An account whose builds occupy more than `USER_DISK_QUOTA_MB`
cannot start another one until it deletes something. Measured from the
`disk_bytes` recorded on each build, so the check is a SQL sum.

**Forgetting.** Deleting a build or an account has to take the VECTOR STORE
with it. A Chroma collection holding a deleted user's source code is exactly
the leftover that makes "we deleted your account" untrue, and it is invisible
in every other check — the row is gone, the directory is gone, and the
embeddings are still there.

The scheduler is in-process and deliberately dumb: a thread that wakes, sweeps
and sleeps. There is one API process; a cron entry would be another moving part
to deploy, and a task queue would be a dependency for one job a day.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from datetime import timedelta
from pathlib import Path

from api_platform import database as db

logger = logging.getLogger(__name__)

#: Statuses a sweep may delete. A `running` or `queued` build is never old
#: enough to matter and deleting one under its own worker is a race.
SWEEPABLE_STATUSES = ("done", "done_with_context", "degraded", "unusable",
                      "failed", "cancelled")


# ── Settings, read at call time ───────────────────────────────────────────────

def retention_days() -> int:
    try:
        return max(1, int(os.getenv("RETENTION_DAYS", "30")))
    except ValueError:
        return 30


#: Statuses with nothing to download. Being a lineage's current version does
#: not protect these from expiry.
NO_RESULT_STATUSES = ("failed", "cancelled")


def sweep_interval_seconds() -> int:
    try:
        return max(60, int(os.getenv("RETENTION_INTERVAL_SECONDS", str(24 * 3600))))
    except ValueError:
        return 24 * 3600


def scheduler_enabled() -> bool:
    """Off with `RETENTION_ENABLED=0`, for a machine that must keep everything."""
    return os.getenv("RETENTION_ENABLED", "1").strip().lower() not in ("0", "false", "no")


def disk_quota_bytes() -> int:
    try:
        megabytes = max(1, int(os.getenv("USER_DISK_QUOTA_MB", "500")))
    except ValueError:
        megabytes = 500
    return megabytes * 1024 * 1024


# ── Measuring and forgetting ──────────────────────────────────────────────────

def directory_bytes(path: str | Path | None) -> int:
    """
    The size of a build's output directory, everything included.

    `node_modules` counts: it is on the disk whether or not it is interesting,
    and a React build is mostly that. Never raises — a size that cannot be
    measured is reported as 0 rather than failing the build that produced it.
    """
    if not path:
        return 0
    root = Path(path)
    if not root.is_dir():
        return 0
    total = 0
    try:
        for item in root.rglob("*"):
            try:
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
            except OSError:
                continue
    except Exception as e:
        logger.warning(f"🗂️  Could not measure {root}: {e}")
        return 0
    return total


def forget_project_memory(project_id: str | None, owner_id: str | None,
                          build_id: str | None = None) -> int:
    """
    Drop a project's chunks from the vector store, or with `build_id` only
    that version's. Never raises: a Chroma that cannot be reached must not
    stop an account from being deleted.
    """
    if not project_id and not build_id:
        return 0
    try:
        from tools import project_memory
        return project_memory.forget(project_id or "", owner_id=owner_id,
                                     build_id=build_id)
    except Exception as e:
        logger.warning(f"🧠 Could not forget project {project_id}: {e}")
        return 0


def find_build_dir(build_id: str | None) -> str | None:
    """The folder of a build whose row never recorded one.

    `output_path` is written only when a build FINISHES. A build that crashed,
    or was settled by the startup sweep, keeps NULL, and so its directory and
    its sandbox volume were invisible to retention and to delete: the row went
    and the files stayed forever. Every build folder is named
    `<app>_<first 8 alphanumerics of the build id>` (agents/architect.py,
    tools/refine_base.child_root), so the suffix finds it. Exactly one match or
    nothing: an ambiguous suffix is never guessed at.
    """
    if not build_id:
        return None
    suffix = "".join(c for c in str(build_id)[:8] if c.isalnum())
    if len(suffix) < 8:
        return None
    try:
        import config
        out = Path(config.OUTPUT_DIR)
        matches = [p for p in out.glob(f"*_{suffix}") if p.is_dir()
                   and not p.is_symlink() and not p.name.startswith((".", "_"))]
    except Exception:
        return None
    return str(matches[0]) if len(matches) == 1 else None


def drop_build_files(output_path: str | None) -> None:
    """The directory and the sandbox volume. Never raises."""
    from api_platform.routes.projects import drop_build_environment

    if output_path:
        try:
            path = Path(output_path)
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
        except Exception as e:
            logger.warning(f"🗂️  Could not remove {output_path}: {e}")
    drop_build_environment(output_path)


# ── The quota ─────────────────────────────────────────────────────────────────

def over_quota(user_id: str | None) -> tuple[bool, int, int]:
    """(over, used_bytes, limit_bytes). An anonymous caller has no quota."""
    limit = disk_quota_bytes()
    if not user_id:
        return False, 0, limit
    used = db.user_disk_bytes(user_id)
    return used >= limit, used, limit


# ── The sweep ─────────────────────────────────────────────────────────────────

def _parse_dt(value: str):
    from datetime import datetime
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def plan(older_than_days: int, statuses) -> tuple[list[dict], list[str]]:
    """
    (targets, kept). `kept` is REPORTED rather than silently skipped: an
    operator who asked to delete 40 builds and saw 12 go needs to know the
    other 28 were current or published versions, not wonder what failed.
    """
    cutoff = db.utcnow() - timedelta(days=older_than_days)
    rows = db.list_projects_by_status_oldest_first(statuses)
    current = db.current_build_ids()
    published = db.published_build_ids()

    targets, kept = [], []
    for row in rows:
        if row.get("status") not in statuses:
            continue
        if not row.get("created_at"):
            continue
        try:
            if _parse_dt(row["created_at"]) >= cutoff:
                continue
        except Exception:
            continue
        # A lineage's current version is kept because it is the project the
        # user is using. A current version that FAILED has no code to use, and
        # every failed first build is its own lineage's current version, so
        # protecting it meant failed builds were never swept at all. Published
        # builds stay protected whatever their status.
        is_current = row["build_id"] in current and row.get("status") not in NO_RESULT_STATUSES
        if is_current or row["build_id"] in published:
            kept.append(row["build_id"])
            continue
        targets.append(row)
    return targets, kept


def sweep(older_than_days: int | None = None, statuses=None,
          dry_run: bool = True) -> dict:
    """
    Delete expired builds. The admin route and the daily scheduler both call
    this, so what an operator sees in a dry run is what the scheduler does.
    """
    older_than_days = retention_days() if older_than_days is None else older_than_days
    statuses = list(SWEEPABLE_STATUSES) if statuses is None else list(statuses)
    cutoff = db.utcnow() - timedelta(days=older_than_days)

    targets, kept = plan(older_than_days, statuses)
    if kept:
        logger.info(f"🗂️  Retention: keeping {len(kept)} build(s) that are a "
                    f"project's current or published version")

    if dry_run:
        return {
            "dry_run": True,
            "would_delete": len(targets),
            "kept_as_current": len(kept),
            "kept_build_ids": kept,
            "older_than_days": older_than_days,
            "statuses": statuses,
            "cutoff": cutoff.isoformat(),
            "projects": [
                {"build_id": t["build_id"], "app_name": t.get("app_name"),
                 "status": t["status"], "created_at": t["created_at"]}
                for t in targets
            ],
            "hint": "Set dry_run=false to actually delete.",
        }

    deleted, errors = [], []
    for row in targets:
        build_id = row["build_id"]
        try:
            drop_build_files(row.get("output_path") or find_build_dir(build_id))
            # The vector store too. Without this, a swept build's source code
            # stays queryable by the lineage it belonged to.
            # This VERSION's chunks only: the lineage's current version is
            # protected from the sweep and must stay searchable.
            forget_project_memory(row.get("project_id"), row.get("owner_id"),
                                  build_id=build_id)
            db.delete_project(build_id)
            deleted.append(build_id)
        except Exception as e:
            errors.append({"build_id": build_id, "error": str(e)})

    if deleted or errors:
        logger.info(f"🗂️  Retention: deleted {len(deleted)} build(s), "
                    f"{len(errors)} error(s)")
    return {
        "dry_run": False,
        "deleted": len(deleted),
        "errors": len(errors),
        "deleted_ids": deleted,
        "error_details": errors,
        "kept_as_current": len(kept),
        "kept_build_ids": kept,
        "cutoff": cutoff.isoformat(),
    }


# ── The scheduler ─────────────────────────────────────────────────────────────

_stop = threading.Event()
_thread: threading.Thread | None = None


def first_sweep_delay_seconds() -> int:
    """How long after boot the first sweep runs.

    It used to be one full interval (24h). A server that crash-loops must not
    spend each of its short lives deleting things, but a server redeployed more
    often than daily then NEVER swept: every restart reset the wait. Ten
    minutes outlasts a crash loop and still sweeps on a normal deploy.
    """
    try:
        return max(60, int(os.getenv("RETENTION_FIRST_DELAY_SECONDS", "600")))
    except ValueError:
        return 600


def _loop() -> None:
    delay = min(first_sweep_delay_seconds(), sweep_interval_seconds())
    while not _stop.wait(delay):
        delay = sweep_interval_seconds()
        try:
            sweep(dry_run=False)
        except Exception as e:
            # A failed sweep is a log line, never the end of the thread: the
            # next one may well work, and a scheduler that dies silently is
            # indistinguishable from one that has nothing to do.
            logger.exception(f"🗂️  Retention sweep failed: {e}")


def start_scheduler() -> bool:
    """True when a thread was started. Idempotent."""
    global _thread
    if not scheduler_enabled():
        logger.info("🗂️  Retention sweep disabled (RETENTION_ENABLED=0)")
        return False
    if _thread and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="retention", daemon=True)
    _thread.start()
    logger.info(f"🗂️  Retention: sweeping builds older than "
                f"{retention_days()} days, every "
                f"{sweep_interval_seconds() // 3600}h")
    return True


def stop_scheduler(timeout: float = 5.0) -> None:
    global _thread
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=timeout)
    _thread = None
