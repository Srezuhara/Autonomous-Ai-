"""
Hand-check of row 6 (Dash) — what a person sees when they open the page.

Not a re-run of dash_smoke. This starts the app the way its README says to,
opens the page over HTTP, and then fires both callbacks with the values the
LAYOUT starts with — the state of the app one second after it loads, before
anyone touches a control. It then looks at what came back: real numbers in the
stats panel and real points on the chart, or an apology.

The bar's honesty clause is "zero rows verified but broken on hand-check", and
[[a-rendered-error-is-not-a-pass]] is why this asserts on the CONTENT and not
on a 200.
"""
import base64
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT = Path(r"C:\programes\comppython\Aiautonomous\generated_projects\city_temp_explorer_0fa68934")
PYTHON = r"C:\programes\comppython\Aiautonomous\venv\Scripts\python.exe"
PORT = 8751
BASE = f"http://127.0.0.1:{PORT}"

RUNNER = f"""
import sys
sys.path.insert(0, r"{PROJECT}")
from app import app
app.run(host="127.0.0.1", port={PORT}, debug=False)
"""

results = []


def points(trace, axis):
    """
    How many values a plotly trace carries on an axis.

    plotly 6+ serializes a numeric array as {"dtype": "f8", "bdata": "<base64>"}
    rather than as a list. `len()` on that is 2 — the number of KEYS — which is
    what the first version of this hand-check reported for a twelve-month
    chart, and it would have called a working dashboard broken.
    """
    values = trace.get(axis)
    if isinstance(values, dict) and "bdata" in values:
        width = int(values.get("dtype", "f8")[1:])
        return len(base64.b64decode(values["bdata"])) // width
    return len(values or [])


def check(name, ok, detail=""):
    results.append((ok, name, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}]  {name}" + (f"  {detail}" if detail else ""))


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return r.status, r.read().decode("utf-8", "replace")


def fire(output, inputs):
    """Fire a Dash callback exactly as the browser does."""
    body = json.dumps({
        "output": output,
        "outputs": {"id": output.split(".")[0], "property": output.split(".")[1]},
        "inputs": inputs,
        "changedPropIds": [],
    }).encode()
    req = urllib.request.Request(
        BASE + "/_dash-update-component", data=body,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, json.loads(r.read().decode())


proc = subprocess.Popen([PYTHON, "-c", RUNNER], cwd=str(PROJECT),
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        text=True, encoding="utf-8", errors="replace")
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
        out = proc.stdout.read() if proc.stdout else ""
        check("the app starts and serves its page", False, out[-800:])
    else:
        check("the app starts and serves its page", status == 200, str(status))
        check("...and the page is the app, not a Dash error screen",
              "City Temperature Explorer" in page or "dash-renderer" in page,
              page[:200])

        status, layout = get("/_dash-layout")
        check("the layout is served", status == 200, str(status))
        # The two controls feature_coverage said were missing.
        check("the month RANGE SLIDER is in the served layout",
              '"month-slider"' in layout and "RangeSlider" in layout)
        check("the STATISTICS PANEL is in the served layout",
              '"stats-panel"' in layout)

        # The starting state: whatever the layout itself says the controls hold.
        doc = json.loads(layout)
        text = json.dumps(doc)
        city = doc["props"]["children"][1]["props"]["children"][1]["props"]["value"]
        months = doc["props"]["children"][1]["props"]["children"][3]["props"]["value"]
        check("the controls start with real values, not blank",
              bool(city) and months == [1, 12], f"city={city!r} months={months}")

        inputs = [{"id": "city-dropdown", "property": "value", "value": city},
                  {"id": "month-slider", "property": "value", "value": months}]

        status, body = fire("stats-panel.children", inputs)
        # ensure_ascii=False, so the degree sign is the degree sign. The first
        # version of this check matched "\u00b0C" against a json.dumps default,
        # where it is "\\u00b0C" \u2014 and called a working panel broken.
        panel = json.dumps(body, ensure_ascii=False)
        check("the statistics panel answers on load", status == 200, str(status))
        check("...with numbers, not 'No data for selected range'",
              "No data" not in panel and "\u00b0C" in panel, panel[:300])
        check("...and the three statistics the prompt asked for",
              all(w in panel for w in ("Mean", "Min", "Max")), panel[:300])

        status, body = fire("temp-line-chart.figure", inputs)
        fig = body.get("response", {}).get("temp-line-chart", {}).get("figure", {})
        data = fig.get("data") or []
        n = points(data[0], "y") if data else 0
        check("the chart answers on load", status == 200, str(status))
        check("...with twelve months of real points on it", n == 12, f"{n} point(s)")
        check("...labelled with the city that is selected",
              city in json.dumps(fig.get("layout", {})), json.dumps(fig.get("layout", {}))[:200])

        # A control actually changing something is the difference between a
        # dashboard and a picture of one.
        narrow = [{"id": "city-dropdown", "property": "value", "value": city},
                  {"id": "month-slider", "property": "value", "value": [6, 8]}]
        status, body = fire("temp-line-chart.figure", narrow)
        fig2 = body.get("response", {}).get("temp-line-chart", {}).get("figure", {})
        n2 = points((fig2.get("data") or [{}])[0], "y")
        check("moving the slider changes the chart (June-August is 3 months)",
              n2 == 3, f"{n2} point(s)")

        other = [c for c in ("New York", "London", "Tokyo", "Sydney", "Cairo") if c != city][0]
        status, body = fire("stats-panel.children", [
            {"id": "city-dropdown", "property": "value", "value": other},
            {"id": "month-slider", "property": "value", "value": months}])
        panel2 = json.dumps(body, ensure_ascii=False)
        check("choosing another city changes the statistics", panel2 != panel,
              panel2[:200])

    # Nothing the app printed should look like a crash.
    proc.terminate()
    try:
        out = proc.communicate(timeout=10)[0] or ""
    except subprocess.TimeoutExpired:
        proc.kill()
        out = ""
    check("the app logged no traceback while serving",
          "Traceback" not in out, out[-500:])
finally:
    if proc.poll() is None:
        proc.kill()

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
sys.exit(1 if bad else 0)
