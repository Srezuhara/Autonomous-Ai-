"""repair_crud.py: the 7-step CRUD hand-check for a task-board build.

Written 2026-12-12 for the live repairs of `7162cc4d` (the first version of
this script lived in a temp folder and was lost). It drives the backend the
way the generated React page drives it (frontend/src/App.jsx):

  1. GET    /api/tasks                      -> 200 and a list
  2. POST   /api/tasks {title, description} -> 201, and the body echoes the title
  3.        that POST body carries an `id`  (the page keys, toggles and deletes by it)
  4. GET    /api/tasks lists the new task by its WHOLE title
  5.        the listed task carries the same `id`
  6. PATCH  /api/tasks/{id} {"done": true}  -> 200 with done true (the page sends ONLY `done`)
  7. DELETE /api/tasks/{id}                 -> 2xx, and a GET no longer lists it

It runs the app IN PROCESS (FastAPI TestClient, startup events fired) in a
child Python, on a COPY under %TEMP%/aia_hc/, so no port can be answered by a
leftover server ("a fixed port interviews whoever answers") and the build
folder is never written to.

    venv/Scripts/python.exe tools/handchecks/repair_crud.py <build dir> [--fresh-db]

By default the copy keeps whatever SQLite files were delivered: that is what
the user gets. --fresh-db removes them first (a control). Exit 0 always; the
score is the last line, "SCORE n/7".
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_CHILD = r'''
import json, sys, os
backend = sys.argv[1]
sys.path.insert(0, backend)
sys.path.insert(0, os.path.dirname(backend))
os.chdir(backend)
results = []
def step(n, name, ok, detail=""):
    results.append({"step": n, "name": name, "ok": bool(ok), "detail": str(detail)[:300]})
try:
    import main as app_module
    from fastapi.testclient import TestClient
except Exception as e:
    print(json.dumps({"import_error": f"{type(e).__name__}: {e}"})); sys.exit(0)
TITLE = "Handcheck task 7a1f"
try:
    with TestClient(app_module.app, raise_server_exceptions=False) as c:
        r = c.get("/api/tasks")
        step(1, "list", r.status_code == 200 and isinstance(r.json() if r.status_code == 200 else None, list), f"{r.status_code} {r.text[:120]}")
        r = c.post("/api/tasks", json={"title": TITLE, "description": "made by the hand-check"})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        step(2, "create", r.status_code in (200, 201) and isinstance(body, dict) and body.get("title") == TITLE, f"{r.status_code} {r.text[:160]}")
        tid = body.get("id") if isinstance(body, dict) else None
        step(3, "create returns id", tid is not None, f"keys={sorted(body) if isinstance(body, dict) else body}")
        r = c.get("/api/tasks")
        listed = [t for t in (r.json() if r.status_code == 200 else []) if isinstance(t, dict) and t.get("title") == TITLE]
        step(4, "listed by whole title", bool(listed), f"{r.status_code} {len(listed)} match(es)")
        lid = listed[0].get("id") if listed else None
        step(5, "listed task has the id", lid is not None and (tid is None or lid == tid), f"listed id={lid!r} created id={tid!r}")
        use = tid if tid is not None else lid
        if use is None:
            step(6, "mark done", False, "no id to address the task by")
            step(7, "delete", False, "no id to address the task by")
        else:
            r = c.patch(f"/api/tasks/{use}", json={"done": True})
            ok = r.status_code == 200 and (r.json() or {}).get("done") is True
            if ok:
                again = [t for t in c.get("/api/tasks").json() if isinstance(t, dict) and t.get("id") == use]
                ok = bool(again) and again[0].get("done") is True
            step(6, "mark done (sends only done)", ok, f"{r.status_code} {r.text[:160]}")
            r = c.delete(f"/api/tasks/{use}")
            gone = not [t for t in c.get("/api/tasks").json() if isinstance(t, dict) and t.get("title") == TITLE]
            step(7, "delete", 200 <= r.status_code < 300 and gone, f"{r.status_code} gone={gone}")
except Exception as e:
    step(len(results) + 1, "harness", False, f"{type(e).__name__}: {e}")
print(json.dumps({"results": results}))
'''


def copy_build(build_dir: Path, fresh_db: bool) -> Path:
    root = Path(os.environ.get("TEMP", tempfile.gettempdir())) / "aia_hc"
    root.mkdir(parents=True, exist_ok=True)
    dest = root / (build_dir.name + ("_freshdb" if fresh_db else ""))
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(build_dir, dest, symlinks=True,
                    ignore=shutil.ignore_patterns("node_modules", "__pycache__", ".pytest_cache"))
    if fresh_db:
        for p in dest.rglob("*"):
            if p.suffix in (".db", ".sqlite", ".sqlite3") and p.is_file():
                p.unlink()
    return dest


def run(build_dir: Path, fresh_db: bool = False) -> dict:
    copy = copy_build(build_dir, fresh_db)
    backend = copy / "backend"
    proc = subprocess.run([sys.executable, "-c", _CHILD, str(backend)],
                          capture_output=True, text=True, timeout=120, cwd=str(backend))
    last = (proc.stdout.strip().splitlines() or ["{}"])[-1]
    try:
        out = json.loads(last)
    except ValueError:
        out = {"import_error": (proc.stderr or proc.stdout)[-600:]}
    out["copy"] = str(copy)
    out["score"] = sum(1 for r in out.get("results", []) if r["ok"])
    return out


def main(argv) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    out = run(Path(args[0]).resolve(), fresh_db="--fresh-db" in argv)
    if "import_error" in out:
        print("IMPORT ERROR:", out["import_error"])
    for r in out.get("results", []):
        print(f"  {'PASS' if r['ok'] else 'FAIL'}  {r['step']}. {r['name']}: {r['detail']}")
    print(f"copy: {out['copy']}")
    print(f"SCORE {out['score']}/7")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
