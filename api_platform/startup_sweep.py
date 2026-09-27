"""
Builds left mid-flight by a crash (Phase 34).

A build's status lives in the database and its work lives in a worker thread.
When the process dies — a crash, an OOM kill, a `docker compose down` in the
middle of a build — the thread goes and the row stays, saying `running` or
`queued` forever. Nothing ever moves it: the runner only updates rows it is
working on, and after a restart it is working on nothing.

What it costs, precisely — because the obvious guess is wrong. Phase 33's
one-build-per-account limit does NOT read these rows: `JobRunner._admit`
counts `self._inflight`, an in-memory dict that is empty in a fresh process
(`runner.py:654`). A crashed build does not lock its owner out.

What it does instead is lie to everyone who reads a status. The owner's
progress page says `running` and advances no further, ever. `/jobs/{id}/status`
agrees with it. The dashboard and `/stats` count the build as active. The row
is never downloadable, never resumable, and nothing will ever move it.

This is not hypothetical: on the machine this was written on, **five builds
had been sitting at `running` since May, June and August 2026** — up to four
months — because each had outlived the process that was building it.

So the first thing a fresh process does is settle them: every non-terminal row
becomes `failed`, with a reason that says the server restarted rather than
implying the build itself was faulty. It runs before the worker pool starts,
so there is no race with a real build.

`--no-reload` matters here. Under reload there are two processes and the
second one's sweep would fail the first one's live builds.
"""

from __future__ import annotations

import logging

from api_platform.database import get_connection

logger = logging.getLogger(__name__)

#: What a build that was interrupted is told. It names the cause, because
#: "failed" on its own reads as "your idea could not be built" and this is not
#: that — the code, if any was written, is still on disk.
SWEEP_REASON = (
    "The server restarted while this build was running, so it was stopped "
    "before it finished. Nothing is wrong with the request — start it again."
)

#: Rows that describe work still in flight. Anything outside
#: `runner.TERMINAL_STATUSES` is here by definition; they are listed rather
#: than derived so that a new status has to be considered deliberately.
UNFINISHED = ("queued", "running")


def sweep_interrupted_builds() -> int:
    """Settle every build the previous process left unfinished.

    Returns how many rows were changed. Never raises: a database that cannot
    be swept must not stop the server from starting, because a server that
    will not start cannot be used to fix anything.
    """
    try:
        with get_connection() as conn:
            placeholders = ", ".join("?" for _ in UNFINISHED)
            rows = conn.execute(
                f"SELECT build_id FROM projects WHERE status IN ({placeholders})",
                UNFINISHED,
            ).fetchall()
            if not rows:
                return 0

            conn.execute(
                f"""UPDATE projects
                       SET status = 'failed',
                           completion_reason = ?
                     WHERE status IN ({placeholders})""",
                (SWEEP_REASON, *UNFINISHED),
            )
            conn.commit()
    except Exception as e:
        logger.warning(f"⚠️  Could not sweep interrupted builds: {e}")
        return 0

    ids = [r["build_id"] if not isinstance(r, tuple) else r[0] for r in rows]

    # An interrupted build never reached the line that records its folder, so
    # its files and sandbox volume were invisible to retention and to delete.
    # Record the folder now (found by the build-id suffix) and measure it.
    try:
        from api_platform.database import get_project, update_project
        from api_platform.retention import directory_bytes, find_build_dir
        for bid in ids:
            row = get_project(bid) or {}
            if row.get("output_path"):
                continue
            found = find_build_dir(bid)
            if found:
                update_project(bid, output_path=found,
                               disk_bytes=directory_bytes(found))
    except Exception as e:
        logger.warning(f"⚠️  Could not record interrupted builds' folders: {e}")

    logger.info(
        f"🧹 {len(ids)} build(s) left running by the previous process marked "
        f"failed: {', '.join(str(i)[:8] for i in ids[:5])}"
        + (" …" if len(ids) > 5 else "")
    )
    return len(ids)
