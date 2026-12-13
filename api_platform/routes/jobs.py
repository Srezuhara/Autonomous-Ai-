"""
api_platform/routes/jobs.py  (Phase 14 - fixed + logs endpoint added)
"""

from datetime import datetime
from fastapi import APIRouter, Depends, HTTPException
from api_platform.runner import (
    job_runner,
    TERMINAL_STATUSES,
    DOWNLOADABLE_STATUSES,
)
from api_platform.database import get_project, get_build_progress, utcnow
from api_platform.deps import can_see, is_admin, project_for, require_admin, require_verified
from api_platform import step_plan

router = APIRouter(prefix="/jobs", tags=["jobs"])



def _load_verification(raw):
    """The stored VerificationOutcome list, or [] — never raises on bad JSON."""
    if not raw:
        return []
    try:
        import json
        value = json.loads(raw)
        return value if isinstance(value, list) else []
    except Exception:
        return []


def _elapsed(created_at: str) -> float:
    """Seconds since build started."""
    try:
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                start = datetime.strptime(created_at, fmt)
                return round((utcnow() - start).total_seconds(), 1)
            except ValueError:
                continue
    except Exception:
        pass
    return 0.0


@router.get("/{build_id}/status")
async def get_job_status(build_id: str, user: dict = Depends(require_verified)):
    """
    Get real-time job status and progress.
    Poll every 5-10 seconds to watch progress live.
    Use WS /ws/jobs/{build_id} for push-based updates.
    """
    project = project_for(build_id, user)

    status = project["status"]
    steps  = get_build_progress(build_id)

    # The step total and every count come from ONE rule, shared with the page
    # (api_platform/step_plan.py): the build's plan, minus optional steps that
    # never started and steps that reported `skipped`. This used to be a
    # literal 9 while a fresh build emits up to twelve step names.
    plan     = step_plan.plan_for(steps, project.get("parent_build_id"))
    rows     = step_plan.visible_rows(steps, plan)
    total    = len(rows)
    finished = step_plan.count_finished(rows)
    started  = [r for r in rows if r["status"] != "pending"]

    current_step = started[-1]["position"] if started else 0
    step_name    = "pending"
    step_status  = "pending"

    if started:
        step_name   = started[-1]["key"]
        step_status = started[-1]["status"]

    response = {
        "build_id":         build_id,
        "status":           status,
        "current_step":     current_step,
        "total_steps":      total,
        "finished_steps":   finished,
        "steps_plan":       plan,
        "step_name":        step_name,
        "step_status":      step_status,
        "progress": {
            "step":      current_step,
            "step_name": step_name,
            "percent":   round((finished / total) * 100) if total else 0,
            "completed_steps": [
                {
                    "step":   s["step"],
                    "name":   s["step_name"],
                    "status": s["status"],
                    "at":     s["timestamp"],
                    # Phase 17: structured step payload (elapsed_seconds, error, traceback)
                    "data":   s.get("data"),  # raw JSON string; frontend JSON.parses it
                }
                for s in steps
            ],
            "remaining_steps": [
                r["key"] for r in rows if r["status"] == "pending"
            ],
        },
        "started_at":        project.get("created_at"),
        "completed_at":      project.get("completed_at"),
        "duration_seconds":  project.get("duration_seconds"),
        "app_name":     project.get("app_name"),
        "app_type":     project.get("app_type"),
        "complexity":   project.get("complexity"),
        "review_score": project.get("review_score"),
        "debug_score":  project.get("debug_score"),
        "test_score":   project.get("test_score"),
        "output_path":  project.get("output_path"),
        # Phase 21: degraded/quota-paused completion metadata
        "completion_reason": project.get("completion_reason"),
        "progress_percent":  project.get("progress_percent"),
        "downloadable":      status in DOWNLOADABLE_STATUSES,
        # Whether the artifact actually runs, and what was checked to find out.
        # These lived only in the server log, which is why run_live_matrix.py
        # tells the operator to grep for them and has never been able to
        # evaluate the second half of its own pass criterion.
        "smoke_summary":     project.get("smoke_summary"),
        "build_shape":       project.get("build_shape"),
        "verification":      _load_verification(project.get("verification")),
    }

    if status == "running":
        elapsed = _elapsed(project["created_at"])
        response["elapsed_seconds"] = elapsed
        if finished > 0:
            secs_per_step = elapsed / finished
            remaining_steps = max(0, total - finished)
            response["estimated_remaining_seconds"] = round(secs_per_step * remaining_steps)
        response["poll_hint"] = "Poll this endpoint every 5-10s to see progress, or use WS /ws/jobs/{build_id}"

    if status == "queued":
        active = job_runner.get_active_jobs()
        queued_ids = [j["build_id"] for j in active.get("queued", [])]
        if build_id in queued_ids:
            response["queue_position"] = queued_ids.index(build_id) + 1
            response["poll_hint"] = "Build is queued. Poll to see when it starts running."

    return response


@router.get("/{build_id}/logs")
async def get_build_logs(build_id: str, user: dict = Depends(require_verified)):
    """
    Get detailed per-step build logs for a completed or running build.
    Returns all recorded pipeline steps with timestamps and data payloads.
    """
    project_for(build_id, user)

    steps = get_build_progress(build_id)

    return [
        {
            "step":      s["step"],
            "step_name": s["step_name"],
            "status":    s["status"],
            "timestamp": s["timestamp"],
            "data":      s.get("data"),   # raw JSON string from DB
        }
        for s in steps
    ]


@router.get("/queue")
async def get_queue_status(_admin: dict = Depends(require_admin)):
    """Job queue statistics — worker utilization, running count, queue depth. Admin only."""
    return job_runner.get_queue_status()


@router.delete("/{build_id}")
async def cancel_job(build_id: str, user: dict = Depends(require_verified)):
    """
    Cancel a running or queued job.
    Returns 409 if the job is already in a terminal state.
    """
    project = project_for(build_id, user)

    if project["status"] in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel job with status '{project['status']}'"
        )

    result = job_runner.cancel_build(build_id)

    if not result.get("success"):
        raise HTTPException(
            status_code=500,
            detail=f"Failed to cancel: {result.get('reason', 'unknown')}"
        )

    return {
        "message": f"Build {build_id} cancelled",
        "build_id": build_id,
        "reason":   result.get("reason"),
    }


@router.get("/active")
async def get_active_jobs(user: dict = Depends(require_verified)):
    """The caller's running and queued jobs (an admin sees everyone's)."""
    active = job_runner.get_active_jobs()
    if is_admin(user):
        return active

    def mine(jobs):
        return [j for j in (jobs or []) if can_see(get_project(j.get("build_id", "")), user)]

    running, queued = mine(active.get("running")), mine(active.get("queued"))
    # queue_position stays global: it answers "how long until mine starts",
    # and a bare number says nothing about whose builds are ahead.
    return {"running": running, "queued": queued,
            "total_active": len(running) + len(queued)}
