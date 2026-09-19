"""
tools/js_check.py — can this JavaScript be parsed? Asked of a real parser.

Phase 31.11. A refine could not edit JavaScript at all: symbol splicing needs an
AST and this process has none for JS, so every planned `.js` edit was refused
and a web app's frontend could never be refined. The fix is a whole-file
rewrite for SMALL files, and this module is its guard. A rewritten file is
written only if `node --check` parses it, in the same module mode the original
parses in.

Why the mode matters: a browser script is often an ES module (`import x from
'./y.js'`), which `node --check` rejects as CommonJS. So the ORIGINAL decides
the mode: whichever of CommonJS or ESM it parses in, the replacement must parse
in too. An original that parses in neither is not a file this can vouch for,
and the edit is refused rather than written unchecked.

`node` runs through `tools.sandbox`, like everything else that touches a build.
The Docker image is `node:20-bookworm-slim`, so the check costs nothing there;
on `SANDBOX_BACKEND=local` it needs `node` on the host and says so when absent.
"""

from __future__ import annotations

import logging
import shutil
import uuid
from pathlib import Path

logger = logging.getLogger(__name__)

#: Seconds. Parsing a 6 KB file takes milliseconds; the slack is for the
#: container starting.
_TIMEOUT = 60

#: `.cjs` is always CommonJS and `.mjs` always ESM, whatever package.json says.
_MODES = ("cjs", "mjs")


def node_available() -> bool:
    """Whether a `node --check` can run at all under the current backend."""
    try:
        from tools import sandbox
        if sandbox.backend() == "docker":
            return True
    except Exception:
        return False
    return shutil.which("node") is not None


def check(code: str, mode: str, workdir) -> tuple:
    """
    `(True, "")` if `code` parses as `mode`, `(False, why)` if it does not, and
    `(None, why)` if the check itself could not run. Never raises.

    The candidate is written beside the project (inside `workdir`, which the
    Docker backend mounts) under a dotted throwaway name, and always removed.
    """
    from tools import sandbox

    # Absolute, always. The Docker backend maps host paths it RECOGNISES into
    # the container; a relative `generated_projects\x\.refine_check.cjs` was
    # passed through untranslated and node reported "Cannot find module" for
    # every file. The local backend never showed it, so the offline suite
    # passed while the check was unusable exactly where the refine runs.
    workdir = Path(workdir).resolve()
    probe = workdir / f".refine_check_{uuid.uuid4().hex[:10]}.{mode}"
    try:
        probe.write_text(code, encoding="utf-8")
        proc = sandbox.run(["node", "--check", str(probe)], timeout=_TIMEOUT,
                           cwd=str(workdir), capture_output=True, text=True)
    except Exception as e:
        return None, f"the JavaScript parser could not be run ({type(e).__name__}: {e})"
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    if proc.returncode == 0:
        return True, ""
    err = (proc.stderr or proc.stdout or "").strip()
    # node prints the file, the offending line, a caret, the error, and then
    # (since v20-ish) its own version. The "…Error: …" line is the one a
    # reader needs; the version banner is what "the last line" used to give.
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    named = [ln for ln in lines if "Error" in ln]
    return False, (named[-1] if named else lines[-1] if lines
                   else f"node exited {proc.returncode}")


def parse_mode(original: str, workdir) -> tuple:
    """
    `(mode, why)`: the module mode the ORIGINAL file parses in, or None.

    A `None` whose `why` says the parser could not run is a missing tool, not
    a verdict about the file, and the caller reports it that way.
    """
    reasons = []
    for mode in _MODES:
        ok, why = check(original, mode, workdir)
        if ok is None:
            return None, why
        if ok:
            return mode, ""
        reasons.append(f"{mode}: {why}")
    return None, ("the original file does not parse as CommonJS or as an ES "
                  "module (" + "; ".join(reasons) + ")")


def declarations(source: str) -> list:
    """Top-level function/class/const names, by the same rule project_memory
    uses to chunk a JS file — so what the planner saw named is what is kept."""
    from tools.project_memory import _JS_DECL

    names = []
    for m in _JS_DECL.finditer(source or ""):
        line_start = source.rfind("\n", 0, m.start()) + 1
        if m.start() != line_start:
            continue
        name = m.group("fn") or m.group("cls") or m.group("var")
        if name:
            names.append(name)
    return names
