# The image a REACT build is verified in (Phase 27.7, ROADMAP_TO_LAUNCH.md).
#
# Separate from `aiautonomous-sandbox:1` on purpose (user decision,
# 2026-09-19): a browser is the largest thing this project would add to an
# image, and every other build — FastAPI, CLI, library, static page, Streamlit,
# Dash — must keep pulling the 425 MB default. Only a React build asks for
# this one, and `tools/sandbox.run(..., image=...)` selects it.
#
# It starts FROM the default image, so everything the harness already relies on
# (Node 20, Python 3.11, pytest, httpx, the unprivileged `node` user, /work)
# is inherited rather than re-declared, and the two images cannot drift.
#
# Chromium comes from Playwright: `npm ci && vite build` then a real page load,
# with console errors, failed module loads and failed requests reported through
# one API. The pip version pins the browser build, so the image is reproducible.
#
# SIZE, measured (27.7). The first cut was 3.58 GB for two reasons, both worth
# remembering: `playwright install` ran BEFORE PLAYWRIGHT_BROWSERS_PATH was
# set, so a second `install` downloaded the browser again into /opt while the
# first copy stayed in its layer (layers are additive: a later `rm` does not
# shrink them); and `chromium` ships a full browser where
# `chromium-headless-shell` is the headless-only build this check needs.
FROM aiautonomous-sandbox:1

USER root

# Set FIRST: it decides where the one download lands.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers

# One layer: install, download the browser and its system libraries, then drop
# every cache in the same layer so none of it is kept.
RUN pip3 install --no-cache-dir --break-system-packages "playwright==1.55.0" \
 && python3 -m playwright install --with-deps chromium-headless-shell \
 && chmod -R a+rX /opt/pw-browsers \
 && rm -rf /var/lib/apt/lists/* /root/.cache /tmp/*

# The React scaffold's dependencies, installed ONCE into the image (27.8).
#
# A container runs with no network, so `npm ci` inside a build could not reach
# the registry. These are the platform's own pinned manifests — the generated
# app never writes them — so the cache always matches what a build asks for.
# `spa_smoke` links this into the project's frontend/ and builds offline.
# The two files are copies of templates/react_vite/; test_phase27 §Y fails if
# they drift.
COPY package.json package-lock.json /opt/scaffold/
RUN cd /opt/scaffold \
 && npm ci --no-audit --no-fund \
 && chmod -R a+rX /opt/scaffold \
 && npm cache clean --force

USER node
WORKDIR /work
