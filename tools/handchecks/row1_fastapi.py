"""
Hand-check of row 1 (FastAPI + SQLite CRUD) — using the API as a user would.

`runtime_smoke` probes each declared route and reads the status code. That is
not the same question as "does the CRUD work": a route can answer 200 and
persist nothing, return the wrong shape, or lose the field you just wrote.
This drives a whole lifecycle through the running server and asserts on the
CONTENT at every step —

    create -> the response carries back what was sent, with an id
    list   -> the new task is IN it
    get    -> by that id, same values
    update -> the change is visible, and visible again on a re-read
    delete -> gone from the list, and the get 404s

and the re-reads are the point: each assertion is made against a SEPARATE
request, so an endpoint that answers from memory without touching the database
fails here even though every status code is green.

    venv/Scripts/python.exe tools/handchecks/row1_fastapi.py <build-dir>

The database is removed before the server starts, so the run begins from the
state a user who just downloaded the ZIP would have ([[tests-touch-live-state]]).
"""
import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import sandbox  # noqa: E402

_DEFAULT = (r"C:\programes\comppython\Aiautonomous\generated_projects"
            r"\task_manager_2c4faa4d")
PROJECT = Path(sys.argv[1] if len(sys.argv) > 1 else _DEFAULT)
PYTHON = sys.executable
# From the OS: a fixed port once let a leftover server answer for the wrong build.
PORT = sandbox.free_port()
BASE = f"http://127.0.0.1:{PORT}"

results = []


def check(name, ok, detail=""):
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}]  {name}" + (f"  {detail}" if detail else ""))


def call(method, path, payload=None, _followed=False):
    """`(status, body)`. A transport failure is a status of 0, never a raise:
    a crashed request must be a finding, not the end of the run.

    A 307/308 is followed once with the same method and body, as `fetch` and
    a browser do: urllib refuses to, and a route declared as `/tasks/` read
    as 5/22 on a build whose CRUD worked (2026-09-27, `c9a8e33f`)."""
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8", "replace")
            try:
                return response.status, json.loads(raw) if raw else None
            except json.JSONDecodeError:
                return response.status, raw
    except urllib.error.HTTPError as e:
        location = e.headers.get("Location") if e.code in (307, 308) else None
        if location and not _followed:
            target = urllib.parse.urlsplit(location)
            return call(method, target.path + (f"?{target.query}" if target.query else ""),
                        payload, _followed=True)
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return e.code, raw
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def entry_point():
    """`(module, app)` for uvicorn, discovered rather than assumed."""
    for candidate in ("backend.main:app", "main:app", "app.main:app",
                      "backend.app:app", "api.main:app"):
        module = candidate.split(":")[0].replace(".", "/") + ".py"
        if (PROJECT / module).is_file():
            return candidate
    return "main:app"


# ── 1. The app really starts, the way its README says to start it ────────────
print("\n[1] uvicorn — the way the SETUP file says to start it")

# A database left by an earlier run would make "does create work" depend on
# who ran this last.
for stale in list(PROJECT.rglob("*.db")) + list(PROJECT.rglob("*.sqlite3")):
    try:
        stale.unlink()
    except Exception:
        pass

target = entry_point()


