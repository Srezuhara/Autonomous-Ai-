"""
agents/refine_generator.py — apply a change plan, one symbol at a time.

Why symbol-level, and not "return the fixed file"
-------------------------------------------------
Every repair prompt in this project used to end "return the complete fixed
code", which pays for a file twice and hits a hard wall: Groq's free tier
allows 8,000 tokens per minute covering prompt AND completion together, so a
full-file rewrite is impossible above roughly 11KB. Matrix row 3 shipped twelve
dead endpoints because a 10,775-character `routes.py` sat exactly there.

`tools/code_patcher` already solved this for repairs: locate the block, ask for
that block, splice it back, refuse the result if it does not parse. A refine
has the same shape and the same constraint, so it uses the same machinery — and
because the chunk boundaries in `tools/project_memory` are the SAME boundaries,
"the planner named this symbol" and "this is the block to replace" are one
address rather than two guesses.

What this module refuses to do
------------------------------
It will not write a file it cannot parse, it will not write a block the model
returned unchanged, and it will not create a file for a `modify` whose target
it cannot find. Each refusal is recorded on the result with its own reason. A
refusal that logs nothing is indistinguishable from never having run, from
throwing, and from success (26.5).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from agents.base_agent import BaseAgent
from tools.code_patcher import file_digest, locate_block, splice

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "refine_generator.txt"

#: Text that means the model produced a placeholder rather than an edit. A stub
#: passes an import check and fails a user, and shipping one is the WEB-side
#: equivalent of the CLI hole 26.4 closed.
_STUB_MARKERS = (
    "todo: implement", "todo:implement", "implement me", "your code here",
    "not implemented", "raise notimplementederror",
)


@dataclass
class EditOutcome:
    """One planned change, and what actually happened to it."""

    path: str
    symbol: str
    action: str
    applied: bool
    reason: str = ""

    def describe(self) -> str:
        where = f"{self.path}::{self.symbol}" if self.symbol else self.path
        verb = "applied" if self.applied else "REFUSED"
        return f"{verb} {self.action} {where}" + (f" — {self.reason}" if self.reason else "")


@dataclass
class RefineResult:
    outcomes: list = field(default_factory=list)
    changed_paths: list = field(default_factory=list)

    @property
    def applied(self) -> int:
        return sum(1 for o in self.outcomes if o.applied)

    @property
    def refused(self) -> list:
        return [o for o in self.outcomes if not o.applied]

    @property
    def nothing_changed(self) -> bool:
        return not self.changed_paths

    def describe(self) -> str:
        return "\n".join(f"  {o.describe()}" for o in self.outcomes)

    def diff_summary(self) -> str:
        """The 'What changed' section of BUILD_REPORT.md."""
        lines = ["## What changed", ""]
        applied = [o for o in self.outcomes if o.applied]
        if not applied:
            lines.append("**Nothing was changed.** Every planned edit was "
                         "refused:")
            lines.append("")
            lines += [f"- {o.describe()}" for o in self.refused]
            return "\n".join(lines)

        for outcome in applied:
            where = (f"`{outcome.path}` — `{outcome.symbol}`"
                     if outcome.symbol else f"`{outcome.path}`")
            lines.append(f"- **{outcome.action}** {where}"
                         + (f": {outcome.reason}" if outcome.reason else ""))
        if self.refused:
            lines += ["", "Planned but **not** done:", ""]
            lines += [f"- {o.describe()}" for o in self.refused]
        return "\n".join(lines)


def looks_like_a_stub(code: str) -> bool:
    """Whether the model returned a placeholder wearing the shape of an edit."""
    lowered = (code or "").lower()
    if any(marker in lowered for marker in _STUB_MARKERS):
        return True
    # A body that is nothing but `pass` — allowed in a real class, so only
    # flagged when that is the ENTIRE block after the signature line.
    body = [ln.strip() for ln in (code or "").splitlines()[1:] if ln.strip()]
    return body == ["pass"]


class RefineGenerator(BaseAgent):
    def __init__(self):
        super().__init__("RefineGenerator",
                         PROMPT_FILE.read_text(encoding="utf-8"))

    def apply_plan(self, plan, project_root) -> RefineResult:
        """
        Carry out a change plan against the CHILD's directory.

        `project_root` must be the clone. Nothing here checks that — it cannot
        — which is why `tools/refine_base.clone_parent` is the only thing that
        ever produces the path handed in, and why it refuses to return the
        parent's own directory.
        """
        root = Path(project_root)
        result = RefineResult()
        changed = []

        for change in plan.changes:
            outcome = self._apply_one(change, root)
            result.outcomes.append(outcome)
            if outcome.applied and change.path not in changed:
                changed.append(change.path)

        result.changed_paths = changed

        if result.refused:
            logger.warning(
                f"refine: {len(result.refused)} planned edit(s) were refused:\n"
                + "\n".join(f"  {o.describe()}" for o in result.refused))
        if result.nothing_changed:
            # Never silent. A refine that changed nothing and said nothing is
            # the same shape as one that worked.
            logger.warning(
                "refine: NOTHING was changed. The new version is a copy of the "
                "parent. Reasons above.")
        else:
            logger.info(
                f"refine: applied {result.applied} edit(s) across "
                f"{len(changed)} file(s): {', '.join(changed)}")
        return result

    # ── one entry ────────────────────────────────────────────────────────────

    def _apply_one(self, change, root: Path) -> EditOutcome:
        path = root / change.path

        def refuse(reason: str) -> EditOutcome:
            return EditOutcome(change.path, change.symbol, change.action,
                               applied=False, reason=reason)

        if change.action == "delete":
            if not path.is_file():
                return refuse("the file is not there to delete")
            try:
                path.unlink()
            except OSError as e:
                return refuse(f"could not delete it: {e}")
            return EditOutcome(change.path, change.symbol, "delete",
                               applied=True, reason=change.reason)

        if change.action == "add":
            return self._add_file(change, path)

        # modify
        if not path.is_file():
            return refuse("the file is not there to modify")
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            return refuse(f"could not read it: {e}")

        if path.suffix.lower() != ".py":
            # Symbol-level splicing is Python-only, because it is the only
            # language this process can parse. Saying so is better than
            # rewriting a whole `.js` file and hoping.
            return refuse(
                f"{path.suffix or 'this file type'} cannot be edited symbol by "
                "symbol; only Python can be spliced")

        block = locate_block(source, function=change.symbol or None)
        if block is None:
            return refuse(
                f"no top-level symbol named {change.symbol!r} in the file"
                if change.symbol else "no symbol was named to edit")

        replacement = self._rewrite_block(change, source, block)
        if replacement is None:
            return refuse("the model did not return usable code")
        if replacement.strip() == block.source.strip():
            # An explicit instruction in the prompt: returning the block
            # unchanged is how the model says "this cannot be done here". It is
            # a refusal, and it is recorded as one rather than as a no-op edit.
            return refuse(
                "the model returned the block unchanged, which it is told to "
                "do when the change cannot be made to this symbol alone")
        if looks_like_a_stub(replacement):
            return refuse(
                "the replacement is a placeholder, not an implementation")

        patched = splice(source, block, replacement)
        if patched is None:
            # `splice` already refused a result that does not parse. Writing it
            # anyway would turn one bad edit into a project that cannot import.
            return refuse("the edited file would not parse, so it was not written")

        try:
            path.write_text(patched, encoding="utf-8")
        except OSError as e:
            return refuse(f"could not write it: {e}")

        return EditOutcome(change.path, change.symbol, "modify",
                           applied=True, reason=change.reason)

    def _add_file(self, change, path: Path) -> EditOutcome:
        prompt = f"""
