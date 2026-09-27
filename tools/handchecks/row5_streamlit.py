"""
Hand-check of row 5 (Streamlit) — what a person sees when they open the page.

Two halves, deliberately.

**The server half** is what a user actually does: `streamlit run app.py`, then
open the page. It is the only part that is fully independent of the platform's
own `streamlit_smoke`, which drives `AppTest` inside the sandbox.

**The render half** uses `AppTest` too, but on the HOST — the machine of
someone who downloaded the ZIP — and asserts on VALUES rather than on the
absence of an exception: the money in the metrics has to equal the sum of the
app's own data, and changing the region has to change it. Row 5's previous
attempt rendered "Failed to load data: DataFrame must contain a 'sales' column"
and every naive check passed it, which is why nothing here is satisfied by a
page that loads. See [[a-rendered-error-is-not-a-pass]].

Two mistakes from `row6_dash.py` are worth not repeating: `json.dumps` escapes
non-ASCII, and plotly serializes numeric arrays as base64 `bdata`, so `len()`
on a trace's `y` counts KEYS.
"""
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import sandbox  # noqa: E402

#: The build to check. Row 5 has been run more than once, so this is an
#: argument: `python tools/handchecks/row5_streamlit.py <build-dir>`. The
#: default is the build the file was written against.
_DEFAULT = (r"C:\programes\comppython\Aiautonomous\generated_projects"
            r"\monthly_sales_dashboard_1cc0e5bf")
PROJECT = Path(sys.argv[1] if len(sys.argv) > 1 else _DEFAULT)
PYTHON = sys.executable
PORT = sandbox.free_port()
BASE = f"http://127.0.0.1:{PORT}"

results = []


def check(name, ok, detail=""):
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}]  {name}" + (f"  {detail}" if detail else ""))


def money(text):
    """'$1,234.50' -> 1234.5. Returns None when it is not a number at all."""
    cleaned = re.sub(r"[^\d.]", "", str(text or ""))
    try:
        return float(cleaned)
    except ValueError:
        return None


# ── 1. The app really runs as a server ────────────────────────────────────────
print("\n[1] streamlit run — the way the README says to start it")

# A scrubbed environment (no operator keys), output to a log file, and the
# process tree killed at exit even if this script raises.
#
# Bound to 127.0.0.1, where free_port() checked: by default Streamlit binds
# every interface, IPv6 too, and failed "Port 49723 is not available" on a
# port that was free on IPv4 (2026-09-27). A lost race gets a fresh port.
for _attempt in range(3):
    proc = sandbox.host_process(
        [PYTHON, "-m", "streamlit", "run", "app.py",
         "--server.headless", "true", "--server.port", str(PORT),
         "--server.address", "127.0.0.1",
         "--browser.gatherUsageStats", "false"],
        cwd=PROJECT)
    page = None
    for _ in range(90):
        time.sleep(1)
        try:
            with urllib.request.urlopen(BASE + "/", timeout=10) as r:
                status, page = r.status, r.read().decode("utf-8", "replace")
            break
        except (urllib.error.URLError, ConnectionError):
            if proc.poll() is not None:
                break
    if page is not None or "is not available" not in proc.output(2000):
        break
    proc.close()
    PORT = sandbox.free_port()
    BASE = f"http://127.0.0.1:{PORT}"
    print(f"  (port taken; retrying on {PORT})")
try:

    if page is None:
        check("the server starts and serves its page", False, proc.output(800))
    else:
        check("the server starts and serves its page", status == 200, str(status))
        try:
            with urllib.request.urlopen(BASE + "/_stcore/health", timeout=10) as r:
                health = r.read().decode().strip()
        except Exception as e:
            health = f"unreachable: {e}"
        check("...and reports itself healthy", health == "ok", health)
        # NOT the app's title: Streamlit serves a fixed shell and sets the
        # title from the script over the websocket, so the app's name is not in
        # this HTML at all. Asserting on it failed against a working server —
        # the check was wrong, not the page.
        check("...and what it serves is the Streamlit app shell",
              'id="root"' in page and "streamlit" in page.lower(), page[:200])
finally:
    proc.close()


# ── 2. What is actually on the page ───────────────────────────────────────────
print("\n[2] The rendered page, on this machine, checked against the app's own data")

sys.path.insert(0, str(PROJECT))
from streamlit.testing.v1 import AppTest  # noqa: E402

# The reference dataset must be the one THE PAGE USES, and finding it is not
# a matter of guessing a module name. Three builds of this row put it in three
# places — `analysis.py`, `data.py`, and then a private `_load_sample_data`
# defined inside `app.py` itself, with the logic module never called at all.
# Preferring a module made this file report that a correct page showed the
# wrong total (2026-09-22): it compared what the app drew against a function
# the app does not use. APP.PY IS ASKED FIRST.
import ast          # noqa: E402
import importlib    # noqa: E402

