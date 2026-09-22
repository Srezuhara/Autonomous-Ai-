"""
tools/removed_api_check.py — calls to APIs that no longer exist (27.10)
=======================================================================

Row 5's fourth build rendered a completely correct dashboard and crashed the
moment its button was pressed:

    if st.button("Recalculate"):
        st.experimental_rerun()     # AttributeError, every click

`st.experimental_rerun` was removed from Streamlit. The fifth build, generated
after the profile prompt was given three explicit lines forbidding exactly
that name, **did it again** — same API, different line. The model has older
Streamlit in its training and reaches for it reflexively; an instruction in a
prompt is a request, and this needs a guarantee.

So it is answered here instead. A removed name whose replacement is an exact
drop-in is repaired deterministically, the way `await_sync_check.repair_await`
deletes an `await` — four characters that no model is needed to decide. A
removed name with no drop-in replacement is REPORTED and not touched, because
the call shape differs and a silent rewrite would be a worse defect than the
one it fixes.

Deterministic and free: no LLM, no tokens. Never raises.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

import config
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "removed_api"

#: Removed name -> its EXACT drop-in replacement. Every pair here must take
#: the same arguments and return the same thing, because the repair below
#: rewrites the call without looking at it.
REPLACEMENTS = {
    "st.experimental_rerun": "st.rerun",
    "st.experimental_memo": "st.cache_data",
    "st.experimental_singleton": "st.cache_resource",
}

#: Removed, with NO drop-in: the replacement has a different shape, so these
#: are reported and left alone. `st.experimental_get_query_params()` returns a
#: dict of lists; `st.query_params` is an object — rewriting one into the
#: other by name would turn a crash into a wrong answer, which is the whole
#: family of defect this phase exists to stop.
NO_REPLACEMENT = {
    "st.experimental_get_query_params": "st.query_params (a different shape)",
    "st.experimental_set_query_params": "st.query_params (a different shape)",
    "st.experimental_show": "st.write (not equivalent)",
}


@dataclass
class RemovedCall:
    file: str
    line: int
    name: str
    replacement: str
    repairable: bool

    def __str__(self) -> str:
        how = (f"Use `{self.replacement}`, which takes the same arguments."
               if self.repairable else
               f"Its replacement is {self.replacement}, so the call has to be "
               f"rewritten rather than renamed.")
        return (f"`{self.name}(...)` at {self.file}:{self.line} was REMOVED "
                f"from Streamlit and raises `AttributeError: module "
                f"'streamlit' has no attribute "
                f"'{self.name.split('.', 1)[-1]}'` the moment that line runs. "
                f"{how}")


@dataclass
class RemovedReport:
    files: int = 0
    calls: int = 0        # references to a streamlit name, removed or not
    issues: list = field(default_factory=list)


def _pattern(names) -> re.Pattern:
    return re.compile(r"\b(" + "|".join(re.escape(n) for n in sorted(names))
                      + r")\b")


_ALL = _pattern(list(REPLACEMENTS) + list(NO_REPLACEMENT))

#: `st.` as a WHOLE name. Counting the substring instead matched `list.`,
#: `first.` and `request.`, which made every project look like a Streamlit
#: project and `not_applicable` unreachable.
_ST_CALL = re.compile(r"(?<![A-Za-z0-9_.])st\.")


def _split_comment(line: str) -> tuple:
    """`(code, comment)`. The ONE definition of "the code part of a line",
    used by the check and the repair alike.

    Crude — a `#` inside a string literal ends the code here — and shared on
    purpose: when the two had their own copies, the check ignored a name in a
    comment and the repair renamed it, so they disagreed about what the file
    contained. A conservative split costs a missed finding; two splits cost
    the ability to say the repair fixed what the check found.
    """
    head, sep, tail = line.partition("#")
    return head, sep + tail


def repair_removed_api(source: str) -> tuple:
    """Rename every removed call that has an exact drop-in. `(source, n)`.

    Text-level, like `repair_await`: `ast.unparse` would reformat the whole
    file, and a repair that rewrites lines it was not asked about is what the
    shrink guards exist to catch. Only `REPLACEMENTS` is applied — a name in
    `NO_REPLACEMENT` is left exactly as it is — and only in code, never in a
    comment, so the count matches what the check reported.
    """
    n = 0
    out = []
    for line in source.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        ending = line[len(stripped):]
        code, comment = _split_comment(stripped)
        for name, replacement in REPLACEMENTS.items():
            code, count = re.subn(r"\b" + re.escape(name) + r"\b",
                                  replacement, code)
            n += count
        out.append(code + comment + ending)
    return "".join(out), n


def check_project_removed(root: str) -> RemovedReport:
    """Every call to a removed Streamlit API. Never raises."""
    report = RemovedReport()
    try:
        project = Path(config.OUTPUT_DIR) / root
        if not project.is_dir():
            return report
        paths = [p for p in sorted(project.rglob("*.py"))
                 if "__pycache__" not in p.parts]
    except Exception:
        return report

    for path in paths:
        rel = str(path.relative_to(project)).replace("\\", "/")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        report.files += 1
        if "streamlit" not in text and "st." not in text:
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            code, _comment = _split_comment(line)
            report.calls += len(_ST_CALL.findall(code))
            for match in _ALL.finditer(code):
                name = match.group(1)
                report.issues.append(RemovedCall(
                    file=rel, line=number, name=name,
                    replacement=REPLACEMENTS.get(name)
                    or NO_REPLACEMENT.get(name, "?"),
                    repairable=name in REPLACEMENTS))

    if report.issues:
        logger.info("🗑️  Removed API check: {n} call(s) to an API that no "
                    "longer exists — {w}".format(
                        n=len(report.issues),
                        w="; ".join(f"{i.file}:{i.line} {i.name}"
                                    for i in report.issues[:5])))
    return report


def check_removed_api(root: str) -> VerificationOutcome:
    """The same check as a VerificationOutcome, for the verification surface."""
    report = check_project_removed(root)
    if not report.calls:
        return VerificationOutcome.not_applicable(
            CHECK, detail="this project calls no Streamlit API")

    detail = (f"{report.calls} Streamlit call(s) read across "
              f"{report.files} file(s)")
    if not report.issues:
        return VerificationOutcome.verified(CHECK, detail=detail)
    return VerificationOutcome.failed(
        CHECK, [str(i) for i in report.issues], detail=detail,
        evidence={
            "removed": sorted({i.name for i in report.issues}),
            "repairable": sorted({i.name for i in report.issues if i.repairable}),
            "repair_targets": {f"{root}/{i.file}": [str(i)]
                               for i in report.issues},
        },
    )
