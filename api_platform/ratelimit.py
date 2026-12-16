"""
api_platform/ratelimit.py — who a limit counts, and what the limits are
======================================================================

Phase 32 limited only what strangers could reach (the public gallery GETs,
remix and report), keyed by the peer address the ASGI server saw. Phase 33
extends it to everything expensive and fixes the key.

**Two things decide a bucket.**

*Signed-in callers are counted per account* (`user_or_ip`). Keying an
authenticated route by IP is wrong in both directions: a household or a campus
behind one address shares a stranger's budget, and one account with a handful of
addresses gets a multiple of its own. The account id comes from the bearer
token's signature alone — no database read — so the key costs nothing and does
not depend on the order dependencies happen to run in. An unauthenticated call
still falls back to the address.

*The address comes from a trusted proxy or not at all* (`client_ip`). Behind a
reverse proxy the peer is the PROXY, so every visitor shares one bucket — the
hole this module carried a note about since Phase 32. `X-Forwarded-For` is the
fix, but it is a request header: a client that is talking to the app directly
can put anything in it and mint a fresh bucket per request. So it is read **only
when the immediate peer is a configured trusted proxy** (`FORWARDED_ALLOW_IPS`),
and then only the entry that proxy itself appended
(`FORWARDED_TRUSTED_HOPS`, counted from the right — the entries to its left are
whatever the client sent). With nothing configured the peer is used, which is
correct for a server facing the internet directly.

*Behind TWO proxies the address is the visitor's, as the first one saw it*
(`visitor_ip`, security review 2026-12-15, F6). The site is Vercel, which
rewrites API paths to Caddy, which proxies to this app: the peer Caddy sees,
and so the address above, is a Vercel edge server shared by everyone it
serves. One script could spend that edge's whole login or register budget.
Vercel tells the origin who the visitor was in a request header; naming that
header in `FORWARDED_CLIENT_HEADER` (`x-vercel-forwarded-for`) keys every
address-based limit on it. That header is only a claim — a client can dial the
origin directly and write anything there — so every route keyed this way also
carries a second ceiling, `FORWARDED_HOP_MULTIPLIER` times larger, on the
address that actually connected (`hop_key`). A forger gets one roomy bucket per
real address, never a fresh one per request. Unset, nothing changes.

Limits are read from the environment at REQUEST time, not import time, so a
test can lower one without re-importing the app.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re

from fastapi import Request
from fastapi.responses import JSONResponse
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from api_platform.security import InvalidToken, decode_token


# ── The key ───────────────────────────────────────────────────────────────────

def _trusted_proxies() -> set[str]:
    """
    Peers whose `X-Forwarded-For` may be believed. `*` trusts any peer, which is
    safe only when the app cannot be reached except through the proxy.
    """
    raw = os.getenv("FORWARDED_ALLOW_IPS", "").strip()
    return {p.strip() for p in raw.split(",") if p.strip()}


def _trusted_hops() -> int:
    """How many proxies of our own are in front. Almost always one."""
    try:
        return max(1, int(os.getenv("FORWARDED_TRUSTED_HOPS", "1")))
    except ValueError:
        return 1


def client_ip(request: Request) -> str:
    """
    The caller's address: forwarded when a trusted proxy forwarded it, else the
    peer. Never a client-supplied header on a direct connection.
    """
    peer = get_remote_address(request)
    trusted = _trusted_proxies()
    if not trusted or not (peer in trusted or "*" in trusted):
        return peer
    forwarded = request.headers.get("x-forwarded-for", "")
    parts = [p.strip() for p in forwarded.split(",") if p.strip()]
    if not parts:
        return peer
    # Each hop appends the address it received from, so the rightmost entries
    # are the ones our own proxies wrote. Anything further left is the client's
    # own claim and is not evidence of anything.
    index = max(0, len(parts) - _trusted_hops())
    return parts[index]


logger = logging.getLogger(__name__)
_announced_forwarded = False


def _client_header() -> str:
    return os.getenv("FORWARDED_CLIENT_HEADER", "").strip().lower()


def visitor_ip(request: Request) -> str:
    """
    The visitor's address as the front proxy (Vercel) reported it, when
    `FORWARDED_CLIENT_HEADER` names the header it uses and the value is a
    real address; otherwise exactly `client_ip`.
    """
    global _announced_forwarded
    hop = client_ip(request)
    name = _client_header()
    if not name:
        return hop
    first = request.headers.get(name, "").split(",")[0].strip()
    try:
        ipaddress.ip_address(first)
    except ValueError:
        return hop
    if not _announced_forwarded:
        # Once per process, so an operator can see the setting took effect.
        _announced_forwarded = True
        logger.info(f"rate limits: keying visitors on the {name} header")
    return first


def hop_key(request: Request) -> str:
    """The address that connected, for the outer ceiling (`per_visitor`)."""
    return f"hop:{client_ip(request)}"


def _scaled(limit: str) -> str:
    """`30/hour` -> `600/hour` at the default multiplier of 20."""
    try:
        factor = max(1, int(os.getenv("FORWARDED_HOP_MULTIPLIER", "20")))
    except ValueError:
        factor = 20
    return re.sub(r"(\d+)(\s*)(/|per\b)",
                  lambda m: f"{int(m.group(1)) * factor}{m.group(2)}{m.group(3)}", limit)


def _user_id_from_bearer(request: Request) -> str | None:
    """
    The account id an `Authorization: Bearer` access token proves, or None.

    Signature-only: an expired, forged or wrong-kind token is simply not an
    account, and the request falls back to its address. The route's own
    dependencies decide whether the call is allowed at all; this only decides
    which bucket it is counted in.
    """
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    try:
        return decode_token(token.strip(), "access").get("sub") or None
    except InvalidToken:
        return None
    except Exception:
        return None


def user_or_ip(request: Request) -> str:
    """The account when the caller proved one, otherwise the address."""
    user_id = _user_id_from_bearer(request)
    return f"user:{user_id}" if user_id else f"ip:{visitor_ip(request)}"


limiter = Limiter(key_func=visitor_ip, default_limits=[])


def per_visitor(limit_fn):
    """
    `@limiter.limit(limit_fn)` per visitor, plus the same limit times
    `FORWARDED_HOP_MULTIPLIER` per connecting address (see the module notes).
    The decorator every address-keyed route uses.
    """
    def decorate(fn):
        fn = limiter.limit(lambda: _scaled(limit_fn()), key_func=hop_key)(fn)
        return limiter.limit(limit_fn)(fn)
    return decorate


# ── The limits ────────────────────────────────────────────────────────────────

def browse_limit() -> str:
    return os.getenv("GALLERY_RATE_BROWSE", "120/minute")


# `remix_limit` (GALLERY_RATE_REMIX) is gone: Phase 33 counts a remix in the
# shared per-account budget below, which is both tighter and the right key. The
# route needs a verified account with a working key, so an IP limit in front of
# it never met an anonymous caller anyway.

def report_limit() -> str:
    return os.getenv("GALLERY_RATE_REPORT", "10/hour")


def preflight_limit() -> str:
    """Phase 27.2: the pre-build label is free to compute, but not unmetered."""
    return os.getenv("PREFLIGHT_RATE", "30/minute")


def build_limit() -> str:
    """
    Phase 33: everything that queues work — build, refine, rebuild, remix —
    against one budget per account. A remix spends no tokens, but it still
    occupies a worker and writes a project to disk, so it is counted here too.
    """
    return os.getenv("BUILD_RATE", "5/hour")


#: The decorator the four work-queueing routes share.
#:
#: `shared_limit`, not `limit`: slowapi scopes a plain limit to the endpoint it
#: decorates, so four routes carrying `5/hour` would be four budgets of five —
#: twenty builds an hour through the front door. One named scope makes it the
#: one budget it is written as. (Measured, not assumed: the first version of
#: this used `limit` and test_phase33's "a remix counts against the same budget"
#: came back 202.)
def queue_work_limit():
    return limiter.shared_limit(build_limit, scope="queue_work",
                                key_func=user_or_ip)


def register_limit() -> str:
    return os.getenv("AUTH_RATE_REGISTER", "5/hour")


def login_limit() -> str:
    """
    Generous on purpose: this is the floor under credential stuffing, not the
    defence against it (the password policy and hashing cost are), and a shared
    address is a normal thing for real people to be behind.
    """
    return os.getenv("AUTH_RATE_LOGIN", "30/hour")


def code_limit() -> str:
    """Resend, forgot-password and reset: each one can send an email."""
    return os.getenv("AUTH_RATE_CODE", "10/hour")


#: How many callers have been refused since this process started, by the path
#: they asked for (Phase 34). In-process and not persisted: it answers "is
#: something hammering us right now", which is the question an operator has
#: during an incident, and it resets on restart like every other counter here.
#: slowapi keeps no tally of its own, and this handler is the one place every
#: refusal passes through.
_REFUSALS: dict[str, int] = {}


def refusal_counts() -> dict[str, int]:
    """A copy, so a reader cannot mutate the tally it is reading."""
    return dict(_REFUSALS)


def rate_limit_exceeded(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """
    429 with `Retry-After`. The header is the whole window, not the time left
    in it — slowapi's moving-window state is not exposed cheaply, and telling a
    client to wait slightly too long is the safe error.
    """
    # The route's template, not the resolved path: `/projects/{build_id}`
    # rather than one key per build id, which would be an unbounded dict fed
    # by strangers.
    try:
        route = request.scope.get("route")
        key = getattr(route, "path", None) or request.url.path
    except Exception:
        key = "unknown"
    _REFUSALS[key] = _REFUSALS.get(key, 0) + 1

    try:
        retry_after = int(exc.limit.limit.get_expiry())
    except Exception:
        retry_after = 60
    return JSONResponse(
        status_code=429,
        content={"detail": "rate_limited", "retry_after": retry_after},
        headers={"Retry-After": str(retry_after)},
    )
