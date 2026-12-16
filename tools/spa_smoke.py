"""
tools/spa_smoke.py — build a React app and open it in a real browser (27.9).

The last and largest shape of Phase 27. `vite build` succeeding proves the code
compiles, which is not the same as the page working: a React app that builds
perfectly can still throw on its first render, or fetch an endpoint the backend
never had. So this check does what a user does:

1. **Install offline.** The scaffold's dependencies are baked into the browser
   image (`/opt/scaffold/node_modules`, Phase 27.8) — a container has no
   network, and the scaffold is platform-owned and pinned, so the cache always
   matches.
2. **`vite build`.** A failure is a finding, with the first error.
3. **Serve `dist`**, and boot the project's FastAPI/Flask backend when it has
   one, proxying `/api` to it exactly as `vite.config.js` does in development.
4. **Open the page in Chromium** and collect uncaught errors, console errors,
   failed requests and 5xx responses. Then click every visible button once and
   collect again.

Runs in `aiautonomous-sandbox-web:1` (1.51 GB, browser included); every other
shape keeps the 425 MB default image. It EXECUTES the app, so it is in
`EXECUTING_CHECKS`. Never raises.
"""
from __future__ import annotations

import json
from tools.build_files import write_text_nofollow
import logging
import subprocess
import sys
from pathlib import Path

import config
from tools import sandbox
from tools.build_shape import detect_shapes
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "spa_smoke"
#: The whole harness: install, build, boot, load, click.
HARNESS_TIMEOUT = 900
_MARKER = "<<<SPA_JSON>>>"

