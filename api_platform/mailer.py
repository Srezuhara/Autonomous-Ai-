"""
api_platform/mailer.py — sending the platform's emails (Phase 28)
=================================================================

One function, `send()`, and three backends chosen by `EMAIL_BACKEND`:

  console  (default) — writes the message to the server log. Development
                       only: the verification code is readable by anyone who
                       can read the log.
  smtp               — a real transactional provider (Brevo, Resend, SES...)
                       over SMTP with STARTTLS. Configured by SMTP_HOST,
                       SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, EMAIL_FROM.
  gmail_oauth        — a Gmail account over SMTP with AUTH XOAUTH2 (Phase 33).
                       No password is stored: a long-lived refresh token is
                       exchanged for a short-lived access token at Google's
                       token endpoint, and that is what authenticates. See
                       docs/EMAIL_SETUP.md.
  memory             — appends to `outbox`, for tests.

Named `mailer`, not `email`, so it can never shadow the standard library's
`email` package.
"""

from __future__ import annotations

import base64
import logging
import os
import smtplib
import threading
import time
from email.message import EmailMessage

logger = logging.getLogger(__name__)

#: Messages sent through the `memory` backend, newest last.
outbox: list[dict] = []

APP_NAME = os.getenv("APP_NAME", "AI App Builder")


def backend() -> str:
    return os.getenv("EMAIL_BACKEND", "console").strip().lower() or "console"


def send(to: str, subject: str, body: str) -> None:
    """
    Send one plain-text email. Raises on an SMTP failure so the caller can
    decide; the auth routes call this from a background task and log instead.
    """
    kind = backend()
    if kind == "memory":
        outbox.append({"to": to, "subject": subject, "body": body})
        return
    if kind == "smtp":
        _send_smtp(to, subject, body)
        return
    if kind == "gmail_oauth":
        _send_gmail_oauth(to, subject, body)
        return
    logger.warning(
        f"📧 [EMAIL_BACKEND=console — development only]\n"
        f"   To:      {to}\n   Subject: {subject}\n\n{body}"
    )


def _send_smtp(to: str, subject: str, body: str) -> None:
    host = os.getenv("SMTP_HOST", "").strip()
    sender = os.getenv("EMAIL_FROM", "").strip()
    if not host or not sender:
        raise RuntimeError("EMAIL_BACKEND=smtp needs SMTP_HOST and EMAIL_FROM")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USERNAME", "")
    password = os.getenv("SMTP_PASSWORD", "")

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(host, port, timeout=20) as smtp:
        smtp.starttls()
        if user:
            smtp.login(user, password)
        smtp.send_message(msg)



# ── gmail_oauth: Gmail without storing a password ─────────────────────────────
#
# Gmail dropped plain-password SMTP for anything but an app password, and an
# app password is a password: a long-lived secret with full mailbox access,
# sitting in the server's environment. OAuth2 gives the same SMTP path a
# credential that expires in an hour and can be revoked from the Google account
# page without changing anything here.
#
# Two seams — `_fetch_access_token` and `_smtp_connection` — are the only places
# this module touches the network, so the suites can drive every branch without
# one.

TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_SMTP_HOST = "smtp.gmail.com"
GMAIL_SMTP_PORT = 587

#: Refresh this long before the token actually expires. Clocks drift and a
#: message takes a moment to send; expiring mid-conversation costs a whole
#: email, and asking again costs one HTTPS request.
_TOKEN_SKEW_SECONDS = 120

_token_lock = threading.Lock()
#: (access_token, expires_at_epoch). Never logged, never returned.
_token_cache: tuple[str, float] | None = None


def forget_access_token() -> None:
    """Drop the cached token. For a credential rotation, and for the suites."""
    global _token_cache
    with _token_lock:
        _token_cache = None


def xoauth2_string(user: str, access_token: str) -> str:
    """
    The SASL XOAUTH2 initial response, before base64.

    Its own function because the format is exact — `` separators and a
    trailing empty field — and a wrong byte here is a login failure that says
    only "535". smtplib base64-encodes what this returns.
    """
    return f"user={user}auth=Bearer {access_token}"


