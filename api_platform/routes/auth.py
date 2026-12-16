"""
api_platform/routes/auth.py — accounts: register, verify, log in (Phase 28)
===========================================================================

    POST   /auth/register         202 always — sends a code, or a notice
    POST   /auth/verify-email     code -> logged in
    POST   /auth/resend-code      202 always
    POST   /auth/login            email + password -> logged in
    POST   /auth/refresh          refresh cookie -> new access token
    POST   /auth/logout           ends every session for this user
    POST   /auth/forgot-password  202 always
    POST   /auth/reset-password   code + new password
    GET    /auth/me               the current user
    DELETE /auth/me               delete the account and everything it owns

Nothing here says whether an email address has an account. Register, resend
and forgot-password answer 202 with the same body either way, and a login for
an unknown email spends the same bcrypt time as a wrong password. Only someone
who already holds the password learns anything more (that the address is
unverified, or the account disabled).

"Logged in" means: an access token in the JSON body, which the frontend keeps
in memory, and a refresh token in an httpOnly cookie scoped to /auth, which
page script cannot read at all.

A sign-in belongs to ONE browser tab. Each tab sends `X-Tab-Id` (a random id
the frontend keeps in that tab's sessionStorage), and the refresh cookie is
named after it: `refresh_token_<tab id>`. A new tab has a new id, finds no
cookie of its own and shows the sign-in page; a reload keeps the id, so it
stays signed in. Those per-tab cookies carry no max-age, so closing the browser
ends them. A request without the header (scripts, the e2e helper) uses the
original shared `refresh_token` cookie. Logout still revokes every session the
user holds, in every tab.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, EmailStr, Field

from api_platform import database as db
from api_platform import mailer
from api_platform import turnstile
from api_platform.ratelimit import (code_limit, limiter, login_limit, per_visitor,
                                    register_limit, visitor_ip)
from api_platform.deps import get_current_user
from api_platform.security import (
    CODE_DAILY_FAILURES, CODE_MAX_ATTEMPTS, CODE_TTL_SECONDS, REFRESH_TOKEN_SECONDS,
    ACCESS_TOKEN_SECONDS,
    InvalidToken, PasswordPolicyError, burn_password_check, check_password_policy,
    code_hash, code_matches, decode_token, hash_password, issue_access_token,
    issue_refresh_token, new_code, verify_password,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

REFRESH_COOKIE = "refresh_token"
# Secure cookies are not sent over plain http://localhost, so this defaults off
# for development. A deployment behind HTTPS must set COOKIE_SECURE=1.
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "0").strip().lower() in ("1", "true", "yes")

# The frontend's tab id: 32 lowercase hex characters (a UUID without dashes).
# Anything else is ignored, so a header can never put arbitrary text into a
# cookie name.
_TAB_ID = re.compile(r"[0-9a-f]{32}")


def _tab_id(header: str | None) -> str | None:
    return header if header and _TAB_ID.fullmatch(header) else None


def _cookie_name(tab_id: str | None) -> str:
    return f"{REFRESH_COOKIE}_{tab_id}" if tab_id else REFRESH_COOKIE

VERIFY = "verify_email"
RESET = "reset_password"

# At most one code a minute and five an hour per address and purpose — enough
# for a real person, and a ceiling on how hard the form can mail-bomb someone.
_CODE_MIN_INTERVAL = 60
_CODE_HOURLY_CAP = 5

_ACCEPTED = {"message": "If that address can receive email, a message is on its way."}


# ── Request bodies ────────────────────────────────────────────────────────────

class RegisterBody(BaseModel):
    email: EmailStr
    password: str = Field(..., max_length=200)
    display_name: str | None = Field(default=None, max_length=80)
    #: Phase 33. Optional in the schema because Turnstile is off unless it is
    #: configured; when it IS configured, a missing token fails the check.
    turnstile_token: str | None = Field(default=None, max_length=2048)


class EmailBody(BaseModel):
    email: EmailStr
    turnstile_token: str | None = Field(default=None, max_length=2048)


class VerifyBody(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")


class LoginBody(BaseModel):
    email: EmailStr
    password: str = Field(..., max_length=200)


class ResetBody(BaseModel):
    email: EmailStr
    code: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")
    new_password: str = Field(..., max_length=200)


class DeleteAccountBody(BaseModel):
    password: str = Field(..., max_length=200)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _send_in_background(tasks: BackgroundTasks, to: str, message: tuple[str, str]):
    subject, body = message

    def _send():
        try:
            mailer.send(to, subject, body)
        except Exception as e:   # never surface: the response is already sent
            logger.error(f"📧 Email to {to} failed: {e}")

    tasks.add_task(_send)


def _may_send_code(user_id: str, purpose: str) -> bool:
    if db.count_recent_codes(user_id, purpose, _CODE_MIN_INTERVAL) >= 1:
        return False
    return db.count_recent_codes(user_id, purpose, 3600) < _CODE_HOURLY_CAP


def _issue_code(tasks: BackgroundTasks, user: dict, purpose: str) -> bool:
    if not _may_send_code(user["id"], purpose):
        return False
    code = new_code()
    db.create_auth_code(user["id"], purpose, code_hash(user["id"], purpose, code),
                        CODE_TTL_SECONDS)
    template = mailer.verification_email if purpose == VERIFY else mailer.reset_email
    _send_in_background(tasks, user["email"], template(code, CODE_TTL_SECONDS))
    return True


# Notices to an address that already has an account, which carry no code and
# so have no row to count. Per process, which is enough to stop a loop; the
# per-IP limits of Phase 33 are the real ceiling.
_notice_sent: dict[str, float] = {}
_notice_lock = threading.Lock()


def _may_send_notice(email: str) -> bool:
    now = time.monotonic()
    with _notice_lock:
        last = _notice_sent.get(email)
        if last is not None and now - last < 3600:
            return False
        _notice_sent[email] = now
        return True


def _public_user(user: dict) -> dict:
    from api_platform.routes.groq_key import key_status
    return {
        "id": user["id"],
        "email": user["email"],
        "display_name": user.get("display_name"),
        "role": user["role"],
        "email_verified": bool(user.get("email_verified_at")),
        "created_at": user.get("created_at"),
        # Phase 29: the key gate. `required` is false for an admin (the
        # operator's pool); `ready` is a saved key that last passed its check.
        "groq_key": {k: v for k, v in key_status(user).items()
                     if k in ("required", "ready", "last4")},
    }


#: Most per-tab sign-ins one browser keeps (security review 2026-12-15, F10).
_MAX_TAB_SESSIONS = 8


def _prune_tab_cookies(request: Request | None, response: Response,
                       keep: str) -> None:
    """
    Delete the other tabs' refresh cookies that can never work again.

    Per-tab cookies were only ever removed by that tab's own logout, so a
    browser collected one 30-day credential per tab it ever signed in from,
    until the Cookie header outgrew the server's limit (a 431 on every
    request). A cookie is deleted when it does not decode, has expired, or
    belongs to an account whose sessions were ended (logout, password reset,
    disabled, deleted). Other accounts' live sign-ins in other tabs are kept;
    only past `_MAX_TAB_SESSIONS` are the oldest of them dropped.
    """
    if request is None:
        return
    prefix = REFRESH_COOKIE + "_"
    live: list[tuple[int, str]] = []
    seen = 0
    for name, value in request.cookies.items():
        if name == keep or not name.startswith(prefix):
            continue
        if not _TAB_ID.fullmatch(name[len(prefix):]):
            continue
        seen += 1
        if seen > 64:           # never do unbounded work for a crafted header
            response.delete_cookie(name, path="/auth")
            continue
        try:
            claims = decode_token(value, "refresh")
            owner = db.get_user(claims["sub"])
            ok = bool(owner) and not owner["disabled"] and \
                int(owner["token_version"]) == int(claims["tv"])
        except InvalidToken:
            ok = False
        except Exception:
            continue            # a database hiccup is not a reason to sign anyone out
        if ok:
            live.append((int(claims.get("iat") or 0), name))
        else:
            response.delete_cookie(name, path="/auth")
    # This sign-in is the newest; keep the most recent others up to the cap.
    for _iat, name in sorted(live, reverse=True)[_MAX_TAB_SESSIONS - 1:]:
        response.delete_cookie(name, path="/auth")


def _logged_in(response: Response, user: dict, tab_id: str | None = None,
               request: Request | None = None) -> dict:
    if tab_id:
        _prune_tab_cookies(request, response, _cookie_name(tab_id))
        # A session cookie (no max-age): this tab's sign-in ends with the
        # browser. The token inside still expires at REFRESH_TOKEN_SECONDS.
        response.set_cookie(
            _cookie_name(tab_id), issue_refresh_token(user),
            httponly=True, secure=COOKIE_SECURE, samesite="strict", path="/auth",
        )
        # Drop the shared cookie an older version of the site left behind.
        response.delete_cookie(REFRESH_COOKIE, path="/auth")
    else:
        response.set_cookie(
            REFRESH_COOKIE, issue_refresh_token(user),
            max_age=REFRESH_TOKEN_SECONDS, httponly=True, secure=COOKIE_SECURE,
            samesite="strict", path="/auth",
        )
    return {
        "access_token": issue_access_token(user),
        "token_type": "bearer",
        "expires_in": ACCESS_TOKEN_SECONDS,
        "user": _public_user(user),
    }


def _require_fetch_header(x_requested_with: str | None) -> None:
    """
    Cookie-authenticated endpoints demand a custom header.

    A cross-site form or image tag cannot set one, and a cross-origin fetch
    that tries triggers a CORS preflight the allowlist refuses — so the refresh
    cookie cannot be spent by another site even if SameSite were bypassed.
    """
    if (x_requested_with or "").lower() != "fetch":
        raise HTTPException(status_code=403, detail="missing_x_requested_with")


def _require_human(request: Request, token: str | None) -> None:
    """
    Phase 33: a solved Turnstile challenge, when Turnstile is configured.

    Called FIRST in the routes that have it, before the password policy and
    before any database read, so a script cannot use the rest of the route as
    an oracle — whether an address is registered, whether a password would be
    accepted — without solving a challenge each time.
    """
    if not turnstile.verify(token, visitor_ip(request)):
        raise HTTPException(status_code=400, detail=turnstile.FAILED_DETAIL)


class _LoginThrottle:
    """
    Failed sign-ins per account, in this process (security review 2026-12-15).

    `AUTH_LOGIN_FAILURES` failures inside `AUTH_LOGIN_WINDOW` seconds lock
    that address out until the oldest failure ages out of the window. Keyed
    by the lower-cased address whether or not an account exists. In memory on
    purpose: one API process serves the site, a restart forgetting the count
    is the safe direction for real people, and the per-IP limit still stands.
    """

    _MAX_KEYS = 50_000

    def __init__(self):
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _limits() -> tuple[int, int]:
        try:
            n = max(1, int(os.getenv("AUTH_LOGIN_FAILURES", "10")))
        except ValueError:
            n = 10
        try:
            window = max(1, int(os.getenv("AUTH_LOGIN_WINDOW", "900")))
        except ValueError:
            window = 900
        return n, window

    def _recent(self, key: str, now: float, window: int) -> list[float]:
        times = [t for t in self._fails.get(key, []) if now - t < window]
        if times:
            self._fails[key] = times
        else:
            self._fails.pop(key, None)
        return times

    def retry_after(self, email: str) -> int:
        """Seconds until this address may try again; 0 when it may now."""
        n, window = self._limits()
        now = time.monotonic()
        with self._lock:
            times = self._recent(email.strip().lower(), now, window)
            if len(times) < n:
                return 0
            return max(1, int(window - (now - times[-n])) + 1)

    def failed(self, email: str) -> None:
        n, window = self._limits()
        now = time.monotonic()
        key = email.strip().lower()
        with self._lock:
            times = self._recent(key, now, window)
            times.append(now)
            self._fails[key] = times[-n:]
            if len(self._fails) > self._MAX_KEYS:
                # Drop the stalest addresses; a flood of made-up ones must
                # not grow this without bound. Down to 90%, so the sort runs
                # once per 5,000 new addresses, not on every failed login.
                keep = self._MAX_KEYS * 9 // 10
                for stale in sorted(self._fails, key=lambda k: self._fails[k][-1])[
                        : len(self._fails) - keep]:
                    self._fails.pop(stale, None)

    def succeeded(self, email: str) -> None:
        with self._lock:
            self._fails.pop(email.strip().lower(), None)

    def reset(self) -> None:
        with self._lock:
            self._fails.clear()


login_throttle = _LoginThrottle()


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post("/register", status_code=202)
@per_visitor(register_limit)
def register(request: Request, body: RegisterBody, tasks: BackgroundTasks):
    _require_human(request, body.turnstile_token)
    try:
        check_password_policy(body.password)
    except PasswordPolicyError as e:
        # Safe to reveal: it is about the password typed, not about the account.
        raise HTTPException(status_code=422, detail=str(e))

    existing = db.get_user_by_email(body.email)
    if existing:
        if _may_send_notice(existing["email"]):
            _send_in_background(tasks, existing["email"],
                                mailer.already_registered_email())
        # Pay the hashing cost anyway, so timing matches the new-account path.
        burn_password_check(body.password)
        return _ACCEPTED

    user = db.create_user(
        body.email, hash_password(body.password),
        display_name=(body.display_name or "").strip() or None,
    )
    _issue_code(tasks, user, VERIFY)
    return _ACCEPTED


@router.post("/verify-email")
@per_visitor(code_limit)
def verify_email(request: Request, body: VerifyBody, response: Response,
                 x_tab_id: str | None = Header(default=None)):
    # Security review 2026-12-15 (F7): this route had no limit at all, and
    # each account's guesses are now capped per day across every code.
    user = db.get_user_by_email(body.email)
    ok = bool(user) and not user["disabled"] and db.check_auth_code(
        user["id"], VERIFY,
        lambda stored: code_matches(user["id"], VERIFY, body.code, stored),
        CODE_MAX_ATTEMPTS, CODE_DAILY_FAILURES,
    )
    if not ok:
        raise HTTPException(status_code=400, detail="invalid_or_expired_code")
    if not user["email_verified_at"]:
        db.update_user(user["id"], email_verified_at=db.utcnow().isoformat())
    return _logged_in(response, db.get_user(user["id"]), _tab_id(x_tab_id), request)


@router.post("/resend-code", status_code=202)
@per_visitor(code_limit)
def resend_code(request: Request, body: EmailBody, tasks: BackgroundTasks):
    user = db.get_user_by_email(body.email)
    if user and not user["disabled"] and not user["email_verified_at"]:
        _issue_code(tasks, user, VERIFY)
    return _ACCEPTED


@router.post("/login")
@per_visitor(login_limit)
def login(request: Request, body: LoginBody, response: Response,
          tasks: BackgroundTasks, x_tab_id: str | None = Header(default=None)):
    # Security review 2026-12-15 (F7): the per-address limit cannot stop a
    # password guesser with many addresses, so each ACCOUNT gets its own
    # ceiling of failures too. Checked first, and for unknown addresses
    # alike, so a refusal says nothing about whether the account exists.
    retry = login_throttle.retry_after(body.email)
    if retry:
        raise HTTPException(status_code=429, detail="rate_limited",
                            headers={"Retry-After": str(retry)})
    creds = db.get_user_credentials(body.email)
    if not creds:
        burn_password_check(body.password)
        login_throttle.failed(body.email)
        raise HTTPException(status_code=401, detail="invalid_credentials")
    if not verify_password(body.password, creds["password_hash"]):
        login_throttle.failed(body.email)
        raise HTTPException(status_code=401, detail="invalid_credentials")
    login_throttle.succeeded(body.email)
    if creds["disabled"]:
        raise HTTPException(status_code=403, detail="account_disabled")
    if not creds["email_verified_at"]:
        # They proved the password, so telling them is safe — and the most
        # useful thing to do is send a fresh code straight away.
        _issue_code(tasks, creds, VERIFY)
        raise HTTPException(status_code=403, detail="email_not_verified")
    return _logged_in(response, db.get_user(creds["id"]), _tab_id(x_tab_id), request)


@router.post("/refresh")
def refresh(
    request: Request, response: Response,
    x_requested_with: str | None = Header(default=None),
    x_tab_id: str | None = Header(default=None),
):
    _require_fetch_header(x_requested_with)
    tab = _tab_id(x_tab_id)
    # Only this tab's cookie. Falling back to the shared one would sign a new
    # tab in with another tab's session, which is what per-tab sign-in forbids.
    name = _cookie_name(tab)
    token = request.cookies.get(name, "")
    try:
        claims = decode_token(token, "refresh")
    except InvalidToken:
        raise HTTPException(status_code=401, detail="not_authenticated")
    user = db.get_user(claims["sub"])
    if (not user or user["disabled"]
            or int(user["token_version"]) != int(claims["tv"])):
        response.delete_cookie(name, path="/auth")
        raise HTTPException(status_code=401, detail="not_authenticated")
    # Rotate the cookie on every refresh, so an active session never expires
    # and a stolen-then-stale cookie stops working at its original deadline.
    return _logged_in(response, user, tab, request)


@router.post("/logout")
def logout(
    request: Request, response: Response,
    x_requested_with: str | None = Header(default=None),
    x_tab_id: str | None = Header(default=None),
):
    _require_fetch_header(x_requested_with)
    name = _cookie_name(_tab_id(x_tab_id))
    token = request.cookies.get(name, "")
    try:
        claims = decode_token(token, "refresh")
        # Every session this user holds ends here, not only this tab's.
        db.bump_token_version(claims["sub"])
    except InvalidToken:
        pass
    response.delete_cookie(name, path="/auth")
    return {"message": "logged_out"}


@router.post("/forgot-password", status_code=202)
@per_visitor(code_limit)
def forgot_password(request: Request, body: EmailBody, tasks: BackgroundTasks):
    _require_human(request, body.turnstile_token)
    user = db.get_user_by_email(body.email)
    if user and not user["disabled"]:
        _issue_code(tasks, user, RESET)
    return _ACCEPTED


@router.post("/reset-password")
@per_visitor(code_limit)
def reset_password(request: Request, body: ResetBody):
    try:
        check_password_policy(body.new_password)
    except PasswordPolicyError as e:
        raise HTTPException(status_code=422, detail=str(e))
    user = db.get_user_by_email(body.email)
    ok = bool(user) and not user["disabled"] and db.check_auth_code(
        user["id"], RESET,
        lambda stored: code_matches(user["id"], RESET, body.code, stored),
        CODE_MAX_ATTEMPTS, CODE_DAILY_FAILURES,
    )
    if not ok:
        raise HTTPException(status_code=400, detail="invalid_or_expired_code")
    fields = {"password_hash": hash_password(body.new_password)}
    # Receiving the code proves control of the inbox, which is what
    # verification means.
    if not user["email_verified_at"]:
        fields["email_verified_at"] = db.utcnow().isoformat()
    db.update_user(user["id"], **fields)
    db.bump_token_version(user["id"])      # sign out everywhere
    return {"message": "password_reset"}


@router.get("/me")
def me(user: dict = Depends(get_current_user)):
    return _public_user(user)


@router.delete("/me")
def delete_account(
    body: DeleteAccountBody, response: Response,
    user: dict = Depends(get_current_user),
    x_tab_id: str | None = Header(default=None),
):
    creds = db.get_user_credentials(user["email"])
    if not creds or not verify_password(body.password, creds["password_hash"]):
        raise HTTPException(status_code=401, detail="invalid_credentials")

    from api_platform.retention import drop_build_files, forget_project_memory
    from api_platform.runner import job_runner

    # Phase 33: read what the deletion will need BEFORE the rows go. The vector
    # store is keyed by lineage and the process's key state by fingerprint, and
    # `delete_user` takes both records away.
    lineage_ids = db.lineage_ids_for_owner(user["id"])
    key_ids = [k["key_id"] for k in db.list_groq_keys(user["id"])]

    removed = db.delete_user(user["id"])
    for project in removed:
        try:
            job_runner.cancel_build(project["build_id"])
        except Exception:
            pass
        drop_build_files(project.get("output_path"))

    # The embeddings of everything they built. A collection that still answers
    # queries about a deleted account's source code makes "account deleted"
    # untrue in the one place nothing else looks.
    forgotten = 0
    for lineage_id in lineage_ids:
        forgotten += forget_project_memory(lineage_id, user["id"])

    # And what THIS PROCESS learned about their Groq key: whether it was
    # rejected, when it was last rate-limited. In memory, so no amount of row
    # deletion touches it.
    if key_ids:
        try:
            import llm_client
            for key_id in key_ids:
                llm_client.forget_key_state(key_id)
        except Exception as e:
            logger.warning(f"could not forget key state: {e}")

    logger.info(f"🗑️  Account deleted: {len(removed)} build(s), "
                f"{len(lineage_ids)} lineage(s), {forgotten} chunk(s)")
    response.delete_cookie(_cookie_name(_tab_id(x_tab_id)), path="/auth")
    return {"message": "account_deleted", "projects_deleted": len(removed),
            "chunks_forgotten": forgotten}
