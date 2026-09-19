"""
tools/platform_client.py — how the operator's scripts talk to the API
====================================================================

Phase 28 put every build route behind a login. `run_live_matrix.py` and
`tools/assert_row.py` call the API directly, so they log in first, as an admin
(the matrix needs `/admin/health` for the quota floors, and must be able to
read any build).

Credentials come from the environment — `.env` is loaded — never from a
command-line argument:

    MATRIX_EMAIL=you@example.com
    MATRIX_PASSWORD=...

Create that account once with:

    venv/Scripts/python.exe -m api_platform.manage create-admin --email you@example.com

Access tokens live 15 minutes and a row takes longer, so a 401 triggers one
fresh login and a retry.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

BASE = os.getenv("PLATFORM_BASE_URL", "http://localhost:8000")

_state: dict[str, str | None] = {"access": None, "prefix": "MATRIX"}


def use_account(prefix: str) -> None:
    """
    Log in as `{prefix}_EMAIL` / `{prefix}_PASSWORD` instead of the admin.

    A refine spends the key of the account that ASKS for it, and the child is
    owned by that account. Driving a member's build as the admin would bill the
    operator's key pool and give the admin the new version, which is not the
    experiment. `live_refine.py --as REFINE` uses this.
    """
    _state["prefix"] = prefix.upper()
    _state["access"] = None


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass


class LoginRequired(RuntimeError):
    """The script has no usable credentials; the message says how to fix it."""


def login() -> str:
    _load_env()
    prefix = _state.get("prefix") or "MATRIX"
    email = os.getenv(f"{prefix}_EMAIL", "").strip()
    password = os.getenv(f"{prefix}_PASSWORD", "")
    if not email or not password:
        if prefix != "MATRIX":
            raise LoginRequired(
                f"Set {prefix}_EMAIL and {prefix}_PASSWORD in .env to the "
                "account this script should act as.")
        raise LoginRequired(
            "The API needs a login since Phase 28. Set MATRIX_EMAIL and "
            "MATRIX_PASSWORD in .env to an admin account, created with:\n"
            "    venv/Scripts/python.exe -m api_platform.manage create-admin "
            "--email you@example.com"
        )
    req = urllib.request.Request(
        f"{BASE}/auth/login",
        data=json.dumps({"email": email, "password": password}).encode(),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            token = json.loads(r.read().decode())["access_token"]
    except urllib.error.HTTPError as e:
        raise LoginRequired(
            f"Login as {email} failed ({e.code}: {e.read().decode(errors='replace')[:200]})"
        ) from None
    _state["access"] = token
    return token


def _headers(extra: dict | None = None) -> dict:
    if not _state["access"]:
        login()
    h = {"Authorization": f"Bearer {_state['access']}"}
    h.update(extra or {})
    return h


def request(method: str, path: str, body: dict | None = None, *,
            timeout: int = 60, accept: str = "application/json"):
    """
    One authenticated call; returns the open response's bytes and metadata as
    (status, headers, body_bytes). Re-logs-in once on a 401.
    """
    data = json.dumps(body).encode() if body is not None else None
    for attempt in (1, 2):
        headers = _headers({"Accept": accept})
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"{BASE}{path}", data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            if e.code == 401 and attempt == 1:
                _state["access"] = None      # expired: log in again, retry once
                continue
            raise
    raise RuntimeError("unreachable")


def get_json(path: str, timeout: int = 30):
    return json.loads(request("GET", path, timeout=timeout)[2].decode())


def post_json(path: str, body: dict, timeout: int = 60):
    return json.loads(request("POST", path, body, timeout=timeout)[2].decode())
