"""
api_platform/step_plan.py — which steps a build has, and which of them to show.

The pipeline stores every step event with a SLOT number (1..9), and several
slots carry more than one agent: frontend_generator and frontend_debugger share
5, tester and remediation share 8, documenter and session_context share 9. The
page used to count slots in one place and events in another, so a finished
build read "9 of 9" in the header and "12 / 9" in the summary box.

The slot numbers stay exactly as they are stored — old builds have them, and
`get_build_progress` orders by them. What changes is that every consumer now
reads a build's steps through ONE rule, matched by `step_name`:

  * a build has a PLAN: an ordered list of steps, some of them optional;
  * a step is shown when it is required, or when it actually started;
  * a step whose latest event is `skipped` is not shown and not counted;
  * an event whose name is not in the plan is shown after the plan's rows,
    so an unknown step is never silently dropped.

`frontend/src/lib/steps.ts` implements the same rule for the live page. The two
must agree; test_step_plan.py and steps.test.ts pin the same cases.
"""

from __future__ import annotations

#: Statuses that mean the step finished. `failed` is terminal but not finished.
FINISHED = ("done", "done_with_context")

#: The runner's pipeline-level events ("complete", "error") use slot -1. They
#: describe the build, not a step.
TERMINAL_SLOT = -1

FRESH_PLAN: list[dict] = [
    {"key": "intent_analyzer",    "label": "Intent Analyzer",     "optional": False},
    {"key": "planner",            "label": "Planner",             "optional": False},
    {"key": "architect",          "label": "Architect",           "optional": False},
    {"key": "backend_developer",  "label": "Backend Developer",   "optional": False},
    {"key": "frontend_generator", "label": "Frontend Developer",  "optional": False},
    # Runs `tsc` on a frontend/ folder; most builds have none.
    {"key": "frontend_debugger",  "label": "Frontend Type Check", "optional": True},
    {"key": "debugger",           "label": "Debugger",            "optional": False},
    {"key": "reviewer",           "label": "Reviewer",            "optional": False},
    {"key": "tester",             "label": "Tester",              "optional": False},
    # Emits only when verification found something to repair.
    {"key": "remediation",        "label": "Remediation",         "optional": True},
    {"key": "documenter",         "label": "Documenter",          "optional": False},
    # Written only for a build that stopped early or finished with issues.
    {"key": "session_context",    "label": "Session Context",     "optional": True},
]

REFINE_PLAN: list[dict] = [
    {"key": "clone_parent",     "label": "Clone Parent",     "optional": False},
    {"key": "change_planner",   "label": "Change Planner",   "optional": False},
    {"key": "refine_generator", "label": "Refine Generator", "optional": False},
    {"key": "remediation",      "label": "Remediation",      "optional": True},
    {"key": "regression_gate",  "label": "Regression Gate",  "optional": False},
]

REMIX_PLAN: list[dict] = [
    {"key": "remix_copy", "label": "Remix Copy", "optional": False},
    {"key": "reverify",   "label": "Reverify",   "optional": False},
]

_REFINE_NAMES = {"clone_parent", "change_planner", "refine_generator",
                 "regression_gate"}
_REMIX_NAMES = {"remix_copy", "reverify"}


def _name(event: dict) -> str:
    return event.get("step_name") or event.get("name") or ""


def _is_step(event: dict) -> bool:
    try:
        return int(event.get("step", 0)) > 0
    except (TypeError, ValueError):
        return False


def label_for(key: str) -> str:
    for plan in (FRESH_PLAN, REFINE_PLAN, REMIX_PLAN):
        for entry in plan:
            if entry["key"] == key:
                return entry["label"]
    return key.replace("_", " ").title()


def plan_for(events: list[dict], parent_build_id: str | None = None) -> list[dict]:
    """The plan of the build these events belong to.

    Read from the events first: they say what actually ran. Before the first
    event, a build with a parent is a refine (or a repair, which runs the
    refine path); a remix cannot be told apart yet and briefly shows the fresh
    plan, which its first event — sent within a second — corrects.
    """
    names = {_name(e) for e in events if _is_step(e)}
    if names & _REMIX_NAMES:
        return REMIX_PLAN
    if names & _REFINE_NAMES:
        return REFINE_PLAN
    if parent_build_id and not names:
        return REFINE_PLAN
    return FRESH_PLAN


def visible_rows(events: list[dict], plan: list[dict]) -> list[dict]:
    """The rows to show, in order, each with its latest status.

    `events` is in stored order (oldest last per step); the LAST event for a
    name is its current status.
    """
    latest: dict[str, str] = {}
    order: list[str] = []
    for e in events:
        if not _is_step(e):
            continue
        name = _name(e)
        if not name:
            continue
        if name not in latest:
            order.append(name)
        latest[name] = e.get("status") or "pending"

    rows: list[dict] = []
    planned = set()
    for entry in plan:
        key = entry["key"]
        planned.add(key)
        status = latest.get(key)
        if status == "skipped":
            continue
        if status is None and entry.get("optional"):
            continue
        rows.append({"key": key, "label": entry["label"],
                     "status": status or "pending"})
    for name in order:
        if name in planned or latest[name] == "skipped":
            continue
        rows.append({"key": name, "label": label_for(name),
                     "status": latest[name]})

    for i, row in enumerate(rows, start=1):
        row["position"] = i
    return rows


def count_finished(rows: list[dict]) -> int:
    return sum(1 for r in rows if r["status"] in FINISHED)