def start():
    # A scrubbed environment (no operator keys), output to a log file, and the
    # process tree killed at exit even if this script raises.
    return sandbox.host_process(
        [PYTHON, "-m", "uvicorn", target, "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=PROJECT, env_extra={"PYTHONPATH": str(PROJECT)})


proc = start()

started = False
for _ in range(60):
    time.sleep(1)
    status, _body = call("GET", "/docs")
    if status:
        started = True
        break
    if proc.poll() is not None:
        break

if not started:
    check(f"the server starts ({target})", False, proc.output(900))
else:
    check(f"the server starts ({target})", True)

    # ── 2. A whole CRUD lifecycle, asserted on content ───────────────────────
    print("\n[2] create -> list -> get -> update -> delete, re-read every time")

    status, created = call("POST", "/tasks", {"title": "Buy milk", "done": False})
    check("POST /tasks accepts a new task", status in (200, 201), str(status))
    check("...and answers with the title that was sent",
          isinstance(created, dict) and created.get("title") == "Buy milk",
          str(created)[:200])
    task_id = (created or {}).get("id") if isinstance(created, dict) else None
    check("...and gives it an id", task_id is not None, str(created)[:200])

    status, listed = call("GET", "/tasks")
    check("GET /tasks answers", status == 200, str(status))
    ids = [t.get("id") for t in listed] if isinstance(listed, list) else []
    check("...and the task that was just created is IN the list",
          task_id in ids, f"id {task_id} among {ids}")

    status, fetched = call("GET", f"/tasks/{task_id}")
    check("GET /tasks/{id} answers", status == 200, str(status))
    check("...with the same title it was created with",
          isinstance(fetched, dict) and fetched.get("title") == "Buy milk",
          str(fetched)[:200])

    # The DONE flag, under whatever name this build gave it. Asking for
    # `done` when the model calls the column `completed` tests the request,
    # not the app: the field is silently dropped, the PUT answers 200, and the
    # re-read shows the old value. That is a finding about the SCHEMA, made
    # separately below; here the question is whether an update persists.
    flag = next((k for k in (created or {})
                 if isinstance((created or {}).get(k), bool)), None)
    payload = {"title": "Buy oat milk"}
    if flag:
        payload[flag] = True
    status, updated = call("PUT", f"/tasks/{task_id}", payload)
    check("PUT /tasks/{id} accepts the change", status in (200, 204), str(status))
    # The re-read is the assertion that matters: an endpoint can answer with
    # the payload it was handed without ever writing it down.
    status, refetched = call("GET", f"/tasks/{task_id}")
    check("...and the change is there on a SEPARATE read",
          isinstance(refetched, dict) and refetched.get("title") == "Buy oat milk",
          str(refetched)[:200])
    check(f"...including the field that is not the title (`{flag}`)",
          bool(flag) and isinstance(refetched, dict)
          and bool(refetched.get(flag)) is True,
          str(refetched)[:200])

    # Did it build the entity that was ASKED for? The row's prompt names the
    # fields: "One Task entity: id, title, done, created_at". A renamed field
    # breaks every client written against the request, and a missing one is
    # simply absent — neither shows up in a status code.
    fields = set(created or {}) if isinstance(created, dict) else set()
    for wanted in ("id", "title", "done", "created_at"):
        check(f"the Task the request asked for has `{wanted}`",
              wanted in fields, f"it has {sorted(fields)}")

    status, _ = call("DELETE", f"/tasks/{task_id}")
    check("DELETE /tasks/{id} accepts the delete", status in (200, 202, 204),
          str(status))
    status, after = call("GET", "/tasks")
    remaining = [t.get("id") for t in after] if isinstance(after, list) else []
    check("...and the task is gone from the list",
          task_id not in remaining, f"id {task_id} among {remaining}")
    status, _ = call("GET", f"/tasks/{task_id}")
    check("...and fetching it now answers 404, not 200 with stale data",
          status == 404, str(status))

    # ── 3. It says no to the things it should ────────────────────────────────
    print("\n[3] the answers a user gets when they are wrong")
    status, _ = call("GET", "/tasks/999999")
    check("a task that never existed is a 404", status == 404, str(status))
    status, _ = call("POST", "/tasks", {})
    check("a create with no title is refused, not accepted as blank",
          status in (400, 422), str(status))

    # ── 4. The data survives a restart ───────────────────────────────────────
    print("\n[4] the database is a database, not a dictionary")
    status, kept = call("POST", "/tasks", {"title": "Survives restart", "done": False})
    kept_id = (kept or {}).get("id") if isinstance(kept, dict) else None
    proc.close()
    proc = start()
    back = False
    for _ in range(60):
        time.sleep(1)
        status, _body = call("GET", "/tasks")
        if status:
            back = True
            break
        if proc.poll() is not None:
            break
    check("the server starts again on the same database", back)
    if back:
        status, after_restart = call("GET", "/tasks")
        ids = ([t.get("id") for t in after_restart]
               if isinstance(after_restart, list) else [])
        check("...and the task written before the restart is still there",
              kept_id in ids, f"id {kept_id} among {ids}")

proc.close()

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
sys.exit(1 if bad else 0)
