"""
tools/streamlit_smoke.py — run a Streamlit app the way Streamlit would (27.5).

Until Phase 27 a Streamlit app was shape `unknown`: every check was
`not_applicable`, and the build finished `done` without anything having run it
(fixed in 27.0a). This check runs each script with Streamlit's own headless
test runner, `streamlit.testing.v1.AppTest`, inside the build's sandbox:

1. **Load.** The script runs top to bottom as it would when a user opens the
   page. An exception is a finding. So is a script that renders nothing.
2. **Interact once.** Every text input gets a value, then every button is
   clicked, one at a time, re-running after each, as a user would.
   An exception here is a finding too. Number inputs, sliders and selects keep
   their defaults: a value the probe invented could break a `min`/`max` the
   app is right to enforce.

It EXECUTES the app, so it is in `EXECUTING_CHECKS`. Its three proofs are in
test_phase27 §U: a working app is `verified`, a broken one `failed` with the
right finding, and a sandbox that raises gives `not_run`
([[a-harness-failure-is-not-a-verdict]]). Never raises.
"""
from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import config
from tools import sandbox
from tools.build_shape import detect_shapes
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "streamlit_smoke"
#: Per script run, inside AppTest. A script still rendering after this is a
#: finding: a page nobody can wait for.
SCRIPT_TIMEOUT = 30
#: The whole harness, around every script and interaction.
HARNESS_TIMEOUT = 300
#: Scripts beyond this many are not run (said in the detail, never silent).
MAX_SCRIPTS = 8
_MARKER = "<<<STREAMLIT_JSON>>>"
_PREFERRED = ("app.py", "streamlit_app.py", "main.py", "home.py", "dashboard.py")

_HARNESS = r'''
import json, os, sys

result = {"scripts": [], "error": ""}

def emit():
    sys.stdout.write("__MARKER__" + json.dumps(result))
    sys.stdout.flush()

try:
    from streamlit.testing.v1 import AppTest
except Exception as e:
    result["error"] = "streamlit could not be imported: %s: %s" % (type(e).__name__, e)
    emit()
    sys.exit(0)

TIMEOUT = float(sys.argv[1])

def elements(at):
    n = 0
    for tree in (at.main, at.sidebar):
        for node in tree:
            if type(node).__name__ not in ("Block", "SpecialBlock"):
                n += 1
    return n

import re
HERE = os.path.realpath(os.getcwd())

def where(trace):
    # The deepest frame inside the project, relative to it. Worked out HERE,
    # where the paths are real: on Docker they are container paths that the
    # host cannot relativise.
    best = ""
    for line in trace:
        for m in re.finditer(r'File "([^"]+)", line (\d+)', line):
            f = os.path.realpath(m.group(1))
            if f.startswith(HERE + os.sep):
                best = os.path.relpath(f, HERE).replace(os.sep, "/") + ":" + m.group(2)
    return best

def collect(at, when, into):
    for e in at.exception:
        trace = list(getattr(e, "stack_trace", None) or [])
        into.append({
            "when": when,
            "message": str(getattr(e, "value", "") or getattr(e, "message", "")),
            "type": str(getattr(getattr(e, "proto", None), "type", "") or ""),
            "where": where(trace),
        })

for path in sys.argv[2:]:
    rec = {"path": path, "elements": 0, "exceptions": [], "errors": [],
           "clicked": 0, "error": ""}
    try:
        at = AppTest.from_file(path, default_timeout=TIMEOUT).run()
        rec["elements"] = elements(at)
        collect(at, "on load", rec["exceptions"])
        # A page that catches its own failure and calls st.error still
        # "renders", and used to pass. Live row 5 (2026-09-20) shipped a page
        # whose whole content was "Failed to load data: load_data() takes 0
        # positional arguments but 1 was given".
        rec["errors"] = [str(getattr(e, "value", "")) for e in at.error][:5]
        if not rec["exceptions"]:
            if len(at.text_input):
                for i in range(len(at.text_input)):
                    at.text_input[i].input("sample")
                at.run()
                collect(at, "after filling the text inputs", rec["exceptions"])
            i = 0
            while not rec["exceptions"] and i < len(at.button):
                label = str(getattr(at.button[i], "label", "") or i)
                at.button[i].click().run()
                rec["clicked"] += 1
                collect(at, "after clicking %r" % label, rec["exceptions"])
                i += 1
    except Exception as e:
        rec["error"] = "%s: %s" % (type(e).__name__, e)
    result["scripts"].append(rec)
emit()
'''.replace("__MARKER__", _MARKER)


def _ordered(scripts: list[str]) -> list[str]:
    """The main script first: shallowest, not under pages/, a usual name."""
    def key(p: str):
        name = p.rsplit("/", 1)[-1].lower()
        return ("/pages/" in f"/{p}", p.count("/"),
                0 if name in _PREFERRED else 1, p)
    return sorted(scripts, key=key)


