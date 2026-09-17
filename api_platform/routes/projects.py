"""
api_platform/routes/projects.py — create, list, read and delete builds
=====================================================================
Every route needs a verified account (Phase 28). A user sees only their own
builds; a build that belongs to someone else answers exactly like one that does
not exist (see `deps.project_for`). An admin may pass `scope=all` to the list,
and may read or delete any build.
"""

import logging
import shutil
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query
from api_platform.models import BuildRequest
from api_platform.runner import job_runner
from api_platform.database import (
    list_projects_filtered, delete_project, get_project_files,
    get_build_progress,
)
from api_platform.deps import is_admin, project_for, require_key, require_verified


def drop_build_environment(output_path: str | None) -> None:
    """
    Remove a deleted build's sandbox environment (docker backend only).

    Each build's Python environment is a Docker volume of tens to hundreds of
    MB; deleting the build without it would leave the disk filling forever.
    Never raises — a failed cleanup must not fail the deletion.
    """
    if not output_path:
        return
    try:
        from tools import sandbox
        sandbox.drop_env(output_path)
    except Exception as e:
        logger.warning(f"⚠️  Could not drop the sandbox environment for {output_path}: {e}")

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])


@router.post("/", status_code=202)
async def create_project(request: BuildRequest, user: dict = Depends(require_key)):
    """
    Start a new project build, owned by the caller.

    Returns immediately with build_id and status "queued".
    The build runs in the background.
    Poll GET /jobs/{build_id}/status for progress updates.
    """
    try:
        build_id = job_runner.start_build(request.prompt, owner_id=user["id"])
        logger.info(f"📝 Created build {build_id[:8]}: {request.prompt[:50]}...")
        return {
            "build_id": build_id,
            "status": "queued",
            "prompt": request.prompt,
            "started_at": None,
            "progress": None,
            "status_url": f"/jobs/{build_id}/status",
        }
    except Exception as e:
        logger.error(f"❌ Failed to start build: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/")
async def list_all_projects(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: str = Query(default=None),
    scope: str = Query(default="mine", pattern="^(mine|all)$"),
    user: dict = Depends(require_verified),
):
    """The caller's projects, newest first. `scope=all` is admin-only."""
    try:
        owner = None if (scope == "all" and is_admin(user)) else user["id"]

        # The status filter runs in SQL (Phase 30). It used to fetch `limit`
        # rows and then drop the non-matching ones in Python, which asks the
        # database for 50 builds and hands back however many of THOSE 50 happen
        # to match — so `?status=failed` came back short, or empty, while later
        # pages held matches and no page ever showed them. `total` reported the
        # size of the pruned page, so the caller could not even tell.
        projects, total = list_projects_filtered(
            limit=limit, offset=offset, owner_id=owner, status=status)

        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "projects": projects,
        }
    except Exception as e:
        logger.error(f"❌ Failed to list projects: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{build_id}")
async def get_project_detail(build_id: str, user: dict = Depends(require_verified)):
    """Get full details for a single project including files and progress."""
    project = project_for(build_id, user)

    # Attach file list
    files = get_project_files(build_id)
    project["files"] = [f["file_path"] for f in files]
    project["file_count"] = len(files)

    # Phase 17: attach per-step build logs so ProjectDetail.tsx BuildLogsPanel renders
    progress = get_build_progress(build_id)
    project["build_steps"] = [
        {
            "step":      s["step"],
            "name":      s["step_name"],
            "status":    s["status"],
            "timestamp": s["timestamp"],
            "data":      s.get("data"),   # raw JSON string; frontend parses it
        }
        for s in progress
    ]

    return project


@router.delete("/{build_id}")
async def delete_project_endpoint(build_id: str, user: dict = Depends(require_verified)):
    """
    Delete a project from the database and its generated files from disk.
    If the build is still running/queued it will be cancelled first.
    """
    project = project_for(build_id, user)

    # Cancel if still active
    if project["status"] in ("queued", "running"):
        job_runner.cancel_build(build_id)

    # Delete files from disk
    files_deleted = False
    output_path = project.get("output_path")
    if output_path:
        p = Path(output_path)
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
            files_deleted = True
            logger.info(f"🗑️  Deleted files: {p}")
        drop_build_environment(output_path)

    # Delete from DB (cascades to files + build_progress tables)
    delete_project(build_id)

    return {
        "message": f"Build {build_id} deleted successfully",
        "build_id": build_id,
        "files_deleted": files_deleted,
    }
