"""
api_platform/remix.py — a remix is a copy, re-verified on its own (Phase 32)
===========================================================================

A remix gives a signed-in user their own copy of a published project. Two rules
shape this module, and both are the user's decisions, recorded in
`docs/PLAN_31F_32_27.md`:

  * **Zero tokens.** Copying a project needs no model. The copy is verified by
    the same deterministic verifiers the corpus runs (`verify_corpus.verify_root`)
    — no LLM client, no repair, nothing that could spend a key.
  * **A remix never inherits a badge.** The source's record describes the
    source's directory, on the day it was built. The remix's badges come from
    ITS OWN re-verification, and its status is derived from that record by the
    pipeline's own rules (`functional_verdict`, `terminal_status`), which were
    extracted for this rather than copied.

The copy is verified IN PLACE, as the pipeline verifies a fresh build, and
every file the verification created is removed afterwards — so what the
remixer receives is byte-for-byte the copy plus one `BUILD_REPORT.md`, and the
Docker environment prepared for it is the one their first refine reuses.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from pathlib import Path

logger = logging.getLogger(__name__)

#: Application state, not code. A published build's directory can hold the
#: database its own verification wrote — the source author's test rows — and
#: that must not travel to another account. Same list the corpus clone strips.
_STATE_PATTERNS = ("*.db", "*.sqlite", "*.sqlite3")

#: File extensions that count as SOURCE for "was anything generated at all".
_SOURCE_SUFFIXES = frozenset({
    ".py", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".html", ".css",
    ".vue", ".svelte",
})


def strip_state(root: Path) -> list[str]:
    """Delete databases from a fresh copy. Returns what was removed."""
    removed = []
    for pattern in _STATE_PATTERNS:
        for stale in sorted(Path(root).rglob(pattern)):
            try:
                stale.unlink()
                removed.append(stale.relative_to(root).as_posix())
            except Exception:
                pass
    return removed


def _digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _inventory(root: Path) -> tuple[dict, set]:
    """
    `({relative entry: fingerprint}, {relative real dir})`.

    Never follows or reads through a link (security review 2026-12-15, F2):
    a regular file's fingerprint is its sha256, a link's is `link:<target>`
    (a link to a folder counts as an entry, not a folder), and a FIFO, socket
    or device is `special` — hashing a FIFO would block the worker forever.
    """
    import stat as _stat

    files, dirs = {}, set()
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            full = Path(dirpath, d)
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                try:
                    files[rel] = "link:" + os.readlink(full)
                except OSError:
                    files[rel] = "link:?"
            else:
                dirs.add(rel)
        for f in filenames:
            full = Path(dirpath, f)
            rel = full.relative_to(root).as_posix()
            try:
                mode = os.lstat(full).st_mode
            except OSError:
                continue
            if _stat.S_ISREG(mode):
                files[rel] = _digest(full)
            elif _stat.S_ISLNK(mode):
                try:
                    files[rel] = "link:" + os.readlink(full)
                except OSError:
                    files[rel] = "link:?"
            else:
                files[rel] = "special"
    return files, dirs


def _remove_entry(path: Path) -> None:
    """Delete whatever is at `path` without following it."""
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def restore(root: Path, before: tuple[dict, set], pristine: Path | None) -> list[str]:
    """
    Put `root` back to `before`: remove what verification created, and copy
    back from `pristine` (the immutable source) any file it changed — an app
    that rewrites its JSON store at startup would otherwise hand the remixer a
    data file full of probe requests. Returns the paths touched.

    The copy back never writes THROUGH what is at the destination (security
    review 2026-12-15, F2). The published app's code ran with this folder
    mounted read-write; a program that swapped `app.py` for a link to the
    API's own source made `shutil.copy2` overwrite that file with the
    published (attacker-chosen) `app.py`. Whatever sits there now is deleted
    and a regular file is written in its place, reached through no link.
    """
    from tools.build_files import confined, read_confined, write_bytes_nofollow

    files_before, dirs_before = before
    files_after, dirs_after = _inventory(root)
    touched = []
    for rel in sorted(set(files_after) - set(files_before)):
        try:
            _remove_entry(root / rel)
            touched.append(rel)
        except Exception:
            pass
    # Deepest first, so a new directory's new children are gone before it is.
    for rel in sorted(dirs_after - dirs_before, key=lambda r: -r.count("/")):
        shutil.rmtree(root / rel, ignore_errors=True)
    for rel, digest in sorted(files_before.items()):
        if files_after.get(rel) == digest:
            continue
        data = None
        if pristine is not None and not digest.startswith(("link:", "special")):
            try:
                data = read_confined(pristine, Path(pristine) / rel)
            except OSError:
                data = None
        if data is None or hashlib.sha256(data).hexdigest() != digest:
            logger.warning(f"remix: {rel} changed during verification and "
                           f"could not be restored")
            continue
        try:
            # The FOLDER must be reached through no link; the entry itself is
            # what may have been swapped for one, and is replaced, not followed.
            parent_rel, _, name = rel.rpartition("/")
            parent = confined(root, parent_rel) if parent_rel else Path(os.path.realpath(root))
            parent.mkdir(parents=True, exist_ok=True)
            if parent_rel:
                # Again after the mkdir: it must not have walked into a link.
                parent = confined(root, parent_rel)
            dest = parent / name
            if os.path.lexists(dest):
                _remove_entry(dest)
            write_bytes_nofollow(dest, data)
            touched.append(rel)
        except Exception as e:
            logger.warning(f"remix: {rel} changed during verification and "
                           f"could not be restored ({e})")
    return touched


def derive_status(outcomes: list[dict], has_source_files: bool) -> tuple[str, list[str]]:
    """
    `(status, unusable_reasons)` from a re-verification record.

    The pipeline's rules, reached through the functions it now calls itself.
    `degraded` is "some check failed or never ran": a remix has had no
    remediation, so every open finding is outstanding. That can only make a
    remix's status STRICTER than its source's — the pipeline hands a failing
    generated test suite over as manual testing when the app itself was
    executed and found sound, and this does not — which is the direction
    missing evidence is allowed to err in.
    """
    from api_platform.runner import terminal_status
    from tools.verification import functional_verdict, has_executing_evidence

    unresolved: list[str] = []
    for o in outcomes:
        if o.get("status") == "failed":
            unresolved.extend(o.get("findings") or [])
        elif o.get("status") == "not_run":
            unresolved.extend(o.get("findings") or [])
            unresolved.append(
                f"{o.get('check')} did not run, so this build is unverified: "
                f"{o.get('detail') or 'no reason recorded'}")
    usable, reasons, _text_only = functional_verdict(
        outcomes, unresolved, has_source_files)
    # Phase 27.0: every check `not_applicable` is not a pass. With nothing that
    # executed the copy, it cannot be `done` — the pipeline's rule, same helper.
    degraded = (any(o.get("status") in ("failed", "not_run") for o in outcomes)
                or not has_executing_evidence(outcomes))
    status = terminal_status(cancelled=False, unusable=not usable,
                             degraded=degraded, success=True)
    return status, reasons


def has_source(root: Path) -> bool:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if d not in ("node_modules", "__pycache__", ".git")]
        if any(Path(f).suffix.lower() in _SOURCE_SUFFIXES for f in filenames):
            return True
    return False


def reverify(root: Path, pristine: Path | None = None) -> dict:
    """
    Verify a remix's directory in place, then put it back as it was.

    `root` must sit directly inside OUTPUT_DIR — every verifier takes a path
    relative to it. Returns `{shape, outcomes, status, unusable_reasons,
    smoke_summary}`. Never calls a model.
    """
    from tools import verify_corpus

    root = Path(root)
    if root.resolve().parent != Path(verify_corpus.OUT).resolve():
        raise RuntimeError(
            f"a remix must be verified from inside OUTPUT_DIR "
            f"({verify_corpus.OUT}); got {root}")

    before = _inventory(root)
    try:
        shape, outcomes = verify_corpus.verify_root(root.name)
    finally:
        touched = restore(root, before, pristine)
        if touched:
            logger.info(f"remix: undid {len(touched)} file change(s) the "
                        f"verification made in {root.name}")

    status, reasons = derive_status(outcomes, has_source(root))
    smoke = next((o for o in outcomes if o.get("check") == "runtime_smoke"), {})
    return {
        "shape": shape,
        "outcomes": outcomes,
        "status": status,
        "unusable_reasons": reasons,
        "smoke_summary": smoke.get("detail") or "",
    }


_STATUS_WORDS = {
    "verified": "passed", "failed": "FAILED", "not_run": "did not run",
    "not_applicable": "does not apply",
}


def report(*, title: str, author: str, source_build_id: str, when: str,
           verification: dict) -> str:
    """The remix's `BUILD_REPORT.md`: where it came from and what was re-run."""
    from tools.verification import (
        EXECUTING_CHECKS, NO_EXECUTION_FINDING, has_executing_evidence)

    lines = [
        f"# {title or 'Remixed project'}",
        "",
        f"Remixed from **{title or 'an untitled project'}** by **{author}** "
        f"(build `{source_build_id[:8]}`).",
        "",
        f"Verification was re-run on this copy at {when} UTC. Nothing here is "
        "inherited from the original: every result below describes THIS "
        "directory. No model was called and no tokens were spent.",
        "",
        f"**Status: {verification['status']}**",
        "",
        "| Check | Result | Kind |",
        "|---|---|---|",
    ]
    for o in verification["outcomes"]:
        check = o.get("check", "?")
        kind = "ran the app" if check in EXECUTING_CHECKS else "read the source"
        lines.append(f"| {check} | {_STATUS_WORDS.get(o.get('status'), o.get('status'))} "
                     f"| {kind} |")
    if verification.get("unusable_reasons"):
        lines += ["", "## Why this copy does not run", ""]
        lines += [f"- {r}" for r in verification["unusable_reasons"][:6]]
    elif not has_executing_evidence(verification["outcomes"]) and not any(
            o.get("check") in EXECUTING_CHECKS and o.get("status") == "failed"
            for o in verification["outcomes"]):
        lines += ["", "## Nothing ran this copy", "", f"- {NO_EXECUTION_FINDING}"]
    failed = [o for o in verification["outcomes"] if o.get("status") == "failed"]
    if failed:
        lines += ["", "## Findings", ""]
        for o in failed:
            for f in (o.get("findings") or [])[:5]:
                lines.append(f"- **{o.get('check')}**: {f}")
    lines += ["", "Refine this project to change it; the original is not "
              "affected by anything you do here.", ""]
    return "\n".join(lines)
