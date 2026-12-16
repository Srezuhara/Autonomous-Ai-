# The API only. The SPA is built and served by Vercel (Phase 34).
#
# Two things about this image are load-bearing and easy to get wrong:
#
#  1. **It needs the `docker` CLI, not the daemon.** `tools/sandbox.py` shells
#     out to `docker` to run every piece of generated code. The container
#     drives the HOST's daemon through the mounted socket, so the binary is
#     required and a daemon inside the container is not.
#
#  2. **`OUTPUT_DIR` must be the same absolute path on the host and in here.**
#     The sandbox bind-mounts a build's directory into its own container, and
#     that mount is resolved by the HOST daemon against the HOST filesystem.
#     A path that exists only inside this container resolves to nothing, or
#     worse to an empty directory, and every build silently verifies nothing.
#     `docker-compose.yml` mounts it at this same path on both sides.

# ── Builder: wheels only, so the runtime image carries no toolchain ──────────
FROM python:3.11-slim-bookworm AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# chromadb pulls in packages that still build from source on slim.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential gcc g++ \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --upgrade pip \
 && /opt/venv/bin/pip install -r requirements.txt

# ── Runtime ──────────────────────────────────────────────────────────────────
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH"

# The docker CLI, to drive the host's daemon through the mounted socket.
# `docker.io` in bookworm ships the client; the daemon it also installs is
# never started, because this container has no init and no privileges.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      docker.io ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
COPY . /app

# Not root, but in the docker group, because the socket is root:docker on the
# host. The GID is passed at build time — it differs between hosts, and
# guessing it is how "permission denied on /var/run/docker.sock" happens on
# the first deploy rather than in testing.
#
# uid 1000, the same as the sandbox images' `node` user. Every build folder
# this process writes is bind-mounted into a sandbox that must write in it
# too (__pycache__, pytest's cache, the app's own data files, node_modules),
# and the API must later replace and delete what the sandbox wrote. With the
# API on 10001 and folders at 755, the sandbox could read but not write, every
# debugger check failed on "Permission denied: __pycache__", and the debugger
# "fixed" code that was not broken (first live build on Linux, 2026-12-14).
# Docker Desktop on Windows ignores ownership on bind mounts, so no local run
# could show it.
#
# /app stays owned by root (security review 2026-12-15, F1/F2): the API's own
# code must not be writable by the user that runs it, so a write primitive
# (a path traversal, a write through a planted link) cannot plant code that
# runs on the next restart. Nothing writes there at runtime: the database,
# ledger, project memory and builds live under OUTPUT_DIR, secrets come from
# the environment in production, and PYTHONDONTWRITEBYTECODE is set.
ARG DOCKER_GID=999
RUN groupadd -g "${DOCKER_GID}" dockerhost 2>/dev/null || true \
 && useradd -m -u 1000 -G dockerhost app \
 && mkdir -p /srv/aiautonomous/generated_projects \
 && chown -R app:app /srv/aiautonomous \
 && chown -R root:root /app \
 && chmod -R go-w /app

USER app

EXPOSE 8000

# `--proxy-headers` and the trusted-proxy list come from start_server.py,
# which reads FORWARDED_ALLOW_IPS. Behind Caddy that is the proxy's address
# and never "*": the rate limiter keys on what uvicorn resolves the client
# to, so believing any peer would hand one caller unlimited budgets.
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8000/health || exit 1

CMD ["python", "start_server.py", "--no-reload", "--host", "0.0.0.0", "--port", "8000"]
