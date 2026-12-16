"""
agents/change_planner.py — what a refine is going to touch, and why.

This is the delta role the Intent and Architect steps take on a refine. Those
two answer "what should exist?" from nothing; on a refine almost all of it
already exists and is verified, so the question becomes "what has to be
different, and what must not be disturbed?"

Why a plan, rather than letting the generator edit as it goes
-------------------------------------------------------------
Because the plan is checkable before a single token is spent on code. Every
entry names a file and a symbol, and both can be confirmed against the parent
version on disk. A plan that names `backend/routes.py::list_bookmarks` is
actionable; one that names `src/api/bookmarks.ts` in a project with no `src/`
is a hallucination, and catching it here costs one cheap call instead of a
generated file written to a path that then fails every check.

`validate_plan` is that check, and it is deterministic: no LLM, no tokens.
"""

import logging
from dataclasses import dataclass, field
from pathlib import Path

from agents.base_agent import BaseAgent

logger = logging.getLogger(__name__)

PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "change_planner.txt"
#: A repair rebuild (tools/failure_brief.py) plans against a project that
#: FAILED, and the refine prompt's premise -- "the project already works" --
#: would tell the model the opposite of the truth.
REPAIR_PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "repair_planner.txt"

#: The actions a plan entry may take. Anything else is dropped by
#: `validate_plan` rather than passed through to a generator that would have to
#: guess what it meant.
ACTIONS = ("modify", "add", "delete")


@dataclass
class ChangeEntry:
    path: str
    symbol: str = ""
    action: str = "modify"
    reason: str = ""

    def describe(self) -> str:
        where = f"{self.path}::{self.symbol}" if self.symbol else self.path
        return f"{self.action} {where} — {self.reason}" if self.reason else \
            f"{self.action} {where}"


@dataclass
class ChangePlan:
    summary: str = ""
    changes: list = field(default_factory=list)
    assumptions: list = field(default_factory=list)
    missing_context: list = field(default_factory=list)
    risk: str = ""
    #: Entries `validate_plan` refused, and why. Never silently dropped: a plan
    #: that quietly shrank is indistinguishable from one the model made small.
    rejected: list = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.changes

    @property
    def paths(self) -> list:
        seen, out = set(), []
        for change in self.changes:
            if change.path not in seen:
                seen.add(change.path)
                out.append(change.path)
        return out

    def describe(self) -> str:
        lines = [self.summary] if self.summary else []
        lines += [f"  - {c.describe()}" for c in self.changes]
        if self.missing_context:
            lines.append("  ! needs to see: " + ", ".join(self.missing_context))
        if self.rejected:
            lines += [f"  x rejected: {r}" for r in self.rejected]
        return "\n".join(lines)


def validate_plan(plan: ChangePlan, project_root, known_paths=None) -> ChangePlan:
    """
    Drop entries that name something that is not there. Deterministic and free.

    A `modify` or `delete` of a file the project does not have is the failure
    mode that matters: the generator would write a NEW file at an invented
    path, every check would pass on it because nothing imports it, and the
    change would appear to have been made. `add` is exempt — a new file is
    supposed not to exist yet — but an `add` of a path that DOES exist is
    quietly turned into a `modify`, because that is unambiguously what it meant.

    Rejections are recorded on the plan, not logged and forgotten. A plan that
    silently shrank to nothing looks exactly like a change request that needed
    nothing done (26.5).
    """
    root = Path(project_root) if project_root else None
    known = set(known_paths or [])

    def exists(rel: str) -> bool:
        if rel in known:
            return True
        return bool(root) and (root / rel).is_file()

    from tools.build_files import PathEscape, clean_rel, confined

    kept, rejected = [], []
    for change in plan.changes:
        if not (change.path or "").strip():
            rejected.append("an entry with no path")
            continue
        # Security review 2026-12-15 (F1): `.lstrip("./")` only removed LEADING
        # dots and slashes, so `src/../../platform.db` reached the generator,
        # which deleted or wrote whatever it resolved to. A path that leaves
        # the project, or reaches a file through a link, is refused here; the
        # generator checks again before it touches anything.
        try:
            rel = clean_rel(change.path)
            if root is not None:
                confined(root, rel)
        except PathEscape as e:
            rejected.append(f"{change.path}: refused, {e}")
            continue
        change.path = rel

        if change.action not in ACTIONS:
            rejected.append(f"{rel}: unknown action {change.action!r}")
            continue

        here = exists(rel)
        if change.action == "add" and here:
            logger.info(
                f"change planner: {rel} was planned as 'add' but already "
                "exists; treating it as a modify")
            change.action = "modify"
        elif change.action in ("modify", "delete") and not here:
            rejected.append(
                f"{rel}: planned to {change.action}, but the project has no "
                "such file")
            continue
        kept.append(change)

    plan.changes = kept
    # Extend, never replace: `parse_plan` may already have recorded entries
    # that were not changes at all, and overwriting the list here would make
    # those disappear on the way through the very function meant to surface
    # what was dropped.
    plan.rejected = list(plan.rejected) + rejected
    if rejected:
        logger.warning(
            f"change planner: refused {len(rejected)} entry(ies) naming files "
            f"the project does not have: {'; '.join(rejected)}")
    return plan


