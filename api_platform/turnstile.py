"""
api_platform/turnstile.py — proving a human asked (Phase 33)
===========================================================

Cloudflare Turnstile on the two routes a script can use to spend someone
else's resources: registration (which creates accounts and sends mail) and
forgot-password (which sends mail to an address the caller chose). The rate
limits in `ratelimit.py` cap how fast one address can do that; this is what
makes each attempt cost a solved challenge rather than a request.

**It is off unless configured, and configuring it is required in production.**
With `TURNSTILE_SECRET_KEY` unset the check passes and nothing is sent
anywhere, so development, the test suites and a self-hosted instance keep
working with no Cloudflare account. With `ENV=production` and no secret, the
server refuses to start (`check_configuration`) — the failure mode this avoids
is a production deploy that silently accepts every registration because someone
forgot an environment variable.

**A verification that cannot be completed fails the request.** If Cloudflare is
unreachable or answers something unexpected, the answer is no. The alternative
— letting the request through when the check breaks — turns an outage into an
open door, and the caller can try again in a minute.
"""

from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

#: What a failed challenge looks like to the client. One code for every reason
#: — which check failed is not the caller's business, and saying would help
#: someone tune a bypass.
FAILED_DETAIL = "captcha_failed"


def secret() -> str:
    return os.getenv("TURNSTILE_SECRET_KEY", "").strip()


def enabled() -> bool:
    return bool(secret())


def check_configuration() -> None:
    """
    Called at startup. Raises when a production deployment has no secret, so
    the mistake is a server that will not start rather than a server that
    accepts everything.
    """
    if os.getenv("ENV", "").strip().lower() == "production" and not enabled():
        raise RuntimeError(
            "ENV=production but TURNSTILE_SECRET_KEY is not set. Registration "
            "and password reset would accept any caller. Set the secret, or "
            "run with ENV unset if this instance is genuinely private.")


def _siteverify(payload: dict) -> dict:
    """
    The one place this module touches the network. A seam, so the suites can
    assert what is SENT and drive every answer without a socket.
    """
    import httpx

    response = httpx.post(SITEVERIFY_URL, data=payload, timeout=10)
    response.raise_for_status()
    return response.json()


def verify(token: str | None, remote_ip: str | None = None) -> bool:
    """
    True when Cloudflare says this token was a solved challenge, or when
    Turnstile is not configured at all. False for everything else, including
    every error: an unverifiable request is not a verified one.
    """
    if not enabled():
        return True
    if not token or not token.strip():
        return False

    payload = {"secret": secret(), "response": token.strip()}
    if remote_ip:
        payload["remoteip"] = remote_ip
    try:
        body = _siteverify(payload)
    except Exception as e:
        logger.warning(f"🛡️  Turnstile could not be reached: {type(e).__name__}: {e}")
        return False
    if not isinstance(body, dict):
        logger.warning("🛡️  Turnstile answered something that is not an object")
        return False
    if body.get("success") is True:
        return True
    logger.info(f"🛡️  Turnstile refused a token: {body.get('error-codes')}")
    return False