def _fetch_access_token(payload: dict) -> dict:
    """The one network call to Google. A seam: see the note above."""
    import httpx

    response = httpx.post(TOKEN_URL, data=payload, timeout=20)
    response.raise_for_status()
    return response.json()


def _smtp_connection():
    """The one SMTP connection. A seam, for the same reason."""
    return smtplib.SMTP(GMAIL_SMTP_HOST, GMAIL_SMTP_PORT, timeout=20)


def _access_token() -> str:
    """
    A valid access token, from the cache or from Google.

    Raises RuntimeError when the configuration is incomplete or Google refuses,
    with a message that names the missing setting and never the secret.
    """
    global _token_cache
    with _token_lock:
        if _token_cache and _token_cache[1] > time.time():
            return _token_cache[0]

        missing = [name for name in
                   ("GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN")
                   if not os.getenv(name, "").strip()]
        if missing:
            raise RuntimeError(
                f"EMAIL_BACKEND=gmail_oauth needs {', '.join(missing)}")

        body = _fetch_access_token({
            "client_id": os.getenv("GMAIL_CLIENT_ID", "").strip(),
            "client_secret": os.getenv("GMAIL_CLIENT_SECRET", "").strip(),
            "refresh_token": os.getenv("GMAIL_REFRESH_TOKEN", "").strip(),
            "grant_type": "refresh_token",
        })
        token = (body or {}).get("access_token") if isinstance(body, dict) else None
        if not token:
            # Google's own error field, which is a code like `invalid_grant`
            # (the usual cause: the consent screen is still in "testing", so
            # the refresh token expired after seven days). Never the response
            # body, which would carry the token on a partial success.
            reason = (body or {}).get("error") if isinstance(body, dict) else None
            raise RuntimeError(
                f"Google did not return an access token"
                + (f" ({reason})" if reason else ""))
        try:
            lifetime = int(body.get("expires_in", 3600))
        except (TypeError, ValueError):
            lifetime = 3600
        _token_cache = (token, time.time() + max(0, lifetime - _TOKEN_SKEW_SECONDS))
        return token


def _send_gmail_oauth(to: str, subject: str, body: str) -> None:
    user = os.getenv("GMAIL_USER", "").strip()
    sender = os.getenv("EMAIL_FROM", "").strip() or user
    if not user:
        raise RuntimeError("EMAIL_BACKEND=gmail_oauth needs GMAIL_USER")

    token = _access_token()

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)

    with _smtp_connection() as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()                      # the server's capabilities change after TLS
        smtp.auth("XOAUTH2", lambda challenge=None: xoauth2_string(user, token))
        smtp.send_message(msg)


# ── The messages ──────────────────────────────────────────────────────────────

def _minutes(seconds: int) -> int:
    return max(1, seconds // 60)


def verification_email(code: str, ttl_seconds: int) -> tuple[str, str]:
    return (
        f"{code} is your {APP_NAME} verification code",
        f"Your verification code is:\n\n    {code}\n\n"
        f"It expires in {_minutes(ttl_seconds)} minutes. If you did not create "
        f"an account, you can ignore this email.\n",
    )


def reset_email(code: str, ttl_seconds: int) -> tuple[str, str]:
    return (
        f"{code} is your {APP_NAME} password reset code",
        f"Your password reset code is:\n\n    {code}\n\n"
        f"It expires in {_minutes(ttl_seconds)} minutes. If you did not ask to "
        f"reset your password, ignore this email — your password is unchanged.\n",
    )


def already_registered_email() -> tuple[str, str]:
    # Sent instead of a code when someone registers with an address that
    # already has an account. The HTTP response is identical either way, so
    # the form cannot be used to find out who has an account.
    return (
        f"Someone tried to create a {APP_NAME} account with your email",
        "An account already exists for this address, so no new one was "
        "created. If this was you, log in or use 'Forgot password'. If it was "
        "not, you can ignore this email.\n",
    )
