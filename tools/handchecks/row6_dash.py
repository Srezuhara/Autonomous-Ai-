"""
Hand-check of row 6 (Dash) — what a person sees when they open the page.

Not a re-run of dash_smoke. This starts the app, opens the page over HTTP, and
then fires the callbacks with the values the LAYOUT starts with — the state of
the app one second after it loads, before anyone touches a control. It then
looks at what came back: real numbers in the stats panel and real points on
the chart, or an apology.

It reads ANY build of row 6. The first version was written against
`0fa68934` and hard-coded its component ids, its title and the positions of
its controls in the layout tree; on a new build every one of those would have
failed as the instrument's defect, not the build's ([[a-checker-is-a-hypothesis]],
row 8 on 2026-09-27). Controls are now found by TYPE (a Dropdown, a
RangeSlider/Slider, a `figure` output, a `children` output) from
`/_dash-layout` and `/_dash-dependencies`, the way dash_smoke finds them.

The bar's honesty clause is "zero rows verified but broken on hand-check", and
[[a-rendered-error-is-not-a-pass]] is why this asserts on the CONTENT and not
on a 200. Counting is not checking: the statistics panel is compared with the
points on the chart for the same selection — two outputs of the app itself,
so no reference data of this script's can be the thing that is wrong.
"""
import base64
import json
import re
import struct
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import sandbox  # noqa: E402
from tools.build_shape import detect_shapes  # noqa: E402
from tools.runtime_smoke import _module_name_for  # noqa: E402

_DEFAULT = r"C:\programes\comppython\Aiautonomous\generated_projects\city_temp_explorer_0fa68934"
PROJECT = Path(sys.argv[1] if len(sys.argv) > 1 else _DEFAULT).resolve()
PYTHON = sys.executable
PORT = sandbox.free_port()
BASE = f"http://127.0.0.1:{PORT}"

results = []


def check(name, ok, detail=""):
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}]  {name}" + (f"  {detail}" if detail else ""))


def finish():
    bad = [r for r in results if not r[0]]
    print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
    sys.exit(1 if bad else 0)


def values(trace, axis):
    """
    The values a plotly trace carries on an axis, as floats where they are numbers.

    plotly 6+ serializes a numeric array as {"dtype": "f8", "bdata": "<base64>"}
    rather than as a list. `len()` on that is 2 — the number of KEYS — which is
    what the first version of this hand-check reported for a twelve-month
    chart, and it would have called a working dashboard broken.
    """
    raw = (trace or {}).get(axis)
    if isinstance(raw, dict) and "bdata" in raw:
        dtype = raw.get("dtype", "f8")
        fmt = {"f8": "d", "f4": "f", "i1": "b", "u1": "B", "i2": "h", "u2": "H",
               "i4": "i", "u4": "I", "i8": "q", "u8": "Q"}.get(dtype, "d")
        data = base64.b64decode(raw["bdata"])
        n = len(data) // struct.calcsize(fmt)
        return list(struct.unpack(f"<{n}{fmt}", data[: n * struct.calcsize(fmt)]))
    return list(raw or [])


def texts(node):
    """Every string a Dash component tree would put on the screen."""
    if isinstance(node, str):
        return [node]
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return [str(node)]
    if isinstance(node, list):
        return [t for x in node for t in texts(x)]
    if isinstance(node, dict):
        props = node.get("props")
        if isinstance(props, dict):
            return texts(props.get("children"))
        return [t for v in node.values() for t in texts(v)]
    return []


def walk(node, found):
    """id -> (type, props) for every component in the layout."""
    if isinstance(node, dict):
        props = node.get("props", {})
        if isinstance(props, dict):
            if isinstance(props.get("id"), str):
                found[props["id"]] = (node.get("type", ""), props)
            for v in props.values():
                walk(v, found)
    elif isinstance(node, list):
        for x in node:
            walk(x, found)
    return found


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return r.status, r.read().decode("utf-8", "replace")


def parse_outputs(out):
    parts = out.strip(".").split("...") if out.startswith("..") else [out]
    return [tuple(p.rsplit(".", 1)) for p in parts]


