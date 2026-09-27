"""
Deployment-time configuration, read from the environment (Phase 34).

Everything here has a default that reproduces today's development behaviour
exactly, so importing this module changes nothing until an operator sets a
variable. That is deliberate: the deployment work must not alter how the
platform runs on the machine it was built on.

`ENV=production` is the switch the rest of the platform already uses —
`api_platform/turnstile.py` refuses to start without a Turnstile secret under
it — and this module reuses that spelling rather than inventing a second one.
"""

from __future__ import annotations

import os

#: The origins the browser is allowed to call the API from, when nothing is
#: configured. `127.0.0.1` is a different origin from `localhost` as far as the
#: browser is concerned and Vite hands out whichever the user typed, so both
#: are listed. In dev the Vite proxy makes requests same-origin anyway.
DEFAULT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
)


def is_production() -> bool:
    """True when this process is serving real users.

    Read from `ENV`, the variable `turnstile.py` already keys off, so an
    operator sets one thing rather than two that can disagree.
    """
    return os.getenv("ENV", "").strip().lower() == "production"


def cors_origins() -> list[str]:
    """The allowed browser origins.

    `CORS_ORIGINS` is a comma-separated list. It REPLACES the defaults rather
    than extending them: in production the localhost entries are exactly what
    must not be there, and an operator who lists their Vercel domain means
    that domain and not that domain plus three development ones.

    Unset — which is every developer machine and every existing test — gives
    back today's list unchanged.
    """
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if not raw:
        return list(DEFAULT_CORS_ORIGINS)
    return [origin.strip().rstrip("/") for origin in raw.split(",")
            if origin.strip()]


def docs_urls() -> tuple[str | None, str | None]:
    """`(docs_url, redoc_url)` for the FastAPI constructor.

    Off in production. The schema browser lists every route, its parameters
    and its models to anyone who asks, which is a map of the attack surface
    and of no use to the people this platform is for.
    """
    if is_production():
        return None, None
    return "/docs", "/redoc"


class UnsafeProductionConfig(RuntimeError):
    """`ENV=production` with a setting that would serve real users unsafely."""


def _truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def production_problems() -> list[str]:
    """Every setting that is fine on a laptop and unsafe on a public host.

    Each of these used to be a quiet default under `ENV=production`, and each
    one fails OPEN: the server starts, works, and is unsafe. They are checked
    together so an operator fixes the whole list in one pass rather than one
    refusal per restart. Empty outside production.
    """
    if not is_production():
        return []
    problems: list[str] = []

    # Generated code runs on the HOST under the local backend, as the API's
    # user, next to platform.db and the key-encryption secret. The module
    # docstring of tools/sandbox.py promised this refusal since Phase 34; only
    # a warning existed.
    backend = os.getenv("SANDBOX_BACKEND", "docker").strip().lower() or "docker"
    if backend != "docker":
        problems.append(f"SANDBOX_BACKEND={backend!r}: generated code would run "
                        "on the host. Production requires the docker backend.")

    # Without it the refresh cookie is sent over plain HTTP.
    if not _truthy("COOKIE_SECURE"):
        problems.append("COOKIE_SECURE is not 1: the refresh cookie would be "
                        "sent without the Secure flag.")

    # Without it a secret is generated into `.secrets/` inside the container,
    # lost on every redeploy (logging everyone out) and, before the
    # `.dockerignore` allowlist, baked in from the developer's machine.
    for name in ("AUTH_SECRET_KEY", "KEY_ENCRYPTION_SECRET"):
        if not os.getenv(name, "").strip():
            problems.append(f"{name} is not set: a file-based secret would be "
                            "generated inside the container.")

    # The console backend writes every sign-in and password-reset code to
    # the server log, where anyone who reads the log can use them.
    email = os.getenv("EMAIL_BACKEND", "console").strip().lower() or "console"
    if email == "console":
        problems.append("EMAIL_BACKEND is 'console': verification and reset "
                        "codes would be written to the log, not emailed.")

    # Unset gives the localhost development origins.
    raw = os.getenv("CORS_ORIGINS", "").strip()
    if not raw:
        problems.append("CORS_ORIGINS is not set: the API would allow the "
                        "localhost development origins and not the real site.")
    elif any(h in raw for h in ("localhost", "127.0.0.1")):
        problems.append("CORS_ORIGINS names localhost: remove the development "
                        "origins in production.")
    return problems


def check_production() -> None:
    """Refuse to start a production server with an unsafe configuration."""
    problems = production_problems()
    if problems:
        raise UnsafeProductionConfig(
            "ENV=production, and this configuration is unsafe for real users:\n  - "
            + "\n  - ".join(problems))


def forwarded_allow_ips() -> str:
    """Which proxies uvicorn may believe about the client's real address.

    Behind Caddy this is the proxy's address, not "*": trusting any peer means
    trusting any client's own `X-Forwarded-For`, and the rate limiter keys on
    what this resolves to, so a forged header would hand one caller unlimited
    budgets. The default is the loopback address a compose-networked proxy
    reaches the API on.
    """
    return os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1").strip() or "127.0.0.1"
