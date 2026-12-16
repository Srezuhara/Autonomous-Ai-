"""
api_platform/routes/projects.py — create, list, read and delete builds
=====================================================================
Every route needs a verified account (Phase 28). A user sees only their own
builds; a build that belongs to someone else answers exactly like one that does
not exist (see `deps.project_for`). An admin may pass `scope=all` to the list,
and may read or delete any build.
"""

import json
import logging
import shutil
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from api_platform.models import BuildRequest, PreflightRequest, RefineRequest
from api_platform.ratelimit import limiter, per_visitor, preflight_limit, queue_work_limit
from api_platform.runner import BuildAdmissionError, job_runner
from api_platform.database import (
    list_projects_filtered, delete_project, get_project_files,
    get_build_progress, get_lineage_for_build, list_versions,
)
from tools.refine_base import RefineBaseError
from api_platform.deps import is_admin, project_for, require_key, require_verified
from api_platform.database import get_project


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


@router.post("/preflight")
@per_visitor(preflight_limit)
async def preflight(request: Request, body: PreflightRequest,
                    user: dict = Depends(require_verified)):
    """
    The pre-build label for an idea (Phase 27.2): can the result be checked
    automatically, and will it be built as asked? Deterministic, zero tokens,
    and advisory — the build is never refused. `POST /projects/` computes the
    same label itself, so skipping this call changes nothing but the warning.
    """
    from tools.idea_shape import classify
    return classify(body.prompt).as_dict()


@router.post("/", status_code=202)
@queue_work_limit()
async def create_project(request: Request, body: BuildRequest,
                         user: dict = Depends(require_key)):
    """
    Start a new project build, owned by the caller.

    Returns immediately with build_id and status "queued".
    The build runs in the background.
    Poll GET /jobs/{build_id}/status for progress updates.
    """
    try:
        build_id = job_runner.start_build(body.prompt, owner_id=user["id"])
        logger.info(f"📝 Created build {build_id[:8]}: {body.prompt[:50]}...")
        try:
            label = json.loads((get_project(build_id) or {}).get("preflight") or "null")
        except Exception:
            label = None
        return {
            "build_id": build_id,
            "status": "queued",
            "prompt": body.prompt,
            "started_at": None,
            "progress": None,
            "status_url": f"/jobs/{build_id}/status",
            # The label the build was made with, as the row records it.
            "preflight": label,
        }
    except BuildAdmissionError as e:
        # Phase 33: refused before anything was queued — too much in flight for
        # this account (409) or for the server (503, with Retry-After).
        logger.info(f"⛔ {e.detail}: {e}")
        raise HTTPException(status_code=e.status_code, detail=e.detail,
                            headers=e.headers or None)
    except Exception as e:
        logger.error(f"❌ Failed to start build: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{build_id}/refine", status_code=202)
@queue_work_limit()
async def refine_project(
    request: Request,
    build_id: str,
    body: RefineRequest,
    user: dict = Depends(require_key),
):
    """
    Build the next version of an existing project (Phase 31).

    The build it is refined FROM is validated synchronously, before anything is
    queued, so a refine that cannot start comes back as a 4xx the caller can
    read rather than as a queued build that dies a minute later in a log.

    `project_for` is what makes this safe: a build belonging to someone else
    answers exactly like one that does not exist, so this cannot be used to
    discover, copy or refine another account's project.
    """
    project = project_for(build_id, user)

    if project["status"] in ("queued", "running"):
        raise HTTPException(
            status_code=409,
            detail="That version is still building. Wait for it to finish "
                   "before refining it.")

    try:
        new_build_id = job_runner.start_refine(
            parent_build_id=build_id,
            change_request=body.change_request,
            owner_id=user["id"],
        )
    except BuildAdmissionError as e:
        # Phase 33: refused before anything was queued — too much in flight for
        # this account (409) or for the server (503, with Retry-After).
        logger.info(f"⛔ {e.detail}: {e}")
        raise HTTPException(status_code=e.status_code, detail=e.detail,
                            headers=e.headers or None)
    except RefineBaseError as e:
        # The parent cannot serve as a base — no files on disk, an empty
        # directory. That is the caller's problem to understand, and the
        # message says which of the reasons it is.
        logger.warning(f"♻️  Refine of {build_id[:8]} refused: {e}")
        raise HTTPException(status_code=409, detail=str(e))
    except Exception as e:
        logger.error(f"❌ Failed to start refine of {build_id[:8]}: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    logger.info(
        f"♻️  Refine {new_build_id[:8]} queued from {build_id[:8]}: "
        f"{body.change_request[:60]}")
    return {
        "build_id": new_build_id,
        "parent_build_id": build_id,
        "status": "queued",
        "change_request": body.change_request,
        "status_url": f"/jobs/{new_build_id}/status",
    }


