"""
tools/dash_smoke.py — load a Dash app the way a browser does (27.5).

A browser opening a Dash app does three things: it fetches the page, fetches
the layout and the callback graph, and then fires every callback once with the
values the layout declares. This check does exactly that, in-process, through
Flask's test client, inside the build's sandbox:

1. Import the module and find the `Dash` instance. An import error is a
   finding, and fatal: nobody can start it.
2. `GET /`, `/_dash-layout` and `/_dash-dependencies` must succeed.
3. `POST /_dash-update-component` once per callback, with the inputs' initial
   values taken from the layout. `PROPAGATE_EXCEPTIONS` is on, so a callback
   that raises comes back with its real traceback, not a bare 500. A callback
   that declines to update (`PreventUpdate`, a 204) is fine.

Callbacks with pattern-matching ids (`{"type": ..., "index": ALL}`) cannot be
fired this way. They are counted and named in the detail, never silently
passed. It EXECUTES the app, so it is in `EXECUTING_CHECKS`; its three proofs
are in test_phase27 §U. Never raises.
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
from tools.runtime_smoke import _module_name_for
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "dash_smoke"
HARNESS_TIMEOUT = 180
_MARKER = "<<<DASH_JSON>>>"

_HARNESS = r'''
import importlib, json, os, re, sys, traceback

result = {"loaded": False, "error": "", "pages": {}, "callbacks": [], "skipped": []}
HERE = os.path.realpath(os.getcwd())

def emit():
    sys.stdout.write("__MARKER__" + json.dumps(result))
    sys.stdout.flush()

def where(tb):
    # The deepest frame inside the project, relative to it, computed here,
    # where the paths are real (on Docker they are container paths).
    best = ""
    for fr in traceback.extract_tb(tb):
        f = os.path.realpath(fr.filename)
        if f.startswith(HERE + os.sep):
            best = os.path.relpath(f, HERE).replace(os.sep, "/") + ":" + str(fr.lineno)
    return best

sys.path.insert(0, HERE)
try:
    from dash import Dash
    module = importlib.import_module(sys.argv[1])
    app = next((v for v in vars(module).values() if isinstance(v, Dash)), None)
    if app is None:
        raise RuntimeError("the module defines no Dash app at module level")
except Exception as e:
    result["error"] = "%s: %s" % (type(e).__name__, e)
    result["where"] = where(e.__traceback__)
    emit()
    sys.exit(0)

result["loaded"] = True
app.server.config["PROPAGATE_EXCEPTIONS"] = True
client = app.server.test_client()

def get(path):
    try:
        r = client.get(path)
        result["pages"][path] = r.status_code
        return r
    except Exception as e:
        result["pages"][path] = "%s: %s" % (type(e).__name__, e)
        result.setdefault("page_where", {})[path] = where(e.__traceback__)
        return None

get("/")
layout = get("/_dash-layout")
deps = get("/_dash-dependencies")

def walk(node, found):
    if isinstance(node, dict):
        props = node.get("props", {})
        if isinstance(props, dict):
            if isinstance(props.get("id"), str):
                found[props["id"]] = props
            for v in props.values():
                walk(v, found)
    elif isinstance(node, list):
        for x in node:
            walk(x, found)
    return found

components = {}
try:
    components = walk(layout.get_json(), {}) if layout is not None else {}
except Exception:
    components = {}

try:
    dependencies = deps.get_json() if deps is not None else []
except Exception:
    dependencies = []

for d in dependencies or []:
    out = d.get("output", "")
    ids = [i.get("id") for i in d.get("inputs", []) + d.get("state", [])]
    if d.get("clientside_function") or any(not isinstance(i, str) for i in ids) or "{" in out:
        result["skipped"].append(out)
        continue
    multi = out.startswith("..")
    parts = out.strip(".").split("...") if multi else [out]
    outputs = [{"id": p.rsplit(".", 1)[0], "property": p.rsplit(".", 1)[1]} for p in parts]
    def vals(items):
        return [{"id": i["id"], "property": i["property"],
                 "value": components.get(i["id"], {}).get(i["property"])} for i in items]
    inputs = vals(d.get("inputs", []))
    body = {"output": out, "outputs": outputs if multi else outputs[0],
            "inputs": inputs, "state": vals(d.get("state", [])),
            "changedPropIds": ["%s.%s" % (i["id"], i["property"]) for i in inputs]}
    rec = {"output": out, "status": None, "error": "", "where": ""}
    try:
        r = client.post("/_dash-update-component", json=body)
        rec["status"] = r.status_code
    except Exception as e:
        rec["error"] = "%s: %s" % (type(e).__name__, e)
        rec["where"] = where(e.__traceback__)
    result["callbacks"].append(rec)
emit()
'''.replace("__MARKER__", _MARKER)


def smoke_test_dash(root: str, timeout: int = HARNESS_TIMEOUT) -> VerificationOutcome:
    """Load every Dash app in the project. `root` is OUTPUT_DIR-relative."""
    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, detail=f"cannot resolve project dir: {e}")
    if not project_dir.is_dir():
        return VerificationOutcome.not_run(CHECK, detail="project directory does not exist")

    shapes = detect_shapes(project_dir, rel_to=project_dir)
    if not shapes.is_dash:
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this project binds no Dash app at module level")

    records = []
    for entry in shapes.dash_entries[:3]:
        module_name, run_dir = _module_name_for(project_dir / entry)
        probe = run_dir / "_dash_probe.py"
        try:
            write_text_nofollow(probe, _HARNESS)
        except Exception as e:
            return VerificationOutcome.not_run(CHECK, shape=shapes.describe(),
                                               detail=f"could not write the probe: {e}")
        try:
            proc = sandbox.run(
                [sys.executable, str(probe), module_name],
                capture_output=True, text=True, timeout=timeout,
                cwd=str(run_dir), project=str(project_dir),
                encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired:
            records.append((entry, run_dir, {"error": f"did not load within {timeout}s",
                                             "timed_out": True}))
            continue
        except Exception as e:
            return VerificationOutcome.not_run(
                CHECK, shape=shapes.describe(),
                detail=f"the sandbox could not run the Dash app: "
                       f"{type(e).__name__}: {e}"[:400])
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
                detail=f"the Dash probe produced no result: {tail}")
        records.append((entry, run_dir, json.loads(raw.split(_MARKER, 1)[1])))
    return _judge(records, project_dir, shapes.describe())


def _rel(run_dir: Path, project_dir: Path, where: str) -> str:
    """`where` is relative to the probe's run dir; make it project-relative."""
    if not where:
        return ""
    try:
        prefix = run_dir.resolve().relative_to(project_dir).as_posix()
    except Exception:
        prefix = ""
    return f"{prefix}/{where}" if prefix and prefix != "." else where


