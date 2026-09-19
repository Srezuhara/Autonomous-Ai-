"""
tools/stack_profile.py — which prompts a build is generated with (Phase 27.1).

A **stack profile** is the per-build switch for the app shapes Phase 27 adds
(`docs/PLAN_27_TO_35.md`). `default` is today's pipeline: FastAPI or a CLI or
a library, with a plain HTML/CSS/JS frontend. The others select profile prompt
files instead of the default ones for the agents that need them.

**The rule this module exists to keep: `default` changes nothing.** Under
`default`, `apply()` does not touch a single agent, so every system prompt is
the file on disk, byte for byte. `test_phase27` §P pins the SHA-256 of every
default prompt as a loaded agent holds it. A new shape is added by adding
files under `prompts/profiles/<profile>/`, never by editing `prompts/*.txt`.

A profile file REPLACES the agent's prompt rather than being appended to it.
The React profile has to remove the architect's "no React" rule; appending
"React is allowed" after it would hand the model two contradictory
instructions.

A profile name is only accepted once its directory exists (`enabled()`).
Otherwise a build could be recorded as `streamlit` while it ran on the default
prompts, and the record would claim something that never happened.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT = "default"

#: Every profile the plan names. A profile is usable only once it has a
#: directory under PROFILES_DIR; see `enabled()`.
KNOWN = (DEFAULT, "streamlit", "dash", "react")

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
PROFILES_DIR = PROMPTS_DIR / "profiles"


class UnknownStackProfile(ValueError):
    """A profile name that is not known, or not usable yet."""


def enabled(profiles_dir: Path | None = None) -> tuple[str, ...]:
    """`default`, plus every known profile that has a prompt directory."""
    root = Path(profiles_dir or PROFILES_DIR)
    return (DEFAULT,) + tuple(
        p for p in KNOWN if p != DEFAULT and (root / p).is_dir())


def normalize(profile: str | None, profiles_dir: Path | None = None) -> str:
    """
    The profile a build will run with. Empty or None means `default`; a value
    that is unknown or not usable yet raises `UnknownStackProfile`.
    """
    name = (profile or DEFAULT).strip().lower()
    if name not in enabled(profiles_dir):
        raise UnknownStackProfile(
            f"stack profile {profile!r} is not available; "
            f"enabled: {', '.join(enabled(profiles_dir))}")
    return name


def profile_prompt_path(profile: str, stem: str,
                        profiles_dir: Path | None = None) -> Path | None:
    """The profile's replacement for `prompts/<stem>.txt`, if it has one."""
    if profile == DEFAULT:
        return None
    path = Path(profiles_dir or PROFILES_DIR) / profile / f"{stem}.txt"
    return path if path.is_file() else None


def prompt_stem(agent) -> str | None:
    """
    The `prompts/<stem>.txt` an agent was built from. Every agent module
    declares `PROMPT_FILE`, so it is read from the module rather than kept in a
    second table here that could drift.
    """
    module = sys.modules.get(type(agent).__module__)
    path = getattr(module, "PROMPT_FILE", None)
    return Path(path).stem if path else None


def apply(agents: dict, profile: str,
          profiles_dir: Path | None = None) -> list[str]:
    """
    Swap each agent's system prompt for the profile's file, where the profile
    has one. Returns the prompt stems replaced, which the build records.

    `agents` maps attribute names to agent objects. Under `default` this
    returns `[]` without touching any agent: that is the guarantee §P pins.
    """
    profile = normalize(profile, profiles_dir)
    if profile == DEFAULT:
        return []
    replaced = []
    for agent in agents.values():
        stem = prompt_stem(agent)
        path = profile_prompt_path(profile, stem, profiles_dir) if stem else None
        if path is None:
            continue
        agent.system_prompt = path.read_text(encoding="utf-8")
        replaced.append(stem)
    logger.info(f"🧩 Stack profile {profile!r}: replaced the "
                f"{', '.join(replaced) or 'no'} prompt(s)")
    return replaced
