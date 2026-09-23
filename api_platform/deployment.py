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


def forwarded_allow_ips() -> str:
    """Which proxies uvicorn may believe about the client's real address.

    Behind Caddy this is the proxy's address, not "*": trusting any peer means
    trusting any client's own `X-Forwarded-For`, and the rate limiter keys on
    what this resolves to, so a forged header would hand one caller unlimited
    budgets. The default is the loopback address a compose-networked proxy
    reaches the API on.
    """
    return os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1").strip() or "127.0.0.1"