def _judge(records: list, project_dir: Path, shape: str) -> VerificationOutcome:
    """The verdict from the harness's records. Pure; test_phase27 drives it."""
    findings: list[str] = []
    targets: dict[str, list[str]] = {}
    fatal = ""
    fired = 0
    skipped: list[str] = []
    for entry, run_dir, rec in records:
        if not rec.get("loaded"):
            where = _rel(run_dir, project_dir, rec.get("where", ""))
            findings.append(f"the Dash app `{entry}` does not start: {rec.get('error', '')[:240]}"
                            + (f" (at {where})" if where else ""))
            targets.setdefault(where.rsplit(":", 1)[0] if where else entry, []).append(
                rec.get("error", "")[:240])
            fatal = fatal or f"the Dash app `{entry}` does not start"
            continue
        for page, status in (rec.get("pages") or {}).items():
            if status != 200:
                where = _rel(run_dir, project_dir, (rec.get("page_where") or {}).get(page, ""))
                findings.append(f"`{entry}`: GET {page} -> {status}"
                                + (f" (at {where})" if where else ""))
                if where:
                    targets.setdefault(where.rsplit(":", 1)[0], []).append(f"GET {page}: {status}")
                if page in ("/", "/_dash-layout"):
                    fatal = fatal or f"the Dash app `{entry}` does not serve its page"
        for cb in rec.get("callbacks", []):
            fired += 1
            if cb.get("error") or (cb.get("status") not in (200, 204)):
                where = _rel(run_dir, project_dir, cb.get("where", ""))
                why = cb.get("error") or f"HTTP {cb.get('status')}"
                findings.append(f"`{entry}`: the callback for `{cb.get('output')}` fails "
                                f"when the page loads: {why[:200]}"
                                + (f" (at {where})" if where else ""))
                targets.setdefault(where.rsplit(":", 1)[0] if where else entry, []).append(
                    why[:200])
        skipped += rec.get("skipped", [])

    detail = (f"loaded {len(records)} Dash app(s): "
              f"{', '.join(e for e, _, _ in records)}; fired {fired} callback(s)")
    if skipped:
        detail += (f"; not fired (pattern-matching or clientside): "
                   f"{', '.join(skipped[:6])}")
    evidence = {"apps": [{"entry": e, **r} for e, _, r in records]}
    if findings:
        evidence["repair_targets"] = targets
        outcome = VerificationOutcome.failed(CHECK, findings, shape=shape,
                                             detail=detail, evidence=evidence)
        if fatal:
            outcome.mark_fatal(fatal)
        return outcome
    return VerificationOutcome.verified(CHECK, shape=shape, detail=detail,
                                        evidence=evidence)
