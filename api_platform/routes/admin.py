"""
api_platform/routes/admin.py — the admin console's backend (Phase 30).

Every route here depends on `require_admin`, which answers **404, not 403**
(`api_platform/deps.py`). A 403 confirms the route exists; a 404 tells a
stranger nothing. That is the existing convention and these routes keep it, so
from outside the admin surface is indistinguishable from a typo.

Three views, and one of them is not a dashboard:

  * `/admin/builds` — every build with its owner, for support.
  * `/admin/users` — who exists, what they have built, and whether their key
    works. **Never what their key is.**
  * `/admin/integrity` — how the pipeline's own verification is doing across
    the whole corpus, which is the view this project actually needs. The
    launch gate is "pipeline integrity above all else", and until now the only
    way to ask "how many builds were really verified" was to grep a log.
"""

import datetime as _dt
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from api_platform import database as db
from api_platform.deps import require_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


# ── Builds ────────────────────────────────────────────────────────────────────

@router.get("/builds")
async def admin_builds(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    status: str = Query(default=None),
    _admin: dict = Depends(require_admin),
):
    """
    Every build on the platform, newest first, each with its owner's email.

    `total` is every build matching the filter, not the size of this page, and
    the filter runs in SQL. `/projects/` does neither: it fetches `limit` rows
    and then filters them in Python, so a filtered page comes back short and
    reports the remainder as the total. Same bug, one layer up, fixed there too.
    """
    try:
        rows, total = db.list_builds_with_owners(
            limit=limit, offset=offset, status=status)
    except Exception as e:
        logger.error(f"❌ /admin/builds failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    return {"total": total, "limit": limit, "offset": offset, "builds": rows}


# ── Users ─────────────────────────────────────────────────────────────────────

@router.get("/users")
async def admin_users(_admin: dict = Depends(require_admin)):
    """
    Every user, with build counts and KEY STATE — never key material.

    `key_state` is one of `ready` / `revoked` / `missing`, read through
    `get_groq_key_meta`. "Revoked" is a row whose `verified_at` is NULL: a key
    that was saved and has stopped verifying, which is a different situation
    from having none and must not be shown as the same thing.
    """
    try:
        return {"users": db.list_users_with_counts()}
    except Exception as e:
        logger.error(f"❌ /admin/users failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class DisableRequest(BaseModel):
    disabled: bool = True


@router.post("/users/{user_id}/disable")
async def admin_disable_user(
    user_id: str, req: DisableRequest = DisableRequest(),
    admin: dict = Depends(require_admin),
):
    """
    Disable (or re-enable) a user.

    Disabling **must also bump `token_version`**, or the user keeps working
    until their current token expires: the flag is checked when a session is
    established, and an issued token does not consult it again. Bumping the
    version is the revocation switch every already-issued token is measured
    against, so the sessions die now rather than eventually.

    Their key state is forgotten in `llm_client` at the same time, so an
    in-flight build cannot go on spending a disabled user's quota.
    """
    target = db.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Not Found")

    # An admin who disables themselves locks the console, and the last admin
    # doing it locks it for everyone. Refuse rather than explain afterwards.
    if req.disabled and target["id"] == admin["id"]:
        raise HTTPException(
            status_code=400,
            detail="You cannot disable your own account while signed in to it.")

    db.update_user(user_id, disabled=1 if req.disabled else 0)
    if req.disabled:
        db.bump_token_version(user_id)
        try:
            import llm_client
            meta = db.get_groq_key_meta(user_id) or {}
            if meta.get("key_id"):
                llm_client.forget_key_state(meta["key_id"])
        except Exception as e:
            # Never fail the disable over bookkeeping — the flag and the token
            # version are what actually stop them.
            logger.warning(f"⚠️  could not forget key state for {user_id}: {e}")

    return {"user": db.get_user(user_id)}


# ── Integrity ─────────────────────────────────────────────────────────────────

#: The buckets a build's verification record can fall into. `no_record` and
#: `unreadable` are NOT statuses any check reports — they are what the record
#: itself can be, and they are counted separately because both used to be
#: invisible.
_RECORD_BUCKETS = ("no_record", "unreadable")


def tally_integrity(rows) -> dict:
    """
    Count verification outcomes per check and per build shape.

    `rows` is `(build_id, status, build_shape, verification)` as
    `db.verification_records()` returns it. Pure, so a test can hand it
    fabricated rows rather than needing a corpus.

    **Three things are deliberately not merged.**

    * A build with NO record has not passed anything. 71 of 103 builds predate
      the record, and folding them into "not_run" would make the platform look
      like it is verifying builds it never looked at.
    * A record that does not PARSE is its own bucket. On 2026-09-17 a build
      stored 20,000 chars of JSON cut mid-string; anything treating that as
      "no findings" scores a broken record as a clean build. It is the reason
      this function takes the raw column instead of a parsed one.
    * `not_applicable` is not a pass. A check that did not apply says nothing
      about the artifact, and counting it with `verified` is how a CLI build
      full of skipped web checks looks fully verified.
    """
    per_check: dict = {}
    per_shape: dict = {}
    records = {"total": 0, "with_record": 0, "no_record": 0, "unreadable": 0}

    for row in rows or []:
        _bid, _status, shape, raw = (list(row) + [None] * 4)[:4]
        shape = shape or "unknown"
        records["total"] += 1
        shape_row = per_shape.setdefault(
            shape, {"builds": 0, "verified": 0, "failed": 0, "not_run": 0,
                    "not_applicable": 0, "no_record": 0, "unreadable": 0})
        shape_row["builds"] += 1

        if not raw:
            records["no_record"] += 1
            shape_row["no_record"] += 1
            continue
        try:
            outcomes = json.loads(raw)
            if not isinstance(outcomes, list):
                raise ValueError("not a list of outcomes")
        except Exception:
            records["unreadable"] += 1
            shape_row["unreadable"] += 1
            continue

        records["with_record"] += 1
        for o in outcomes:
            if not isinstance(o, dict):
                continue
            check = o.get("check") or "unknown"
            status = o.get("status") or "unknown"
            bucket = per_check.setdefault(
                check, {"verified": 0, "failed": 0, "not_run": 0,
                        "not_applicable": 0, "unknown": 0})
            bucket[status] = bucket.get(status, 0) + 1
            if status in shape_row:
                shape_row[status] += 1

    return {"records": records, "per_check": per_check, "per_shape": per_shape}


@router.get("/integrity")
async def admin_integrity(_admin: dict = Depends(require_admin)):
    """
    How the pipeline's own verification is doing, across every saved build.

    The launch gate for this project is pipeline integrity, and until now the
    only way to ask it was to grep a server log. `executing_checks` is sent
    with the tally so the UI can render a pass badge ONLY for a check that
    actually ran the artifact — a verified `sql_schema` means the source reads
    correctly and nothing was ever executed.
    """
    try:
        tally = tally_integrity(db.verification_records())
    except Exception as e:
        logger.error(f"❌ /admin/integrity failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    try:
        from tools.verification import EXECUTING_CHECKS
        executing = sorted(EXECUTING_CHECKS)
    except Exception:
        executing = []

    tally["executing_checks"] = executing
    tally["record_buckets"] = list(_RECORD_BUCKETS)
    return tally


# ── Operational metrics (Phase 34) ───────────────────────────────────────────

@router.get("/metrics")
async def admin_metrics(_admin: dict = Depends(require_admin)):
    """
    What the server is doing right now, for whoever is holding the pager.

    Distinct from `/admin/integrity`, which asks how well the pipeline
    VERIFIES. This asks how the host is bearing up: what is queued, what is on
    disk, what has been refused.

    Two deliberate omissions, stated here rather than guessed at by a reader:

      * **Counters are per process.** `refusals` resets on restart. It answers
        "is something hammering us right now", which is the question during an
        incident; a durable tally needs a store this deployment does not have.
      * **No per-user detail.** `/admin/users` is where that lives, with the
        owner-consent story already worked out. Nothing here names a person.

    Never raises on a partial failure: a metrics endpoint that 500s because
    one query failed is useless exactly when it is needed, so each block is
    gathered independently and its own error reported in place.
    """
    out: dict = {"generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat()}

    def gather(name, fn):
        try:
            out[name] = fn()
        except Exception as e:                     # never fatal
            logger.warning(f"/admin/metrics: {name} failed: {e}")
            out[name] = {"error": f"{type(e).__name__}: {e}"}

    def _by(column):
        with db.get_connection() as conn:
            rows = conn.execute(
                f"SELECT {column} AS k, COUNT(*) AS n FROM projects "
                f"GROUP BY {column} ORDER BY n DESC").fetchall()
        return {(r["k"] if r["k"] is not None else "unknown"): r["n"]
                for r in rows}

    gather("builds_by_status", lambda: _by("status"))
    gather("builds_by_shape", lambda: _by("build_shape"))
    gather("builds_by_profile", lambda: _by("stack_profile"))

    def _recent():
        # Filtered in SQL and returning the real total, rather than counting a
        # page of rows.
        with db.get_connection() as conn:
            day = conn.execute(
                "SELECT COUNT(*) AS n FROM projects "
                "WHERE created_at >= datetime('now', '-1 day')").fetchone()["n"]
            week = conn.execute(
                "SELECT COUNT(*) AS n FROM projects "
                "WHERE created_at >= datetime('now', '-7 day')").fetchone()["n"]
        return {"last_24h": day, "last_7d": week}

    gather("builds_recent", _recent)

    def _disk():
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(disk_bytes), 0) AS total, "
                "       COUNT(*) AS n FROM projects").fetchone()
        return {"total_bytes": row["total"], "projects": row["n"]}

    gather("disk", _disk)

    def _queue():
        from api_platform.runner import job_runner
        return job_runner.get_queue_status()

    gather("queue", _queue)

    def _refusals():
        from api_platform.ratelimit import refusal_counts
        counts = refusal_counts()
        return {"total": sum(counts.values()), "by_route": counts,
                "since": "this process started"}

    gather("refusals", _refusals)

    def _sandbox():
        # A sandbox that could not run is `not_run` -- a hole, not a pass --
        # and how many there are is the health of the host's Docker.
        #
        # `verification_records()` returns TUPLES whose fourth column is the
        # checks as a JSON STRING. Reading them as dicts of lists counted
        # nothing and reported a confident `not_run: 0` on 126 records, which
        # is the shape of every silent-zero this project has been caught by.
        tally = {"not_run": 0, "records": 0, "builds_with_not_run": 0}
        for rec in db.verification_records():
            raw = rec[3] if isinstance(rec, (list, tuple)) and len(rec) > 3                 else (rec or {}).get("checks") if isinstance(rec, dict) else None
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except Exception:
                    continue
            if not isinstance(raw, (list, tuple)):
                continue
            tally["records"] += 1
            here = sum(1 for c in raw
                       if isinstance(c, dict) and c.get("status") == "not_run")
            tally["not_run"] += here
            if here:
                tally["builds_with_not_run"] += 1
        return tally

    gather("sandbox", _sandbox)
    return out
