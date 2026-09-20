"""
tools/verification.py — "not checked" is not "checked and clean"
================================================================

Every verifier in this pipeline used to answer with a plain `list[str]` of
findings, and an empty list meant four different things:

  * the check ran and the artifact is good;
  * the check does not apply to this build shape;
  * the check could not run (no entry point, a crashed step, a timeout);
  * the check ran and found nothing because there was nothing to look at —
    an app that boots and declares **zero routes** returned `[]` and was
    reported as a clean run.

`Pipeline._smoke_test_runtime` returned `[]` for all four. Downstream,
`report.unresolved` could not tell them apart, so a build nobody had verified
and a build that passed verification were the same value. That is the mechanism
behind every "empty build" that shipped with a healthy status: matrix row 4
finished `done_with_context` with a valid ZIP, and its primary artifact — a CLI
tool — was never executed by anything.

A `VerificationOutcome` makes the distinction explicit and un-loseable. A
verifier returns one; nothing returns a bare list. `NOT_RUN` is not silence, and
it is never counted as a pass.

Deterministic and free — no LLM, no tokens.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


#: Checks that RUN the artifact, as opposed to reading it.
#:
#: Membership is the difference between "the code looks right" and "the thing
#: works", and only the second is evidence. Adding a check here is a claim that
#: it executes something — a static analyser must never be listed.
EXECUTING_CHECKS = frozenset({
    "runtime_smoke",     # HTTP-probes every declared route
    "cli_smoke",         # runs each entry point's --help and subcommands
    "package_smoke",     # imports the package as a user would
    "generated_tests",   # runs the suite the build ships
    "static_smoke",      # serves the page over HTTP and fetches its assets
    "streamlit_smoke",   # runs each Streamlit script with AppTest (27.5)
    "dash_smoke",        # loads a Dash app and fires its callbacks (27.5)
    "spa_smoke",         # builds a React app and opens it in Chromium (27.9)
})


#: The unresolved item a build carries when nothing executed it.
#:
#: Phase 27.0. A Streamlit app and a pygame game, run through every verifier as
#: fixtures, came out with every check `not_applicable` and status `done`, and
#: the gallery shows `done` as Verified. Every check was right to have nothing
#: to say, and that is exactly the problem: nothing failing is not the same as
#: something having run it. A build with no executing evidence finishes
#: `done_with_context` and says why. The wording must not contain an
#: `UNUSABLE_MARKERS` phrase: we don't know the app is broken, only that
#: nothing has shown it works.
NO_EXECUTION_FINDING = (
    "Nothing ran this build: no automatic check that executes the app applies "
    "to this kind of project, so there is no evidence that it works. Run it "
    "yourself before relying on it."
)


def has_executing_evidence(outcomes) -> bool:
    """
    Did any check that EXECUTES the artifact pass?

    Accepts `VerificationOutcome`s or the dicts the `verification` column
    stores, so the pipeline, a remix and the gallery decide it from one rule.
    A malformed entry is not evidence.
    """
    for o in outcomes or []:
        try:
            if isinstance(o, VerificationOutcome):
                if o.is_evidence_of_working:
                    return True
            elif isinstance(o, dict):
                if (o.get("status") == Status.VERIFIED.value
                        and o.get("check") in EXECUTING_CHECKS):
                    return True
        except Exception:
            continue
    return False


class Status(str, Enum):
    """
    Why NOT_APPLICABLE and NOT_RUN are different.

    NOT_APPLICABLE is a *decision*: this build has no frontend, so the frontend
    check has nothing to say, and that is a complete and correct answer.

    NOT_RUN is an *absence*: the check should have had something to say and did
    not get to speak. A missing entry point, a crashed tester step, a timeout.
    It is the state the old empty list was hiding, and it must never be read as
    success — the whole point of separating them is that NOT_RUN is a hole in
    the evidence, and a hole is not a pass.
    """

    VERIFIED       = "verified"
    NOT_APPLICABLE = "not_applicable"
    NOT_RUN        = "not_run"
    FAILED         = "failed"


@dataclass
class VerificationOutcome:
    """
    What one verifier did, and what it found.

    `check`    — which verifier ("runtime_smoke", "cli_smoke", …)
    `shape`    — the build shape it was verifying ("web_api", "cli", …)
    `detail`   — what was actually executed, in the operator's words. This is
                 the field that answers "how do you know?", and it is what the
                 old `[]` could never carry.
    `findings` — the problems, in the form the pipeline already reports them.
    `evidence` — structured facts a later step can act on (route counts, exit
                 codes, the entry point used).
    """

    check:     str
    status:    Status
    shape:     str = ""
    detail:    str = ""
    findings:  list[str] = field(default_factory=list)
    evidence:  dict = field(default_factory=dict)

    # ── Constructors, so call sites read as statements of fact ───────────────

    @classmethod
    def verified(cls, check: str, detail: str = "", **kw) -> "VerificationOutcome":
        return cls(check=check, status=Status.VERIFIED, detail=detail, **kw)

    @classmethod
    def not_applicable(cls, check: str, detail: str = "", **kw) -> "VerificationOutcome":
        return cls(check=check, status=Status.NOT_APPLICABLE, detail=detail, **kw)

    @classmethod
    def not_run(cls, check: str, detail: str = "", **kw) -> "VerificationOutcome":
        return cls(check=check, status=Status.NOT_RUN, detail=detail, **kw)

    @classmethod
    def failed(cls, check: str, findings: list[str], detail: str = "", **kw
               ) -> "VerificationOutcome":
        return cls(check=check, status=Status.FAILED, detail=detail,
                   findings=list(findings), **kw)

    # ── Reading ──────────────────────────────────────────────────────────────

    @property
    def ok(self) -> bool:
        """
        True only for a check that ran and passed, or one that genuinely does
        not apply.

        NOT_RUN is deliberately excluded. A build whose verification never ran
        has not been shown to work, and treating the two alike is the bug this
        module exists to remove.
        """
        return self.status in (Status.VERIFIED, Status.NOT_APPLICABLE)

    @property
    def is_evidence_of_working(self) -> bool:
        """
        Stricter than `ok`: did this check actually execute the artifact and
        find it sound?

        `ok` answers "is there anything to report"; this answers "do we have
        positive evidence". NOT_APPLICABLE passes the first and fails the
        second, which is what the terminal-status decision needs — a build with
        no evidence at all should not be called verified.

        **VERIFIED is not enough on its own.** Half the checks never run the
        thing they inspect: `feature_coverage`, `web_assets`, `schema_attr` and
        `sql_schema` read the source and nothing else. A green static check says
        the code looks right, which is exactly the claim this property must not
        make — 27 of the 41 saved builds have a verified static check and no
        verified executing one, and two of them (`project`, `todo_app`) passed
        the row criterion on `sql_schema` alone, with nothing having run.

        That is the defect this whole phase exists to remove, one level up: not
        an empty list meaning four things, but a verdict meaning "inspected"
        while it is read as "executed".
        """
        return self.status is Status.VERIFIED and self.check in EXECUTING_CHECKS

    @property
    def is_fatal(self) -> bool:
        """
        Did this check find that the artifact does not run at all?

        The `unusable` verdict used to be decided by substring-matching finding
        text — "declares no routes", "fails on `--help`". Reword a finding and
        the verdict silently stops firing, which is the same class of defect as
        an empty list meaning four things: the signal lives in prose that
        nothing guarantees. A verifier that knows the artifact is dead says so
        here, in a field.
        """
        return bool(self.evidence.get("fatal"))

    def mark_fatal(self, reason: str) -> "VerificationOutcome":
        """Record that this finding means the artifact does not run."""
        self.evidence["fatal"] = True
        self.evidence.setdefault("fatal_reasons", []).append(reason)
        return self

    def summary(self) -> str:
        head = f"{self.check}: {self.status.value}"
        if self.shape:
            head += f" [{self.shape}]"
        if self.detail:
            head += f" — {self.detail}"
        return head

    def to_dict(self) -> dict:
        return {
            "check":    self.check,
            "status":   self.status.value,
            "shape":    self.shape,
            "detail":   self.detail,
            "findings": list(self.findings),
            "evidence": dict(self.evidence),
        }


def collect_findings(outcomes: list[VerificationOutcome]) -> list[str]:
    """
    Every finding across a set of outcomes, plus an explicit line for each check
    that never ran.

    The NOT_RUN line is the point: it puts "we do not know" into the same list
    the pipeline already reports, so an unverified build reads as unverified
    instead of disappearing.
    """
    out: list[str] = []
    for o in outcomes:
        out.extend(o.findings)
        if o.status is Status.NOT_RUN:
            reason = o.detail or "no reason recorded"
            out.append(f"{o.check} did not run, so this build is unverified: {reason}")
    return out


def worst_status(outcomes: list[VerificationOutcome]) -> Status:
    """FAILED beats NOT_RUN beats VERIFIED beats NOT_APPLICABLE."""
    order = [Status.FAILED, Status.NOT_RUN, Status.VERIFIED, Status.NOT_APPLICABLE]
    for status in order:
        if any(o.status is status for o in outcomes):
            return status
    return Status.NOT_APPLICABLE


# ── Is the artifact usable at all? (Phase 32: extracted from the pipeline) ────

#: Phrases that mean "this artifact does not function", as opposed to "this
#: artifact has a problem". The difference is the whole point of the
#: `unusable` verdict: one flaky generated test and an app that serves nothing
#: were both `done_with_context`, which made the status useless as a signal.
#: Matched against the findings the verifiers already produce, so there is one
#: vocabulary rather than a parallel set of predicates.
UNUSABLE_MARKERS = (
    "the application does not start",
    # An app that never answers is an app nobody can use, so it belongs
    # here — but it is worded for what the probe saw, because a timeout
    # does not establish that the app failed to START.
    "did not respond within",
    "declares no routes",
    "could not be started for verification",
    "fails on `--help`",
    "prints nothing for `--help`",
    "the page has no content",
)


def functional_verdict(
    outcomes, unresolved, has_source_files: bool,
    markers: tuple = UNUSABLE_MARKERS,
) -> tuple[bool, list[str], bool]:
    """
    `(is_usable, reasons, decided_on_text_alone)`. False means the thing does
    not run at all.

    Extracted from `Pipeline._functional_verdict` in Phase 32 so a remix's
    zero-token re-verification reaches the SAME verdict from the same record,
    rather than a copy of this that drifts. `outcomes` are outcome dicts as the
    `verification` column stores them.

    Deliberately narrow. This is not "is the build good" — degraded already
    covers that. This is "did we ship something that cannot work".
    """
    reasons: list[str] = []

    # First, what the verifiers *said in a field*. A check that establishes the
    # artifact does not run marks its outcome fatal, so the verdict does not
    # depend on the wording of a sentence.
    structured: list[str] = []
    for outcome in (outcomes or []):
        try:
            evidence = outcome.get("evidence") or {}
            if not evidence.get("fatal"):
                continue
            structured.extend(
                outcome.get("findings")
                or evidence.get("fatal_reasons")
                or [f"{outcome.get('check', 'a check')} found the artifact "
                    f"does not run"]
            )
        except Exception:
            continue
    reasons.extend(structured)

    # Then the wording, as a fallback — some findings reach `unresolved` from
    # paths that produce no outcome.
    matched_text: list[str] = []
    for finding in (unresolved or []):
        low = finding.lower()
        for marker in markers:
            if marker in low:
                matched_text.append(finding)
                break
    for finding in matched_text:
        if finding not in reasons:
            reasons.append(finding)

    # Nothing was generated at all: the emptiest build possible must not score
    # clean.
    if not has_source_files:
        reasons.append("no source files were generated")

    return (not reasons), reasons, bool(matched_text and not structured)
