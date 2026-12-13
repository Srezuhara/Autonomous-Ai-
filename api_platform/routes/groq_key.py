"""
api_platform/routes/groq_key.py — the caller's own Groq keys (Phase 29)
======================================================================

    GET    /auth/me/groq-key                     the keys, which work, what's left today
    PUT    /auth/me/groq-key                     validate a key, REPLACE every saved key with it
    DELETE /auth/me/groq-key                     forget every key (the key gate comes back)
    POST   /auth/me/groq-key/keys                validate a key, ADD it at the end of the order
    DELETE /auth/me/groq-key/keys/{key_id}       forget one key
    POST   /auth/me/groq-key/keys/{key_id}/primary   move one key to the front

A user may save up to `database.MAX_GROQ_KEYS` keys. Builds spend the first
working one and fall back to the next when Groq refuses it or it is out of
today's quota. Groq's limits are per ORGANISATION, so keys from the same Groq
account share one quota: a second key adds capacity only when it comes from a
different organisation; otherwise it is a spare.

A key itself never leaves this server again once saved: not in a response,
not in a log, not in a build file. Responses carry its last four characters
and its fingerprint (`key_id`, a truncated sha256 the ledger already uses).

Errors are string codes in `detail`, like the rest of the auth API:
`groq_key_malformed`, `groq_key_invalid`, `groq_key_models_missing` (422),
`groq_key_rate_limited`, `groq_key_attempts` (429), `groq_unreachable` (503),
`groq_key_not_needed` (400, an admin — admins build on the operator's pool),
`groq_key_limit` (409, already at the maximum), `groq_key_duplicate` (409,
that key is already saved and working), `groq_key_not_found` (404).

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
    """What the account screen and the key gate need. Never the key.

    `last4` and `verified_at` describe the key a build would spend first;
    `count` is how many keys are saved, `working` how many of them verify.
    """
    if is_admin(user):
        return {"required": False, "present": False, "ready": True,
                "last4": None, "verified_at": None, "uses_operator_pool": True,
                "count": 0, "working": 0, "max_keys": 0}
    keys = db.list_groq_keys(user["id"])
    first = next((k for k in keys if k["verified_at"]), keys[0] if keys else None)
    return {
        "required": True,
        "present": bool(keys),
        "ready": any(k["verified_at"] for k in keys),
        "last4": first["last4"] if first else None,
        "verified_at": first.get("verified_at") if first else None,
        "uses_operator_pool": False,
        "count": len(keys),
        "working": sum(1 for k in keys if k["verified_at"]),
        "max_keys": db.MAX_GROQ_KEYS,
    }


def _usage(key_id: str) -> dict:
    import llm_client
    usage = llm_client.get_daily_usage(key_id=key_id)
    return {
        "estimate": True,   # only calls that succeeded are counted
        "limit_per_model": usage["limit_per_model"],
        "models": {m: {"tokens_used": r["tokens_used"],
                       "tokens_remaining": r["tokens_remaining"]}
                   for m, r in usage["models"].items()},
    }


def _full_status(user: dict) -> dict:
    status = key_status(user)
    if is_admin(user):
        return status
    keys = db.list_groq_keys(user["id"])
    status["keys"] = [
        {"key_id": k["key_id"], "last4": k["last4"], "verified_at": k["verified_at"],
         "created_at": k["created_at"], "primary": k["primary"], "usage": _usage(k["key_id"])}
        for k in keys
    ]
    # Kept for the account screen's older reader: the first key's usage.
    primary = next((k for k in status["keys"] if k["primary"]), None)
    if primary:
        status["usage"] = primary["usage"]
    return status


@router.get("")
def get_key(user: dict = Depends(require_verified)):
    return _full_status(user)


async def _validated_key(request: Request, user: dict):
    """Read `{"key": ...}`, rate-limit the attempt, validate it with Groq."""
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
    return key


async def _check_with_groq(key: str, user: dict):
    if not _may_attempt(user["id"]):
        raise HTTPException(status_code=429, detail="groq_key_attempts",
                            headers={"Retry-After": str(ATTEMPT_WINDOW_SECONDS)})
    # Blocking HTTP to Groq: off the event loop.
    from starlette.concurrency import run_in_threadpool
    check = await run_in_threadpool(groq_key.validate_key, key)
    if not check.ok:
        logger.info(f"🔑 Groq key refused for user {user['id'][:8]}: {check.code}")
        raise HTTPException(status_code=_STATUS_FOR.get(check.code, 422), detail=check.code)
    return check


@router.put("")
async def put_key(request: Request, user: dict = Depends(require_verified)):
    """Replace every saved key with this one."""
    key = await _validated_key(request, user)
    check = await _check_with_groq(key, user)

    import llm_client
    previous = db.list_groq_keys(user["id"])
    meta = db.set_groq_key(user["id"], groq_key.encrypt(key), groq_key.last4(key),
                           llm_client.key_fingerprint(key))
    for old in previous:
        if old["key_id"] != meta["key_id"]:
            llm_client.forget_key_state(old["key_id"])
    # A key that was refused before and now passes starts with a clean slate.
    llm_client.forget_key_state(meta["key_id"])
    logger.info(f"🔑 Groq key saved for user {user['id'][:8]} (…{meta['last4']})")
    return {**key_status(db.get_user(user["id"])), "warning": check.warning or None}


@router.delete("", status_code=204)
def delete_key(user: dict = Depends(require_verified)):
    """Forget every saved key."""
    keys = [] if is_admin(user) else db.list_groq_keys(user["id"])
    if keys:
        import llm_client
        db.delete_groq_key(user["id"])
        for k in keys:
            llm_client.forget_key_state(k["key_id"])
        logger.info(f"🔑 {len(keys)} Groq key(s) deleted for user {user['id'][:8]}")
    return Response(status_code=204)


@router.post("/keys")
async def add_key(request: Request, user: dict = Depends(require_verified)):
    """Add a key at the end of the fallback order."""
    key = await _validated_key(request, user)
    import llm_client
    key_id = llm_client.key_fingerprint(key)
    existing = {k["key_id"]: k for k in db.list_groq_keys(user["id"])}
    if key_id in existing and existing[key_id]["verified_at"]:
        # Checked BEFORE any call to Groq: re-adding a working key costs nothing.
        raise HTTPException(status_code=409, detail="groq_key_duplicate")
    if key_id not in existing and len(existing) >= db.MAX_GROQ_KEYS:
        raise HTTPException(status_code=409, detail="groq_key_limit")
    check = await _check_with_groq(key, user)

    meta = db.add_groq_key(user["id"], groq_key.encrypt(key), groq_key.last4(key), key_id)
    llm_client.forget_key_state(key_id)
    logger.info(f"🔑 Groq key added for user {user['id'][:8]} (…{meta['last4']}, "
                f"{len(existing) + (0 if key_id in existing else 1)} saved)")
    return {**_full_status(db.get_user(user["id"])), "added": meta["key_id"],
            "warning": check.warning or None}


@router.delete("/keys/{key_id}", status_code=204)
def remove_key(key_id: str, user: dict = Depends(require_verified)):
    """Forget one key. The last one gone brings the key gate back."""
    if is_admin(user):
        raise HTTPException(status_code=400, detail="groq_key_not_needed")
    if not db.delete_groq_key(user["id"], key_id):
        raise HTTPException(status_code=404, detail="groq_key_not_found")
    import llm_client
    llm_client.forget_key_state(key_id)
    logger.info(f"🔑 Groq key {key_id[:6]}… removed for user {user['id'][:8]}")
    return Response(status_code=204)


@router.post("/keys/{key_id}/primary")
def make_primary(key_id: str, user: dict = Depends(require_verified)):
    """Move one key to the front: builds spend it first."""
    if is_admin(user):
        raise HTTPException(status_code=400, detail="groq_key_not_needed")
    if not db.make_groq_key_primary(user["id"], key_id):
        raise HTTPException(status_code=404, detail="groq_key_not_found")
    return _full_status(db.get_user(user["id"]))
