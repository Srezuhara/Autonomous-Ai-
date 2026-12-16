"""
tools/requirements_filter.py — what a networked install is allowed to fetch
===========================================================================

Security review 2026-12-15, F4. A build's requirements.txt is written by a
model, and the model follows the user's prompt, so every line in it is
attacker-controlled. `pip install -r` honours far more than package names:
`git+https://…`, direct URLs, `name @ url`, local paths, and options such as
`--index-url`, `--extra-index-url`, `-e` and `-r other.txt` inside the file.
Any of those points pip at a server the attacker runs, while the install
container has the network.

So only a plain requirement passes: a name, optional extras, optional version
specifiers and an optional environment marker (`name[extra]>=1,<2; python_version
< "3.12"`). Everything else is dropped and reported, the way an uninstallable
package already was.

The install itself also takes `PIP_SAFE_FLAGS`:

  * `--only-binary=:all:` — wheels only. A source distribution runs its
    `setup.py` at install time, i.e. arbitrary code WITH the network. A wheel
    runs nothing until the app imports it, and the app runs with no network.
  * `--index-url https://pypi.org/simple` — PyPI and nothing else, whatever
    the environment says.
  * `--no-input` — never wait on a prompt.

Measured before wiring (2026-12-16): every one of the 19 packages the 114 saved
builds' requirements files name ships a Linux wheel, and no line in any of
them is dropped by this filter.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

PYPI_INDEX = "https://pypi.org/simple"

#: Added to every networked `pip install` of generated requirements.
PIP_SAFE_FLAGS = ("--only-binary=:all:", "--index-url", PYPI_INDEX, "--no-input")

#: Added to every networked `npm install`: lifecycle scripts are code too.
NPM_SAFE_FLAGS = ("--ignore-scripts",)

_URLISH = re.compile(r"://|^git\+|^hg\+|^svn\+|^bzr\+|^file:", re.IGNORECASE)
_PATHISH = re.compile(r"^[./~\\]|\.(whl|zip|tar\.gz|tgz|tar\.bz2|tar)$", re.IGNORECASE)
# Every character a plain requirement can need: names, extras, specifiers and
# a marker (`; python_version < "3.12" and os_name == 'posix'`). A marker VALUE
# may hold any text, and `pip_install_requirements` hands requirements to a
# shell (`sh -c`, or cmd locally) inside double quotes, where `$(…)`, a
# backtick or `%VAR%` still expands, so anything else is refused.
_PLAIN_CHARS = re.compile(r"[A-Za-z0-9 ._\-\[\],<>=!~*;'\"()+]+")


def check_line(line: str) -> tuple[str | None, str | None]:
    """
    `(requirement, None)` for a line that may be installed, `(None, reason)`
    for one that may not, `(None, None)` for a blank or comment line.

    The requirement is returned as packaging normalises it, so what is handed
    to pip is exactly what was checked.
    """
    from packaging.requirements import InvalidRequirement, Requirement

    # No plain requirement contains `#`; a URL's `#egg=` fragment goes with
    # the rest of a line that is refused below anyway.
    text = line.split("#", 1)[0].strip()
    if not text:
        return None, None
    if text.startswith("-"):
        return None, f"{text[:80]!r}: an option line (index, -e, -r, …) is not allowed"
    if _URLISH.search(text) or _PATHISH.search(text):
        return None, f"{text[:80]!r}: a URL or local path, not a package name"
    if not _PLAIN_CHARS.fullmatch(text):
        return None, f"{text[:80]!r}: a character no plain requirement needs"
    try:
        req = Requirement(text)
    except InvalidRequirement as e:
        return None, f"{text[:80]!r}: not a valid requirement ({e})"
    if req.url:
        return None, f"{text[:80]!r}: a direct reference (`name @ url`) is not allowed"
    return str(req), None


def filter_text(text: str) -> tuple[list[str], list[str]]:
    """`(requirements kept, reasons for the lines dropped)` for a whole file."""
    kept, dropped = [], []
    for raw in (text or "").splitlines():
        req, why = check_line(raw)
        if req:
            if req not in kept:
                kept.append(req)
        elif why:
            dropped.append(why)
    return kept, dropped


def filter_files(paths) -> tuple[list[str], list[str]]:
    """`filter_text` over several requirements files, in order."""
    kept, dropped = [], []
    for p in paths:
        try:
            text = open(p, encoding="utf-8", errors="ignore").read()
        except OSError as e:
            dropped.append(f"{p}: could not be read ({e})")
            continue
        k, d = filter_text(text)
        kept += [r for r in k if r not in kept]
        dropped += d
    if dropped:
        logger.warning("📦 Refused %d requirement line(s): %s",
                       len(dropped), "; ".join(dropped[:5]))
    return kept, dropped