def check_symbols(plan: ChangePlan, inventory, named_routes=()) -> ChangePlan:
    """
    Every `modify`/`delete` must name a symbol that exists in its file.

    Deterministic and free, like `validate_plan`, which checks FILES. A
    missing symbol is corrected when the change request names a route whose
    handler lives in that same file and is the only one there — the planner
    meant the endpoint the user named and misspelled its handler (live,
    2026-09-19: `get_bookmarks` for `list_bookmarks`, twice). Otherwise the
    entry is refused, and the refusal lists the names that DO exist, so the
    report says what the planner should have picked.

    Files with no symbols in the inventory (not Python or JS, or unparsable)
    are left alone: absence from the inventory there proves nothing.
    """
    if not inventory:
        return plan
    by_file: dict = {}
    for sym in inventory:
        by_file.setdefault(sym.path, set()).add(sym.name)

    kept, rejected = [], []
    for change in plan.changes:
        names = by_file.get(change.path)
        if (change.action not in ("modify", "delete") or not change.symbol
                or not names or change.symbol in names):
            kept.append(change)
            continue
        here = [h for h in named_routes if h.path == change.path]
        if len(here) == 1:
            note = (f"{change.path}: planned `{change.symbol}`, which does not "
                    f"exist; corrected to `{here[0].name}`, the handler of "
                    f"{here[0].method} {here[0].route} that the request names")
            logger.info(f"change planner: {note}")
            plan.assumptions = list(plan.assumptions) + [note]
            change.symbol = here[0].name
            kept.append(change)
            continue
        real = ", ".join(sorted(names)[:15])
        rejected.append(f"{change.path}: planned to {change.action} "
                        f"`{change.symbol}`, which does not exist in that file "
                        f"(it defines: {real})")
    plan.changes = kept
    plan.rejected = list(plan.rejected) + rejected
    if rejected:
        logger.warning("change planner: refused entry(ies) naming symbols that "
                       f"do not exist: {'; '.join(rejected)}")
    return plan


def parse_plan(raw) -> ChangePlan:
    """
    A `ChangePlan` from whatever the model returned.

    Tolerant of shape, strict about content: an entry with no `path` is not a
    change, so it goes. It never raises — a malformed plan must reach the
    caller as an EMPTY plan it can see and refuse, not as an exception that
    ends the refine on a JSON error.
    """
    if not isinstance(raw, dict):
        logger.warning(
            f"change planner: expected an object, got {type(raw).__name__}; "
            "treating it as an empty plan")
        return ChangePlan(summary="", changes=[])

    entries, dropped = [], []
    for item in (raw.get("changes") or []):
        if isinstance(item, str):
            entries.append(ChangeEntry(path=item))
            continue
        if not isinstance(item, dict):
            dropped.append(f"an entry that is a {type(item).__name__}, "
                           "not a change")
            continue
        path = (item.get("path") or item.get("file") or "").strip()
        if not path:
            # Recorded, not skipped quietly. An entry that vanished between
            # the model and the plan looks exactly like one the model never
            # proposed, and the difference matters when a refine ends up
            # changing less than the user asked for.
            dropped.append("an entry with no path"
                           + (f" ({item.get('reason')})" if item.get("reason")
                              else ""))
            continue
        entries.append(ChangeEntry(
            path=path,
            symbol=(item.get("symbol") or item.get("function") or "").strip(),
            action=(item.get("action") or "modify").strip().lower(),
            reason=(item.get("reason") or "").strip(),
        ))

    def _strings(key):
        value = raw.get(key) or []
        if isinstance(value, str):
            return [value] if value.strip() else []
        return [str(v) for v in value if str(v).strip()]

    if dropped:
        logger.warning(
            f"change planner: {len(dropped)} entry(ies) were not changes at "
            f"all: {'; '.join(dropped)}")

    return ChangePlan(
        summary=str(raw.get("summary") or "").strip(),
        changes=entries,
        assumptions=_strings("assumptions"),
        missing_context=_strings("missing_context"),
        risk=str(raw.get("risk") or "").strip(),
        rejected=dropped,
    )


