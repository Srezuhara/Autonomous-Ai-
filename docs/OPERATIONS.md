# Operations

Deploying and running the platform. Written for whoever is holding the pager,
which for now is the person who built it.

The topology is the SPA on Vercel and the API on one Docker host. There is one
of everything: one API process, one SQLite database, one host. That is a
deliberate choice for an invite-only launch and the thing to revisit first if
it outgrows it.

---

## 1. What runs where

| | Where | Notes |
|---|---|---|
| SPA | Vercel | Built from `frontend/`, served on `*.vercel.app` |
| API | Docker host, behind Caddy | `docker-compose.yml` |
| Database | `platform.db`, inside `OUTPUT_DIR` | SQLite, one file |
| Builds | `OUTPUT_DIR` on the host | 140 MB for 126 builds today |
| Sandbox | The host's Docker daemon | Driven by the API through the socket |

The browser only ever talks to Vercel. `vercel.json` rewrites the API-shaped
paths to the API origin, so everything is same-origin and the
`SameSite=strict; path=/auth` refresh cookie keeps working untouched.

**The one exception is the WebSocket.** A Vercel rewrite cannot carry an
upgrade, so the progress socket dials the API host directly — set
`VITE_WS_URL` in the Vercel project or builds will appear to hang with no
progress. It authenticates with a bearer token in `Sec-WebSocket-Protocol`,
never a cookie, so cross-origin is fine.

---

## 2. First deploy

On the host:

```bash
# 1. The two values compose refuses to start without.
export DOCKER_GID=$(getent group docker | cut -d: -f3)
export API_HOSTNAME=api.example.com
export HOST_OUTPUT_DIR=/srv/aiautonomous/generated_projects
export HOST_TMP_DIR=/srv/aiautonomous/tmp
mkdir -p "$HOST_OUTPUT_DIR" "$HOST_TMP_DIR"
# The API runs as uid 1000 (`app` in the Dockerfile), the same uid as the
# sandbox images' `node` user, so both can write a build folder. A root-owned
# directory is a server that starts and then cannot write a single build.
chown 1000:1000 "$HOST_OUTPUT_DIR" "$HOST_TMP_DIR"

# 2. The sandbox images, built on the HOST.
docker build -t aiautonomous-sandbox:1     docker/sandbox
docker build -t aiautonomous-sandbox-web:1 docker/sandbox-web

# 3. Configuration. Start from .env.example; every key is documented there.
cp .env.example .env && $EDITOR .env

# 4. Up.
docker compose up -d --build
curl -fsS https://$API_HOSTNAME/health
```

Then the Vercel project, step by step in **[DEPLOY_VERCEL.md](DEPLOY_VERCEL.md)**:
fill in the host with
`node frontend/scripts/check-vercel-config.mjs --set-host api.example.com`,
set `VITE_WS_URL=https://api.example.com`, and leave `VITE_API_URL` unset.
The rewrites are what make the API same-origin. The Vercel build runs that
script first and **refuses to deploy** while the placeholder, a missing
`VITE_WS_URL`, a host mismatch or a set `VITE_API_URL` would ship a site that
loads and then fails.

**Three things that are silent when wrong:**

1. **The sandbox images must be built on the host**, not inside the API image.
   The API drives the host's daemon, so they have to exist where that daemon
   can see them.
2. **`OUTPUT_DIR` and `TMPDIR` are mounted at the same absolute path on both
   sides.** The sandbox bind-mounts each build's directory, and the CLI and
   test probes' temp copies, into its own container, and the *host* daemon
   resolves those paths against the *host* filesystem. A container-only path
   resolves to nothing: builds verify an empty directory, and the CLI probe
   comes back `not_run` on every build.
3. **`FORWARDED_ALLOW_IPS` is never `*`.** The rate limits key on the address
   uvicorn resolves the client to, so trusting any peer means trusting any
   client's own `X-Forwarded-For`, and one caller gets unlimited budgets.

### Block the cloud metadata address for containers

Generated code runs in the sandbox containers, and the package-install
container has the network. On Azure (and most clouds) every machine answers
`http://169.254.169.254/` with its instance details and, if a managed identity
is attached, cloud credentials. Nothing in the platform uses it, so containers
are refused it. The host itself keeps access: the Azure agent needs it.

