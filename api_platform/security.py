"""
api_platform/security.py — passwords, tokens and emailed codes (Phase 28)
========================================================================

Library choices, and why they differ from what requirements.txt used to say:

  * **bcrypt, called directly — not passlib.** passlib 1.7.4 is unmaintained
    and its bcrypt backend breaks on the bcrypt 5.x installed here (it probes
    `bcrypt.__about__`, removed in 4.1, and its wrap-bug self-test hashes a
    password longer than the 72 bytes bcrypt 5 now refuses).
  * **PyJWT with HS256 — not python-jose.** python-jose drags in `ecdsa`,
    which carries CVE-2024-23342 with no fix (Phase 24 audit). A single-server
    HMAC token needs none of that.

Tokens. Two kinds, both JWTs signed with the server secret:

  * access  — short-lived (15 min), sent as `Authorization: Bearer`, held in
              the browser's memory only.
  * refresh — long-lived (30 days), an httpOnly cookie scoped to /auth, so
              page script can never read it.

Both carry `tv`, the user's `token_version`. Bumping it (password reset,
logout) invalidates every outstanding token for that user at once.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
import time
from pathlib import Path

import bcrypt
import jwt

logger = logging.getLogger(__name__)

ACCESS_TOKEN_SECONDS = int(os.getenv("ACCESS_TOKEN_MINUTES", "15")) * 60
REFRESH_TOKEN_SECONDS = int(os.getenv("REFRESH_TOKEN_DAYS", "30")) * 86400
CODE_TTL_SECONDS = int(os.getenv("AUTH_CODE_TTL_MINUTES", "10")) * 60
CODE_MAX_ATTEMPTS = int(os.getenv("AUTH_CODE_MAX_ATTEMPTS", "5"))
#: Security review 2026-12-15 (F7): wrong guesses one account may make at one
#: kind of code in any 24 hours, across every code issued. Five guesses a code
#: and five codes an hour was 25 guesses an hour with no ceiling — about a
#: one-in-five chance a year of guessing a six-digit reset code. With 10 a day
#: it is about 0.4% a year, and a real person who mistypes ten times waits.
CODE_DAILY_FAILURES = int(os.getenv("AUTH_CODE_DAILY_FAILURES", "10"))

PASSWORD_MIN_CHARS = 8
# bcrypt only ever reads the first 72 bytes, and bcrypt 5 raises past them.
# Refusing is honest; silently truncating would accept a different password.
PASSWORD_MAX_BYTES = 72

_ALGORITHM = "HS256"
_MIN_SECRET_LEN = 32
_secret_cache: str | None = None


class InvalidToken(Exception):
    """A token that is missing, malformed, expired, or of the wrong kind."""


class PasswordPolicyError(ValueError):
    """A password the policy refuses. The message is safe to show the user."""


# ── The server secret ─────────────────────────────────────────────────────────

def _secret_file() -> Path:
    # Not under OUTPUT_DIR: `tools/verify_corpus.py` treats every directory
    # there as a saved build, so a secrets folder would appear in the corpus
    # as a project. `.secrets/` is git-ignored.
    return Path(__file__).resolve().parent.parent / ".secrets" / "auth_secret.key"


def secret_key() -> str:
    """
    The key every token and code HMAC is signed with.

    `AUTH_SECRET_KEY` wins, and a public deployment must set it. For local
    development one is generated on first use and kept in
    `.secrets/auth_secret.key` (git-ignored), so sessions survive a server
    restart.
    """
    global _secret_cache
    if _secret_cache:
        return _secret_cache

    explicit = os.getenv("AUTH_SECRET_KEY", "").strip()
    if explicit:
        if len(explicit) < _MIN_SECRET_LEN:
            raise RuntimeError(
                f"AUTH_SECRET_KEY must be at least {_MIN_SECRET_LEN} characters"
            )
        _secret_cache = explicit
        return explicit

    path = _secret_file()
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        value = ""
    if len(value) < _MIN_SECRET_LEN:
        path.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_urlsafe(48)
        path.write_text(value, encoding="utf-8")
        logger.warning(
            "🔐 AUTH_SECRET_KEY is not set; generated a development secret at "
            f"{path}. Set AUTH_SECRET_KEY for any deployment others can reach."
        )
    _secret_cache = value
    return value


def reset_secret_cache() -> None:
    """Forget the cached secret. For tests that switch AUTH_SECRET_KEY."""
    global _secret_cache
    _secret_cache = None


# ── Passwords ─────────────────────────────────────────────────────────────────

def check_password_policy(password: str) -> None:
    if len(password or "") < PASSWORD_MIN_CHARS:
        raise PasswordPolicyError(
            f"Password must be at least {PASSWORD_MIN_CHARS} characters."
        )
    if len(password.encode("utf-8")) > PASSWORD_MAX_BYTES:
        raise PasswordPolicyError(
            f"Password must be at most {PASSWORD_MAX_BYTES} bytes."
        )


def hash_password(password: str) -> str:
    check_password_policy(password)
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, password_hash: str) -> bool:
    """Never raises: a malformed hash or an over-long password is just False."""
    try:
        return bcrypt.checkpw(password.encode("utf-8"),
                              password_hash.encode("ascii"))
    except Exception:
        return False


# A real hash to check against when the account does not exist, so a login for
# an unknown email costs the same bcrypt time as a wrong password and response
# timing does not reveal which emails are registered. Built on first use, not
# at import: a bcrypt round is a quarter-second on every server start.
_dummy_hash: str | None = None


def burn_password_check(password: str) -> None:
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = bcrypt.hashpw(b"not-a-real-password",
                                    bcrypt.gensalt()).decode("ascii")
    verify_password(password or "", _dummy_hash)


# ── Tokens ────────────────────────────────────────────────────────────────────

def _issue(user: dict, kind: str, lifetime: int) -> str:
    now = int(time.time())
    claims = {
        "sub": user["id"],
        "tv": int(user.get("token_version") or 0),
        "typ": kind,
        "iat": now,
        "exp": now + lifetime,
    }
    return jwt.encode(claims, secret_key(), algorithm=_ALGORITHM)


def issue_access_token(user: dict) -> str:
    return _issue(user, "access", ACCESS_TOKEN_SECONDS)


def issue_refresh_token(user: dict) -> str:
    return _issue(user, "refresh", REFRESH_TOKEN_SECONDS)


DOWNLOAD_TOKEN_SECONDS = 60


def issue_download_token(user: dict, build_id: str) -> str:
    """
    A token that downloads ONE build, for one minute.

    It exists because the Download button opens the ZIP with a browser
    navigation, which cannot carry an Authorization header. The token rides in
    the URL instead — so it is scoped to a single build and dies almost at
    once, which bounds what a leaked URL (history, a log) is worth.
    """
    now = int(time.time())
    claims = {
        "sub": user["id"],
        "tv": int(user.get("token_version") or 0),
        "typ": "download",
        "bid": build_id,
        "iat": now,
        "exp": now + DOWNLOAD_TOKEN_SECONDS,
    }
    return jwt.encode(claims, secret_key(), algorithm=_ALGORITHM)


def decode_token(token: str, kind: str) -> dict:
    """The claims of a valid token of `kind`, or InvalidToken."""
    if not token:
        raise InvalidToken("missing token")
    try:
        claims = jwt.decode(
            token, secret_key(), algorithms=[_ALGORITHM],
            options={"require": ["sub", "tv", "typ", "exp", "iat"]},
        )
    except jwt.PyJWTError as e:
        raise InvalidToken(str(e)) from None
    if claims.get("typ") != kind:
        # A refresh token presented as an access token (or vice versa) is
        # rejected, so the long-lived one can never authorise an API call.
        raise InvalidToken(f"expected a {kind} token")
    return claims


# ── Emailed codes ─────────────────────────────────────────────────────────────

def new_code() -> str:
    """Six digits, uniformly random, leading zeros kept."""
    return f"{secrets.randbelow(1_000_000):06d}"


def code_hash(user_id: str, purpose: str, code: str) -> str:
    """HMAC of the code, bound to its user and purpose."""
    msg = f"{user_id}:{purpose}:{code.strip()}".encode("utf-8")
    return hmac.new(secret_key().encode("utf-8"), msg, hashlib.sha256).hexdigest()


def code_matches(user_id: str, purpose: str, code: str, stored_hash: str) -> bool:
    return hmac.compare_digest(code_hash(user_id, purpose, code), stored_hash)
