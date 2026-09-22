"""
tools/invented_column_check.py — a guard that INVENTS the data (27.10)
======================================================================

Live row 5's third build (`826296e3`, 2026-09-22) drew two charts of pure
zeros over $4,266,000 of its own data:

    analysis.py  def sales_by_region(df):       # -> columns region, total_sales
                     return df.groupby("region", as_index=False)["sales"].sum() \\
                              .rename(columns={"sales": "total_sales"})
    app.py       region_sales = sales_by_region(filtered_df)
                 if "sales" not in region_sales.columns:
                     region_sales["sales"] = 0          # the whole chart, invented
                 st.bar_chart(region_sales.set_index("region")["sales"])

The two modules disagree about a column name. That disagreement should have
been an exception on the first render; instead the guard answers it with
zeros, and the page renders a confident, wrong chart — no traceback, no
`st.error`, and correct METRICS sitting beside it. It is the `$0.00` defect
([[a-rendered-error-is-not-a-pass]]) one display across.

**What is and is not reported.** Finding a column missing is not the defect;
what you do about it is. Across the 86 saved builds this pattern appears 14
times, and the bodies separate cleanly:

    return None / return 0.0 / return df.copy()   declines to compute — fine
    raise ValueError(...)                          fails loudly — fine
    st.error(...)                                  tells the user — fine
    for alt in ("amount", "total"): ...            looks for the real one — fine
    df["Region"] = "Unknown"                       a visible placeholder — fine
    df["sales"] = 0                                INVENTS IT — the defect
    df["date"] = pd.NaT                            INVENTS IT — the defect

Only the last kind is reported: an `if <name> not in <frame>.columns` whose
body does nothing but assign a ZERO OR A NULL to that same column. Measured
over all 86 builds: 12 guards read, **3 findings, all three in the broken
build, none anywhere else**.

The `"Unknown"` line is the distinction the corpus forced, and it is this
phase's own principle rather than a rule bent to fit the data: a placeholder
LABEL is visible to the reader as an admission, while a `0` in a column that
is about to be summed and charted is indistinguishable from a measurement.
Reporting the label case as well cost 2 false findings out of 5 — both in a
build whose `load_data()` raises before either guard is reached.

Deterministic and free: no LLM, no tokens. Never raises.
"""
from __future__ import annotations

import ast
import logging
from dataclasses import dataclass, field
from pathlib import Path

import config
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

CHECK = "invented_column"

#: Constants that are not `ast.Constant`: pandas and numpy spell their empties
#: as attributes. `pd.NaT` filled an entire date axis in `826296e3`.
_CONSTANT_ATTRS = {"NaT", "nan", "NA", "NAN", "NaN"}


@dataclass
class InventedColumn:
    file: str
    line: int
    column: str          # the column name the guard could not find
    frame: str           # the expression it was looked for on, as written
    filler: str          # what it was filled with, as written

    def __str__(self) -> str:
        return (
            f"`{self.frame}` has no `{self.column}` column, and "
            f"{self.file}:{self.line} fills it with `{self.filler}` instead of "
            f"failing: `if \"{self.column}\" not in {self.frame}.columns: "
            f"{self.frame}[\"{self.column}\"] = {self.filler}`. Every value "
            f"drawn from that column is then invented, and nothing raises — "
            f"the page renders a confident, wrong answer. Two modules "
            f"disagree about the column's NAME; make them agree, and let the "
            f"mismatch raise until they do."
        )


@dataclass
class InventedReport:
    files: int = 0
    guards: int = 0      # `<name> not in <frame>.columns` guards examined
    issues: list = field(default_factory=list)


def _is_constant(node) -> str:
    """What this node fills the column with, or "" when this must not report it.

    Only a MEASURE is reported: a zero, a null, a `NaT`. The corpus made this
    distinction necessary and it is the phase's own principle, not a rule bent
    to fit — `monthly_sales_dashboard_efe1aa72` answers a missing region column
    with `df["Region"] = "Unknown"`, and "Unknown" is VISIBLE as an admission.
    A `0` in a column that will be summed and charted is indistinguishable
    from a measurement, which is the whole defect ("a wrong number is not an
    error message"). Reporting the label case cost 2 false findings out of 5.
    """
    if isinstance(node, ast.Constant):
        value = node.value
        if value is None:
            return "None"
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return ""          # a string placeholder is not this defect
        return repr(value) if value == 0 else ""
    if isinstance(node, ast.Attribute) and node.attr in _CONSTANT_ATTRS:
        try:
            return ast.unparse(node)
        except Exception:
            return node.attr
    return ""


def _guard(test):
    """`(column, frame)` for `<str> not in <frame>.columns`, else None."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1:
        return None
    if not isinstance(test.ops[0], ast.NotIn):
        return None
    left, right = test.left, test.comparators[0]
    if not (isinstance(left, ast.Constant) and isinstance(left.value, str)):
        return None
    if not (isinstance(right, ast.Attribute) and right.attr == "columns"):
        return None
    try:
        frame = ast.unparse(right.value)
    except Exception:
        return None
    return left.value, frame


def check_project_columns(root: str) -> InventedReport:
    """Every guard that answers a missing column by inventing it."""
    report = InventedReport()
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
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        report.files += 1
        for node in ast.walk(tree):
            if not isinstance(node, ast.If):
                continue
            guard = _guard(node.test)
            if guard is None:
                continue
            column, frame = guard
            report.guards += 1
            # The body must do nothing BUT fill that column in. One `return`,
            # one `raise`, one `st.error`, one search for an alternative name,
            # and this guard is handling the problem rather than hiding it.
            fillers = []
            for statement in node.body:
                if not isinstance(statement, ast.Assign) or len(statement.targets) != 1:
                    fillers = []
                    break
                target = statement.targets[0]
                if not (isinstance(target, ast.Subscript)
                        and isinstance(target.slice, ast.Constant)
                        and target.slice.value == column):
                    fillers = []
                    break
                try:
                    if ast.unparse(target.value) != frame:
                        fillers = []
                        break
                except Exception:
                    fillers = []
                    break
                filler = _is_constant(statement.value)
                if not filler:
                    fillers = []
                    break
                fillers.append(filler)
            if not fillers or node.orelse:
                continue
            report.issues.append(InventedColumn(
                file=rel, line=getattr(node, "lineno", 0), column=column,
                frame=frame, filler=fillers[0]))

    if report.issues:
        logger.info("🧪 Invented column check: {n} guard(s) that fill a missing "
                    "column in — {w}".format(
                        n=len(report.issues),
                        w="; ".join(f"{i.file}:{i.line}" for i in report.issues[:5])))
    return report


def check_invented_columns(root: str) -> VerificationOutcome:
    """The same check as a VerificationOutcome, for the verification surface."""
    report = check_project_columns(root)
    if not report.guards:
        return VerificationOutcome.not_applicable(
            CHECK, detail="no column guard in this project to judge")

    detail = f"{report.guards} column guard(s) read across {report.files} file(s)"
    if not report.issues:
        return VerificationOutcome.verified(CHECK, detail=detail)
    return VerificationOutcome.failed(
        CHECK, [str(i) for i in report.issues], detail=detail,
        evidence={
            "invented": [f"{i.frame}[{i.column!r}] = {i.filler}"
                         for i in report.issues],
            # The file holding the guard is the one to change: the names have
            # to be made to agree, and this is where the lie is written.
            "repair_targets": {f"{root}/{i.file}": [str(i)]
                               for i in report.issues},
        },
    )