_LOADER_NAMES = ("_load_sample_data", "load_sample_data", "load_data",
                 "get_sample_data", "sample_data", "load_sales_data")


def _app_namespace():
    """`app.py`'s imports and function definitions, with nothing else run.

    The module-level Streamlit calls are dropped, so this is importable
    outside a Streamlit runtime; the functions it defines are the real ones.
    """
    tree = ast.parse((PROJECT / "app.py").read_text(encoding="utf-8"))
    keep = [n for n in tree.body
            if isinstance(n, (ast.Import, ast.ImportFrom, ast.FunctionDef,
                              ast.AsyncFunctionDef, ast.ClassDef))]
    namespace = {"__name__": "_app_defs", "__file__": str(PROJECT / "app.py")}
    exec(compile(ast.Module(body=keep, type_ignores=[]), "app.py", "exec"),
         namespace)
    return namespace


load_sample_data = None
_where = ""
try:
    _ns = _app_namespace()
except Exception as _e:
    _ns = {}
    print(f"  (app.py's own definitions could not be read: {_e})")
for _name in _LOADER_NAMES:
    if callable(_ns.get(_name)):
        load_sample_data, _where = _ns[_name], f"app.py:{_name}"
        break


def _app_literal_data():
    """A fourth place (build `8e960820`, 2026-09-27): a module-level literal in
    app.py, `DATA = [{"month": ..., "region": ..., "sales": ...}, ...]`, with an
    `analysis.py` beside it holding a DIFFERENT dataset the page never imports.
    `(name, loader)` for the first literal that is a table with `sales`."""
    import pandas as _pd
    tree = ast.parse((PROJECT / "app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            continue
        try:
            value = ast.literal_eval(node.value)
            frame = _pd.DataFrame(value)
        except Exception:
            continue
        if "sales" in frame.columns and len(frame):
            return node.targets[0].id, (lambda v=value: _pd.DataFrame(v))
    return None, None


def _app_imported_modules():
    """The project modules app.py imports: the only other places its data can
    come from. A module it does not import is not the page's data, whatever it
    is called (`analysis.load_sample_data` in `8e960820` was dead code)."""
    tree = ast.parse((PROJECT / "app.py").read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".")[0])
    return names


if load_sample_data is None:
    try:
        _lit_name, _lit = _app_literal_data()
    except Exception:
        _lit_name, _lit = None, None
    if _lit is not None:
        load_sample_data, _where = _lit, f"app.py:{_lit_name} (a literal)"
if load_sample_data is None:
    _imported = _app_imported_modules()
    for _mod in sorted(q.stem for q in PROJECT.glob("*.py")):
        if _mod in ("app", "__init__", "tests") or _mod not in _imported:
            continue
        try:
            _m = importlib.import_module(_mod)
        except Exception:
            continue
        for _name in _LOADER_NAMES:
            if callable(getattr(_m, _name, None)):
                load_sample_data, _where = getattr(_m, _name), f"{_mod}.{_name}"
                break
        if load_sample_data is not None:
            break
print(f"  (sample data from {_where or 'nowhere'})")
check("the project exposes the sample data its page is built on",
      load_sample_data is not None,
      str(sorted(q.name for q in PROJECT.glob("*.py"))))

data = load_sample_data()
expected_total = float(data["sales"].sum())
expected_avg = float(data["sales"].mean())

# Is the reference usable at all? Build `2c7002df` (2026-09-22) builds its
# "sample" data with `np.random.rand()` and NO seed, so calling the loader a
# second time — which is what this file does — produces different numbers than
# the page is showing. The page was self-consistent and correct; the
# comparison below was not. THIRD time today the instrument was wrong rather
# than the code, so it now asks the question instead of assuming.
_second = load_sample_data()
DETERMINISTIC = abs(float(_second["sales"].sum()) - expected_total) < 0.01
# A dashboard of "monthly sales" whose totals change every time it is opened
# is reported — the row's prompt says it SHIPS a sample dataset — but it is a
# judgement, not arithmetic, and it is kept separate from the hard checks.
check("the sample data is the same every run, so the page can be verified",
      DETERMINISTIC,
      "the loader is random and unseeded: two calls gave "
      f"{expected_total:,.2f} and {float(_second['sales'].sum()):,.2f}"
      if not DETERMINISTIC else "")

at = AppTest.from_file(str(PROJECT / "app.py"), default_timeout=90).run()

check("the script runs to the end without raising",
      not at.exception, str([e.value for e in at.exception])[:300])
# The defect row 5's previous attempt shipped: a page that catches its own
# failure, renders an apology and looks fine to anything counting exceptions.
check("no error message is shown to the user",
      not at.error, str([e.value for e in at.error])[:300])

check("it shows the two metrics the prompt asked for", len(at.metric) >= 2,
      f"{len(at.metric)} metric(s)")
labels = [m.label for m in at.metric]
values = [money(m.value) for m in at.metric]
check("...labelled Total and Average",
      any("Total" in l for l in labels) and any("Average" in l for l in labels),
      str(labels))
# `all([])` is True, so this used to PASS on a page with NO metrics at all —
# found on 2026-09-22 against a build that rendered none. An empty list is the
# absence of evidence, never the presence of a number.
check("...showing real money, not zero or a dash",
      bool(values) and all(v is not None and v > 0 for v in values),
      str([m.value for m in at.metric]) or "no metrics rendered")


def _labelled(word):
    """The value of the metric whose label carries `word`, or None."""
    for label, value in zip(labels, values):
        if word in (label or ""):
            return value
    return None


total_shown = _labelled("Total")
avg_shown = _labelled("Average")
# Reported, never raised: a missing metric is a finding, and a traceback here
# would hide every check below it.
if DETERMINISTIC:
    check("the total EQUALS the sum of the app's own data",
          total_shown is not None and abs(total_shown - expected_total) < 0.01,
          f"shown {total_shown} vs data {expected_total}")
else:
    # The reference cannot be recomputed, so the page is measured against
    # ITSELF instead of being given a free pass. This still catches both
    # defect classes this row has shipped: `$0.00` beside real charts, and
    # flat charts beside a real metric.
    check("the total is a real number the page stands behind "
          "(the loader is random, so it cannot be recomputed)",
          total_shown is not None and total_shown > 0, str(total_shown))
if DETERMINISTIC:
    check("the average EQUALS the mean of the app's own data",
          avg_shown is not None and abs(avg_shown - expected_avg) < 0.01,
          f"shown {avg_shown} vs data {expected_avg}")
else:
    check("the average is consistent with the total the page shows",
          avg_shown is not None and total_shown is not None
          and 0 < avg_shown <= total_shown,
          f"average {avg_shown} vs total {total_shown}")

# The prompt: "It must show the sample data straight away, before anything is
# uploaded or chosen." That is this check, and it is the one the shape exists
# to satisfy.
check("all of this is on the FIRST render, before anything is chosen",
      bool(total_shown) and total_shown > 0 and not at.error,
      "nothing but a prompt to click" if not total_shown else "")

_CHART_KINDS = ("plotly_chart", "arrow_vega_lite_chart", "vega_lite_chart",
                "arrow_line_chart", "line_chart", "bar_chart", "altair_chart",
                "deck_gl_json_chart", "graphviz_chart", "pyplot")
_charts = sum(len(at.get(k)) for k in _CHART_KINDS)
check("it shows the two charts the prompt asked for", _charts >= 2,
      f"{_charts} chart(s): " + str({k: len(at.get(k)) for k in _CHART_KINDS
                                     if at.get(k)}))

# COUNTING A CHART IS NOT CHECKING IT. Build `826296e3` (2026-09-22) rendered
# two charts of pure zeros — bar: East 0, North 0, South 0; line: NaT 0 — on
# data totalling $4,266,000, because `analysis.sales_by_region` returns a
# `total_sales` column while `app.py` reads `["sales"]` and its own guard
# (`if "sales" not in cols: df["sales"] = 0`) filled the gap with zeros. No
# exception, no st.error, correct METRICS beside them, and this file reported
# 18/18. The numbers inside the charts are read here for that reason.
def _plotly_series(spec):
    """`{name: [values]}` for one plotly figure's traces.

    plotly 6+ serializes a numeric array as `{"dtype": "f8", "bdata": "<b64>"}`,
    so reading `trace["y"]` as a list gets a DICT and `len()` of it counts KEYS
    — the mistake `row6_dash.py` made and documented. Decoded properly here.
    """
    import base64
    import json as _json
    import numpy as np

    out = {}
    figure = _json.loads(spec)
    for i, trace in enumerate(figure.get("data") or []):
        if not isinstance(trace, dict):
            continue
        for axis in ("x", "y", "z", "values"):
            value = trace.get(axis)
            if isinstance(value, dict) and "bdata" in value:
                value = np.frombuffer(base64.b64decode(value["bdata"]),
                                      dtype=value.get("dtype", "f8")).tolist()
            if isinstance(value, list) and value:
                out[f"trace{i}.{axis}"] = value
    return out


def chart_frames(app_test):
    """Every rendered chart's data, as DataFrames.

    Both serializations, because this row has been built with BOTH: st.bar_chart
    and st.line_chart ship Arrow (vega-lite), st.plotly_chart ships a JSON spec.
    A reader that knew only one FAILED the plotly build whose charts were
    correct — measured on `1cc0e5bf`, 2026-09-22, before this was believed.
    """
    import pandas as pd
    import pyarrow as pa
    out = []
    for tree in (app_test.main, app_test.sidebar):
        for node in tree:
            proto = getattr(node, "proto", None)
            if proto is None:
                continue
            blobs = []
            data = getattr(proto, "data", None)
            if getattr(data, "data", b""):
                blobs.append(data.data)
            for dataset in getattr(proto, "datasets", []) or []:
                if getattr(dataset.data, "data", b""):
                    blobs.append(dataset.data.data)
            for blob in blobs:
                out.append(pa.ipc.open_stream(pa.BufferReader(blob))
                           .read_all().to_pandas())
            spec = getattr(proto, "spec", "")
            if isinstance(spec, str) and '"data"' in spec:
                series = _plotly_series(spec)
                if series:
                    out.append(pd.DataFrame(
                        {k: pd.Series(v) for k, v in series.items()}))
    return out


try:
    frames = chart_frames(at)
    decoded = True
except Exception as e:                      # a harness failure is not a pass
    frames, decoded = [], False
    check("the rendered charts can be read at all", False, f"{type(e).__name__}: {e}")

if decoded:
    check("the charts carry data, not just a place on the page",
          bool(frames), f"{len(frames)} chart dataset(s)")
    sums = {}
    for i, frame in enumerate(frames):
        for column in frame.columns:
            series = frame[column]
            if str(series.dtype).startswith(("int", "float")):
                sums[f"chart{i}.{column}"] = float(series.fillna(0).sum())
    check("at least one chart shows a NON-ZERO value",
          any(v != 0 for v in sums.values()), str(sums))
    # Both charts the prompt asks for — by region, over time — are partitions
    # of the same sales, so each totals the whole dataset. When the loader is
    # random the reference is useless, but the PAGE's own metric is not: a
    # chart that disagrees with the number printed above it is the defect
    # `826296e3` shipped, and this catches it either way.
    _target = expected_total if DETERMINISTIC else total_shown
    check("a chart's values add up to the total the page itself shows"
          if not DETERMINISTIC else "a chart's values add up to the app's own total",
          _target is not None
          and any(abs(v - _target) < 0.01 for v in sums.values()),
          f"{sums} vs {'data' if DETERMINISTIC else 'the page'} total {_target}")
    nulls = [f"chart{i}.{c}" for i, f in enumerate(frames) for c in f.columns
             if f[c].isna().all() and len(f)]
    check("no chart axis is entirely empty", not nulls, str(nulls))

check("there is a region filter", len(at.selectbox) >= 1, f"{len(at.selectbox)} selectbox(es)")
check("there is a recalculate button — the feature feature_coverage says is missing",
      len(at.button) >= 1 and any("ecalculate" in (b.label or "") for b in at.button),
      str([b.label for b in at.button]))

# A control that changes nothing is a picture of a dashboard.
region = sorted(data["region"].unique())[0]
at2 = AppTest.from_file(str(PROJECT / "app.py"), default_timeout=90).run()
at2.selectbox[0].select(region).run()
at2.button[0].click().run()
region_total = money(at2.metric[0].value) if at2.metric else None
expected_region = float(data[data["region"] == region]["sales"].sum())
if DETERMINISTIC:
    check(f"choosing {region} and pressing Recalculate narrows the total",
          region_total is not None and abs(region_total - expected_region) < 0.01,
          f"shown {region_total} vs {region} total {expected_region}")
else:
    # With a random loader the exact figure cannot be predicted, but the
    # CONTROL still has to do something: one region out of several must show
    # less than all of them, and it must be a real number.
    check(f"choosing {region} and pressing Recalculate changes the total",
          region_total is not None and region_total > 0
          and total_shown is not None and region_total < total_shown,
          f"{region} {region_total} vs all {total_shown}")
# Measured against the app's own data rather than against `total_shown`, which
# is None when the first render showed nothing: a page that renders only after
# a click is a separate finding above, and it must not make this one unaskable.
check("...and that is genuinely less than the all-regions total",
      region_total is not None
      and region_total < (expected_total if DETERMINISTIC else total_shown),
      f"{region_total} vs {expected_total if DETERMINISTIC else total_shown}")
check("...with no error raised by the interaction",
      not at2.exception and not at2.error,
      str([e.value for e in at2.error] + [e.value for e in at2.exception])[:300])

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
sys.exit(1 if bad else 0)