Create a new file for an existing project.

FILE: {change.path}
WHAT IT IS FOR: {change.reason or change.symbol or 'see the change request'}

Return the complete contents of the new file, and nothing else.
"""
        try:
            code = self.think(prompt)
        except Exception as e:
            return EditOutcome(change.path, change.symbol, "add", False,
                               f"the model failed: {e}")
        if not code or not code.strip():
            return EditOutcome(change.path, change.symbol, "add", False,
                               "the model returned nothing")
        if looks_like_a_stub(code):
            return EditOutcome(change.path, change.symbol, "add", False,
                               "the new file is a placeholder")
        if path.suffix.lower() == ".py":
            import ast
            try:
                ast.parse(code)
            except SyntaxError as e:
                return EditOutcome(change.path, change.symbol, "add", False,
                                   f"the new file would not parse ({e})")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(code.rstrip() + "\n", encoding="utf-8")
        except OSError as e:
            return EditOutcome(change.path, change.symbol, "add", False,
                               f"could not write it: {e}")
        return EditOutcome(change.path, change.symbol, "add", True,
                           change.reason)

    def _rewrite_block(self, change, source: str, block):
        """
        Ask for one block back. The rest of the file goes as a DIGEST.

        `file_digest` is imports plus the other top-level names — what an edit
        needs to know so it does not use a symbol the file never imported or
        collide with one that already exists. Sending the whole file instead is
        the cost this entire approach exists to avoid.
        """
        prompt = f"""
FILE: {change.path}

{file_digest(source, exclude=block)}

THE BLOCK TO REPLACE ({block.name}, lines {block.start_line}-{block.end_line}):
{block.source}

WHAT HAS TO CHANGE ABOUT IT:
{change.reason or 'see the change request'}

Return the complete replacement block.
"""
        try:
            code = self.think(prompt)
        except Exception as e:
            logger.warning(
                f"refine: the model failed on {change.path}::{block.name}: {e}")
            return None
        return code.strip("\n") if code and code.strip() else None
