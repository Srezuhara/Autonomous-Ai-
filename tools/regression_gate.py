"""
tools/regression_gate.py — a refine may not take away what already worked
=========================================================================

The rule
--------
Every check that was `VERIFIED` on the parent version must still be `VERIFIED`
on the child. Anything else is a regression: the refine kept the version, the
report says exactly what broke, and the lineage's "current" stays on the
parent.

This is the integrity core of Phase 31. A refine is the one operation in the
platform that can make a WORKING project worse, and the only thing standing
between "add a tag filter" and a bookmark manager that no longer boots is this
comparison.

The thing that is easy to get wrong
-----------------------------------
**An unreadable parent record is NOT "nothing passed".**

The gate compares outcomes to outcomes. If the parent's record cannot be
parsed, the natural-looking implementation — parse, get nothing, compare
against nothing — concludes that the parent had no passing checks, so nothing
can possibly have regressed, so the refine is clean. That is a false all-clear
produced by missing evidence, and it is the strongest kind: every subsequent
refine of that lineage inherits it.

It is not hypothetical. `9e0db56c` is in the database right now with a record
cut mid-JSON at 20,000 characters (`_safe_json`, fixed 2026-09-17), and
`/admin/integrity` counts it in its `unreadable` bucket for exactly this
reason. A refine of that build must report NO BASELINE — "I cannot tell you
whether this regressed" — and never "clean".

The same asymmetry runs the other way and is resolved the other way. An
unreadable CHILD record means the child cannot be shown to have preserved
anything, so it is a regression. Missing evidence never favours the artifact.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from tools.verification import EXECUTING_CHECKS, Status

logger = logging.getLogger(__name__)

#: The gate's answers. "I could not tell" is a real outcome and collapsing it
#: into either of the others is the defect this module exists to avoid.
PASS = "pass"
REGRESSED = "regressed"
NO_BASELINE = "no_baseline"
#: Phase 32, found live: a refine whose every edit was refused (or whose plan
#: was empty) changes NOTHING, is never verified, and was gated anyway — so
#: its empty record was read as eight checks lost, and an untouched copy was
#: marked `regressed`. Nothing was compared because nothing changed; that is
#: its own answer, not a regression and not a pass.
UNCHANGED = "unchanged"

#: The regression kind for a route that kept its status and lost its content.
STUBBED_ROUTE = "stubbed_route"
#: ...and for a route that answered on the previous version and is gone. A
#: splice that drops `@app.get('/items')` deletes the endpoint while every
#: remaining route still answers, so no status-based check can see it either.
REMOVED_ROUTE = "removed_route"

#: `runtime_smoke` probes at most this many routes. A child at the cap may
#: simply have pushed a route past it, so absence there proves nothing.
_PROBE_CAP = 25


@dataclass
class Regression:
    """
    One check that was verified on the parent and is not verified on the child.

    `kind` separates cases a single "regressed" label would blur, because the
    report has to be actionable:

    * `broken`      — the check ran and FAILED. Something is wrong with the code.
    * `unevidenced` — NOT_RUN. The check did not get to speak; the code may be
                      fine and nobody knows. A hole in the evidence is not a
                      pass, and it is not a bug report either.
    * `removed`     — NOT_APPLICABLE. The thing the check verified is gone. If
                      the change request asked for that, this is the expected
                      answer and the user can see it and accept it.
    * `missing`     — the child's record does not mention the check at all,
                      which is `unevidenced` with even less to go on.
    * `stubbed_route` — (31.10) the check still PASSES, but a route that
                      answered with content on the previous version answers
                      with nothing here. A handler gutted to `return []` keeps
                      its 200, so no status-based check can see this.
    * `removed_route` — (31.10) a route that answered on the previous version
                      does not exist here. If the change asked for that, this
                      is the expected answer, shown so the user can accept it.
    """

    check: str
    kind: str
    child_status: str
    detail: str = ""
    executing: bool = False

    def describe(self) -> str:
        if self.kind == STUBBED_ROUTE:
            return (f"{self.detail} — the route still answers, so "
                    f"{self.check} stays verified, but it has lost its content")
        if self.kind == REMOVED_ROUTE:
            return (f"{self.detail} — the other routes still answer, so "
                    f"{self.check} stays verified, but this one is gone")
        words = {
            "broken": "failed on this version",
            "unevidenced": "did not run on this version",
            "removed": "no longer applies to this version",
            "missing": "is absent from this version's record",
        }
        line = f"{self.check} passed on the previous version but {words.get(self.kind, self.kind)}"
        if self.executing:
            line += " (it is one of the checks that actually RUNS the artifact)"
        if self.detail:
            line += f" — {self.detail}"
        return line


@dataclass
class GateResult:
    verdict: str = PASS
    regressions: list = field(default_factory=list)
    new_passes: list = field(default_factory=list)
    baseline: list = field(default_factory=list)   # checks verified on parent
    reason: str = ""
    #: 31.10: how many routes had their CONTENT compared, which were not, and
    #: why. "Not compared" is reported, never read as "fine": silence about a
    #: route is not evidence that it kept working.
    routes_compared: int = 0
    routes_not_compared: list = field(default_factory=list)
    route_note: str = ""
    #: Checks the caller said could not be compared like with like, which the
    #: child reported NOT_APPLICABLE: `"check: reason"`. Excused from the
    #: verdict, never from the report.
    checks_not_compared: list = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """
        True only for a clean comparison against a baseline that could be read.

        `NO_BASELINE` is deliberately NOT ok. The caller may well decide to
        accept the version anyway — there is nothing to compare it against, and
        refusing every refine of a build with a damaged record would be its own
        kind of wrong — but it has to make that decision knowingly, and it can
        only do that if this property does not quietly say yes.
        """
        return self.verdict == PASS

    @property
    def broke_something_that_ran(self) -> bool:
        """A regression in a check that EXECUTES the artifact — the serious kind."""
        return any(r.executing for r in self.regressions)

    def summary(self) -> str:
        if self.verdict == UNCHANGED:
            return f"Nothing was changed, so nothing was compared: {self.reason}"
        if self.verdict == NO_BASELINE:
            return f"No baseline to compare against: {self.reason}"
        if self.verdict == PASS:
            gained = (f", and {len(self.new_passes)} new check(s) now pass"
                      if self.new_passes else "")
            if self.checks_not_compared:
                held = len(self.baseline) - len(self.checks_not_compared)
                return (f"No regressions: {held} of {len(self.baseline)} "
                        f"check(s) verified on the previous version are still "
                        f"verified, {len(self.checks_not_compared)} could not "
                        f"be compared{gained}.")
            return (f"No regressions: all {len(self.baseline)} check(s) verified "
                    f"on the previous version are still verified{gained}.")
        return (f"{len(self.regressions)} regression(s) against the previous "
                f"version:\n  - " + "\n  - ".join(r.describe()
                                                  for r in self.regressions))


class _Unreadable(Exception):
    """A record that exists but cannot be understood."""


def _parse(record) -> dict:
    """
    `{check: status}` from a stored verification record.

    Raises `_Unreadable` rather than returning `{}` for a record that is
    present and broken. Those two cases have to reach the caller as different
    things: `{}` from a build that genuinely ran no checks is a real (if bleak)
    baseline, while `{}` from a truncated JSON blob is an absence of
    information. Returning the same value for both is the whole bug.
    """
    if record is None:
        raise _Unreadable("there is no verification record")
    if isinstance(record, str):
        text = record.strip()
        if not text:
            raise _Unreadable("the verification record is empty")
        try:
            record = json.loads(text)
        except Exception as e:
            raise _Unreadable(
                f"the verification record does not parse ({e}); at "
                f"{len(text)} characters it was probably truncated") from e
    if not isinstance(record, list):
        raise _Unreadable(
            f"the verification record is a {type(record).__name__}, not a list "
            "of outcomes")

    statuses: dict = {}
    for outcome in record:
        if hasattr(outcome, "to_dict"):
            outcome = outcome.to_dict()
        if not isinstance(outcome, dict):
            continue
        check = outcome.get("check")
        status = outcome.get("status")
        if hasattr(status, "value"):
            status = status.value
        if not check or not isinstance(status, str):
            continue
        # A check appearing twice keeps its WORST status. The pipeline rewrites
        # some outcomes late (`_refine_and_remediate`), and a record carrying
        # both copies must not be read as the better one.
        if check in statuses and statuses[check] != Status.VERIFIED.value:
            continue
        statuses[check] = status
    return statuses


_KIND_BY_STATUS = {
    Status.FAILED.value: "broken",
    Status.NOT_RUN.value: "unevidenced",
    Status.NOT_APPLICABLE.value: "removed",
}


def _get(probe, name, default=None):
    """A probe is a `RouteProbe` or a dict; read either."""
    if isinstance(probe, dict):
        return probe.get(name, default)
    return getattr(probe, name, default)


def route_key(probe) -> str:
    full = " (all fields)" if _get(probe, "full", False) else ""
    return f"{_get(probe, 'method', '?')} {_get(probe, 'path', '?')}{full}"


def _live(shape) -> bool:
    """A 2xx answer that carried something: a non-empty list or object."""
    return (isinstance(shape, dict) and shape.get("kind") in ("list", "dict")
            and int(shape.get("n") or 0) > 0)


def _is_2xx(probe) -> bool:
    status = _get(probe, "status")
    return isinstance(status, int) and 200 <= status < 300


def _describe_shape(shape) -> str:
    if not shape:
        return "nothing measurable"
    kind, n = shape.get("kind"), shape.get("n", 0)
    if kind == "list":
        return f"a list of {n}"
    if kind == "dict":
        return f"an object with {n} field(s)"
    if kind == "empty":
        return "an empty body"
    if kind == "scalar":
        return "a bare value"
    return "a body that is not JSON"


def compare_routes(baseline_runs, child_probes) -> tuple:
    """
    `(regressions, compared, not_compared)` for route CONTENT.

    `baseline_runs` is two or more probe lists of the UNCHANGED previous
    version, each taken on its own fresh copy. A route is compared only when
    it answered 2xx with content in EVERY baseline run. A route whose content
    differed between two probes of unchanged code depends on state or order,
    and a gate that compared it would flake, and a flaky gate gets ignored. So
    those are reported as not compared, never judged.

    A compared route that answers 2xx on the child with no content — an empty
    list, an object with no fields, an empty body, a bare value — is a
    STUBBED_ROUTE regression. A route that answered 2xx in every baseline run
    and is ABSENT from the child is a REMOVED_ROUTE regression (minimal probes
    only, and never when the child's probe hit its route cap). A route that
    answers a different status is reported as not compared here: a status
    change is the outcome comparison's business, and this function must not
    double-count it.
    """
    runs = [list(r or []) for r in (baseline_runs or [])]
    if len(runs) < 2:
        return [], 0, []

    def index(probes):
        return {route_key(p): p for p in probes}

    maps = [index(r) for r in runs]
    child = index(child_probes or [])
    regressions, not_compared, compared = [], [], 0
    #: Routes that answered with NO content on the previous version — an
    #: empty list on a fresh database, say. There is nothing to lose, so they
    #: are not compared; they are NAMED, so the report does not read as if
    #: they had been. Measured on the corpus: common (e.g. a list endpoint
    #: before any row exists), which is exactly why silence would mislead.
    empty = []
    child_minimal = sum(1 for p in (child_probes or []) if not _get(p, "full", False))
    capped = child_minimal >= _PROBE_CAP

    for key, first in maps[0].items():
        answered = _is_2xx(first) and all(
            m.get(key) is not None and _is_2xx(m.get(key)) for m in maps[1:])
        if (answered and key not in child and not _get(first, "full", False)):
            if capped:
                not_compared.append(
                    f"{key}: not probed on this version, which reached the "
                    f"{_PROBE_CAP}-route probe cap")
            else:
                compared += 1
                regressions.append(Regression(
                    check="runtime_smoke", kind=REMOVED_ROUTE,
                    child_status="verified",
                    detail=f"{key} answered {_get(first, 'status')} on the "
                           f"previous version and does not exist here",
                    executing=True,
                ))
            continue
        if not answered:
            continue                  # status is the outcome comparison's job
        lives = [_live(_get(m[key], "shape")) for m in maps]
        if not any(lives):
            empty.append(key)
            continue
        if not all(lives):
            not_compared.append(
                f"{key}: its content differed between two probes of the "
                "unchanged previous version")
            continue
        now = child.get(key)
        if now is None:
            not_compared.append(f"{key}: not probed on this version")
            continue
        if not _is_2xx(now):
            not_compared.append(
                f"{key}: answered {_get(now, 'status')} on this version")
            continue
        shape = _get(now, "shape") or {}
        if not shape:
            not_compared.append(f"{key}: no content was recorded on this version")
            continue
        compared += 1
        if _live(shape):
            continue
        was = _describe_shape(_get(first, "shape"))
        regressions.append(Regression(
            check="runtime_smoke", kind=STUBBED_ROUTE,
            child_status="verified",
            detail=(f"{key} returned {was} on the previous version and "
                    f"{_describe_shape(shape)} here"),
            executing=True,
        ))
    if empty:
        shown = ", ".join(empty[:5]) + (f", … {len(empty) - 5} more"
                                        if len(empty) > 5 else "")
        not_compared.append(
            f"{len(empty)} route(s) answered with no content on the previous "
            f"version, so there was nothing to lose: {shown}")
    return regressions, compared, not_compared


def compare(parent_record, child_record, route_baseline=None,
            child_routes=None, route_note: str = "",
            not_compared_checks: dict | None = None) -> GateResult:
    """
    Compare a child version's verification against its parent's.

    Both arguments are the raw `projects.verification` column: a JSON string, a
    parsed list, a list of `VerificationOutcome`, or None. Raw on purpose —
    like `database.verification_records`, the caller must not get the chance to
    turn an unreadable record into an empty one on the way in.

    `not_compared_checks` — `{check: reason}` — names checks the CALLER knows
    cannot be compared like with like on this version. Such a check is excused
    ONLY when the child reports it NOT_APPLICABLE, and it is listed in
    `checks_not_compared` (and so in the report), never dropped silently. A
    check that ran and FAILED is still a regression. None, the default, is the
    old behaviour exactly.

    Why it exists (2026-12-12): a repair of `inventory_system_9733027d`, a
    build that declared NO routes, re-derived its features from the original
    prompt ("CRUD for Supplier entity", ...). They did not verify against that
    broken parent -- of course: it had no endpoints -- so the pipeline left
    `feature_coverage` inapplicable on purpose, and this gate called that a
    regression. The repair (hand-check 2/12 -> 12/19) never became current.
    """
    try:
        parent = _parse(parent_record)
    except _Unreadable as e:
        # The load-bearing branch. "Cannot read the baseline" must never become
        # "the baseline was empty", because an empty baseline makes every
        # refine trivially clean.
        logger.warning(
            f"regression gate: no usable baseline — {e}. Reporting NO BASELINE "
            "rather than a clean comparison.")
        return GateResult(verdict=NO_BASELINE, reason=str(e))

    baseline = sorted(c for c, s in parent.items()
                      if s == Status.VERIFIED.value)

    try:
        child = _parse(child_record)
    except _Unreadable as e:
        # Symmetrical, and resolved the other way. The child cannot be SHOWN to
        # have kept anything, and a refine that produced no readable evidence
        # is not a refine that passed.
        logger.warning(
            f"regression gate: the new version's record is unusable — {e}. "
            "Treating every baseline check as regressed.")
        return GateResult(
            verdict=REGRESSED if baseline else NO_BASELINE,
            baseline=baseline,
            reason=str(e),
            regressions=[
                Regression(check=c, kind="missing", child_status="unreadable",
                           detail="the new version's record could not be read",
                           executing=c in EXECUTING_CHECKS)
                for c in baseline
            ],
        )

    regressions = []
    excused = []
    for check in baseline:
        status = child.get(check)
        if status == Status.VERIFIED.value:
            continue
        reason = (not_compared_checks or {}).get(check)
        if reason and status == Status.NOT_APPLICABLE.value:
            excused.append(f"{check}: {reason}")
            continue
        if status is None:
            kind, child_status = "missing", "absent"
        else:
            kind, child_status = _KIND_BY_STATUS.get(status, "broken"), status
        regressions.append(Regression(
            check=check, kind=kind, child_status=child_status,
            executing=check in EXECUTING_CHECKS,
        ))

    new_passes = sorted(
        c for c, s in child.items()
        if s == Status.VERIFIED.value and parent.get(c) != Status.VERIFIED.value
    )

    # 31.10: content, for the routes that answered with content before —
    # WHATEVER runtime_smoke's status. An earlier draft compared only when
    # runtime_smoke passed on the child, "to avoid double-counting". The 31.12
    # pre-flight showed why that was wrong: member build 1350215f already
    # FAILS runtime_smoke (PUT /tasks/{id} -> 500), so on exactly the build
    # being refined, gutting the working GET /tasks/ would have been invisible.
    # There is no double count to avoid: a stubbed route must answer 2xx, and
    # the routes that make runtime_smoke fail answer 5xx.
    routes_compared, routes_not_compared = 0, []
    if route_baseline is None or child_routes is None:
        route_note = route_note or "route content was not compared"
    else:
        stubbed, routes_compared, routes_not_compared = compare_routes(
            route_baseline, child_routes)
        regressions += stubbed
    route_fields = dict(routes_compared=routes_compared,
                        routes_not_compared=routes_not_compared,
                        route_note=route_note,
                        checks_not_compared=excused)

    if regressions:
        logger.warning(
            f"regression gate: {len(regressions)} regression(s) — "
            + ", ".join(f"{r.check}:{r.child_status}" for r in regressions))
        return GateResult(verdict=REGRESSED, regressions=regressions,
                          new_passes=new_passes, baseline=baseline,
                          **route_fields)

    # A clean comparison against an empty baseline is still a PASS, and says so
    # in `reason`. It is not the same as NO_BASELINE: the parent's record was
    # read successfully and genuinely had nothing verified, so there was
    # nothing to lose. The report should not pretend that is reassuring.
    reason = ("the previous version had no verified checks, so there was "
              "nothing to regress") if not baseline else ""
    logger.info(
        f"regression gate: clean — {len(baseline)} baseline check(s) held"
        + (f", {len(new_passes)} newly passing" if new_passes else ""))
    return GateResult(verdict=PASS, new_passes=new_passes, baseline=baseline,
                      reason=reason, **route_fields)


def report_section(result: GateResult) -> str:
    """
    The "Compared with the previous version" section of `BUILD_REPORT.md`.

    Written here rather than in the documenter so that what the gate DECIDED
    and what the report SAYS cannot drift apart — they are the same object.
    """
    lines = ["## Compared with the previous version", ""]

    if result.verdict == UNCHANGED:
        lines += [
            "**Nothing changed.** No edit was applied, so this version is the "
            "previous one copied, and it was not re-verified or compared.",
            "",
            "It is not marked `regressed` — nothing it had was lost — and it "
            "does not become the current version either. The previous version "
            "stays current.",
        ]
        if result.reason:
            lines += ["", f"> {result.reason}"]
        return "\n".join(lines)

    if result.verdict == NO_BASELINE:
        lines += [
            "**No baseline.** The previous version's verification record could "
            "not be read, so this build cannot be compared with it.",
            "",
            f"> {result.reason}",
            "",
            "This is not a clean bill of health. It means the evidence needed "
            "to judge the change is missing. Nothing below was checked against "
            "the previous version.",
        ]
        return "\n".join(lines)

    if result.verdict == PASS:
        held = len(result.baseline) - len(result.checks_not_compared)
        if result.checks_not_compared:
            lines.append(
                f"**No regressions.** {held} of the {len(result.baseline)} "
                f"check(s) that passed on the previous version still pass; "
                f"{len(result.checks_not_compared)} could not be compared "
                f"(listed below).")
        else:
            lines.append(
                f"**No regressions.** All {len(result.baseline)} check(s) that "
                "passed on the previous version still pass.")
        if result.reason:
            lines += ["", f"> {result.reason}"]
    else:
        lines.append(
            f"**{len(result.regressions)} regression(s).** These passed on the "
            "previous version and do not pass here:")
        lines.append("")
        for reg in result.regressions:
            lines.append(f"- {reg.describe()}")
        lines += [
            "",
            "The previous version is still the current one. This version has "
            "been kept so the change can be inspected, and is marked "
            "`regressed`.",
        ]

    # 31.10. Said every time, including when nothing was compared: a report
    # that is silent about route content reads as if content had been checked.
    if result.routes_compared or result.routes_not_compared:
        lines += ["", f"**Route content compared:** {result.routes_compared} "
                  "route(s) that answered with content on the previous version "
                  "were checked for still doing so."]
        if result.routes_not_compared:
            lines += ["", "Not compared:", ""]
            lines += [f"- {r}" for r in result.routes_not_compared[:12]]
            if len(result.routes_not_compared) > 12:
                lines.append(f"- … and {len(result.routes_not_compared) - 12} more")
    elif result.route_note:
        lines += ["", f"**Route content was not compared:** {result.route_note}."]

    if result.checks_not_compared:
        lines += ["", "**Checks not compared** (they could not be judged like "
                  "with like on this version, so they neither pass nor fail "
                  "it):", ""]
        lines += [f"- {c}" for c in result.checks_not_compared]
    if result.new_passes:
        lines += ["", "**Newly passing:** " + ", ".join(result.new_passes) + "."]
    if result.baseline:
        lines += ["", "Baseline (verified on the previous version): "
                  + ", ".join(result.baseline) + "."]
    return "\n".join(lines)
