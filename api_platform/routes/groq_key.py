"""
api_platform/routes/groq_key.py — the caller's own Groq key (Phase 29)
=====================================================================

    GET    /auth/me/groq-key    is there a key, is it working, what's left today
    PUT    /auth/me/groq-key    validate a key with small calls, then store it
    DELETE /auth/me/groq-key    forget it (the key gate comes back)

The key itself never leaves this server again once saved: not in a response,
not in a log, not in a build file. Responses carry its last four characters.

Errors are string codes in `detail`, like the rest of the auth API:
`groq_key_malformed`, `groq_key_invalid`, `groq_key_models_missing` (422),
`groq_key_rate_limited`, `groq_key_attempts` (429), `groq_unreachable` (503),
`groq_key_not_needed` (400, an admin — admins build on the operator's pool).

PUT reads its JSON by hand on purpose. A pydantic body model answers a
malformed request with a 422 that ECHOES THE INPUT, and the input here is a
secret.
"""

from __future__ import annotations

import logging
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from api_platform import database as db
from api_platform import groq_key
from api_platform.deps import is_admin, require_verified

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/me/groq-key", tags=["auth"])

#: Saving a key makes live calls to Groq with it. Without a cap, this endpoint
#: is a free, anonymous-ish oracle for testing stolen keys.
ATTEMPTS_PER_WINDOW = 5
ATTEMPT_WINDOW_SECONDS = 15 * 60
_attempts: dict[str, list[float]] = {}
_attempts_lock = threading.Lock()

_STATUS_FOR = {
    "groq_key_malformed": 422,
    "groq_key_invalid": 422,
    "groq_key_models_missing": 422,
    "groq_key_rate_limited": 429,
    "groq_unreachable": 503,
}


def _may_attempt(user_id: str) -> bool:
    now = time.monotonic()
    with _attempts_lock:
        recent = [t for t in _attempts.get(user_id, []) if now - t < ATTEMPT_WINDOW_SECONDS]
        if len(recent) >= ATTEMPTS_PER_WINDOW:
            _attempts[user_id] = recent
            return False
        recent.append(now)
        _attempts[user_id] = recent
        return True


def reset_attempts() -> None:
    """Tests only."""
    with _attempts_lock:
        _attempts.clear()


def key_status(user: dict) -> dict:
    """What the account screen and the key gate need. Never the key."""
    if is_admin(user):
        return {"required": False, "present": False, "ready": True,
                "last4": None, "verified_at": None, "uses_operator_pool": True}
    meta = db.get_groq_key_meta(user["id"])
    return {
        "required": True,
        "present": bool(meta),
        "ready": bool(meta and meta.get("verified_at")),
        "last4": meta["last4"] if meta else None,
        "verified_at": meta.get("verified_at") if meta else None,
        "uses_operator_pool": False,
    }


@router.get("")
def get_key(user: dict = Depends(require_verified)):
    status = key_status(user)
    meta = None if is_admin(user) else db.get_groq_key_meta(user["id"])
    if meta:
        import llm_client
        usage = llm_client.get_daily_usage(key_id=meta["key_id"])
        status["usage"] = {
            "estimate": True,   # only calls that succeeded are counted
            "limit_per_model": usage["limit_per_model"],
            "models": {m: {"tokens_used": r["tokens_used"],
                           "tokens_remaining": r["tokens_remaining"]}
                       for m, r in usage["models"].items()},
        }
    return status


@router.put("")
async def put_key(request: Request, user: dict = Depends(require_verified)):
    if is_admin(user):
        raise HTTPException(status_code=400, detail="groq_key_not_needed")
    try:
        body = await request.json()
    except Exception:
        body = None
    key = body.get("key") if isinstance(body, dict) else None
    key = key.strip() if isinstance(key, str) else ""
    if not key:
        raise HTTPException(status_code=422, detail="groq_key_malformed")
    if not _may_attempt(user["id"]):
        raise HTTPException(status_code=429, detail="groq_key_attempts",
                            headers={"Retry-After": str(ATTEMPT_WINDOW_SECONDS)})

    # Blocking HTTP to Groq: off the event loop.
    from starlette.concurrency import run_in_threadpool
    check = await run_in_threadpool(groq_key.validate_key, key)
    if not check.ok:
        logger.info(f"🔑 Groq key refused for user {user['id'][:8]}: {check.code}")
        raise HTTPException(status_code=_STATUS_FOR.get(check.code, 422), detail=check.code)

    import llm_client
    previous = db.get_groq_key_meta(user["id"])
    meta = db.set_groq_key(user["id"], groq_key.encrypt(key), groq_key.last4(key),
                           llm_client.key_fingerprint(key))
    if previous and previous["key_id"] != meta["key_id"]:
        llm_client.forget_key_state(previous["key_id"])
    # A key that was refused before and now passes starts with a clean slate.
    llm_client.forget_key_state(meta["key_id"])
    logger.info(f"🔑 Groq key saved for user {user['id'][:8]} (…{meta['last4']})")
    return {**key_status(db.get_user(user["id"])), "warning": check.warning or None}


@router.delete("", status_code=204)
def delete_key(user: dict = Depends(require_verified)):
    meta = None if is_admin(user) else db.get_groq_key_meta(user["id"])
    if meta:
        import llm_client
        db.delete_groq_key(user["id"])
        llm_client.forget_key_state(meta["key_id"])
        logger.info(f"🔑 Groq key deleted for user {user['id'][:8]}")
    return Response(status_code=204)