_HARNESS = r'''
import json, os, subprocess, sys, threading, time, urllib.request, urllib.error
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

result = {"built": False, "build_error": "", "served": False, "page": {},
          "problems": [], "clicked": 0, "backend": "", "error": ""}
HERE = os.path.realpath(os.getcwd())
FRONTEND = os.path.realpath(sys.argv[1])
BACKEND_ENTRY = sys.argv[2] if len(sys.argv) > 2 else ""

def emit():
    sys.stdout.write("__MARKER__" + json.dumps(result))
    sys.stdout.flush()

def rel(path):
    try:
        p = os.path.realpath(path)
        return os.path.relpath(p, HERE).replace(os.sep, "/") if p.startswith(HERE) else path
    except Exception:
        return path

# ── 1. dependencies, offline ────────────────────────────────────────────────
CACHE = "/opt/scaffold/node_modules"
modules = os.path.join(FRONTEND, "node_modules")
LINKED = False
if not os.path.isdir(modules):
    if os.path.isdir(CACHE):
        try:
            os.symlink(CACHE, modules)
            LINKED = True
        except OSError as e:
            result["error"] = "could not link the dependency cache: %s" % e
            emit(); sys.exit(0)
    else:
        result["error"] = "no dependency cache in this image and no node_modules"
        emit(); sys.exit(0)

def cleanup():
    # The link points INSIDE the container. Left behind, it is a broken link
    # on the host, and the next check crashes walking the project (WinError
    # 1920, found by the corpus on 2026-09-20).
    if LINKED:
        try:
            os.unlink(modules)
        except OSError:
            pass

_emit = emit

def emit():
    cleanup()
    _emit()

# ── 2. build ────────────────────────────────────────────────────────────────
build = subprocess.run(
    ["node", os.path.join(modules, "vite", "bin", "vite.js"), "build"],
    cwd=FRONTEND, capture_output=True, text=True, timeout=420)
if build.returncode != 0:
    out = (build.stderr or "") + (build.stdout or "")
    # esbuild prints absolute paths, which on Docker are container paths
    # (/work/out/...). Say where the file is in the PROJECT.
    out = out.replace(HERE + os.sep, "").replace(HERE + "/", "")
    result["build_error"] = out.strip()[-1200:]
    emit(); sys.exit(0)
result["built"] = True

dist = os.path.join(FRONTEND, "dist")
if not os.path.isfile(os.path.join(dist, "index.html")):
    result["build_error"] = "vite build wrote no dist/index.html"
    emit(); sys.exit(0)

# ── 3. the backend, when there is one ───────────────────────────────────────
backend_port = 8111
backend_proc = None
if BACKEND_ENTRY:
    module = os.path.splitext(os.path.basename(BACKEND_ENTRY))[0]
    cwd = os.path.dirname(os.path.realpath(BACKEND_ENTRY)) or HERE
    for attr in ("app", "application"):
        backend_proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "%s:%s" % (module, attr),
             "--host", "127.0.0.1", "--port", str(backend_port), "--log-level", "warning"],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for _ in range(60):
            time.sleep(0.5)
            if backend_proc.poll() is not None:
                break
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/" % backend_port, timeout=2)
                break
            except urllib.error.HTTPError:
                break
            except Exception:
                continue
        if backend_proc.poll() is None:
            result["backend"] = "%s:%s" % (module, attr)
            break
        backend_proc = None
    if backend_proc is None:
        result["problems"].append({"kind": "backend", "text":
            "the backend at %s could not be started" % rel(BACKEND_ENTRY)})

# ── 4. serve dist, proxying /api to the backend like vite.config.js does ────
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **k):
        super().__init__(*a, directory=dist, **k)

    def log_message(self, *a):
        pass

    def _proxy(self):
        url = "http://127.0.0.1:%d%s" % (backend_port, self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        req = urllib.request.Request(url, data=body, method=self.command)
        for h in ("Content-Type", "Accept"):
            if self.headers.get(h):
                req.add_header(h, self.headers[h])
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                payload, status = r.read(), r.status
        except urllib.error.HTTPError as e:
            payload, status = e.read(), e.code
        except Exception as e:
            payload, status = str(e).encode(), 502
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path.startswith("/api"):
            return self._proxy()
        return super().do_GET()

    def do_POST(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    def do_PUT(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    def do_DELETE(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

    # Without it this proxy answered every PATCH itself with http.server's
    # "501 Unsupported method", and the finding blamed the BACKEND: row 7
    # `d8407bd3` (2026-09-29) serves PATCH /api/tasks/{id} correctly.
    def do_PATCH(self):
        return self._proxy() if self.path.startswith("/api") else self.send_error(405)

server =ThreadingHTTPServer(("127.0.0.1", 0), Handler)
port = server.server_address[1]
threading.Thread(target=server.serve_forever, daemon=True).start()
result["served"] = True

# ── 5. the browser ──────────────────────────────────────────────────────────
try:
    from playwright.sync_api import sync_playwright
except Exception as e:
    result["error"] = "playwright is not available: %s" % e
    emit(); sys.exit(0)

def record(kind, text, where=""):
    result["problems"].append({"kind": kind, "text": str(text)[:300], "where": where})

try:
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chromium-headless-shell",
                                    args=["--no-sandbox"])
        page = browser.new_page()
        page.on("console", lambda m: record("console", m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: record("pageerror", e))
        page.on("requestfailed", lambda r: record(
            "request", "%s %s: %s" % (r.method, r.url, (r.failure or ""))))
        page.on("response", lambda r: record(
            "response", "%s %s -> %d" % (r.request.method, r.url, r.status))
            if r.status >= 500 else None)
        page.goto("http://127.0.0.1:%d/" % port, wait_until="networkidle", timeout=60000)
        page.wait_for_timeout(500)
        body = (page.inner_text("body") or "").strip()
        if len(body) < 40:
            # Data fetched on mount can land just after networkidle. Look once
            # more before recording what the page shows.
            page.wait_for_timeout(1500)
            body = (page.inner_text("body") or "").strip()
        result["page"] = {"title": page.title(), "text_length": len(body),
                          "text": body[:400]}
        buttons = page.locator("button:visible")
        for i in range(min(buttons.count(), 6)):
            try:
                buttons.nth(i).click(timeout=5000)
                result["clicked"] += 1
                page.wait_for_timeout(300)
            except Exception:
                continue
        page.wait_for_timeout(300)
        browser.close()
except Exception as e:
    result["error"] = "the browser could not load the page: %s: %s" % (type(e).__name__, e)

server.shutdown()
if backend_proc is not None:
    try:
        backend_proc.terminate()
    except Exception:
        pass
emit()
'''.replace("__MARKER__", _MARKER)


def _frontend_dir(project_dir: Path) -> Path | None:
    """The Vite project: the shallowest package.json that is not a dependency."""
    best = None
    for path in sorted(project_dir.rglob("package.json")):
        if "node_modules" in path.parts:
            continue
        if best is None or len(path.parts) < len(best.parts):
            best = path
    return best.parent if best else None


