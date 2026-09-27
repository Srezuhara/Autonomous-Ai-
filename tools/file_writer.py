"""
tools/file_writer.py — File system tools for AI agents.
Agents use these to physically create project files on disk.
"""
import json
import logging
import os
from pathlib import Path

import config

logger = logging.getLogger(__name__)


#: How deep under OUTPUT_DIR a path must be. A FILE always lives inside a
#: build's folder (`<root>/<file>`); the top level of OUTPUT_DIR holds the
#: platform's own state (`platform.db`, `token_ledger.json`, `.project_memory`)
#: and no generated write or read has any business there.
_FILE_DEPTH = 2
_FOLDER_DEPTH = 1


def _same_part(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def _resolve(path_arg: str, min_depth: int = _FILE_DEPTH) -> Path:
    """Resolve a path the pipeline asked for, confined to ONE build's folder.

    The paths reaching here are built from model output (`root_folder`, each
    file's `path`). The old check was `str(full).startswith(str(base))` over
    the whole OUTPUT_DIR, which let `<root>/../platform.db` overwrite the
    platform database and `<root>/../<other build>/main.py` write into another
    user's build, and let a sibling like `generated_projects_x` through.

    Rules:
      * a relative path may not contain `..` or a drive/colon component;
      * the resolved path must be inside OUTPUT_DIR (a real containment test);
      * it must be at least `min_depth` levels deep (files: inside a build);
      * it may not enter a dot-folder at the top level (`.project_memory`);
      * the build folder it resolves into must be the one it NAMED, so a
        symlink planted in a build cannot redirect a write into another one.
    """
    base = Path(config.OUTPUT_DIR).resolve()
    raw = Path(path_arg)
    if raw.is_absolute():
        # Our own callers pass absolute paths found by walking a build.
        lexical = None
        for root in (base, Path(os.path.abspath(config.OUTPUT_DIR))):
            try:
                lexical = Path(os.path.abspath(raw)).relative_to(root)
                break
            except ValueError:
                continue
        if lexical is None:
            raise ValueError(f"Path traversal detected: {path_arg}")
    else:
        if any(part == ".." or ":" in part for part in raw.parts):
            raise ValueError(f"Path traversal detected: {path_arg}")
        lexical = raw
    named = [p for p in lexical.parts if p not in ("", ".")]

    full = (base / lexical).resolve()
    try:
        rel = full.relative_to(base)
    except ValueError:
        raise ValueError(f"Path traversal detected: {path_arg}") from None
    if len(rel.parts) < min_depth:
        raise ValueError(f"Path is outside any build folder: {path_arg}")
    if rel.parts and rel.parts[0].startswith("."):
        raise ValueError(f"Path enters platform state: {path_arg}")
    if named and rel.parts and not _same_part(rel.parts[0], named[0]):
        raise ValueError(f"Path resolves into a different build: {path_arg}")
    return full


def create_folder(folder_path: str) -> str:
    """Create a folder (and any missing parents)."""
    path = _resolve(folder_path, _FOLDER_DEPTH)
    path.mkdir(parents=True, exist_ok=True)
    logger.info(f"📁 Created folder: {path}")
    return str(path)


def create_file(file_path: str, content: str = "") -> str:
    """Create a file with optional content. Creates parent folders too."""
    path = _resolve(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    logger.info(f"📄 Created file: {path} ({len(content)} chars)")
    return str(path)


def write_json(file_path: str, data: dict | list) -> str:
    """Write a Python dict/list as formatted JSON."""
    content = json.dumps(data, indent=2, ensure_ascii=False)
    return create_file(file_path, content)


def read_file(file_path: str) -> str:
    """Read and return file contents."""
    path = _resolve(file_path)
    if not path.exists():
        raise FileNotFoundError(f"File not found: {path}")
    return path.read_text(encoding="utf-8")


def list_files(folder_path: str = "") -> list[str]:
    """List all files recursively inside a folder."""
    path = _resolve(folder_path, 0 if not folder_path else _FOLDER_DEPTH)
    if not path.exists():
        return []
    return [
        str(f.relative_to(Path(config.OUTPUT_DIR).resolve()))
        for f in path.rglob("*")
        if f.is_file()
    ]


def delete_file(file_path: str) -> str:
    """Delete a file."""
    path = _resolve(file_path)
    if path.exists():
        path.unlink()
        logger.info(f"🗑️  Deleted: {path}")
        return f"Deleted: {path}"
    return f"File not found: {path}"


# ── Smoke test ────────────────────────────────────────────
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    print("Testing file_writer tools...\n")

    create_folder("test_project/src")
    create_file("test_project/src/main.py", "print('Hello from AI!')\n")
    create_file("test_project/README.md", "# Test Project\nGenerated by AI App Builder.\n")
    write_json("test_project/config.json", {"name": "test", "version": "0.1.0"})

    print("\nFiles created:")
    for f in list_files("test_project"):
        print(f"  {f}")

    print("\nReading main.py:")
    print(read_file("test_project/src/main.py"))

    delete_file("test_project/config.json")
    print("config.json deleted.")
    print("\n✅ file_writer tests passed!")
