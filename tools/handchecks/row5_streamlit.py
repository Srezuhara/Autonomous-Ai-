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
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT = Path(r"C:\programes\comppython\Aiautonomous\generated_projects\monthly_sales_dashboard_1cc0e5bf")
PYTHON = r"C:\programes\comppython\Aiautonomous\venv\Scripts\python.exe"
PORT = 8752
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

proc = subprocess.Popen(
    [PYTHON, "-m", "streamlit", "run", "app.py",
     "--server.headless", "true", "--server.port", str(PORT),
     "--browser.gatherUsageStats", "false"],
    cwd=str(PROJECT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, encoding="utf-8", errors="replace")
try:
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

    if page is None:
        out = proc.stdout.read() if proc.stdout else ""
        check("the server starts and serves its page", False, out[-800:])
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
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ── 2. What is actually on the page ───────────────────────────────────────────
print("\n[2] The rendered page, on this machine, checked against the app's own data")

sys.path.insert(0, str(PROJECT))
from streamlit.testing.v1 import AppTest  # noqa: E402

from analysis import load_sample_data  # noqa: E402

data = load_sample_data()
expected_total = float(data["sales"].sum())
expected_avg = float(data["sales"].mean())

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
check("...showing real money, not zero or a dash",
      all(v is not None and v > 0 for v in values), str([m.value for m in at.metric]))

total_shown = values[labels.index(next(l for l in labels if "Total" in l))]
avg_shown = values[labels.index(next(l for l in labels if "Average" in l))]
check("the total EQUALS the sum of the app's own data",
      abs(total_shown - expected_total) < 0.01,
      f"shown {total_shown} vs data {expected_total}")
check("the average EQUALS the mean of the app's own data",
      abs(avg_shown - expected_avg) < 0.01,
      f"shown {avg_shown} vs data {expected_avg}")

# The prompt: "It must show the sample data straight away, before anything is
# uploaded or chosen." That is this check, and it is the one the shape exists
# to satisfy.
check("all of this is on the FIRST render, before anything is chosen",
      total_shown > 0 and not at.error)

check("it shows the two charts the prompt asked for",
      len(at.get("plotly_chart")) >= 2, f"{len(at.get('plotly_chart'))} chart(s)")

check("there is a region filter", len(at.selectbox) >= 1, f"{len(at.selectbox)} selectbox(es)")
check("there is a recalculate button — the feature feature_coverage says is missing",
      len(at.button) >= 1 and any("ecalculate" in (b.label or "") for b in at.button),
      str([b.label for b in at.button]))

# A control that changes nothing is a picture of a dashboard.
region = sorted(data["region"].unique())[0]
at2 = AppTest.from_file(str(PROJECT / "app.py"), default_timeout=90).run()
at2.selectbox[0].select(region).run()
at2.button[0].click().run()
region_total = money(at2.metric[0].value)
expected_region = float(data[data["region"] == region]["sales"].sum())
check(f"choosing {region} and pressing Recalculate narrows the total",
      region_total is not None and abs(region_total - expected_region) < 0.01,
      f"shown {region_total} vs {region} total {expected_region}")
check("...and that is genuinely less than the all-regions total",
      region_total < total_shown, f"{region_total} vs {total_shown}")
check("...with no error raised by the interaction",
      not at2.exception and not at2.error,
      str([e.value for e in at2.error] + [e.value for e in at2.exception])[:300])

bad = [r for r in results if not r[0]]
print(f"\n{len(results) - len(bad)}/{len(results)} hand-checks passed")
sys.exit(1 if bad else 0)
