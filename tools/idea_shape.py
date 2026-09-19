"""
tools/idea_shape.py — what an idea looks like before any token is spent (27.2).

`classify(prompt)` reads the user's idea with keyword rules and answers, for
free, the question the build would otherwise answer only after it has spent
~100K tokens: **can the result be checked automatically?**

The answer is DERIVED, not written down per shape. A shape is verifiable when
the profile it needs is enabled (`tools.stack_profile.enabled`) and one of its
checks is in `EXECUTING_CHECKS`. So when 27.5 adds `streamlit_smoke` and 27.6
adds the profile, Streamlit ideas stop being labelled unverifiable without
anyone editing this file, and a label can never promise a check that does not
exist.

It is a checker, so it is a hypothesis ([[a-checker-is-a-hypothesis]]). The
rules were measured against every past prompt, plus a table of traps written by
hand ("dashboard" is not Dash; "library lending system" is not a Python
library; "mobile-friendly" is not a mobile app); see test_phase27 §Q.

It never refuses. A label is shown, and the user decides (user decision,
2026-09-19). The IntentAnalyzer's `app_type` cross-checks it during the build
(`cross_check`), and a disagreement is written into the build's report.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class _Shape:
    #: Human wording, used in the label.
    label: str
    #: The stack profile that generates it.
    profile: str
    #: Checks that can run it. Empty: nothing can, at all.
    checks: tuple = ()
    #: When it cannot be generated as asked: what it is built as instead, and
    #: the profile that builds it. None: it is built as asked, verifiable or not.
    fallback: str | None = None


SHAPES: dict[str, _Shape] = {
    "web_app": _Shape("a web app or API", "default",
                      ("runtime_smoke", "static_smoke")),
    "cli": _Shape("a command-line tool", "default", ("cli_smoke",)),
    "library": _Shape("a Python library", "default", ("package_smoke",)),
    "streamlit": _Shape("a Streamlit app", "streamlit", ("streamlit_smoke",)),
    "dash": _Shape("a Plotly Dash app", "dash", ("dash_smoke",)),
    "react": _Shape("a React app", "react", ("spa_smoke",),
                    fallback="a web app with a plain HTML/CSS/JavaScript frontend"),
    "other_frontend": _Shape("an app in that frontend framework", "default", (),
                             fallback="a web app with a plain HTML/CSS/JavaScript "
                                      "frontend"),
    "game": _Shape("a game", "default"),
    "desktop_gui": _Shape("a desktop GUI app", "default"),
    "bot": _Shape("a chat bot", "default"),
    "mobile": _Shape("a mobile app", "default"),
    "unknown": _Shape("", "default"),
}

_I = re.IGNORECASE

#: Ordered: the first shape whose pattern matches wins. The ones nothing can
#: run come first, so a "Discord bot with a FastAPI dashboard" is labelled for
#: the part we cannot check, not hidden behind the part we can.
_RULES: tuple[tuple[str, re.Pattern], ...] = (
    # "iOS-style" is a look, not a platform.
    ("mobile", re.compile(
        r"\b(android|ios|iphone|ipad|react[ -]native|flutter|swiftui|kotlin|"
        r"mobile (app|application|game))\b(?![- ](style|like|inspired|look))",
        _I)),
    ("bot", re.compile(
        r"\b(telegram|discord|slack|whatsapp)\b[^.\n]{0,40}\bbots?\b|"
        r"\bbots?\b[^.\n]{0,40}\b(telegram|discord|slack|whatsapp)\b|"
        r"\baiogram\b|\bdiscord\.py\b|\bpython-telegram-bot\b", _I)),
    # Only a named game library is a strong signal. A game in the browser is a
    # web page, which static_smoke can serve.
    ("game", re.compile(r"\bpygame\b|\barcade library\b", _I)),
    ("web_app", re.compile(
        r"\bgames?\b[^.\n]{0,40}\b(browser|web ?page|html5?|javascript)\b|"
        r"\b(browser|web|html5?|javascript)[- ](based )?games?\b", _I)),
    ("desktop_gui", re.compile(
        r"\b(tkinter|tk gui|pyqt\d?|pyside\d?|kivy|wxpython|"
        r"desktop (app|application|gui|program)|gui (app|application))\b", _I)),
    ("streamlit", re.compile(r"\bstreamlit\b", _I)),
    # `\bdash\b` cannot match "dashboard": there is no word boundary inside it.
    ("dash", re.compile(r"\bplotly dash\b|\bdash (app|application|framework)\b|"
                        r"\b(in|with|using) dash\b", _I)),
    ("react", re.compile(r"\breact(\.?js)?\b|\bvite\b|\bjsx\b", _I)),
    ("other_frontend", re.compile(
        r"\b(vue(\.?js)?|angular(js)?|svelte(kit)?|next\.?js|nuxt(\.?js)?|"
        r"typescript)\b", _I)),
    ("cli", re.compile(r"\b(cli|command[- ]line|terminal (tool|app|program))\b",
                       _I)),
    ("library", re.compile(
        r"\b(python|importable|reusable|pip[- ]installable) "
        r"(library|package|module)\b|\blibrary (for|that)\b|\bsdk\b", _I)),
    ("web_app", re.compile(
        r"\b(fastapi|flask|rest(ful)? api|api|web ?app|web application|"
        r"website|web ?page|landing page|backend|frontend|html|crud)\b", _I)),
    # WEAK: a game word only decides when nothing above did. "A score tracker
    # web app for board game nights" is a web app about games.
    ("game", re.compile(
        r"\b(platformer|snake|tetris|pong|breakout|asteroids|space invaders|"
        r"flappy bird|chess|sudoku|tic[- ]tac[- ]toe|minesweeper|shooter|rpg)\b"
        r"[^.\n]{0,20}\bgame\b|"
        r"\b(video|arcade|2d|3d|puzzle|platform|board|card) game\b|"
        r"\b(a|the) game\b", _I)),
)

#: "A FastAPI backend for my mobile app": the product is the backend. A mobile
#: or bot match right after "<backend> for (a|my|...)" does not set the shape.
_FOR_CLIENT = re.compile(
    r"\b(backend|api|server|service|website|dashboard)\s+for\s+"
    r"(a|an|my|the|our|your)?\s*$", _I)

#: What the IntentAnalyzer's `app_type` is compatible with. A preflight shape
#: outside this set, for a known app_type, is a disagreement worth reporting.
_APP_TYPE_COMPATIBLE = {
    "web_app": {"web_app", "react", "other_frontend", "streamlit", "dash",
                "game", "mobile"},
    "api": {"web_app"},
    "dashboard": {"web_app", "streamlit", "dash", "react", "other_frontend"},
    "cli_tool": {"cli", "library", "game", "desktop_gui"},
    "bot": {"bot"},
}


@dataclass
class Preflight:
    shape_guess: str
    profile: str
    verifiable: bool | None      # None: unknown until the build has a shape
    substituted: bool
    needs_confirmation: bool
    reason: str
    will_build_as: str
    matched: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


_OPTIONAL = re.compile(r"\b(optional(ly)?|if possible|nice to have|maybe|"
                       r"could also|bonus)\b", _I)


def _optional(text: str, start: int) -> bool:
    """Is the match inside a clause the user marked as optional?"""
    clause = re.split(r"[.;!?\n]", text[:start])[-1]
    return bool(_OPTIONAL.search(clause))


def _supported(shape: _Shape) -> bool:
    from tools.stack_profile import enabled
    from tools.verification import EXECUTING_CHECKS
    return (shape.profile in enabled()
            and any(c in EXECUTING_CHECKS for c in shape.checks))


def classify(prompt: str) -> Preflight:
    """The pre-build label for an idea. Deterministic, zero tokens, never raises."""
    text = prompt or ""
    matched: list[str] = []
    guess = "unknown"
    for name, pattern in _RULES:
        for m in pattern.finditer(text):
            if _optional(text, m.start()):
                # "…a PDF report tool. Optionally add a Streamlit UI." The
                # idea is the report tool; labelling it "a Streamlit app we
                # cannot check" overstated 17 real builds. Recorded, not used.
                matched.append(f"{name} (optional): {m.group(0)!r}")
                continue
            if name in ("mobile", "bot") and _FOR_CLIENT.search(
                    re.split(r"[.;!?\n]", text[:m.start()])[-1]):
                matched.append(f"{name} (the client, not the product): "
                               f"{m.group(0)!r}")
                continue
            matched.append(f"{name}: {m.group(0)!r}")
            if guess == "unknown":
                guess = name
            break

    shape = SHAPES[guess]
    if guess == "unknown":
        return Preflight(
            guess, "default", None, False, False,
            "No specific kind of app was recognised. The builder will choose a "
            "web app, command-line tool or library; the build report says "
            "whether it could be checked.",
            "whatever the builder chooses", matched)

    if _supported(shape):
        return Preflight(
            guess, shape.profile, True, False, False,
            f"This looks like {shape.label}, which the builder can run and "
            f"check automatically.",
            shape.label, matched)

    if shape.fallback:
        # Not generated as asked (yet). The substitute is a default web app,
        # which IS checked, so the honest part to say is the substitution.
        return Preflight(
            guess, "default", _supported(SHAPES["web_app"]), True, True,
            f"This looks like {shape.label}, which the builder cannot generate "
            f"yet. It will be built as {shape.fallback}, with the same "
            f"features.",
            shape.fallback, matched)

    if shape.checks:
        why = (f"This looks like {shape.label}. The builder can make one, but "
               f"cannot check it automatically yet")
    else:
        why = (f"This looks like {shape.label}. The builder can make one, but "
               f"has no way to run it automatically")
    return Preflight(
        guess, "default", False, False, True,
        why + ", so it will not be marked Verified. Test it yourself after "
              "downloading.",
        shape.label, matched)


def cross_check(preflight: dict | None, app_type: str | None) -> str | None:
    """
    A sentence for the build report when the IntentAnalyzer read the idea
    differently from the preflight, else None. Never raises.
    """
    try:
        guess = (preflight or {}).get("shape_guess") or "unknown"
        app_type = (app_type or "").strip()
        if guess == "unknown" or app_type not in _APP_TYPE_COMPATIBLE:
            return None
        if guess in _APP_TYPE_COMPATIBLE[app_type]:
            return None
        label = SHAPES.get(guess, SHAPES["unknown"]).label or guess
        return (f"Before the build, the idea looked like {label}; the build's "
                f"own analysis classified it as `{app_type}`. If the result is "
                f"not what you asked for, rephrase the idea and build again.")
    except Exception:
        return None
