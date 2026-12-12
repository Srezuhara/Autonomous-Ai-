"""
tools/refine_base.py — the parent version, and the copy a refine works on

The rule this file exists to enforce
------------------------------------
**A refine never edits the parent in place.** It copies the parent's directory
to a new one named for the new build, and everything after that touches only
the copy.

This is not tidiness. The parent is a version somebody is using: it built, it
was verified, and its `verification` record is the baseline the regression gate
measures the child against. If a refine edited it directly, then a refine that
went wrong would have destroyed the working version AND the evidence needed to
notice — the gate would compare the broken code against a record describing the
code that used to be there, and every answer it gave would be about a build
that no longer exists.

So the parent directory is read-only to everything downstream.
`clone_parent` and `probe_copy` are the only functions here that write, and
both write only to a NEW directory, never to the parent's.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from tools.build_files import ignore_links

logger = logging.getLogger(__name__)

#: Never copied into the child. Build artefacts and caches: reproducible,
#: sometimes enormous, and a stale `__pycache__` copied alongside edited source
#: is a genuine hazard — Python will import the `.pyc` if its timestamp wins.
_SKIP_NAMES = {
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    "node_modules", ".git", ".venv", "venv", "dist", "build", ".next",
    "htmlcov", ".coverage",
}

#: Pipeline documents that describe the PARENT's build session. They are
#: regenerated for the child, and carrying the parent's copy across would have
#: the child shipping a report about a build that is not it.
_SKIP_FILES = {"BUILD_CONTEXT.md", "SESSION_CONTEXT.md", "BUILD_REPORT.md"}


class RefineBaseError(RuntimeError):
    """The parent cannot be used as a base. Always fatal to the refine."""


@dataclass
class ParentSnapshot:
    """
    Everything a refine needs to know about the version it is building on.

    `verification` is deliberately the RAW column. The regression gate must be
    the thing that decides what an unreadable record means, and it cannot do
    that if something on the way here has already turned it into an empty list.
    """

    build_id: str
    project_id: str
    version: int
    output_path: str
    prompt: str = ""
    app_name: str = ""
    app_type: str = ""
    build_shape: str = ""
    status: str = ""
    verification: object = None          # raw `projects.verification`
    owner_id: str = ""
    files: list = field(default_factory=list)
    #: A repair rebuild's `tools.failure_brief.FailureBrief`: set by the runner,
    #: never read from the database. None for an ordinary refine.
    repair: object = None

    @property
    def root(self) -> Path:
        return _resolve(self.output_path)

    def summary(self) -> str:
        """
        The project, in the few lines a change planner needs to orient itself.

        Short on purpose: every character here is a character not spent on the
        project's actual code, and the code is what makes a plan correct.
        """
        lines = [f"Name: {self.app_name or '(unnamed)'}"]
        if self.app_type:
            lines.append(f"Type: {self.app_type}")
        if self.build_shape:
            lines.append(f"Shape: {self.build_shape}")
        lines.append(f"Currently at version {self.version}.")
        if self.prompt:
            lines.append(f"Originally asked for: {self.prompt}")
        if self.files:
            shown = ", ".join(self.files[:40])
            more = f", … {len(self.files) - 40} more" if len(self.files) > 40 else ""
            lines.append(f"Files: {shown}{more}")
        return "\n".join(lines)


def _resolve(output_path) -> Path:
    """
    A build's directory on disk.

    `output_path` is stored relative to the repository root and already carries
    OUTPUT_DIR (`generated_projects/bookmark_manager_9e0db56c`). This project
    has two path conventions and a bare `open()` against the wrong one reads
    nothing while reporting no error, so the resolution lives in one place.
    """
    path = Path(output_path)
    if path.is_absolute() or path.exists():
        return path
    candidate = Path(os.getenv("OUTPUT_DIR", "generated_projects")) / path.name
    return candidate if candidate.exists() else path


def snapshot_from_build(build_id: str) -> ParentSnapshot:
    """
    Read a parent version out of the database and off disk.

    Raises `RefineBaseError` when the build cannot serve as a base, naming
    which of the reasons it is. A refine that cannot start must say why in a
    form the API can hand back — "the version you asked to refine has no files
    on disk" is actionable, and a KeyError is not.
    """
    from api_platform import database as db

    row = db.get_project(build_id)
    if not row:
        raise RefineBaseError(f"there is no build {build_id}")
    if not row.get("output_path"):
        raise RefineBaseError(
            f"build {build_id} has no output directory; there is nothing to "
            "build on")

    root = _resolve(row["output_path"])
    if not root.is_dir():
        raise RefineBaseError(
            f"build {build_id}'s files are not on disk at {row['output_path']}")

    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_NAMES]
        for name in sorted(filenames):
            if name in _SKIP_FILES:
                continue
            try:
                files.append((Path(dirpath) / name).relative_to(root).as_posix())
            except ValueError:
                continue
    if not files:
        raise RefineBaseError(
            f"build {build_id}'s directory is empty; there is nothing to "
            "build on")

    return ParentSnapshot(
        build_id=build_id,
        project_id=row.get("project_id") or "",
        version=int(row.get("version") or 1),
        output_path=row["output_path"],
        prompt=row.get("prompt") or "",
        app_name=row.get("app_name") or "",
        app_type=row.get("app_type") or "",
        build_shape=row.get("build_shape") or "",
        status=row.get("status") or "",
        verification=row.get("verification"),
        owner_id=row.get("owner_id") or "",
        files=sorted(files),
    )


def child_root(parent: ParentSnapshot, child_build_id: str) -> Path:
    """
    Where the child version's files go.

    Named the same way `agents/architect.py` names a from-scratch build —
    `{app_name}_{build_id[:8]}` — so a refined version is indistinguishable
    from any other build to every tool that walks `OUTPUT_DIR`.
    """
    base = parent.root.name
    # Strip the parent's own build-id suffix so versions do not accumulate one
    # per refine: bookmark_manager_9e0db56c_a1b2c3d4_e5f6g7h8.
    stem = base.rsplit("_", 1)[0] if "_" in base else base
    stem = stem or (parent.app_name or "project")
    return Path(os.getenv("OUTPUT_DIR", "generated_projects")) / \
        f"{stem}_{child_build_id[:8]}"


def clone_parent(parent: ParentSnapshot, child_build_id: str) -> Path:
    """
    Copy the parent's files into a fresh directory for the child. Returns it.

    The ONLY writing function in this module, and it writes only inside the
    child's directory. If this raises, the refine must not proceed: a partial
    copy is a project with some of its files, which would fail verification in
    ways that look like the change broke something.
    """
    source = parent.root
    if not source.is_dir():
        raise RefineBaseError(
            f"the parent's files are not on disk at {parent.output_path}")

    target = child_root(parent, child_build_id)
    if target.resolve() == source.resolve():
        # Defensive, and worth the two lines: everything downstream assumes it
        # is writing to a copy, so if these ever resolved to the same place the
        # refine would be editing the parent in place with nothing to notice.
        raise RefineBaseError(
            f"the child would be written over the parent at {target}")

    if target.exists():
        logger.info(f"refine: clearing a stale child directory at {target}")
        shutil.rmtree(target, ignore_errors=True)

    def _ignore(_dir, names):
        # Symlinks are dropped, never followed: a link planted by generated
        # code would otherwise copy a host file into a build its owner (or a
        # remixer) can download. See tools/build_files.py.
        return ({n for n in names if n in _SKIP_NAMES or n in _SKIP_FILES}
                | ignore_links(_dir, names))

    try:
        shutil.copytree(source, target, ignore=_ignore, symlinks=True)
    except Exception as e:
        # Leave nothing half-copied behind: a directory with some of a
        # project's files verifies as a broken project, not as a failed copy.
        shutil.rmtree(target, ignore_errors=True)
        raise RefineBaseError(
            f"could not copy the parent version: {e}") from e

    copied = sum(1 for _ in target.rglob("*") if _.is_file())
    logger.info(
        f"refine: copied {copied} file(s) from {source.name} to {target.name}; "
        f"the parent is untouched")
    return target


#: The prefix of a throwaway copy made only to PROBE the unchanged parent.
#: `tools/verify_corpus.py` skips it, so a crashed refine that leaves one
#: behind is never mistaken for a build.
PROBE_PREFIX = "_refine_probe_"


def probe_copy(parent: ParentSnapshot) -> Path:
    """
    A throwaway copy of the parent to boot and probe. The caller deletes it.

    31.10's route baseline has to come from the UNCHANGED version, and
    probing the parent in place would write the app's database into it,
    breaking the one promise this module makes. Probing the child's clone
    instead would leave that database in the directory the child is then
    verified in, so the child would be measured against state the baseline
    created. Each probe therefore gets a copy of its own, made exactly as
    `clone_parent` makes the child's, so both start from the same state.
    """
    import uuid

    import config

    source = parent.root
    if not source.is_dir():
        raise RefineBaseError(
            f"the parent's files are not on disk at {parent.output_path}")
    target = Path(config.OUTPUT_DIR) / f"{PROBE_PREFIX}{uuid.uuid4().hex[:12]}"
    if target.resolve() == source.resolve():               # pragma: no cover
        raise RefineBaseError(f"the probe copy would overwrite the parent at {target}")

    def _ignore(_dir, names):
        return ({n for n in names if n in _SKIP_NAMES or n in _SKIP_FILES}
                | ignore_links(_dir, names))

    try:
        shutil.copytree(source, target, ignore=_ignore, symlinks=True)
    except Exception as e:
        shutil.rmtree(target, ignore_errors=True)
        raise RefineBaseError(f"could not copy the parent to probe it: {e}") from e
    return target


def parent_digest(parent: ParentSnapshot) -> dict:
    """
    A fingerprint of the parent's files, for proving it was not modified.

    `{relative path: (size, sha256)}`. The test suite takes one before a refine
    and one after and requires them to be identical — the roadmap's "the parent
    directory is byte-identical after a refine" made checkable. Sizes alone
    would miss a same-length edit, which is exactly what a spliced function
    often is.
    """
    import hashlib

    root = parent.root
    out: dict = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_NAMES]
        for name in sorted(filenames):
            full = Path(dirpath) / name
            try:
                rel = full.relative_to(root).as_posix()
                data = full.read_bytes()
            except (OSError, ValueError):
                continue
            out[rel] = (len(data), hashlib.sha256(data).hexdigest())
    return out
