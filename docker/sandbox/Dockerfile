# The image every piece of generated code runs in when SANDBOX_BACKEND=docker
# (Phase 25, ROADMAP_TO_LAUNCH.md). Built by tools/sandbox.py on first use:
#
#     docker build -t aiautonomous-sandbox:1 docker/sandbox
#
# Node 20 and Debian bookworm's Python 3.11 — the same minor version as the
# platform's own venv, so "works in the sandbox" and "works for the platform"
# are not two different claims.
#
# What is NOT in here matters as much as what is. The image carries only what
# the HARNESS needs (pytest to run a generated suite, httpx for FastAPI's
# TestClient in the runtime probe). Everything a generated project imports
# comes from that project's own requirements.txt, installed into a per-build
# environment — the same thing a person who downloads the ZIP will do. The
# platform's venv, which months of builds have pip-installed into, is exactly
# the contamination this replaces.
FROM node:20-bookworm-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      python3 python3-venv python3-pip ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && ln -s /usr/bin/python3 /usr/local/bin/python

# System site-packages; per-build venvs are created with --system-site-packages
# so they see these without every build reinstalling them.
RUN pip3 install --no-cache-dir --break-system-packages \
      "pytest>=8" "httpx>=0.27"

# Unprivileged. `node` (uid 1000) ships with the base image.
USER node
WORKDIR /work