def fire(dep, components, override):
    """
    Fire one callback exactly as the browser does, with each input at its
    layout value unless `override` names it. Returns (status, {(id, prop): value}).
    """
    def vals(items):
        return [{"id": i["id"], "property": i["property"],
                 "value": override.get(i["id"], components.get(i["id"], ("", {}))[1].get(i["property"]))}
                for i in items]
    outs = parse_outputs(dep["output"])
    multi = dep["output"].startswith("..")
    o = [{"id": i, "property": p} for i, p in outs]
    inputs = vals(dep.get("inputs", []))
    body = json.dumps({
        "output": dep["output"], "outputs": o if multi else o[0],
        "inputs": inputs, "state": vals(dep.get("state", [])),
        "changedPropIds": [f"{i['id']}.{i['property']}" for i in inputs],
    }).encode()
    req = urllib.request.Request(BASE + "/_dash-update-component", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, raw = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, {}
    if status == 204 or not raw:
        return status, {}
    resp = json.loads(raw).get("response", {})
    return status, {(i, p): resp.get(i, {}).get(p) for i, p in outs}


def numbers(text):
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", text)]


def shown(value, text):
    """Is `value` on the panel, at whatever precision the panel rounds to?"""
    for tok in re.findall(r"-?\d+(?:\.\d+)?", text):
        places = len(tok.split(".")[1]) if "." in tok else 0
        if abs(float(tok) - value) <= 0.5 * 10 ** -places + 1e-9:
            return True
    return False


# ── which module is the app ──────────────────────────────────────────────────
shapes = detect_shapes(PROJECT, rel_to=PROJECT)
if not shapes.dash_entries:
    check("the project has a Dash app bound at module level", False, shapes.describe())
    finish()
ENTRY = PROJECT / shapes.dash_entries[0]
MODULE, RUN_DIR = _module_name_for(ENTRY)
print(f"  project: {PROJECT.name}  entry: {shapes.dash_entries[0]}  module: {MODULE}")

RUNNER = f"""
import importlib, sys
sys.path.insert(0, r"{RUN_DIR}")
from dash import Dash
m = importlib.import_module({MODULE!r})
app = next(v for v in vars(m).values() if isinstance(v, Dash))
app.run(host="127.0.0.1", port={PORT}, debug=False)
"""

# A scrubbed environment (no operator keys), output to a log file, and the
# process tree killed at exit even if this script raises.
proc = sandbox.host_process([PYTHON, "-c", RUNNER], cwd=RUN_DIR)
try:
    page = None
    for _ in range(60):
        time.sleep(1)
        try:
            status, page = get("/")
            break
        except (urllib.error.URLError, ConnectionError):
            if proc.poll() is not None:
                break

    if page is None:
        check("the app starts and serves its page", False, proc.output(800))
    else:
        check("the app starts and serves its page", status == 200, str(status))

        status, layout = get("/_dash-layout")
        doc = json.loads(layout)
        components = walk(doc, {})
        words = " ".join(texts(doc))
        check("the layout is served, and it is the app, not a Dash error screen",
              status == 200 and len(components) >= 3 and "Traceback" not in layout,
              f"{len(components)} component(s); {words[:120]!r}")

        _, deps_raw = get("/_dash-dependencies")
        deps = [d for d in json.loads(deps_raw) if not d.get("clientside_function")]

        def typed(*kinds):
            ids = {i["id"] for d in deps for i in d.get("inputs", []) if isinstance(i["id"], str)}
            return [c for c in ids if components.get(c, ("",))[0] in kinds]

        dropdowns = typed("Dropdown")
        sliders = typed("RangeSlider", "Slider")
        check("a DROPDOWN drives a callback (choose the city)", bool(dropdowns), str(dropdowns))
        check("a SLIDER drives a callback (choose the range of months)", bool(sliders),
              str([(s, components[s][0]) for s in sliders]))

        fig_deps = [d for d in deps if any(p == "figure" for _, p in parse_outputs(d["output"]))]
        stat_deps = [d for d in deps if any(p == "children" for _, p in parse_outputs(d["output"]))]
        check("a callback draws a CHART and one fills a text panel (the statistics)",
              bool(fig_deps) and bool(stat_deps),
              f"figure: {[d['output'] for d in fig_deps]}  text: {[d['output'] for d in stat_deps]}")

        blanks = [f"{i['id']}.{i['property']}" for d in deps for i in d.get("inputs", [])
                  if components.get(i["id"], ("", {}))[1].get(i["property"]) in (None, "", [])]
        check("every control starts with a real value, not blank", not blanks, str(blanks))

        if not (dropdowns and sliders and fig_deps and stat_deps):
            raise SystemExit  # nothing below can be asked; the FAILs above say why

        city_id, slider_id = dropdowns[0], sliders[0]
        city = components[city_id][1].get("value")
        slider_type, slider = components[slider_id]
        months = slider.get("value")
        print(f"  on load: {city_id}={city!r}  {slider_id}={months!r} ({slider_type})")

        def figure(override):
            for d in fig_deps:
                st, out = fire(d, components, override)
                for (_, p), v in out.items():
                    if p == "figure":
                        return st, v or {}
            return st, {}

        def panel(override):
            best = (0, "")
            for d in stat_deps:
                st, out = fire(d, components, override)
                for (_, p), v in out.items():
                    if p == "children":
                        t = " ".join(texts(v))
                        if len(numbers(t)) > len(numbers(best[1])):
                            best = (st, t)
            return best

        status, stats = panel({})
        check("the statistics panel answers on load", status == 200, str(status))
        check("...with numbers, not an apology",
              len(numbers(stats)) >= 3 and not re.search(r"no data|error|invalid", stats, re.I),
              stats[:300])
        check("...and the three statistics the prompt asked for (min, max, average)",
              all(re.search(w, stats, re.I) for w in (r"\bmin", r"\bmax", r"\b(avg|average|mean)")),
              stats[:300])

        status, fig = figure({})
        traces = fig.get("data") or []
        ys = [float(v) for v in values(traces[0], "y")] if traces else []
        if isinstance(months, list) and len(months) == 2:
            want = int(months[1] - months[0]) // int(slider.get("step") or 1) + 1
        else:
            want = None
        check("the chart answers on load", status == 200 and bool(traces), f"{status}, {len(traces)} trace(s)")
        check("...with one real point per month in the starting range",
              bool(ys) and (want is None or len(ys) == want), f"{len(ys)} point(s), range {months}")

        # The panel against the chart: the same selection, two outputs.
        if ys:
            lo, hi, avg = min(ys), max(ys), sum(ys) / len(ys)
            missing = [n for n, v in (("min", lo), ("max", hi), ("average", avg)) if not shown(v, stats)]
            check("the panel's min / max / average match the points on the chart",
                  not missing,
                  f"chart says min={lo:.2f} max={hi:.2f} avg={avg:.2f}; panel {stats[:160]!r}"
                  + (f"; not on the panel: {missing}" if missing else ""))

        # A control actually changing something is the difference between a
        # dashboard and a picture of one.
        if slider_type == "RangeSlider" and isinstance(months, list):
            a = slider.get("min", months[0])
            narrow = [a, a + 2 * (slider.get("step") or 1)]
            _, fig2 = figure({slider_id: narrow})
            n2 = len(values((fig2.get("data") or [{}])[0], "y"))
            check(f"moving the slider changes the chart ({narrow} is 3 months)", n2 == 3,
                  f"{n2} point(s)")
        else:
            check("the slider selects a RANGE of months", False,
                  f"it is a {slider_type} with value {months!r}")

        opts = components[city_id][1].get("options") or []
        opts = [o.get("value") if isinstance(o, dict) else o for o in opts]
        other = next((o for o in opts if o != city), None)
        if other is None:
            check("the dropdown offers more than one city", False, str(opts))
        else:
            _, stats2 = panel({city_id: other})
            _, fig3 = figure({city_id: other})
            ys3 = values((fig3.get("data") or [{}])[0], "y")
            check(f"choosing another city ({other!r}) changes the statistics and the chart",
                  stats2 != stats and ys3 != ys, f"{stats2[:160]!r}")
            check("the dropdown offers the five cities the prompt asked for", len(opts) >= 5,
                  str(opts))
except SystemExit:
    pass
finally:
    # Nothing the app printed should look like a crash.
    proc.stop()
    out = proc.output(20000)
    check("the app logged no traceback while serving", "Traceback" not in out, out[-500:])
    proc.close()

finish()
