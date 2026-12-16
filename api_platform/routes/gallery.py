"""
api_platform/routes/gallery.py — the public gallery, publishing and remix (Phase 32)
===================================================================================

The first surface of this platform a stranger can read without an account, so
three rules are enforced here rather than trusted to callers:

  * **An allowlist, built field by field.** `_public_entry` takes named
    arguments and has no access to a row: `_LIST_COLUMNS` and
    `_VERSION_COLUMNS` both carry `output_path` and `owner_id`, and a
    serializer that spread a row would publish them the day someone added a
    column. The author is `display_name`, else "Anonymous" — NEVER the email.
  * **Private and unknown ids are the same 404, byte for byte.** A different
    answer for "exists but private" lets anyone enumerate projects.
  * **Badges are honest.** One per check, from the PINNED build's own record,
    marked `executes` only for a check that ran the artifact. `not_run` and
    `not_applicable` are never a pass, and a record that does not parse is
    `record: "unreadable"` with no badges — the admin integrity view's rule.
    `detail` and `evidence` are never sent: they quote paths and output.
"""

# No `from __future__ import annotations` here: slowapi wraps each limited
# endpoint, and FastAPI would then resolve string annotations such as
# `ReportRequest` against slowapi's module globals instead of this one's.
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from api_platform import database as db
from api_platform.deps import project_for, require_admin, require_key, require_verified
from api_platform.ratelimit import (browse_limit, limiter, per_visitor,
                                    queue_work_limit, report_limit)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/gallery", tags=["gallery"])
owner_router = APIRouter(prefix="/projects", tags=["gallery"])
admin_router = APIRouter(prefix="/admin/gallery", tags=["admin"])

#: The one 404 every private or unknown lineage gets. A constant, so the two
#: cases cannot drift into different bodies.
_NOT_FOUND = "Not Found"

#: Exactly the keys a public entry carries. The suite asserts a response's key
#: set EQUALS this, so adding a field is a deliberate act in two places.
PUBLIC_FIELDS = (
    "id", "title", "description", "author", "prompt", "shape", "published_at",
    "version_count", "remix_count", "record", "badges",
)

_KNOWN_STATUSES = ("verified", "failed", "not_run", "not_applicable")


# ── Badges ────────────────────────────────────────────────────────────────────

def badges_from_record(raw) -> tuple[str, list[dict]]:
    """
    `(record, badges)` from a build's raw `verification` column.

    `record` is `ok`, `none` (the build predates the record, or has none) or
    `unreadable`. Only `ok` carries badges. Pure, so a test hands it strings.
    """
    from tools.verification import EXECUTING_CHECKS

    if not raw:
        return "none", []
    try:
        outcomes = json.loads(raw)
        if not isinstance(outcomes, list):
            raise ValueError("not a list of outcomes")
    except Exception:
        return "unreadable", []

    badges = []
    for o in outcomes:
        if not isinstance(o, dict) or not o.get("check"):
            continue
        status = o.get("status")
        badges.append({
            "check": str(o["check"]),
            # An unknown status is shown as "not_run", never passed through:
            # the frontend maps statuses to colours, and a status it has no
            # entry for must not fall into a default that looks like success.
            "status": status if status in _KNOWN_STATUSES else "not_run",
            "executes": o["check"] in EXECUTING_CHECKS,
        })
    return "ok", badges


def record_is_verified(raw, status: str | None = None) -> bool:
    """
    The gallery's "verified" filter: a check that EXECUTED the artifact passed
    — the app demonstrably runs. (Until Phase 27.0a, `done` alone also counted;
    see below.)

    Loosened by the user on 2026-09-19. The first rule also required that no
    check failed, and nearly every build's own generated test suite fails
    (usually the tests are broken, not the app), so the filter admitted almost
    nothing. A failed check still shows as a red badge; it no longer hides the
    project from the filter. A static check alone is still not enough: nothing
    ran the app.

    Phase 27.0: `done` is no longer a shortcut. A build no verifier could run
    (Streamlit, pygame) used to finish `done` with every check
    `not_applicable`, and would have been Verified here with nothing having
    run it. Since 27.0 a new `done` build always has an executing check that
    passed, so this rule still admits every one of them. What the shortcut
    still admitted was 21 `done` builds from before verification was recorded,
    which have no evidence at all. `status` is kept for callers.
    """
    record, badges = badges_from_record(raw)
    if record != "ok":
        return False
    return any(b["status"] == "verified" and b["executes"] for b in badges)


