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
import os
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from agents.base_agent import BaseAgent
from tools.build_files import PathEscape, confined, write_text_nofollow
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


#: 31.11. JavaScript files small enough to rewrite whole. Above this the edit
#: is refused: sending and receiving the entire file is the token cost symbol
#: splicing exists to avoid, and a long rewrite is where silent deletions hide.
REFINE_JS_MAX_BYTES = int(os.getenv("REFINE_JS_MAX_BYTES", "6000"))
_JS_WHOLE_FILE = (".js", ".mjs", ".cjs")
#: A repair rebuild may rewrite a small PYTHON file whole, when the planner
#: names no symbol: the fix is often a module-level statement (a middleware
#: registered by a string instead of its class, a `create_all` never run), and
#: symbol splicing cannot reach one. Repairs only; an ordinary refine still
#: refuses a symbol-less edit.
REFINE_PY_MAX_BYTES = int(os.getenv("REFINE_PY_MAX_BYTES", "6000"))
#: Parseable only with a JSX/TypeScript toolchain, which Phase 27 brings.
_JS_NEEDS_TOOLCHAIN = (".jsx", ".ts", ".tsx")


def _strip_fences(code: str) -> str:
    """A reply wrapped in ``` fences despite the rule, reduced to the code."""
    text = code.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    return text


def lost_js_symbols(original: str, replacement: str) -> list:
    """Top-level names the original declared that the rewrite does not."""
    from tools import js_check

    kept = set(js_check.declarations(replacement))
    return [n for n in js_check.declarations(original) if n not in kept]


def _decorator_callees(code: str) -> list:
    """`['app.get', 'staticmethod']` for the first top-level def/class in `code`."""
    import ast

    try:
        tree = ast.parse(textwrap.dedent(code))
    except SyntaxError:
        return []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out = []
            for dec in node.decorator_list:
                target = dec.func if isinstance(dec, ast.Call) else dec
                try:
                    out.append(ast.unparse(target))
                except Exception:
                    continue
            return out
    return []


def dropped_decorators(original: str, replacement: str) -> list:
    """
    Decorators the original block had that the replacement does not.

    Compared by CALLEE, not by the whole call: `@app.get('/items')` becoming
    `@app.get('/things')` is a legitimate edit to a route, while losing
    `@app.get` altogether unregisters it. Unparseable input answers `[]` and
    is left to `splice`, which already refuses a result that will not parse.
    """
    remaining = list(_decorator_callees(replacement))
    lost = []
    for callee in _decorator_callees(original):
        if callee in remaining:
            remaining.remove(callee)
        else:
            lost.append(f"@{callee}")
    return lost