```bash
sudo tee /usr/local/sbin/srezix-block-imds >/dev/null <<'EOF'
#!/bin/sh
# Containers must not reach the cloud instance metadata service. Host traffic
# (OUTPUT) is untouched. Idempotent: adds the rule only if it is missing.
set -e
iptables -N DOCKER-USER 2>/dev/null || true
iptables -C DOCKER-USER -d 169.254.169.254/32 -m comment --comment srezix-block-imds -j REJECT 2>/dev/null \
  || iptables -I DOCKER-USER 1 -d 169.254.169.254/32 -m comment --comment srezix-block-imds -j REJECT
EOF
sudo chmod 755 /usr/local/sbin/srezix-block-imds

sudo tee /etc/systemd/system/srezix-block-imds.service >/dev/null <<'EOF'
[Unit]
Description=Block the cloud metadata address (169.254.169.254) for Docker containers
After=docker.service
Requires=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/srezix-block-imds

[Install]
WantedBy=docker.service
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now srezix-block-imds.service
sudo iptables -S DOCKER-USER     # shows the srezix-block-imds REJECT rule
```

`DOCKER-USER` is the chain Docker leaves to the operator: it is consulted for
all container traffic (every network, the compose one included) and Docker
never rewrites it, but a reboot empties it, hence the service. Check it from a
container; this must fail with "connection refused":

```bash
docker run --rm --network bridge aiautonomous-sandbox:1 python -c \
  "import urllib.request as u; u.urlopen(u.Request('http://169.254.169.254/metadata/instance?api-version=2021-02-01', headers={'Metadata': 'true'}), timeout=5)"
```

**Do not block `168.63.129.16` wholesale.** It is Azure's other platform
address, and containers use it as their DNS server: blocking it breaks every
package install. If you ever restrict it, leave port 53 open.

### Run the sandbox under gVisor

The sandbox containers already drop every capability, cannot gain privileges,
have a read-only root and no network except while installing packages. What
they still share is the host's kernel: one kernel or runc bug and generated
code is root on the server. gVisor (`runsc`) puts a user-space kernel in
between. Only the sandbox containers use it; the API and Caddy stay on runc.
It needs no hardware virtualisation (no `/dev/kvm`), so small cloud VMs work.

```bash
# 1. Install runsc from gVisor's signed apt repository.
curl -fsSL https://gvisor.dev/archive.key | sudo gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
  | sudo tee /etc/apt/sources.list.d/gvisor.list
sudo apt-get update && sudo apt-get install -y runsc

# 2. Register it as an EXTRA runtime (the default stays runc). A reload, not a
#    restart: no running container is stopped.
sudo runsc install
sudo systemctl reload docker
docker info --format '{{json .Runtimes}}'        # lists runsc

# 3. Check it runs the sandbox image: this must print a "-gvisor" kernel.
docker run --rm --runtime runsc aiautonomous-sandbox:1 uname -r

# 4. Turn it on: SANDBOX_RUNTIME=runsc in .env, then recreate the API.
docker compose up -d api
docker compose logs api | grep -i "runtime runsc"
```

`SANDBOX_RUNTIME` is **fail-closed**: once set, if the engine does not have
that runtime, the API refuses to start and nothing runs, rather than quietly
falling back to runc. To undo it, empty `SANDBOX_RUNTIME` and run
`docker compose up -d api`.

---

## 3. Backups

```bash
docker compose exec api python tools/backup.py create --out /srv/backups
docker compose exec api python tools/backup.py verify /srv/backups/platform_<stamp>.db
```

`create` verifies what it just wrote, by row counts against the live database
rather than by the file existing at a plausible size. Run it nightly from
cron on the host and copy the output off the machine — a backup on the disk
that dies with the machine is not a backup.

Chroma is deliberately not backed up: it is an index over the project files
and rebuilds from them.

### Restore

```bash
docker compose stop api
docker compose run --rm api python tools/backup.py restore /srv/backups/platform_<stamp>.db --force
docker compose start api
```

It refuses a backup that does not verify, keeps what it replaced as
`platform.pre-restore-<stamp>.db`, and re-checks the restored file against
the backup it came from. Restore the builds tarball alongside it if the
project directories were lost too — the database rows point at paths on disk,
and a row whose directory is gone has nothing to download.

