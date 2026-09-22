"""
tools/feature_coverage.py — did it build what was asked for?
============================================================

`intent["features"]` is a list the IntentAnalyzer extracts from the user's
prompt — "CRUD for Supplier", "low-stock report endpoint", "filter by tag". A
repo-wide search shows it reaching exactly one place: `agents/documenter.py`,
where it is printed into the README. Nothing compares it to what was built.

So a build could implement two of six requested features and every gate would
stay green: the files import, the tests pass, the routes that DO exist answer
200. "It works" and "it is what you asked for" are different questions, and the
pipeline only ever asked the first.

The method
----------
For each requested feature, look for evidence in the artifact: a route path, a
handler or function name, a CLI subcommand, a class. Report a feature as missing
only when **none** of its meaningful words appear anywhere.

Precision over recall, the same discipline as `tools/sql_schema_check.py` and
for the same reason — a false "you didn't build this" would send a repair pass
at an application that is already complete, and would train the reader to
ignore the report. So:

  * a feature matches if ANY of its content words is found, not all;
  * words are normalised crudely (plurals, common verb endings) rather than
    stemmed properly, because over-normalising creates false matches;
  * very short and very generic words are ignored entirely — "the", "data",
    "system", "app" match everything and prove nothing;
  * a feature with no usable content words is skipped, not reported.

The result is a floor, not a ceiling: it catches the feature nobody implemented
at all, which is the failure that matters. It cannot tell you a route exists but
returns the wrong shape — the runtime probe and the schema checks are for that.

Deterministic and free — no LLM, no tokens.
"""

from __future__ import annotations

import ast
import logging
import re
from pathlib import Path

import config
from tools.build_shape import detect_shapes
from tools.verification import VerificationOutcome

logger = logging.getLogger(__name__)

# Words that appear in almost every generated project and so prove nothing.
_STOPWORDS = {
    "the", "a", "an", "and", "or", "for", "with", "to", "of", "in", "on", "by",
    "from", "at", "as", "is", "are", "be", "it", "its", "this", "that", "each",
    "all", "any", "per", "via", "into", "over", "using", "use", "used",
    "app", "application", "system", "data", "database", "db", "api", "endpoint",
    "endpoints", "route", "routes", "page", "pages", "support", "supports",
    "feature", "features", "user", "users", "simple", "basic", "full", "new",
    "add", "adds", "allow", "allows", "able", "can", "should", "must", "will",
    "plus", "also", "one", "two", "three", "four", "five", "six",
    "value", "values", "field", "fields", "item", "items", "entry", "entries",
    "management", "manager", "handling", "handle", "handles",
}

# CRUD verbs are meaningful as a group but are present in every generated
# backend, so on their own they are not evidence that a SPECIFIC feature exists.
_WEAK = {
    "crud", "create", "read", "update", "delete", "list", "get", "post", "put",
    "patch", "remove", "edit", "view", "show", "display", "store", "save",
}

_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

# HTML elements that answer "what did you build", as opposed to how it is laid
# out. A page containing a `<form>` is evidence for a feature that asked for a
# form; a `<div>` is evidence of nothing.
_MEANINGFUL_TAGS = {
    "form", "input", "button", "table", "select", "textarea", "nav", "search",
    "label", "video", "audio", "canvas", "dialog", "progress", "meter",
    "fieldset", "iframe", "details", "summary",
}

# Directories that are never something the user asked for. `tests` is in here
# deliberately: a test directory is scaffolding, and letting it answer a feature
# request would let a project "implement" a feature by testing for it.
_VOCAB_SKIP_DIRS = {
    "__pycache__", "node_modules", ".git", "venv", ".venv", "env",
    "dist", "build", ".pytest_cache", ".mypy_cache", "migrations",
    "alembic", "versions", ".idea", ".vscode", "htmlcov", "tests", "test",
}

_TAG_RE = re.compile(r"<\s*([a-zA-Z][a-zA-Z0-9-]*)")

