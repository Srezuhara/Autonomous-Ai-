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
  memory             — appends to `outbox`, for tests.

Named `mailer`, not `email`, so it can never shadow the standard library's
`email` package.
"""

from __future__ import annotations

import logging
import os
import smtplib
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
