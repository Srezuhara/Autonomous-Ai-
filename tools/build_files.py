"""
tools/build_files.py — walking a build directory without being led out of it.

Generated code runs with its build folder mounted read-write, so it can create
symlinks there. On a POSIX host the container's paths ARE the host's paths
(`tools/sandbox.py`), so a link like `x -> /srv/.../platform.db` or
`-> /proc/self/environ` written by a generated app points at the real host file,
and every host-side reader that follows it (the ZIP download, the report
routes, the public gallery report, refine and remix copies) would hand that
file to whoever asked for the build.

Two layers, both here:

  * `purge_escaping_links(root)` runs after every sandboxed program exits and
    deletes any link whose target leaves the build. Links INSIDE the build are
    kept: `npm install` makes `node_modules/.bin/*` relative links that the
    React builds need.
  * `iter_files` / `read_confined` are for the readers that serve a build to a
    person. They never follow a link at all, so a link created after the purge
    (or by an old build) still cannot leak.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _target_escapes(link: Path, root: Path) -> bool:
    """True when the link's target is outside `root` (or cannot be resolved)."""
    try:
        target = Path(os.path.realpath(link))
    except (OSError, RuntimeError):
        return True
    return not _inside(target, root)


def escaping_links(root: str | os.PathLike) -> list[Path]:
    """Every symlink under `root` whose target leaves `root`. Never follows one."""
    base = Path(os.path.realpath(root))
    found: list[Path] = []
    if not base.is_dir():
        return found
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink() and _target_escapes(p, base):
                found.append(p)
    return found


def purge_escaping_links(root: str | os.PathLike) -> int:
    """Delete every link under `root` that points outside it. Returns the count."""
    removed = 0
    for link in escaping_links(root):
        try:
            link.unlink()
            removed += 1
        except OSError as e:
            logger.warning(f"could not remove escaping link {link}: {e}")
    if removed:
        logger.warning(
            f"🔗 Removed {removed} symlink(s) pointing outside the build at {root}")
    return removed


def iter_files(root: str | os.PathLike) -> Iterator[Path]:
    """Regular files under `root`, sorted, never through or at a symlink."""
    base = Path(root)
    real = Path(os.path.realpath(base))
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        # Prune linked directories so the walk cannot be led elsewhere.
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
        for name in filenames:
            p = Path(dirpath) / name
            if p.is_symlink() or not p.is_file():
                continue
            if not _inside(Path(os.path.realpath(p)), real):
                continue
            out.append(p)
    yield from sorted(out)


def read_confined(root: str | os.PathLike, path: str | os.PathLike) -> bytes | None:
    """The bytes of `path` if it is a regular, non-linked file inside `root`."""
    p = Path(path)
    real_root = Path(os.path.realpath(root))
    # Any link on the way (the file or a parent directory) is refused.
    probe = p
    while True:
        if probe.is_symlink():
            return None
        if Path(os.path.realpath(probe)) == real_root or probe.parent == probe:
            break
        probe = probe.parent
    if not p.is_file() or not _inside(Path(os.path.realpath(p)), real_root):
        return None
    return p.read_bytes()


def ignore_links(src_dir: str, names: list[str]) -> set[str]:
    """A `shutil.copytree` ignore that drops every symlink.

    Used with `symlinks=True` as well, so a link is never followed while
    copying and never recreated in the copy.
    """
    return {n for n in names if os.path.islink(os.path.join(src_dir, n))}