#: The LABEL argument of a Streamlit widget — the words printed on the control
#: the user clicks. Read for the same reason `add_parser("serve")` is: it is a
#: name the user asked for and can see. Phase 27.10: this check reported "the
#: request asked for a 'recalculate button' and nothing in the generated code
#: refers to it" against `st.button("Recalculate")` on **four separate live
#: builds**, because nothing here had ever opened a Streamlit call.
_ST_LABEL_RE = re.compile(
    r"""\bst(?:\.sidebar)?\.(?:button|download_button|form_submit_button|
        link_button|checkbox|toggle|radio|selectbox|multiselect|slider|
        select_slider|text_input|number_input|text_area|date_input|time_input|
        file_uploader|color_picker|metric|header|subheader|title|caption|
        expander|popover|status)\s*\(\s*(?:label\s*=\s*)?
        (?P<q>['"])(?P<text>[^'"]{2,60})(?P=q)""",
    re.VERBOSE,
)

#: A Dash component's `id=`, which names the control in the page's own
#: vocabulary (`id="month-slider"`), and the text of an `html.*` element.
#: Live row 6 scored 0/5 on a working dashboard whose every control is here.
_DASH_ID_RE = re.compile(r"""\bid\s*=\s*(?P<q>['"])(?P<text>[^'"]{2,60})(?P=q)""")
_DASH_TEXT_RE = re.compile(
    r"""\bhtml\.[A-Z]\w*\s*\(\s*(?P<q>['"])(?P<text>[^'"]{2,60})(?P=q)""")

#: Text a JSX element puts on the page: `<button>Add task</button>`, and the
#: label-ish attributes React uses. Row 8 scored 0/5 ("0 route(s), 1
#: function(s)") on a working tip calculator because nothing read `.jsx` at
#: all — only `.js` was ever globbed.
#: Real JSX text is `<p>Total: ${totalAmount.toFixed(2)}</p>` — words mixed
#: with `{expressions}`. A pattern that demanded letters and spaces only read
#: none of it and left row 8 reporting a missing "total display" against a
#: page that prints "Total:". The braces are cut out and the words kept.
_JSX_TEXT_RE = re.compile(r">([^<>]{2,160})<")
_JSX_EXPR_RE = re.compile(r"\{[^{}]*\}")
#: A segment carrying these is code that happened to sit between two angle
#: brackets, not text a user reads.
_JSX_CODE_HINTS = ("=>", ";", "&&", "||", "===", "!==")
_JSX_LABEL_ATTR_RE = re.compile(
    r"""\b(?:placeholder|aria-label|title|alt|label)\s*=\s*
        (?P<q>['"])(?P<text>[^'"]{2,60})(?P=q)""",
    re.VERBOSE,
)


