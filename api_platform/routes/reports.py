"""
In-app build reports (Phase 35).

Every build writes its handoff documents into its own directory:
`BUILD_REPORT.md` (what was built and how it was checked) and
`SESSION_CONTEXT.md` (what is unfinished and what to check next). Until now
they were only inside the ZIP, so the one document that explains a
`done_with_context` build was two clicks and an unzip away from the page that
shows it.

Two routes, one per audience:

* `GET /projects/{build_id}/report/{name}`: the owner (or an admin), by the
  same `project_for` rule as every other project route: 404 for a build that
  is missing and for one that is someone else's, alike.
* `GET /gallery/{lineage_id}/report/{name}`: anyone, but only for the build a
  published entry PINS, following the gallery's rule that private and unknown
  look the same (404). A later refine is not public until it is published.

`name` is an allowlist, not a path: nothing a caller sends is joined onto the
filesystem. The response is the text; the page renders it as text, never HTML.
"""

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request

from api_platform import database as db
from api_platform.deps import project_for, require_verified
from api_platform.ratelimit import browse_limit, limiter, per_visitor

#: The documents a caller may ask for, by name. Anything else is a 404.
REPORTS = {
    "BUILD_REPORT": "BUILD_REPORT.md",
    "SESSION_CONTEXT": "SESSION_CONTEXT.md",
}

#: Bigger than any report seen (the largest in the corpus is ~20 KB); a cap so
#: a pathological file cannot become a pathological response.
MAX_BYTES = 256 * 1024

_NOT_FOUND = "Report not found"

owner_router = APIRouter(prefix="/projects", tags=["reports"])
public_router = APIRouter(prefix="/gallery", tags=["reports"])


def _read_report(output_path: str | None, name: str) -> dict:
    filename = REPORTS.get(name)
    if not filename or not output_path:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    # Read only a regular file inside the build, never through a link: the
    # public gallery route serves this to anyone, and a report planted as a
    # symlink by generated code would otherwise serve the host file it names.
    from tools.build_files import read_confined
    raw = read_confined(output_path, Path(output_path) / filename)
    if raw is None:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    truncated = len(raw) > MAX_BYTES
    return {
        "name": name,
        "content": raw[:MAX_BYTES].decode("utf-8", errors="replace"),
        "truncated": truncated,
    }


@owner_router.get("/{build_id}/report/{name}")
async def owner_report(build_id: str, name: str,
                       user: dict = Depends(require_verified)):
    project = project_for(build_id, user)
    return _read_report(project.get("output_path"), name)


@public_router.get("/{lineage_id}/report/{name}")
@per_visitor(browse_limit)
async def public_report(request: Request, lineage_id: str, name: str):
    entry = db.get_public(lineage_id)
    if not entry or not entry.get("published_build_id"):
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    project = db.get_project(entry["published_build_id"])
    if not project:
        raise HTTPException(status_code=404, detail=_NOT_FOUND)
    return _read_report(project.get("output_path"), name)