@router.get("/{build_id}/versions")
async def project_versions(build_id: str, user: dict = Depends(require_verified)):
    """
    The version timeline of the lineage this build belongs to.

    Keyed on a BUILD rather than on a lineage id, because that is what every
    caller already holds — `ProjectDetail.tsx` has a build_id in the URL — and
    because `project_for` enforces ownership on a build. A lineage id in the
    path would need its own ownership check, and a second check is a second
    thing that can be got wrong.
    """
    project_for(build_id, user)          # 404s for someone else's build

    lineage = get_lineage_for_build(build_id)
    if not lineage:
        # Every build has had a lineage since 0005 backfilled them, so this is
        # a real inconsistency rather than an expected case. It is reported as
        # one instead of being smoothed over into an empty timeline, which
        # would render as a project with no versions.
        logger.warning(f"⚠️  Build {build_id[:8]} has no lineage row")
        raise HTTPException(
            status_code=404, detail="This build has no version history")

    versions = list_versions(lineage["id"])
    return {
        "project_id": lineage["id"],
        "current_build_id": lineage["current_build_id"],
        "root_build_id": lineage["root_build_id"],
        "version_count": len(versions),
        "versions": [
            {
                **v,
                "is_current": v["build_id"] == lineage["current_build_id"],
                # `regressed` is stored as 0/1; the UI asks a yes/no question.
                "regressed": bool(v.get("regressed")),
            }
            for v in versions
        ],
    }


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

    # Phase 32: the owner sees the same badges a visitor would, computed by the
    # same function — one rule for what a badge means, not a second copy of it
    # in the frontend. `verification` itself stays, for the owner's own report.
    from api_platform.routes.gallery import badges_from_record
    project["record"], project["badges"] = badges_from_record(
        project.get("verification"))

    return project


@router.delete("/{build_id}")
async def delete_project_endpoint(build_id: str, user: dict = Depends(require_verified)):
    """
    Delete a project from the database and its generated files from disk.
    If the build is still running/queued it will be cancelled first.
    """
    project = project_for(build_id, user)

    # A live build is not deleted under its worker. This used to cancel and
    # then delete at once, but a cancel is a flag the worker reads between
    # steps: it went on writing, re-created the directory and the sandbox
    # volume after both were removed, and left them with no row to find them.
    if project["status"] in ("queued", "running"):
        raise HTTPException(
            status_code=409,
            detail="This build is still running. Cancel it first, then delete it.")

    # Delete files from disk. A build that failed before its row recorded an
    # output path still has a folder, found by the build-id suffix.
    from api_platform.retention import find_build_dir
    files_deleted = False
    output_path = project.get("output_path") or find_build_dir(build_id)
    if output_path:
        p = Path(output_path)
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
            files_deleted = True
            logger.info(f"🗑️  Deleted files: {p}")
        drop_build_environment(output_path)

    # Phase 33: and from the vector store. A Chroma collection still holding a
    # deleted project's source code is the one leftover no other check can see
    # — the row is gone, the directory is gone, and the embeddings are still
    # answering queries.
    from api_platform.retention import forget_project_memory
    # This version's chunks, not the lineage's: deleting an old version must
    # not blind the refines of the versions that remain.
    forgotten = forget_project_memory(project.get("project_id"),
                                      project.get("owner_id") or user["id"],
                                      build_id=build_id)

    # Delete from DB (cascades to files + build_progress tables)
    delete_project(build_id)

    return {
        "message": f"Build {build_id} deleted successfully",
        "build_id": build_id,
        "files_deleted": files_deleted,
        "chunks_forgotten": forgotten,
    }