# ── The allowlist ─────────────────────────────────────────────────────────────

def _public_entry(
    *, id: str, title, description, display_name, prompt, shape,
    published_at, version_count, remix_count, verification,
) -> dict:
    record, badges = badges_from_record(verification)
    return {
        "id": id,
        "title": title or "",
        "description": description or "",
        "author": (display_name or "").strip() or "Anonymous",
        "prompt": prompt or "",
        "shape": shape or "unknown",
        "published_at": published_at,
        "version_count": int(version_count or 0),
        "remix_count": int(remix_count or 0),
        "record": record,
        "badges": badges,
    }


def _entry_from_row(row: dict) -> dict:
    # Named, one by one. `row` also holds `published_build_id` and
    # `published_verified`, which are internal and are deliberately not passed.
    return _public_entry(
        id=row["id"], title=row["title"], description=row["description"],
        display_name=row["display_name"], prompt=row["prompt"],
        shape=row["build_shape"], published_at=row["published_at"],
        version_count=row["version_count"], remix_count=row["remix_count"],
        verification=row["verification"],
    )


# ── Public, anonymous ─────────────────────────────────────────────────────────

@router.get("/")
@per_visitor(browse_limit)
async def list_gallery(
    request: Request,
    # One component of a build's shape. A closed set: the value reaches a LIKE
    # pattern, and `%`/`_` in it would widen the match.
    shape: str | None = Query(
        default=None,
        pattern="^(web_api|cli|static_frontend|node_frontend|streamlit|dash|"
                "package|unknown)$"),
    verified: bool = Query(default=False),
    sort: str = Query(default="newest", pattern="^(newest|remixed)$"),
    page: int = Query(default=1, ge=1, le=10_000),
    page_size: int = Query(default=24, ge=1, le=60),
):
    rows, total = db.list_public(
        shape=shape or None, verified_only=verified, sort=sort,
        limit=page_size, offset=(page - 1) * page_size)
    return {
        "total": total, "page": page, "page_size": page_size,
        "entries": [_entry_from_row(r) for r in rows],
    }


@router.get("/{lineage_id}")
@per_visitor(browse_limit)
async def get_gallery_entry(request: Request, lineage_id: str):
    row = db.get_public(lineage_id)
    if not row:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return _entry_from_row(row)


@router.post("/{lineage_id}/remix", status_code=202)
@queue_work_limit()
async def remix_entry(request: Request, lineage_id: str,
                      user: dict = Depends(require_key)):
    """Copy a published project into the caller's account. Zero tokens."""
    from api_platform.runner import BuildAdmissionError, job_runner
    from tools.refine_base import RefineBaseError

    try:
        build_id = job_runner.start_remix(lineage_id, owner_id=user["id"])
    except LookupError:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    except BuildAdmissionError as e:
        # Phase 33: refused before anything was queued — too much in flight for
        # this account (409) or for the server (503, with Retry-After).
        logger.info(f"⛔ {e.detail}: {e}")
        raise HTTPException(status_code=e.status_code, detail=e.detail,
                            headers=e.headers or None)
    except RefineBaseError as e:
        logger.warning(f"🔀 remix of {lineage_id[:8]} refused: {e}")
        raise HTTPException(status_code=409,
                            detail="This project's files are not available to copy.")
    return {"build_id": build_id, "status": "queued",
            "status_url": f"/jobs/{build_id}/status"}


class ReportRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


@router.post("/{lineage_id}/report", status_code=201)
@per_visitor(report_limit)
async def report_entry(request: Request, lineage_id: str, body: ReportRequest,
                       user: dict = Depends(require_verified)):
    if not db.get_public(lineage_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    db.create_report(lineage_id, user["id"], body.reason.strip())
    return {"reported": True}


# ── Owner ─────────────────────────────────────────────────────────────────────

class PublishRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=2000)
    #: The prompt becomes public. Not a default: the owner has to say so.
    acknowledge_prompt_public: bool = False


def _owned(build_id: str, user: dict) -> dict:
    """
    The build, if the caller OWNS it — otherwise 404.

    Stricter than `project_for`, which also admits an admin. Publishing is the
    author's decision: an admin who could publish anyone's project could make
    a user's prompt public without them. Admins moderate through
    `/admin/gallery/{id}/unpublish` instead.
    """
    project = project_for(build_id, user)
    if project.get("owner_id") != user["id"]:
        raise HTTPException(status_code=404, detail=f"Build {build_id} not found")
    return project


