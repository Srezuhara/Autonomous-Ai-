"""
api_platform/ratelimit.py — per-IP rate limits (Phase 32)
========================================================

Only on what strangers can reach: the public gallery GETs, remix and report.
Phase 33 extends it to everything else.

**The key is the client IP as the ASGI server sees it.** Behind a reverse proxy
that is the PROXY's address, so every visitor shares one bucket. Phase 34 fixes
that with proxy-headers handling; until then this is correct only for a server
that faces the internet directly (see docs/PLAN_31F_32_27.md §32.3).

Limits are read from the environment at REQUEST time, not import time, so a
test can lower one without re-importing the app.
"""

from __future__ import annotations

import os

from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

limiter = Limiter(key_func=get_remote_address, default_limits=[])


def browse_limit() -> str:
    return os.getenv("GALLERY_RATE_BROWSE", "120/minute")


def remix_limit() -> str:
    return os.getenv("GALLERY_RATE_REMIX", "10/hour")


def report_limit() -> str:
    return os.getenv("GALLERY_RATE_REPORT", "10/hour")


def preflight_limit() -> str:
    """Phase 27.2: the pre-build label is free to compute, but not unmetered."""
    return os.getenv("PREFLIGHT_RATE", "30/minute")


def rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """
    429 with `Retry-After`. The header is the whole window, not the time left
    in it — slowapi's moving-window state is not exposed cheaply, and telling a
    client to wait slightly too long is the safe error.
    """
    try:
        retry_after = int(exc.limit.limit.get_expiry())
    except Exception:
        retry_after = 60
    return JSONResponse(
        status_code=429,
        content={"detail": "rate_limited", "retry_after": retry_after},
        headers={"Retry-After": str(retry_after)},
    )