def lost_python_structure(original: str, replacement: str) -> list:
    """
    What a whole-file Python rewrite dropped: top-level functions and classes
    the original defined, and decorators on them (a route, a command, a
    fixture). Each is something it was not asked to delete.
    """
    import ast

    def identity(d) -> str:
        # What the decorator IS and WHERE it routes: the callee and its
        # positional arguments (`app.post('/api/tasks')`), never its keyword
        # arguments. The fourth live repair of `7162cc4d` (2026-12-12) changed
        # `response_model=TaskBase` to `TaskRead` on three routes -- the very
        # fix its brief asked for -- and the old full-text comparison read
        # each changed decorator as a dropped one and refused the rewrite.
        # Dropping a decorator, or changing its path or method, still counts.
        if isinstance(d, ast.Call):
            return (ast.unparse(d.func) + "("
                    + ", ".join(ast.unparse(a) for a in d.args) + ")")
        return ast.unparse(d)

    def shape(tree):
        names, decorated, text = set(), set(), {}
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                names.add(node.name)
                for d in node.decorator_list:
                    key = (node.name, identity(d))
                    decorated.add(key)
                    text[key] = ast.unparse(d)
        return names, decorated, text

    try:
        old_names, old_decs, old_text = shape(ast.parse(original))
    except SyntaxError:
        return []                  # nothing to compare against
    try:
        new_names, new_decs, _new_text = shape(ast.parse(replacement))
    except SyntaxError:
        # Never raises: an exception here would abort every OTHER edit in the
        # plan. A rewrite that does not parse has kept nothing.
        return ["everything (the rewrite does not parse)"]
    lost = [f"`{n}`" for n in sorted(old_names - new_names)]
    lost += [f"`@{old_text[(n, d)]}` on `{n}`" for n, d in sorted(old_decs - new_decs)
             if n in new_names]
    return lost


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
    #: Set by the pipeline on a repair rebuild. A class attribute so a test
    #: double that skips `__init__` behaves like an ordinary refine.
    allow_python_file_rewrite = False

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
        def refuse(reason: str) -> EditOutcome:
            return EditOutcome(change.path, change.symbol, change.action,
                               applied=False, reason=reason)

        # Security review 2026-12-15 (F1): every plan entry is confined here
        # as well as in `validate_plan`, because a repair channel can build a
        # plan of its own. `root / "src/../../platform.db"` used to be deleted
        # or rewritten wherever it pointed.
        try:
            path = confined(root, change.path)
        except PathEscape as e:
            logger.warning(f"refine: refused a path outside the project: {e}")
            return refuse(f"the path is not inside the project ({e})")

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

        suffix = path.suffix.lower()
        if suffix in _JS_WHOLE_FILE:
            return self._rewrite_js_file(change, path, source, refuse)
        if suffix in _JS_NEEDS_TOOLCHAIN:
            return refuse(
                f"a {suffix} edit needs a JSX/TypeScript parser to check it, "
                "and there is none here yet (Phase 27's React shape brings "
                "one); refused rather than written unchecked")
        if suffix != ".py":
            # Symbol-level splicing is Python-only, because it is the only
            # language this process can parse. Saying so is better than
            # rewriting the file and hoping.
            return refuse(
                f"{path.suffix or 'this file type'} cannot be edited symbol by "
                "symbol; only Python can be spliced")

        if not change.symbol and self.allow_python_file_rewrite:
            return self._rewrite_python_file(change, path, source, refuse)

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
        lost = dropped_decorators(block.source, replacement)
        if lost:
            # The block handed to the model includes its decorators, and a
            # reply that leaves them off REMOVES what they register: splicing
            # `def list_items(): ...` over `@app.get('/items') def list_items`
            # deletes the route, and every status check still passes because
            # the remaining routes still answer. Found by 31.10's own test.
            return refuse(
                f"the replacement drops the decorator(s) {', '.join(lost)}, "
                "which would remove what they register (a route, a command, "
                "a fixture)")

        patched = splice(source, block, replacement)
        if patched is None:
            # `splice` already refused a result that does not parse. Writing it
            # anyway would turn one bad edit into a project that cannot import.
            return refuse("the edited file would not parse, so it was not written")

        try:
            write_text_nofollow(path, patched)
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
            write_text_nofollow(path, code.rstrip() + "\n")
        except OSError as e:
            return EditOutcome(change.path, change.symbol, "add", False,
                               f"could not write it: {e}")
        return EditOutcome(change.path, change.symbol, "add", True,
                           change.reason)

    def _rewrite_js_file(self, change, path: Path, source: str,
                         refuse) -> EditOutcome:
        """
        31.11: a small JavaScript file is rewritten WHOLE, then parse-checked.

        There is no JS AST in this process, so a symbol cannot be spliced; a
        whole-file rewrite is the only edit available. It is kept honest by
        three guards, each with its own refusal: a size cap (the token wall
        `code_patcher` exists to avoid comes back for large files), `node
        --check` in the original's own module mode, and every top-level name
        the original declared still being declared. Nothing unchecked is ever
        written: no parser available is a refusal, not a pass.
        """
        from tools import js_check

        size = len(source.encode("utf-8"))
        cap = REFINE_JS_MAX_BYTES
        if size > cap:
            return refuse(
                f"the file is {size} bytes, over the {cap}-byte limit for a "
                "whole-file rewrite; refine a smaller file or split this one")
        if not js_check.node_available():
            return refuse("cannot parse-check JavaScript here (no `node`), so "
                          "the edit was not written")
        mode, why = js_check.parse_mode(source, path.parent)
        if mode is None:
            return refuse(f"cannot establish how to parse this file: {why}")

        prompt = f"""
FILE: {change.path}  (JavaScript, {mode.upper()} module syntax)

THIS TIME THE UNIT IS THE WHOLE FILE. There is no way to replace one function
of a JavaScript file here, so you are given the entire file and must return
the entire file: every function, import and export it has now, with only the
change below applied. Anything you leave out is deleted.

THE SYMBOL THE CHANGE IS ABOUT: {change.symbol or '(the file as a whole)'}

WHAT HAS TO CHANGE:
{change.reason or 'see the change request'}

THE FILE:
{source}

Return the complete file.
"""
        try:
            code = self.think(prompt)
        except Exception as e:
            logger.warning(f"refine: the model failed on {change.path}: {e}")
            return refuse("the model did not return usable code")
        code = _strip_fences(code or "").strip("\n")
        if not code.strip():
            return refuse("the model did not return usable code")
        if code.strip() == source.strip():
            return refuse(
                "the model returned the file unchanged, which it is told to "
                "do when the change cannot be made")
        # Relative to the original: a whole-file rewrite carries the file's
        # existing text along, and a marker that was ALREADY there (an error
        # message reading "not implemented") is not the model stubbing.
        if looks_like_a_stub(code) and not looks_like_a_stub(source):
            return refuse("the replacement is a placeholder, not an implementation")

        ok, why = js_check.check(code, mode, path.parent)
        if ok is None:
            return refuse(f"the edit could not be parse-checked ({why}), so it "
                          "was not written")
        if not ok:
            return refuse(f"the rewritten file does not parse as {mode}: {why}")

        gone = lost_js_symbols(source, code)
        if gone:
            return refuse(
                "the rewrite dropped " + ", ".join(gone) + ", which the "
                "original declared; a whole-file rewrite may not delete what "
                "it was not asked to")

        try:
            write_text_nofollow(path, code + ("\n" if source.endswith("\n") else ""))
        except OSError as e:
            return refuse(f"could not write it: {e}")
        return EditOutcome(change.path, change.symbol, "modify",
                           applied=True, reason=change.reason)

    def _rewrite_python_file(self, change, path: Path, source: str,
                             refuse) -> EditOutcome:
        """
        A repair's module-level edit: a small Python file rewritten WHOLE.

        The same discipline as the JavaScript rewrite (31.11): a size cap, a
        parse check, and nothing it was not asked to delete — every top-level
        function and class, and every decorator on them, must survive. Nothing
        unchecked is ever written.
        """
        import ast

        size = len(source.encode("utf-8"))
        cap = REFINE_PY_MAX_BYTES
        if size > cap:
            return refuse(
                f"the file is {size} bytes, over the {cap}-byte limit for a "
                "whole-file rewrite; name the function to change instead")
        try:
            ast.parse(source)
        except SyntaxError as e:
            # The original does not parse: the rewrite's structure cannot be
            # compared with it, so only the parse of the result is checked.
            original_parses, why = False, str(e)
        else:
            original_parses, why = True, ""

        prompt = f"""
FILE: {change.path}  (Python)

THIS TIME THE UNIT IS THE WHOLE FILE, because the change is to module-level
code (imports, app setup, middleware, statements run at import time), which no
single function holds. You are given the entire file and must return the
entire file: every import, function, class and decorator it has now, with only
the change below applied. Anything you leave out is deleted.
{f"THE FILE DOES NOT CURRENTLY PARSE: {why}" if why else ""}
WHAT HAS TO CHANGE:
{change.reason or 'see the change request'}

THE FILE:
{source}

Return the complete file.
"""
        try:
            code = self.think(prompt)
        except Exception as e:
            logger.warning(f"refine: the model failed on {change.path}: {e}")
            return refuse("the model did not return usable code")
        code = _strip_fences(code or "").strip("\n")
        if not code.strip():
            return refuse("the model did not return usable code")
        if code.strip() == source.strip():
            return refuse(
                "the model returned the file unchanged, which it is told to "
                "do when the change cannot be made")
        if looks_like_a_stub(code) and not looks_like_a_stub(source):
            return refuse("the replacement is a placeholder, not an implementation")
        try:
            ast.parse(code)
        except SyntaxError as e:
            return refuse(f"the rewritten file would not parse ({e}), so it "
                          "was not written")
        if original_parses:
            gone = lost_python_structure(source, code)
            if gone:
                return refuse(
                    "the rewrite dropped " + ", ".join(gone) + ", which the "
                    "original had; a whole-file rewrite may not delete what "
                    "it was not asked to")
        try:
            write_text_nofollow(path, code + ("\n" if source.endswith("\n") else ""))
        except OSError as e:
            return refuse(f"could not write it: {e}")
        return EditOutcome(change.path, "", "modify", applied=True,
                           reason=change.reason)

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
