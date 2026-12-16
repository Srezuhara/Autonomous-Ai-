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
3. **Read the figures.** Live row 5 (2026-09-20) shipped a sales dashboard
   reading `$0.00` for Total and Average over $181,400 of its own data. No
   exception, no `st.error`, and this check called it verified: the app caught
   its own failure and turned it into content. **A wrong number is not an
   error message.** So the probe now records what every `st.metric` rendered
   and how much data the page drew, and `_judge` reports a page whose every
   headline figure is zero or blank while its own charts and tables are full.

It EXECUTES the app, so it is in `EXECUTING_CHECKS`. Its three proofs are in
test_phase27 §U: a working app is `verified`, a broken one `failed` with the
right finding, and a sandbox that raises gives `not_run`
([[a-harness-failure-is-not-a-verdict]]). Never raises.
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

def metrics(at):
    # What every st.metric RENDERED, as the user reads it. The value is the
    # formatted string, which is the point: "$0.00" is what shipped.
    out = []
    try:
        for m in at.metric:
            out.append({"label": str(getattr(m, "label", "") or ""),
                        "value": str(getattr(m, "value", "") or "")})
    except Exception:
        pass
    return out[:12]

def data_points(at):
    # How much data the page actually DREW. The counterweight to a zero
    # metric: a figure of 0 over an empty table is a correct 0.
    n = 0
    for tree in (at.main, at.sidebar):
        for node in tree:
            proto = getattr(node, "proto", None)
            if proto is None:
                continue
            try:
                # A plotly/vega chart carries its figure as a JSON spec. Any
                # other element has no `spec` and is skipped by the getattr.
                traces = json.loads(getattr(proto, "spec", "") or "{}").get("data")
            except Exception:
                continue
            if not isinstance(traces, list):
                continue
            for trace in traces:
                if not isinstance(trace, dict):
                    continue
                for axis in ("x", "y", "z", "values", "lat", "lon", "labels"):
                    if isinstance(trace.get(axis), list):
                        n += len(trace[axis])
    for kind in ("dataframe", "table"):
        try:
            for el in getattr(at, kind):
                try:
                    n += len(el.value)
                except Exception:
                    pass
        except Exception:
            pass
    return n

def _frames(proto):
    # A chart's data, whichever way Streamlit shipped it. `st.bar_chart` and
    # `st.line_chart` send Arrow; `st.plotly_chart` sends a JSON spec, and
    # plotly 6 packs numeric arrays as base64 {"dtype","bdata"} — read as a
    # list that is a DICT, and len() of it counts KEYS.
    import base64
    import pandas as pd
    out = []
    blobs = []
    data = getattr(proto, "data", None)
    if getattr(data, "data", b""):
        blobs.append(data.data)
    for dataset in getattr(proto, "datasets", []) or []:
        if getattr(getattr(dataset, "data", None), "data", b""):
            blobs.append(dataset.data.data)
    if blobs:
        import pyarrow as pa
        for blob in blobs:
            out.append(pa.ipc.open_stream(pa.BufferReader(blob)).read_all().to_pandas())
    spec = getattr(proto, "spec", "")
    if isinstance(spec, str) and '"data"' in spec:
        import numpy as np
        series = {}
        for i, trace in enumerate(json.loads(spec).get("data") or []):
            if not isinstance(trace, dict):
                continue
            for axis in ("x", "y", "z", "values"):
                v = trace.get(axis)
                if isinstance(v, dict) and "bdata" in v:
                    v = np.frombuffer(base64.b64decode(v["bdata"]),
                                      dtype=v.get("dtype", "f8")).tolist()
                if isinstance(v, list) and v:
                    series["t%d.%s" % (i, axis)] = v
        if series:
            out.append(pd.DataFrame({k: pd.Series(v) for k, v in series.items()}))
    return out

def charts(at):
    # What each chart actually DREW. Live row 5's third build (2026-09-22)
    # rendered two charts of pure zeros over $4,266,000 of its own data,
    # because a guard in the app filled a column it could not find with 0.
    out = []
    for tree in (at.main, at.sidebar):
        for node in tree:
            proto = getattr(node, "proto", None)
            if proto is None:
                continue
            try:
                frames = _frames(proto)
            except Exception as e:
                out.append({"cells": 0, "nonzero": 0, "empty_axes": [],
                            "unreadable": "%s: %s" % (type(e).__name__, e)})
                continue
            if not frames:
                continue
            rec = {"cells": 0, "nonzero": 0, "empty_axes": [], "unreadable": ""}
            for frame in frames:
                for column in frame.columns:
                    s = frame[column]
                    if str(s.dtype).startswith(("int", "float")):
                        rec["cells"] += int(s.notna().sum())
                        rec["nonzero"] += int((s.fillna(0) != 0).sum())
                    if len(s) and bool(s.isna().all()):
                        rec["empty_axes"].append(str(column))
            out.append(rec)
    return out[:8]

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
           "clicked": 0, "error": "", "metrics": [], "data_points": 0,
           "charts": []}
    try:
        at = AppTest.from_file(path, default_timeout=TIMEOUT).run()
        rec["elements"] = elements(at)
        # On the DEFAULT view, before the probe touches anything: that is the
        # page a user opens, and it is the page row 5 shipped.
        rec["metrics"] = metrics(at)
        rec["data_points"] = data_points(at)
        rec["charts"] = charts(at)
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


