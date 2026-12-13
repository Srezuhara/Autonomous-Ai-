"""
api_platform/deps.py — who is calling (Phase 28)
===============================================

FastAPI dependencies every protected route declares:

    get_current_user   a valid access token for an enabled user, or 401
    require_verified   ... whose email is verified, or 403 `email_not_verified`
    require_admin      ... with the admin role, or 404

`require_admin` answers 404, not 403, on purpose: a 403 confirms the route
exists and is worth attacking, and a non-admin has no business knowing that.
The same rule applies to other users' builds (see the routes): a build you do
not own does not exist, as far as you can tell.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from api_platform import database as db
from api_platform.security import InvalidToken, decode_token

_bearer = HTTPBearer(auto_error=False)

_UNAUTHENTICATED = HTTPException(
    status_code=401,
    detail="not_authenticated",
    headers={"WWW-Authenticate": "Bearer"},
)


def user_from_access_token(token: str) -> dict | None:
    """
    The user an access token belongs to, or None.

    None covers every way a token can be wrong: malformed, expired, the wrong
    kind, a deleted or disabled user, or a `token_version` that has moved on
    because the password was reset or the user logged out.
    """
    try:
        claims = decode_token(token, "access")
    except InvalidToken:
        return None
    user = db.get_user(claims["sub"])
    if not user or user["disabled"]:
        return None
    if int(user["token_version"]) != int(claims["tv"]):
        return None
    return user


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _UNAUTHENTICATED
    user = user_from_access_token(credentials.credentials)
    if user is None:
        raise _UNAUTHENTICATED
    return user


def require_verified(user: dict = Depends(get_current_user)) -> dict:
    if not user.get("email_verified_at"):
        raise HTTPException(status_code=403, detail="email_not_verified")
    return user


def require_admin(user: dict = Depends(require_verified)) -> dict:
    if user.get("role") != "admin":
        raise HTTPException(status_code=404, detail="Not Found")
    return user


def require_key(user: dict = Depends(require_verified)) -> dict:
    """
    Phase 29: a build may start only on a key that works right now.

    An admin builds on the operator's pool. Anyone else needs a saved key that
    passed validation, and it is re-checked here with Groq's `GET /models` —
    free, and it catches a key revoked since it was saved before a build is
    queued behind it. Deliberately a SYNC dependency: FastAPI runs it in a
    thread, so the HTTP call cannot stall the event loop, and its 4xx cannot be
    swallowed by a route body's `except Exception`.
    """
    if is_admin(user):
        return user
    from api_platform import groq_key

    # Several saved keys: the build may start once ONE of them checks out, in
    # fallback order. A key Groq refuses is marked unverified on the way, so
    # the build does not spend it; the user is back at the gate only when no
    # key is left.
    stored = db.list_groq_key_ciphertexts(user["id"])
    if not stored:
        raise HTTPException(status_code=403, detail="groq_key_required")
    refused, unavailable = None, None
    for row in stored:
        key = groq_key.decrypt(row["ciphertext"])
        if not key:
            db.mark_groq_key_unverified(user["id"], row["key_id"])
            refused = refused or "groq_key_required"
            continue
        check = groq_key.check_models(key)
        if check.ok:
            return user
        if check.code in ("groq_key_invalid", "groq_key_models_missing"):
            db.mark_groq_key_unverified(user["id"], row["key_id"])
            refused = check.code
        else:
            # Groq is unreachable or busy: the key may well be fine, so keep it.
            unavailable = check.code
    if unavailable:
        raise HTTPException(status_code=503, detail=unavailable)
    raise HTTPException(status_code=403, detail=refused or "groq_key_required")


def is_admin(user: dict | None) -> bool:
    return bool(user) and user.get("role") == "admin"


def can_see(project: dict | None, user: dict | None) -> bool:
    """The owner sees their build; an admin sees every build; nobody else."""
    if not project or not user:
        return False
    return is_admin(user) or project.get("owner_id") == user["id"]


def project_for(build_id: str, user: dict) -> dict:
    """
    The project, if this user may see it — otherwise 404.

    404 whether the build is missing or merely someone else's, with the same
    body in both cases, so build ids cannot be probed for existence.
    """
    project = db.get_project(build_id)
    if not can_see(project, user):
        raise HTTPException(status_code=404, detail=f"Build {build_id} not found")
    return project
