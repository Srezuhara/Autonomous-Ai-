# Deploying the web app to Vercel

This is the manual part of a deploy: what you click and type, in order. The
reasoning behind the topology is in [OPERATIONS.md](OPERATIONS.md).

## What goes where

The web app (the React SPA in `frontend/`) runs on **Vercel**. The API can't
run there: every build is executed in a Docker sandbox, and the API keeps a
SQLite database and a directory of builds on disk. Vercel functions have no
Docker daemon and no persistent disk. So the API runs on **one Docker host**
behind Caddy, and Vercel forwards API calls to it.

```
browser ──► your-app.vercel.app ──(rewrites /auth /projects /jobs ...)──► api.example.com (Caddy ► API ► Docker)
        └──────────── progress WebSocket, direct ─────────────────────────►┘
```

**Deploy the API first.** The Vercel build refuses to finish until it knows
the API's hostname.

---

## Part 1: the API host (once)

You need an x86 Linux machine with Docker, at least 2 GB RAM and 4 GB of free
disk, plus a DNS name pointing at it (for example `api.example.com`). The
host options are compared in OPERATIONS.md §5.

```bash
git clone <this repo> && cd <repo>

export DOCKER_GID=$(getent group docker | cut -d: -f3)
export API_HOSTNAME=api.example.com
export HOST_OUTPUT_DIR=/srv/aiautonomous/generated_projects
mkdir -p "$HOST_OUTPUT_DIR"

docker build -t aiautonomous-sandbox:1     docker/sandbox
docker build -t aiautonomous-sandbox-web:1 docker/sandbox-web

cp .env.example .env
```

Edit `.env`. These are the values that must change:

| Key | Set it to |
|---|---|
| `AUTH_SECRET_KEY` | a long random string: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `KEY_ENCRYPTION_SECRET` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` |
| `TURNSTILE_SECRET_KEY` | from Cloudflare Turnstile. **Required**: with `ENV=production` the server refuses to start without it |
| `EMAIL_BACKEND` + its keys | `smtp` or `gmail_oauth` (see [EMAIL_SETUP.md](EMAIL_SETUP.md)). `console` only writes the sign-up codes to the log |
| `CORS_ORIGINS` | your Vercel origin, e.g. `https://your-app.vercel.app` |
| `RETENTION_ENABLED` | leave `1` in production |

Leave `FORWARDED_ALLOW_IPS` **empty**. Compose supplies Caddy's network. Any
value you put there replaces it, and a wrong one merges every visitor into a
single rate-limit bucket.

```bash
docker compose up -d --build
curl -fsS https://$API_HOSTNAME/health      # {"status":"healthy",...}
```

Caddy gets the TLS certificate on first request, so allow a few seconds and
check that ports 80 and 443 are open.

---

## Part 2: point the repo at the API (once, committed)

`vercel.json` ships with the placeholder `API_HOSTNAME`. Fill it in from the
repo root and commit it:

```bash
node frontend/scripts/check-vercel-config.mjs --set-host api.example.com
git commit -am "deploy: point the Vercel rewrites at api.example.com" && git push
```

---

## Part 3: the Vercel project

1. **Add New → Project**, then import this Git repository.
2. **Root Directory**: leave it as the **repository root**. `vercel.json`
   lives there. Setting the root to `frontend/` skips it, and every API call
   then returns the SPA's `index.html`.
3. **Framework Preset**: *Other*. Leave the build command, output directory
   and install command **unset**, because `vercel.json` provides all three.
4. **Settings → General → Node.js Version**: **22.x**. Vite needs
   ≥ 20.19 / 22.12.
5. **Settings → Environment Variables** (Production, and Preview if you use it):

   | Name | Value |
   |---|---|
   | `VITE_WS_URL` | `https://api.example.com`, the same host as in Part 2. **Required.** |
   | `VITE_TURNSTILE_SITE_KEY` | the Turnstile *site* key (the pair of `TURNSTILE_SECRET_KEY`) |
   | `VITE_API_URL` | **do not set.** |

   These are read at **build** time. Redeploy after changing one.
6. **Deploy.**

### The build checks itself

The first step of the Vercel build is `frontend/scripts/check-vercel-config.mjs`.
It **fails the deploy** with a message naming the fix when any of these is
true:

* `vercel.json` still says `API_HOSTNAME` (Part 2 wasn't done);
* `VITE_WS_URL` is missing or not an absolute URL;
* `VITE_WS_URL` and the rewrites point at different hosts;
* `VITE_API_URL` is set, which would make the API cross-origin and break the
  `SameSite=strict` sign-in cookie.

Each of these would otherwise deploy "successfully" and fail in the browser.
Locally the same script reports and does not fail, so `npm run build` on a
laptop is unaffected.

---

## Part 4: check it end to end

1. Open `https://your-app.vercel.app/health`. It should return JSON, not the
   app's HTML. HTML means the rewrites aren't in effect (see step 2 above).
2. Register an account. The code arrives by email; with `EMAIL_BACKEND=console`
   it's in `docker compose logs api`.
3. Save a Groq key under **Account**. Builds spend the user's own key.
4. Start a small build. The progress steps should move within seconds. If
   the progress page shows nothing while `docker compose logs api` shows the
   build running, the socket can't reach the API: check `VITE_WS_URL` and
   redeploy.
5. When it finishes, download the ZIP.

Before inviting anyone, also set up an uptime monitor on
`https://api.example.com/health`, the nightly backup (OPERATIONS.md §3), and
a restore rehearsal.

---

## Updating

* **Web app**: push to the branch Vercel deploys. Nothing else is needed.
* **API**: on the host, `git pull && docker compose up -d --build`, then
  `curl -fsS https://$API_HOSTNAME/health`.
* **A new API host**: repeat Part 2 with the new name, update `VITE_WS_URL`
  in Vercel, and redeploy.