class ChangePlanner(BaseAgent):
    #: Class-level default, so a subclass that skips `__init__` still plans as
    #: an ordinary refine.
    repair = False

    def __init__(self, repair: bool = False):
        self.repair = repair
        prompt = REPAIR_PROMPT_FILE if repair else PROMPT_FILE
        super().__init__("ChangePlanner", prompt.read_text(encoding="utf-8"))

    def run(self, change_request: str, project_summary: str, retrieved: str,
            project_root=None, known_paths=None, focus=()) -> ChangePlan:
        """
        Plan a change against the retrieved slice of an existing project.

        `retrieved` is `Retrieval.render()` from `tools/project_memory` — the
        chunks that matched, already inside the character budget. It is passed
        through verbatim, headers included, because the headers are what let
        the model name a real path and say which checks cover the code it is
        about to touch.

        `focus` is `[(path, symbol)]`: code a repair's errors point at (the
        traceback frames, the function a likely cause names). Shown in full
        whatever retrieval chose, because a repair aimed without the code the
        error was raised in is a guess.
        """
        from tools import symbol_inventory

        logger.info(f"📐 Planning a change: {change_request[:120]}")

        # The real names, read from the files, so the plan cannot invent one;
        # and the code behind any route the request names, which vector
        # retrieval can miss (it did, live, on 2026-09-19).
        inventory = []
        named = []
        pinned = ""
        try:
            inventory = symbol_inventory.build(project_root, known_paths or [])
            named = symbol_inventory.routes_named(change_request, inventory)
            blocks = []
            for h in named[:3]:
                if f"def {h.name}(" in (retrieved or ""):
                    continue                     # retrieval already showed it
                src = symbol_inventory.source_of(project_root, h)
                if src:
                    blocks.append(f"# ── {h.path}:{h.line}  (def {h.name})  "
                                  f"[serves {h.method} {h.route}]\n{src}")
            for path, name in list(focus or [])[:4]:
                sym = next((x for x in inventory
                            if x.path == path and x.name == name), None)
                if sym is None or f"def {sym.name}(" in (retrieved or "") \
                        or any(f"(def {sym.name})" in b for b in blocks):
                    continue
                src = symbol_inventory.source_of(project_root, sym)
                if src:
                    blocks.append(f"# ── {sym.path}:{sym.line}  (def {sym.name})  "
                                  f"[named by the errors]\n{src[:1500]}")
            pinned = "\n\n".join(blocks)[:4500 if focus else 3000]
        except Exception as e:
            logger.warning(f"change planner: no symbol inventory ({e})")

        inventory_text = (symbol_inventory.render(inventory) if inventory
                          else "(not available)")
        pinned_title = ("THE CODE THE ERRORS AND THE REQUEST POINT AT" if self.repair
                        else "THE CODE THAT SERVES THE ROUTE THE REQUEST NAMES")
        pinned_text = (f"""
{pinned_title}
{pinned}
""" if pinned else "")

        prompt = f"""
THE PROJECT
{project_summary}

{"THE REPAIR REQUESTED" if self.repair else "THE CHANGE REQUESTED"}
{change_request}

EVERY FUNCTION AND CLASS IN THE PROJECT — the only symbol names you may use
{inventory_text}
{pinned_text}
THE PROJECT'S CODE, as far as it looked relevant
{retrieved or "(nothing could be retrieved — plan conservatively and say what you needed to see)"}

Return the JSON change plan.
"""
        try:
            raw = self.think_json(prompt)
        except Exception as e:
            # An empty plan is a refusal the caller can see and act on. An
            # exception here would end a refine on a parse error and leave the
            # user with neither a new version nor a reason.
            logger.warning(f"change planner: could not produce a plan ({e})")
            return ChangePlan(
                summary="",
                missing_context=[f"the planner did not return a usable plan: {e}"],
            )

        plan = validate_plan(parse_plan(raw), project_root, known_paths)
        plan = check_symbols(plan, inventory, named)
        if plan.empty:
            logger.warning(
                "change planner: the plan is empty — "
                + ("; ".join(plan.missing_context + plan.rejected)
                   or "the model proposed no changes"))
        else:
            logger.info(f"📐 Change plan:\n{plan.describe()}")
        return plan