#: Rendered values that say "nothing here" in words rather than digits.
_EMPTY_FIGURES = frozenset({"", "-", "--", "---", "—", "–", "n/a", "na",
                            "none", "nan", "null", "no data", "?"})


def _is_blank_figure(value: str) -> bool:
    """Does this rendered metric say nothing — `0`, `$0.00`, `—`, empty?

    Narrow on purpose. A value carrying any non-zero digit is a figure and is
    never blank; a value carrying letters (`0 items`, `North`, `Low`) is a
    word, not a broken number, and is never blank either. What is left is the
    shape live row 5 shipped: zeros and currency, or a placeholder dash.
    """
    text = (value or "").strip()
    if text.lower() in _EMPTY_FIGURES:
        return True
    digits = [c for c in text if c.isdigit()]
    if not digits or any(c != "0" for c in digits):
        return False
    return not any(c.isalpha() for c in text)


def _dead_figures(rec: dict) -> str:
    """The finding for a page whose every headline figure is blank while its
    own data is not, or "" when there is nothing to say.

    Both halves are required, and the second is the one that keeps this honest:
    an app with no data yet SHOULD render `0`, and a check that flagged it
    would be the fifth false finding of the phase. Only a page that drew real
    points and real rows, and still has nothing but zeros at the top, is making
    a claim its own data contradicts.
    """
    figures = rec.get("metrics") or []
    points = int(rec.get("data_points") or 0)
    if not figures or points <= 0:
        return ""
    if not all(_is_blank_figure(f.get("value", "")) for f in figures):
        return ""
    shown = ", ".join(f"{f.get('label') or 'a metric'} = `{f.get('value')}`"
                      for f in figures[:4])
    return (f"every headline figure on the page is zero or blank — {shown} — "
            f"while the page's own charts and tables drew {points} value(s). "
            f"A figure the app's own data contradicts is wrong, and the app "
            f"cannot report it: nothing raised and no `st.error` was shown.")


#: A chart with one or two points can be flat for honest reasons. Below this
#: many numeric cells the question is not worth asking.
_MIN_CHART_CELLS = 3


def _dead_charts(rec: dict) -> str:
    """The finding for a page whose every chart is flat zero while the page
    itself shows real numbers, or "" when there is nothing to say.

    The mirror of `_dead_figures`, and the witness is swapped: there, the
    charts proved the app had data and the metrics were wrong; here, a metric
    (or a table) proves it and the charts are wrong. Live row 5's third build
    drew `East 0, North 0, South 0` beside a correct `$4,266,000.00`.

    A chart this could not read is never a finding — a harness failure is not
    a verdict — but it is not silently a pass either: it is said in the detail.
    """
    charts = [c for c in (rec.get("charts") or []) if not c.get("unreadable")]
    if not charts:
        return ""
    cells = sum(int(c.get("cells") or 0) for c in charts)
    if cells < _MIN_CHART_CELLS:
        return ""
    if any(int(c.get("nonzero") or 0) for c in charts):
        return ""
    # The page's own claim that it HAS data, made somewhere other than a chart.
    figures = [f for f in (rec.get("metrics") or [])
               if not _is_blank_figure(f.get("value", ""))]
    if not figures:
        return ""
    empty = sorted({a for c in charts for a in (c.get("empty_axes") or [])})
    said = ", ".join(f"{f.get('label') or 'a metric'} = `{f.get('value')}`"
                     for f in figures[:3])
    return (f"every chart on the page is flat zero across {cells} value(s) "
            f"while the page itself reports {said}. The charts contradict the "
            f"app's own numbers, and nothing raised: a column the drawing code "
            f"could not find was most likely filled in with zeros."
            + (f" These axes are entirely empty: {', '.join(empty)}." if empty
               else ""))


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
        write_text_nofollow(probe, _HARNESS)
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
        # Asked only of a page that neither raised nor said it failed: when it
        # did either, the cause is already in the findings and this would only
        # repeat it in a weaker voice.
        if not rec.get("exceptions") and not rec.get("errors"):
            dead = _dead_figures(rec) or _dead_charts(rec)
            if dead:
                findings.append(f"`{path}` {dead}")
                targets.setdefault(path, []).append(dead)
                # NOT fatal. The page loads, renders and responds; what is
                # wrong is what it says. `functional_verdict` answers "did we
                # ship something that cannot work", and this app runs.

    detail = (f"ran {len(scripts)} Streamlit script(s): {', '.join(scripts)}; "
              f"clicked {clicked} button(s)")
    # A chart this could not read is a hole in the evidence, and a hole is not
    # a pass. Said out loud rather than left to be inferred from silence.
    unreadable = [c["unreadable"] for r in payload.get("scripts", [])
                  for c in (r.get("charts") or []) if c.get("unreadable")]
    if unreadable:
        detail += f"; {len(unreadable)} chart(s) could not be read ({unreadable[0][:80]})"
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