def _normalise(word: str) -> str:
    """
    Crude singularisation, deliberately not a stemmer.

    "suppliers" -> "supplier", "queries" -> "queri" -> close enough to match
    "query" after the same treatment. A real stemmer would collapse more pairs
    and also collapse unrelated ones, which is the wrong trade here: a false
    match hides a missing feature, which is the thing we are looking for.
    """
    w = word.lower()
    # "-ing" first: `filtering` has to reach `filter`, or a request for "tag
    # filtering" cannot match a `filter_bookmarks` handler. Measured on the
    # corpus, that miss was real — the feature passed anyway, on the word "tag",
    # which is the check being right by accident.
    #
    # The >= 5 guard is the whole safety margin. `string` -> `str` would be a
    # false match against a very common fragment, and a false match hides a
    # missing feature, which is the thing this is looking for. Requiring five
    # characters left over keeps `filtering`, `reporting`, `notifying` and
    # rejects `string`, `thing`, `rating`.
    if w.endswith("ing") and len(w) - 3 >= 5:
        return w[:-3]
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("ses"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _content_words(text: str) -> set[str]:
    """
    The meaningful words in a phrase, with identifiers broken up.

    "CRUD for StockMovement" has to yield {crud, stock, movement}, not
    {crud, stockmovement}. The artifact spells the same idea as a route
    `/stock_movements/` and a class `StockMovement`, and comparing an unsplit
    token against split ones matches nothing — row 3 was reported as missing
    "CRUD for StockMovement" while serving five routes for it.
    """
    out = set()
    for raw in _WORD_RE.findall(text or ""):
        for piece in _split_identifier(raw) or [raw]:
            if len(piece) < 3:
                continue
            norm = _normalise(piece)
            if norm in _STOPWORDS or len(norm) < 3:
                continue
            out.add(norm)
    return out


def _split_identifier(name: str) -> list[str]:
    """`list_low_stock` / `listLowStock` / `LowStockReport` -> parts."""
    parts = re.split(r"[_\-./{}]+", name)
    out: list[str] = []
    for part in parts:
        if not part:
            continue
        out.extend(re.findall(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+", part))
    return out


def _artifact_vocabulary(project_dir: Path) -> tuple[set[str], dict]:
    """
    Every word the built artifact uses in a name a user would recognise.

    Route paths, function and class names, CLI subcommand strings, and the
    visible text of any HTML page. Deliberately NOT comments or docstrings: the
    documenter writes the requested features into prose, so counting prose would
    let a project "implement" a feature by describing it.
    """
    vocab: set[str] = set()
    evidence = {"routes": [], "functions": 0, "classes": 0, "html_pages": 0,
                "dirs": 0, "widgets": 0, "components": 0}

    # Directory names are structure the user asked for and can see. "a frontend
    # that lists bookmarks" is answered by a `frontend/` directory, and nothing
    # here collected one, so that feature passed on the word "bookmark" instead
    # — the check being right by accident, which is what this pass removes.
    for path in project_dir.rglob("*"):
        if not path.is_dir():
            continue
        if any(part in _VOCAB_SKIP_DIRS for part in path.parts):
            continue
        # An empty directory is not a feature. Without this, a build could
        # satisfy "a frontend that lists bookmarks" by creating `frontend/` and
        # putting nothing in it — the architect scaffolds directories before the
        # generators fill them, so this is a shape that really occurs.
        try:
            if not any(child.is_file() for child in path.iterdir()):
                continue
        except Exception:
            continue
        evidence["dirs"] += 1
        for part in _split_identifier(path.name):
            vocab.add(_normalise(part))

    route_re = re.compile(
        r"""@\w+\.(?:get|post|put|patch|delete|route)\s*\(\s*['"]([^'"]+)['"]""",
        re.IGNORECASE,
    )
    # `add_parser("serve")` names a subcommand. For flags, match the literal
    # anywhere rather than only the first argument of the call: argparse takes
    # the short form first, so `add_argument("-d", "--dry-run", ...)` puts
    # "-d" in the position a first-argument regex reads, and the long name --
    # the only one carrying meaning -- was never seen. Row 4 was reported as
    # missing its "dry-run flag" while implementing it.
    subparser_re = re.compile(r"""add_parser\s*\(\s*['"]([^'"]+)['"]""")
    flag_re = re.compile(r"""['"](--[A-Za-z][\w-]*)['"]""")
    # A POSITIONAL argument, which is a name the user types just as much as a
    # flag is: `add_argument("directory", ...)`. Phase 27.10 — live row 4 was
    # told "the request asked for 'accept directory input' and nothing in the
    # generated code refers to it" against exactly that line. The leading
    # letter is what separates it from `--pattern`, which `flag_re` has.
    positional_re = re.compile(r"""add_argument\s*\(\s*['"]([A-Za-z]\w*)['"]""")

    for path in project_dir.rglob("*.py"):
        if "__pycache__" in str(path) or path.name.startswith("test_"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue

        for route in route_re.findall(text):
            evidence["routes"].append(route)
            for part in _split_identifier(route):
                vocab.add(_normalise(part))

        for name in (subparser_re.findall(text) + flag_re.findall(text)
                     + positional_re.findall(text)):
            for part in _split_identifier(name):
                vocab.add(_normalise(part))

        # The controls a dashboard user actually sees. Gated on the file
        # importing the framework, so no other shape's string literals are
        # swept in: the rule here stays "a name the user would recognise",
        # never "every string in the project".
        if "streamlit" in text:
            for match in _ST_LABEL_RE.finditer(text):
                evidence["widgets"] += 1
                for word in _WORD_RE.findall(match.group("text")):
                    vocab.add(_normalise(word))
        if "dash" in text or "dcc." in text or "html." in text:
            for match in _DASH_ID_RE.finditer(text):
                evidence["widgets"] += 1
                for part in _split_identifier(match.group("text")):
                    vocab.add(_normalise(part))
            for match in _DASH_TEXT_RE.finditer(text):
                evidence["widgets"] += 1
                for word in _WORD_RE.findall(match.group("text")):
                    vocab.add(_normalise(word))

        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                evidence["functions"] += 1
            elif isinstance(node, ast.ClassDef):
                evidence["classes"] += 1
            else:
                continue
            for part in _split_identifier(node.name):
                vocab.add(_normalise(part))

    for path in project_dir.rglob("*.html"):
        if "node_modules" in str(path):
            continue
        evidence["html_pages"] += 1
        try:
            html = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        visible = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
        # The element names themselves, read before the markup is discarded.
        # A request for "adds a bookmark through a form" is answered by the page
        # having a form, and stripping all markup made that unanswerable — the
        # feature passed on "bookmark". `visible` still carries the markup at
        # this point; only script and style bodies have been removed, which is
        # exactly the text to read tags from.
        for tag in _TAG_RE.findall(visible):
            low = tag.lower()
            if low in _MEANINGFUL_TAGS:
                vocab.add(_normalise(low))

        visible = re.sub(r"(?s)<[^>]+>", " ", visible)
        for word in _WORD_RE.findall(visible):
            vocab.add(_normalise(word))

    # Markup emitted from JavaScript. A plain-JS frontend — the shape row 2 is —
    # ships a page that is one empty `<div>` and builds everything else at
    # runtime, so scanning only `.html` sees no form, no table and no button on
    # a page that has all three. `_live_verify_row2_final` is exactly that: its
    # `index.html` declares a single div and `app.js` writes `<form>`, `<input>`
    # and `<button>` into it, so "adds a bookmark through a form" could only ever
    # match on the word "bookmark".
    #
    # Only tag names are taken from JavaScript, never free words: identifiers and
    # string literals in a script are not user-visible names, and counting them
    # would let any project match almost any feature.
    for path in sorted(set(project_dir.rglob("*.js"))
                       | set(project_dir.rglob("*.jsx"))
                       | set(project_dir.rglob("*.tsx"))):
        if any(part in _VOCAB_SKIP_DIRS for part in path.parts):
            continue
        if path.name.endswith(".min.js"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except Exception:
            continue
        for tag in _TAG_RE.findall(text):
            low = tag.lower()
            if low in _MEANINGFUL_TAGS:
                vocab.add(_normalise(low))
        # In a COMPONENT file the markup is the page, so its visible text is
        # read the way an .html page's is. Still never bare identifiers: what
        # is taken is text between tags and the label-ish attributes, which is
        # what the user reads on screen.
        if path.suffix in (".jsx", ".tsx"):
            evidence["components"] += 1
            for text_node in _JSX_TEXT_RE.findall(text):
                if any(hint in text_node for hint in _JSX_CODE_HINTS):
                    continue
                visible_text = _JSX_EXPR_RE.sub(" ", text_node)
                for word in _WORD_RE.findall(visible_text):
                    vocab.add(_normalise(word))
            for match in _JSX_LABEL_ATTR_RE.finditer(text):
                for word in _WORD_RE.findall(match.group("text")):
                    vocab.add(_normalise(word))

    vocab.discard("")
    return vocab, evidence


def check_feature_coverage(root: str, intent: dict) -> VerificationOutcome:
    """
    Compare `intent["features"]` against what the artifact actually contains.
    Never raises.
    """
    features = [f for f in (intent or {}).get("features", []) if str(f).strip()]
    if not features:
        return VerificationOutcome.not_applicable(
            "feature_coverage",
            detail="the request did not enumerate any features to check",
        )

    try:
        project_dir = (Path(config.OUTPUT_DIR) / root).resolve()
    except Exception as e:
        return VerificationOutcome.not_run(
            "feature_coverage", detail=f"cannot resolve project dir: {e}"
        )
    if not project_dir.is_dir():
        return VerificationOutcome.not_run(
            "feature_coverage", detail="project directory does not exist"
        )

    vocab, ev = _artifact_vocabulary(project_dir)
    if not vocab:
        return VerificationOutcome.not_run(
            "feature_coverage",
            detail="the artifact exposes no readable names to compare against",
        )

    shapes = detect_shapes(project_dir, rel_to=Path(config.OUTPUT_DIR))

    # A web API that declares NO route cannot have its features "covered" by
    # anything, and this check must not say otherwise.
    #
    # It said otherwise four times. On rows 3 and 4 (`e3894a9e`, `9733027d`) and
    # on two corpus builds (`9600d11d`, `e6a1da32`) it reported
    # `verified, 6/6, "0 route(s)"` — printing the disproof inside its own
    # detail string — against applications `runtime_smoke` independently found
    # to serve nothing. It is the first defect in this phase to recur, and the
    # worst kind: a check certifying a dead build.
    #
    # The verdict is NOT_RUN rather than FAILED, deliberately. `route_presence`
    # already reports the defect, and filing one fact twice under two check
    # names is how a clean build acquires phantom findings. What is true here is
    # narrower and is exactly what NOT_RUN means: the check should have had
    # something to say and could not: matching feature words against an artifact
    # that exposes no endpoints proves nothing either way. A hole in the
    # evidence, and a hole is never a pass.
    #
    # Counted with `route_presence`'s AST scan rather than this module's regex,
    # so the two cannot drift into disagreeing about how many routes exist.
    if shapes.is_web:
        try:
            from tools.route_presence_check import check_project_routes
            declared = len(check_project_routes(root).routes)
        except Exception:
            declared = len(ev["routes"])
        if declared == 0:
            return VerificationOutcome.not_run(
                "feature_coverage", shape=shapes.describe(),
                detail=("this project is a web API that declares no routes at "
                        "all, so there is nothing for its requested features to "
                        "be covered BY — matching words against it would prove "
                        "nothing"),
                evidence={"routes": 0, "features": len(features)},
            )

    missing: list[str] = []
    covered = 0

    for feature in features:
        words = _content_words(str(feature))
        strong = {w for w in words if w not in _WEAK}
        # A feature described only in CRUD verbs ("create and delete") has no
        # distinguishing content; every backend would match it, so checking it
        # would prove nothing either way.
        if not strong:
            continue
        if strong & vocab:
            covered += 1
        else:
            missing.append(str(feature))

    checked = covered + len(missing)
    # What was READ, not just how many features matched. "0 route(s), 1
    # function(s)" on a working React app is what exposed that nothing here
    # opened a `.jsx` file, so the widget and component counts are printed for
    # exactly the same reason: a reader can see whether the check had anything
    # to look at before believing what it says.
    looked_at = (f"{len(ev['routes'])} route(s), {ev['functions']} function(s)")
    if ev.get("widgets"):
        looked_at += f", {ev['widgets']} widget label(s)"
    if ev.get("components"):
        looked_at += f", {ev['components']} component file(s)"
    detail = (
        f"{covered}/{checked} requested feature(s) have supporting code "
        f"({looked_at} across {shapes.describe()})"
    )
    evidence = {"covered": covered, "checked": checked,
                "missing": missing, "routes": ev["routes"][:25]}

    if missing:
        findings = [
            f"the request asked for \"{m}\" and nothing in the generated code "
            f"refers to it"
            for m in missing
        ]
        return VerificationOutcome.failed(
            "feature_coverage", findings, shape=shapes.describe(),
            detail=detail, evidence=evidence,
        )
    return VerificationOutcome.verified(
        "feature_coverage", shape=shapes.describe(),
        detail=detail, evidence=evidence,
    )