def _lineage_or_404(build_id: str) -> dict:
    lineage = db.get_lineage_for_build(build_id)
    if not lineage:
        raise HTTPException(status_code=404, detail=f"Build {build_id} not found")
    return lineage


def _publication(lineage: dict, build_id: str) -> dict:
    public = lineage.get("visibility") == db.PUBLIC
    return {
        "lineage_id": lineage["id"],
        "published": public,
        "published_build_id": lineage.get("published_build_id") if public else None,
        "this_build_is_published": public and lineage.get("published_build_id") == build_id,
        "published_at": lineage.get("published_at") if public else None,
        "title": lineage.get("title") or "",
        "description": lineage.get("description") or "",
    }


@owner_router.get("/{build_id}/publish")
async def publication_state(build_id: str, user: dict = Depends(require_verified)):
    project_for(build_id, user)
    return _publication(_lineage_or_404(build_id), build_id)


@owner_router.post("/{build_id}/publish")
async def publish_build(build_id: str, body: PublishRequest,
                        user: dict = Depends(require_verified)):
    """
    Publish this build's project, pinned to THIS build.

    Refused unless the build is finished (`DOWNLOADABLE_STATUSES`, the one
    definition Step 0.4 reconciled), the owner acknowledged the prompt goes
    public, and the secret scan finds nothing in the files, the prompt, the
    title or the description. The scan's findings are returned on a 422 —
    as `file:line: kind` with at most four characters of the value.
    """
    from pathlib import Path

    from api_platform.runner import DOWNLOADABLE_STATUSES
    from tools import secret_scan
    from tools.refine_base import _resolve

    project = _owned(build_id, user)
    lineage = _lineage_or_404(build_id)

    if project["status"] not in DOWNLOADABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"Only a finished build can be published; this one is "
                   f"{project['status']}.")
    if project.get("regressed"):
        raise HTTPException(
            status_code=409,
            detail="This version failed the regression gate and cannot be published.")
    if not body.acknowledge_prompt_public:
        raise HTTPException(
            status_code=422,
            detail={"code": "acknowledge_prompt_public",
                    "message": "Publishing makes the prompt public. Confirm "
                               "that before publishing."})

    root = _resolve(project["output_path"]) if project.get("output_path") else None
    if root is None or not Path(root).is_dir():
        raise HTTPException(status_code=409,
                            detail="This build's files are not on disk.")
    findings = secret_scan.scan_publication(
        root, prompt=project.get("prompt") or "", title=body.title,
        description=body.description)
    if findings:
        logger.warning(f"🔒 publish of {build_id[:8]} refused: "
                       f"{len(findings)} secret-scan finding(s)")
        raise HTTPException(
            status_code=422,
            detail={
                "code": "secrets_found",
                "message": "This project contains what look like secrets. "
                           "Remove them — refine the project to read them from "
                           "environment variables — and publish again.",
                "findings": [f.as_dict() for f in findings[:50]],
            })

    ok = db.publish_lineage(
        lineage["id"], build_id, title=body.title.strip(),
        description=body.description.strip(),
        verified=record_is_verified(project.get("verification"),
                                    project.get("status")))
    if not ok:
        raise HTTPException(status_code=409, detail="This build could not be published.")
    logger.info(f"🌐 lineage {lineage['id'][:8]} published at {build_id[:8]}")
    return _publication(db.get_lineage(lineage["id"]), build_id)


@owner_router.delete("/{build_id}/publish")
async def unpublish_build(build_id: str, user: dict = Depends(require_verified)):
    _owned(build_id, user)
    lineage = _lineage_or_404(build_id)
    db.unpublish_lineage(lineage["id"])
    return _publication(db.get_lineage(lineage["id"]), build_id)


# ── Admin ─────────────────────────────────────────────────────────────────────

@admin_router.get("/reports")
async def admin_reports(include_resolved: bool = Query(default=False),
                        _admin: dict = Depends(require_admin)):
    return {"reports": db.list_reports(include_resolved=include_resolved)}


@admin_router.post("/{lineage_id}/unpublish")
async def admin_unpublish(lineage_id: str, _admin: dict = Depends(require_admin)):
    if not db.get_lineage(lineage_id):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    was_public = db.unpublish_lineage(lineage_id)
    resolved = db.resolve_reports(lineage_id)
    logger.info(f"🛡️  admin unpublished {lineage_id[:8]} "
                f"(was public: {was_public}; {resolved} report(s) resolved)")
    return {"unpublished": was_public, "reports_resolved": resolved}