def smoke_test_spa(root: str, timeout: int = HARNESS_TIMEOUT) -> VerificationOutcome:
    """Build a React app, serve it and open it. `root` is OUTPUT_DIR-relative."""
    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, detail=f"cannot resolve project dir: {e}")
    if not project_dir.is_dir():
        return VerificationOutcome.not_run(CHECK, detail="project directory does not exist")

    shapes = detect_shapes(project_dir, rel_to=project_dir)
    frontend = _frontend_dir(project_dir)
    if not shapes.has_node_frontend or frontend is None:
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this project has no npm frontend to build")

    package = frontend / "package.json"
    try:
        manifest = package.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        manifest = ""
    if not (frontend / "index.html").is_file() or "vite" not in manifest:
        # Found by the corpus: two legacy builds have a package.json and no
        # Vite entry point, and this reported "does not build" about a project
        # it was never going to build.
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this npm frontend is not a Vite app (no index.html beside "
                   "package.json, or vite is not a dependency)")

    entry = shapes.primary_web_entry
    backend_entry = str(project_dir / entry.path) if entry is not None else ""
    probe = project_dir / "_spa_probe.py"
    try:
        write_text_nofollow(probe, _HARNESS)
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, shape=shapes.describe(),
                                           detail=f"could not write the probe: {e}")
    try:
        proc = sandbox.run(
            [sys.executable, str(probe), str(frontend), backend_entry],
            capture_output=True, text=True, timeout=timeout,
            cwd=str(project_dir), project=str(project_dir),
            image=sandbox.WEB_IMAGE,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return VerificationOutcome.failed(
            CHECK, [f"building and loading the app did not finish within {timeout}s"],
            shape=shapes.describe(), detail=f"timed out after {timeout}s",
        ).mark_fatal("the app never finished building and loading")
    except Exception as e:
        return VerificationOutcome.not_run(
            CHECK, shape=shapes.describe(),
            detail=f"the sandbox could not build the app: {type(e).__name__}: {e}"[:400])
    finally:
        try:
            probe.unlink()
        except Exception:
            pass

    raw = proc.stdout or ""
    if _MARKER not in raw:
        tail = (proc.stderr or raw or "no output").strip()[-300:]
        return VerificationOutcome.not_run(
            CHECK, shape=shapes.describe(),
            detail=f"the SPA probe produced no result: {tail}")
    payload = json.loads(raw.split(_MARKER, 1)[1])
    rel_front = frontend.relative_to(project_dir).as_posix() or "."
    return _judge(payload, rel_front, shapes.describe())


def _judge(payload: dict, frontend: str, shape: str) -> VerificationOutcome:
    """The verdict from the harness's record. Pure; test_phase27 drives it."""
    evidence = {"spa": payload, "frontend": frontend}
    if payload.get("error"):
        # The image, the cache or the browser — not the app.
        return VerificationOutcome.not_run(
            CHECK, shape=shape, evidence=evidence,
            detail=f"the app could not be exercised: {payload['error'][:300]}")

    if not payload.get("built"):
        # The line that says WHAT is wrong, not "Build failed in 135ms":
        # esbuild prints the diagnosis a line or two above that summary.
        lines = [line.strip() for line in
                 (payload.get("build_error") or "").splitlines() if line.strip()]
        # In ORDER of usefulness. esbuild prints the diagnosis
        # ("… ERROR: Expected ')' but found '}'", with file:line) above a
        # summary line ("Transform failed with 1 error:"), and a summary that
        # merely counts errors tells the reader nothing.
        tiers = (("Expected", "Unexpected", "Could not resolve", "is not defined",
                  "Missing", "Cannot find"),
                 ("ERROR",),
                 ("error", "failed"))
        detail = "no output"
        for words in tiers:
            match = next((line for line in lines
                          if any(w in line for w in words)), "")
            if match:
                detail = match
                break
        else:
            detail = lines[0] if lines else "no output"
        outcome = VerificationOutcome.failed(
            CHECK, [f"`{frontend}` does not build: {detail[:300]}"],
            shape=shape, detail="vite build failed", evidence=evidence)
        return outcome.mark_fatal("the React app does not build")

    findings: list[str] = []
    fatal = ""
    for problem in payload.get("problems", []):
        kind, text = problem.get("kind"), problem.get("text", "")
        if kind == "pageerror":
            findings.append(f"the page throws when it loads: {text}")
            fatal = fatal or "the React app throws as soon as it is opened"
        elif kind == "console":
            findings.append(f"the browser console reports an error: {text}")
        elif kind == "request":
            findings.append(f"a request the page makes fails: {text}")
        elif kind == "response":
            findings.append(f"the backend answers the page with a server error: {text}")
        elif kind == "backend":
            findings.append(text)
            fatal = fatal or "the app's backend does not start"

    page = payload.get("page") or {}
    if not page:
        findings.append("the page never loaded")
        fatal = fatal or "the React app never loaded"
    elif int(page.get("text_length") or 0) == 0:
        findings.append("the page loads blank: it renders no text at all")
        fatal = fatal or "the React app renders nothing"

    detail = (f"built `{frontend}` and opened it in Chromium; "
              f"clicked {payload.get('clicked', 0)} button(s)")
    if payload.get("backend"):
        detail += f"; backend {payload['backend']} served /api"
    if findings:
        outcome = VerificationOutcome.failed(CHECK, findings, shape=shape,
                                             detail=detail, evidence=evidence)
        if fatal:
            outcome.mark_fatal(fatal)
        return outcome
    return VerificationOutcome.verified(CHECK, shape=shape, detail=detail,
                                        evidence=evidence)