**Practise this before you need it.** A restore that has never been run is a
hope.

---

## 4. Routine operations

### Deploy a change

```bash
git pull && docker compose up -d --build
curl -fsS https://$API_HOSTNAME/health
```

The API is started with `--no-reload` on purpose: the process holds the code
it started with, so a change is only live after a restart.

**A changed `Caddyfile` needs its own restart.** It is mounted as a single
file, and `git pull` replaces the file rather than editing it, so the running
Caddy keeps reading the old one, and `up -d` does not recreate it. Validate,
then restart:

```bash
docker compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker compose restart caddy
```

### Rollback

```bash
git checkout <previous-sha> && docker compose up -d --build
```

There is no database migration to undo as of `0008_disk_usage`. If a release
adds one, note its revision in the release notes and take a backup **before**
deploying, not after.

### Rotate a secret

Edit `.env`, then `docker compose up -d api`. `AUTH_SECRET_KEY` is the one
with a user-visible cost: rotating it invalidates every session, and everyone
signs in again.

### Builds stuck at `running`

They settle themselves. Every restart marks non-terminal rows `failed` before
the worker pool starts, with a reason saying the server restarted. If you see
one while the server is up, it is a live build.

### Abuse

`GET /admin/metrics` -> `refusals` shows what is being rate-limited right now,
by route. Limits are in `.env` and documented there; Phase 33 owns them. To stop
everything while you look: `docker compose stop api` leaves Caddy serving and
the SPA up, and returns a gateway error rather than taking the domain down.

### Deleting a user's data

`DELETE /auth/me` removes the account, its projects, their directories and
their env volumes, and forgets the project memory and key state. It is tested
by searching the database *file* for the address, because SQLite leaves a
deleted row's bytes in the free list — hence `PRAGMA secure_delete=ON`.

---

## 5. Choosing a host

Measured on the build machine:

| Image | Size | Needed for |
|---|---|---|
| `aiautonomous-sandbox:1` | **425 MB** | Every build |
| `aiautonomous-sandbox-web:1` | **1.56 GB** | React builds only, built on first use |
| API image | ~700 MB | The API itself |
| `generated_projects/` | **140 MB** for 126 builds | Grows; 500 MB per user is the quota |

So a host needs roughly **4 GB of disk** before any builds, and RAM enough to
run a sandbox container alongside the API — 2 GB is the floor and 4 GB is
comfortable, because `npm ci` and Chromium are the peaks.

| Option | For | Against |
|---|---|---|
| **Oracle free ARM** (4 cores, 24 GB) | Free; by far the most headroom | **arm64** — both sandbox images must be rebuilt for it, and Playwright's Chromium on arm64 is the part most likely to need work. Capacity is famously hard to get. |
| **A ~€5/mo x86 VPS** (Hetzner, etc.) | Same architecture as everything measured above, so no surprises | Costs money; 2 GB RAM is the floor at that price |
| **A tunnel to this machine** | Zero cost, zero new infrastructure | The machine has to stay on; a laptop lid is an outage |

**The recommendation is the x86 VPS for the invite-only launch**, because
every measurement in this document was taken on x86 and an arm64 rebuild is
unmeasured work in front of a launch rather than after one. Oracle's free tier
is the right thing to move to once the images are proven on arm64, and the
tunnel is fine for showing someone the thing this week.

This is the user's call and is deliberately left open.

---

## 6. What is NOT in place yet

Stated plainly so nobody discovers it during an incident:

* **Metrics are per process and in memory.** `/admin/metrics` exists (admin
  only; 404 to anyone else) and reports builds by status, shape and profile,
  builds in the last 24h and 7d, disk totals, queue depth, sandbox `not_run`
  counts and rate-limit refusals. The refusal tally resets on restart: it
  answers "is something hammering us right now", not "how many last month".
* **No error tracking.** Sentry is planned, gated on `SENTRY_DSN`; not wired.
  A crash is found in `docker compose logs -f api`.
* **No uptime monitor.** Set one up against `/health` before inviting anyone.
* **Logs are human-readable, not JSON.** Fine for one host and one operator;
  they are not structured for a log aggregator.
* **One host, one database, no failover.** A host that dies is an outage
  lasting as long as it takes to restore onto a new one — which is why §3
  says to practise that.
