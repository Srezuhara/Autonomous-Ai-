"""
Phase 14: WebSocket real-time build progress streaming.

WS /ws/jobs/{build_id}
  - Streams progress events as JSON lines
  - Closes automatically when build completes or fails
  - Reconnect-safe: sends full history on connect
"""

import asyncio
import json
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from api_platform.database import get_project, get_build_progress
from api_platform.deps import can_see, user_from_access_token
from api_platform.runner import TERMINAL_STATUSES

# Phase 28: a browser cannot put an Authorization header on a WebSocket, so the
# access token travels as the second entry of the subprotocol list:
#     new WebSocket(url, ["bearer", accessToken])
# Not in the URL — query strings land in access logs; this header does not.
# The server echoes "bearer" as the chosen subprotocol, as the handshake needs.
WS_AUTH_PROTOCOL = "bearer"


def _ws_user(websocket: WebSocket) -> dict | None:
    raw = websocket.headers.get("sec-websocket-protocol", "")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) >= 2 and parts[0] == WS_AUTH_PROTOCOL:
        user = user_from_access_token(parts[1])
        if user and user.get("email_verified_at"):
            return user
    return None

router = APIRouter(tags=["websocket"])

# In-memory subscriber registry: build_id → list of (queue, loop)
# Populated by runner.py via notify_subscribers()
_subscribers: dict[str, list[tuple[asyncio.Queue, asyncio.AbstractEventLoop]]] = {}

POLL_INTERVAL = 0.5    # seconds between DB polls for progress
#: Close after N seconds without progress, but ONLY for a build no worker in
#: this process holds (orphaned by a restart, say). A live build's step can be
#: silent for minutes (a 3.5-minute step on 2026-12-12), and closing then sent
#: every first build's page to "Live stream unavailable".
MAX_SILENCE = 120
#: Backstop: no socket stays open longer than this, live build or not. The
#: page falls back to polling, so nothing is lost if a build outlives it.
MAX_SOCKET_SECONDS = 3 * 60 * 60


def _build_is_live(build_id: str) -> bool:
    """Whether this process's worker pool is running or queuing the build."""
    try:
        from api_platform.runner import job_runner
        return job_runner.is_active(build_id)
    except Exception:
        # Unknown is not live: the silence rule then applies as it always did.
        return False


def should_close(silence_seconds: float, open_seconds: float, is_live) -> bool:
    """
    Whether to end a live build's socket with "Build timeout".

    `is_live` is a zero-argument callable, asked only once the silence limit is
    reached, so a quiet socket costs one lock per poll at most.
    """
    if open_seconds >= MAX_SOCKET_SECONDS:
        return True
    return silence_seconds >= MAX_SILENCE and not is_live()


def notify_subscribers(build_id: str, event: dict):
    """
    Called by runner.py whenever a build step completes.
    Thread-safe: schedules coroutine from sync thread.
    """
    import asyncio as _asyncio
    queues = _subscribers.get(build_id, [])
    for q, loop in queues:
        def _put(queue=q, ev=event):
            try:
                queue.put_nowait(ev)
            except _asyncio.QueueFull:
                pass
        
        # Schedule the _put call on the event loop that owns the queue
        if loop and not loop.is_closed():
            loop.call_soon_threadsafe(_put)


@router.websocket("/ws/jobs/{build_id}")
async def websocket_progress(websocket: WebSocket, build_id: str):
    """
    Stream build progress events for a given build_id.

    Message format:
    {
      "type": "progress" | "status_change" | "complete" | "error" | "ping",
      "build_id": "...",
      "step": 3,
      "step_name": "backend_developer",
      "status": "done",
      "timestamp": "...",
      "data": {...}        # optional extra
    }
    """
    user = _ws_user(websocket)
    if user is None:
        # Refused at the handshake: nothing is sent, not even "not found".
        await websocket.close(code=4401)
        return
    await websocket.accept(subprotocol=WS_AUTH_PROTOCOL)

    # Missing and someone-else's look identical, as on every HTTP route.
    project = get_project(build_id)
    if not can_see(project, user):
        await websocket.send_json({
            "type": "error",
            "build_id": build_id,
            "message": f"Project {build_id} not found",
        })
        await websocket.close(code=4004)
        return

    # If already finished, send history and close
    if project["status"] in TERMINAL_STATUSES:
        await _send_full_history(websocket, build_id, project)
        await websocket.send_json({
            "type": "complete",
            "build_id": build_id,
            "status": project["status"],
            "duration_seconds": project.get("duration_seconds"),
        })
        await websocket.close()
        return

    # Register as subscriber
    queue: asyncio.Queue = asyncio.Queue(maxsize=100)
    loop = asyncio.get_running_loop()
    _subscribers.setdefault(build_id, []).append((queue, loop))

    # Send history so far immediately on connect
    await _send_full_history(websocket, build_id, project)

    silence_seconds = 0
    open_seconds = 0.0

    try:
        while True:
            # Drain any events from runner
            try:
                while True:
                    event = queue.get_nowait()
                    await websocket.send_json(event)
                    silence_seconds = 0
            except asyncio.QueueEmpty:
                pass

            # Poll DB for status change
            project = get_project(build_id)
            if not project:
                await websocket.send_json({"type": "error", "message": "Project disappeared"})
                break

            if project["status"] in TERMINAL_STATUSES:
                # Drain any final queued events
                try:
                    while True:
                        event = queue.get_nowait()
                        await websocket.send_json(event)
                except asyncio.QueueEmpty:
                    pass

                await websocket.send_json({
                    "type": "complete",
                    "build_id": build_id,
                    "status": project["status"],
                    "duration_seconds": project.get("duration_seconds"),
                    "review_score": project.get("review_score"),
                })
                break

            # Keepalive ping every 10s
            silence_seconds += POLL_INTERVAL
            open_seconds += POLL_INTERVAL
            if silence_seconds % 10 < POLL_INTERVAL:
                await websocket.send_json({"type": "ping", "build_id": build_id})

            if should_close(silence_seconds, open_seconds,
                            lambda: _build_is_live(build_id)):
                await websocket.send_json({"type": "error", "message": "Build timeout"})
                break

            await asyncio.sleep(POLL_INTERVAL)

    except WebSocketDisconnect:
        pass  # client disconnected normally
    finally:
        # Unregister subscriber
        subs = _subscribers.get(build_id, [])
        subs_to_keep = [s for s in subs if s[0] != queue]
        if subs_to_keep:
            _subscribers[build_id] = subs_to_keep
        else:
            _subscribers.pop(build_id, None)

    await websocket.close()


async def _send_full_history(websocket: WebSocket, build_id: str, project: dict):
    """Send all progress steps recorded so far."""
    await websocket.send_json({
        "type": "status_change",
        "build_id": build_id,
        "status": project["status"],
        "app_name": project.get("app_name"),
        "app_type": project.get("app_type"),
    })

    steps = get_build_progress(build_id)
    for step in steps:
        await websocket.send_json({
            "type": "progress",
            "build_id": build_id,
            "step": step["step"],
            "step_name": step["step_name"],
            "status": step["status"],
            "timestamp": step["timestamp"],
            # The stored JSON string; the page parses it. Without it a reloaded
            # build showed no step details at all ("6/6 passed", "12 files
            # planned"): the history carried none, and the REST poll that
            # would have filled them in is cancelled once the socket reports
            # the build finished.
            "data": step.get("data"),
        })
