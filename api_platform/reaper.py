"""
api_platform/reaper.py — sandbox containers and volumes nothing owns any more.

Every sandbox container is started with a timeout and killed when its call
fails, times out or is interrupted (`tools/sandbox.py`). What survives that is
a container whose OWNER died: the API process crashed, was OOM-killed, or was
restarted by compose mid-probe. Nothing else will ever stop it, and it keeps
its CPU, memory and, for an install, the network.

Rules that are safe whoever owns the resource (a test run, a mutation child,
a second server on the same daemon):

  * **A container** labelled `aiautonomous.sandbox=1` that has been running
    longer than the longest timeout any sandbox call uses, plus a margin, is
    an orphan. No live caller can own it: its caller would have killed it.
  * **A volume** labelled `aiautonomous.env=1` whose build folder is gone from
    OUTPUT_DIR and which is older than an hour is an orphan, when its label
    names a BUILD (`<app>_<8 hex>`) or a probe clone. Anything else, such as a
    test fixture's name, is left alone: a rule is not trusted before it is
    measured.

It runs once at boot and then every `REAPER_INTERVAL_SECONDS` (10 minutes).
Every docker failure is a log line, never an exception: the reaper must not be
the thing that stops a server from starting.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

CONTAINER_LABEL = "aiautonomous.sandbox=1"
VOLUME_LABEL = "aiautonomous.env=1"

#: Folder names that belong to a build or to one of the harness's clones.
_BUILD_NAME = re.compile(r"^(?:.+_[0-9a-f]{8}|_(?:refine|corpus|repair)_probe_.+)$")


def max_container_seconds() -> int:
    """Older than this, a sandbox container cannot belong to a live call."""
    try:
        env_timeout = int(os.getenv("SANDBOX_ENV_TIMEOUT", "1200"))
    except ValueError:
        env_timeout = 1200
    default = max(env_timeout, 1800) + 600
    try:
        return max(600, int(os.getenv("SANDBOX_REAP_AFTER_SECONDS", str(default))))
    except ValueError:
        return default


def volume_min_age_seconds() -> int:
    try:
        return max(600, int(os.getenv("SANDBOX_VOLUME_REAP_AFTER_SECONDS", "3600")))
    except ValueError:
        return 3600


def interval_seconds() -> int:
    try:
        return max(60, int(os.getenv("REAPER_INTERVAL_SECONDS", "600")))
    except ValueError:
        return 600


def _docker(args: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
    # Through the sandbox module, the one place allowed to spawn processes
    # (test_phase25 pins that).
    from tools import sandbox
    return sandbox._docker(args, timeout=timeout)


def _parse_time(value: str) -> datetime | None:
    """Docker's RFC 3339 times, with nanoseconds, to an aware datetime."""
    value = (value or "").strip()
    if not value or value.startswith("0001-"):
        return None
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})?$", value)
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7]
    tz = m.group(3) or "Z"
    tz = "+00:00" if tz == "Z" else tz
    try:
        return datetime.fromisoformat(f"{m.group(1)}{frac}{tz}")
    except ValueError:
        return None


def _age_seconds(value: str, now: datetime) -> float | None:
    t = _parse_time(value)
    return None if t is None else (now - t).total_seconds()


def stale_containers(now: datetime | None = None) -> list[tuple[str, float]]:
    """`[(name, age_seconds)]` of labelled containers past the limit."""
    now = now or datetime.now(timezone.utc)
    ps = _docker(["ps", "-q", "--filter", f"label={CONTAINER_LABEL}"])
    ids = ps.stdout.split() if ps.returncode == 0 else []
    if not ids:
        return []
    info = _docker(["inspect", "-f", "{{.Name}} {{.State.StartedAt}}", *ids])
    stale = []
    limit = max_container_seconds()
    for line in info.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        age = _age_seconds(parts[1], now)
        if age is not None and age > limit:
            stale.append((parts[0].lstrip("/"), age))
    return stale


def orphan_volumes(output_dir: str | os.PathLike, now: datetime | None = None
                   ) -> list[tuple[str, str]]:
    """`[(volume, project folder)]` whose build folder is gone."""
    now = now or datetime.now(timezone.utc)
    out = Path(output_dir)
    ls = _docker(["volume", "ls", "-q", "--filter", f"label={VOLUME_LABEL}"])
    names = ls.stdout.split() if ls.returncode == 0 else []
    if not names:
        return []
    info = _docker(["volume", "inspect", "-f",
                    '{{.Name}} {{.CreatedAt}} {{index .Labels "aiautonomous.project"}}',
                    *names])
    orphans = []
    min_age = volume_min_age_seconds()
    for line in info.stdout.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        name, created, project = parts
        # `docker volume inspect` prints CreatedAt as RFC 3339.
        age = _age_seconds(created, now)
        if age is None or age < min_age:
            continue
        if not _BUILD_NAME.match(project):
            continue
        if (out / project).exists():
            continue
        orphans.append((name, project))
    return orphans


def reap(output_dir: str | os.PathLike | None = None, dry_run: bool = False) -> dict:
    """One pass. Never raises."""
    result = {"containers": [], "volumes": [], "dry_run": dry_run, "error": None}
    try:
        from tools import sandbox
        if sandbox.backend() != "docker":
            result["error"] = "not the docker backend"
            return result
        if output_dir is None:
            import config
            output_dir = config.OUTPUT_DIR
        for name, age in stale_containers():
            result["containers"].append({"name": name, "age_seconds": int(age)})
            if not dry_run:
                _docker(["kill", name], timeout=30)
        for vol, project in orphan_volumes(output_dir):
            result["volumes"].append({"name": vol, "project": project})
            if not dry_run:
                _docker(["volume", "rm", "-f", vol], timeout=60)
    except Exception as e:                       # the reaper never stops a server
        result["error"] = str(e)
        logger.warning(f"🧹 Sandbox reaper: {e}")
        return result
    if result["containers"] or result["volumes"]:
        verb = "would reap" if dry_run else "reaped"
        logger.warning(f"🧹 Sandbox reaper {verb} {len(result['containers'])} "
                       f"orphaned container(s), {len(result['volumes'])} orphaned "
                       f"volume(s)")
    return result


_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    reap()
    while not _stop.wait(interval_seconds()):
        reap()


def start() -> bool:
    """Start the periodic reaper. Off with `REAPER_ENABLED=0`. Idempotent."""
    global _thread
    if os.getenv("REAPER_ENABLED", "1").strip().lower() in ("0", "false", "no"):
        return False
    if _thread and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="sandbox-reaper", daemon=True)
    _thread.start()
    return True


def stop(timeout: float = 5.0) -> None:
    global _thread
    _stop.set()
    if _thread and _thread.is_alive():
        _thread.join(timeout=timeout)
    _thread = None