def smoke_test_streamlit(root: str, timeout: int = HARNESS_TIMEOUT) -> VerificationOutcome:
    """Run every Streamlit script in the project. `root` is OUTPUT_DIR-relative."""
    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, detail=f"cannot resolve project dir: {e}")
    if not project_dir.is_dir():
        return VerificationOutcome.not_run(CHECK, detail="project directory does not exist")

    shapes = detect_shapes(project_dir, rel_to=project_dir)
    if not shapes.is_streamlit:
        return VerificationOutcome.not_applicable(
            CHECK, shape=shapes.describe(),
            detail="this project has no Streamlit script")

    scripts = _ordered(shapes.streamlit_scripts)
    skipped = scripts[MAX_SCRIPTS:]
    scripts = scripts[:MAX_SCRIPTS]
    probe = project_dir / "_streamlit_probe.py"
    try:
        probe.write_text(_HARNESS, encoding="utf-8")
    except Exception as e:
        return VerificationOutcome.not_run(CHECK, shape=shapes.describe(),
                                           detail=f"could not write the probe: {e}")
    try:
        proc = sandbox.run(
            [sys.executable, str(probe), str(SCRIPT_TIMEOUT),
             *[str(project_dir / s) for s in scripts]],
            capture_output=True, text=True, timeout=timeout,
            cwd=str(project_dir), project=str(project_dir),
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        outcome = VerificationOutcome.failed(
            CHECK, [f"the Streamlit app did not finish loading within {timeout}s"],
            shape=shapes.describe(), detail=f"timed out after {timeout}s")
        return outcome.mark_fatal("the Streamlit app never finished loading")
    except Exception as e:
        # The SANDBOX failed, not the app: a hole in the evidence.
        return VerificationOutcome.not_run(
            CHECK, shape=shapes.describe(),
            detail=f"the sandbox could not run the Streamlit app: "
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
            detail=f"the Streamlit probe produced no result: {tail}")
    payload = json.loads(raw.split(_MARKER, 1)[1])
    return _judge(payload, scripts, skipped, project_dir, shapes.describe())


def _judge(payload: dict, scripts: list, skipped: list, project_dir: Path,
           shape: str) -> VerificationOutcome:
    """The verdict from the harness's record. Pure; test_phase27 drives it."""
    main = scripts[0] if scripts else ""
    evidence = {"scripts": payload.get("scripts", []), "not_run": skipped}
    if payload.get("error"):
        # The app's environment has no Streamlit: requirements.txt is missing
        # it. The app cannot start for anyone who installs it as shipped.
        finding = (f"{payload['error']} (requirements.txt must list streamlit)")
        outcome = VerificationOutcome.failed(CHECK, [finding], shape=shape,
                                             detail="Streamlit is not installed",
                                             evidence=evidence)
        return outcome.mark_fatal("Streamlit is not installed for this app")

    findings: list[str] = []
    targets: dict[str, list[str]] = {}
    fatal = ""
    clicked = 0
    for index, rec in enumerate(payload.get("scripts", [])):
        # By position, never by the path the harness saw: on Docker that is a
        # container path.
        path = scripts[index] if index < len(scripts) else "?"
        clicked += int(rec.get("clicked") or 0)
        if rec.get("error"):
            findings.append(f"`{path}` could not be run: {rec['error'][:240]}")
            targets.setdefault(path, []).append(rec["error"][:240])
            if path == main:
                fatal = f"the main Streamlit script `{path}` could not be run"
            continue
        for exc in rec.get("exceptions", []):
            where = exc.get("where", "")
            kind = f"{exc.get('type')}: " if exc.get("type") else ""
            findings.append(
                f"`{path}` raises {exc.get('when')}: {kind}{exc.get('message', '')[:200]}"
                + (f" (at {where})" if where else ""))
            target = where.rsplit(":", 1)[0] if where else path
            targets.setdefault(target, []).append(exc.get("message", "")[:200])
            if path == main and exc.get("when") == "on load":
                fatal = f"the main Streamlit page `{path}` raises as soon as it loads"
        # An error message IS the page's content when the app caught its own
        # failure (`except: st.error(...); st.stop()`). Live row 5 shipped
        # exactly that and this check called it verified.
        for message in rec.get("errors", [])[:3]:
            findings.append(
                f"`{path}` shows an error message instead of working: "
                f"{message[:200]}")
            targets.setdefault(path, []).append(message[:200])
            if path == main:
                fatal = fatal or (f"the main Streamlit page `{path}` shows an "
                                  f"error message instead of content")
        if not rec.get("exceptions") and int(rec.get("elements") or 0) == 0:
            findings.append(f"`{path}` runs but renders nothing")
            if path == main:
                fatal = f"the main Streamlit page `{path}` renders nothing"

    detail = (f"ran {len(scripts)} Streamlit script(s): {', '.join(scripts)}; "
              f"clicked {clicked} button(s)")
    if skipped:
        detail += f"; not run (over the limit of {MAX_SCRIPTS}): {', '.join(skipped)}"
    if findings:
        evidence["repair_targets"] = targets
        outcome = VerificationOutcome.failed(CHECK, findings, shape=shape,
                                             detail=detail, evidence=evidence)
        if fatal:
            outcome.mark_fatal(fatal)
        return outcome
    return VerificationOutcome.verified(CHECK, shape=shape, detail=detail,
                                        evidence=evidence)
