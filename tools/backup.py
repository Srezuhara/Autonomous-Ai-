"""
Back up the platform, and prove the backup restores (Phase 34).

Two things are backed up and one is deliberately not:

  * **`platform.db`** via SQLite's own online backup API. Not `cp`: the file
    can be mid-transaction, and a copied one is then a file that opens fine
    and is missing the last write, or refuses to open at all. `Connection.backup`
    takes a consistent snapshot of a live database.
  * **`generated_projects/`** as a tarball — every build's code, which is what
    a user paid tokens for and the only thing here that cannot be regenerated.
  * **Chroma is excluded.** It is an index over project files, rebuildable from
    them, and it is the largest thing on disk.

A backup nobody has restored is a hope. `verify` opens the copy, counts its
rows against the live database and reads a sample back, so the check is on
CONTENTS rather than on a file existing with a plausible size — this project
has been caught before by "not touched" judged by name.

    venv/Scripts/python.exe tools/backup.py create  [--out DIR]
    venv/Scripts/python.exe tools/backup.py verify  <backup.db>
    venv/Scripts/python.exe tools/backup.py restore <backup.db> [--force]

`restore` refuses to overwrite a live database unless `--force` is given, and
always writes a `.pre-restore` copy of what it replaced first.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import shutil
import sqlite3
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402

OUTPUT_DIR = Path(config.OUTPUT_DIR)
LIVE_DB = OUTPUT_DIR / "platform.db"

#: Directories inside OUTPUT_DIR that are not a build's source.
_EXCLUDE = {"__pycache__", "chroma", "chroma_db", ".pytest_cache"}


def _stamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d_%H%M%S")


def _counts(db_path: Path) -> dict:
    """Row counts per table — the thing a restore has to reproduce."""
    out = {}
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'")]
        for t in tables:
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    finally:
        conn.close()
    return out


def create(out_dir: Path) -> tuple[Path, Path | None]:
    """A consistent DB snapshot plus a tarball of the builds."""
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _stamp()

    db_out = out_dir / f"platform_{stamp}.db"
    if not LIVE_DB.is_file():
        raise SystemExit(f"no database at {LIVE_DB}")

    # The online backup API, not a file copy: a copied file can be
    # mid-transaction and open fine while missing the last write.
    source = sqlite3.connect(str(LIVE_DB))
    try:
        dest = sqlite3.connect(str(db_out))
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    print(f"  database -> {db_out}  ({db_out.stat().st_size:,} bytes)")

    tar_out = out_dir / f"generated_projects_{stamp}.tar.gz"
    kept = 0
    with tarfile.open(tar_out, "w:gz") as tar:
        for entry in sorted(OUTPUT_DIR.iterdir()):
            if entry.name in _EXCLUDE or entry.name.endswith(".db"):
                continue
            if entry.is_dir():
                tar.add(entry, arcname=entry.name,
                        filter=lambda ti: None
                        if any(p in _EXCLUDE for p in Path(ti.name).parts)
                        else ti)
                kept += 1
    print(f"  builds   -> {tar_out}  ({tar_out.stat().st_size:,} bytes, "
          f"{kept} project(s); chroma excluded, it rebuilds from these)")
    return db_out, tar_out


def verify(backup_db: Path) -> bool:
    """Is this backup a database, and does it hold what the live one holds?

    Compared by CONTENTS. A file of a plausible size with the right name is
    what a broken backup looks like.
    """
    if not backup_db.is_file():
        print(f"  MISSING: {backup_db}")
        return False

    try:
        got = _counts(backup_db)
    except sqlite3.DatabaseError as e:
        print(f"  NOT A DATABASE: {e}")
        return False

    if not got:
        print("  the backup has no tables")
        return False

    ok = True
    if LIVE_DB.is_file():
        live = _counts(LIVE_DB)
        for table, n in sorted(live.items()):
            mine = got.get(table)
            mark = "ok " if mine == n else "DIFF"
            if mine != n:
                ok = False
            print(f"  {mark} {table:<28} live {n:>6}   backup "
                  f"{'missing' if mine is None else mine:>6}")
    else:
        for table, n in sorted(got.items()):
            print(f"  --  {table:<28} backup {n:>6}  (no live db to compare)")

    # Read something back, so "it opens" is not the whole claim.
    conn = sqlite3.connect(f"file:{backup_db}?mode=ro", uri=True)
    try:
        if got.get("projects"):
            row = conn.execute(
                "SELECT build_id, status FROM projects "
                "ORDER BY rowid DESC LIMIT 1").fetchone()
            print(f"  read back: most recent project {row[0][:8]} ({row[1]})")
    finally:
        conn.close()
    return ok


def restore(backup_db: Path, force: bool) -> None:
    if not verify(backup_db):
        raise SystemExit("refusing to restore a backup that does not verify")
    if LIVE_DB.is_file() and not force:
        raise SystemExit(
            f"{LIVE_DB} exists. Stop the server and pass --force. "
            f"The current file will be kept as .pre-restore first.")
    if LIVE_DB.is_file():
        keep = LIVE_DB.with_suffix(f".pre-restore-{_stamp()}.db")
        shutil.copy2(LIVE_DB, keep)
        print(f"  current database kept at {keep}")
    shutil.copy2(backup_db, LIVE_DB)
    print(f"  restored {backup_db} -> {LIVE_DB}")
    print("  verifying the restored file against the backup it came from:")
    if _counts(LIVE_DB) != _counts(backup_db):
        raise SystemExit("the restored database does not match the backup")
    print("  contents match.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)

    c = sub.add_parser("create", help="snapshot the database and the builds")
    c.add_argument("--out", default="backups", help="directory to write into")

    v = sub.add_parser("verify", help="check a backup by its contents")
    v.add_argument("backup")

    r = sub.add_parser("restore", help="put a backup back")
    r.add_argument("backup")
    r.add_argument("--force", action="store_true",
                   help="overwrite an existing live database")

    args = ap.parse_args()

    if args.command == "create":
        print(f"Backing up {OUTPUT_DIR}")
        db_out, _tar = create(Path(args.out))
        print("\nVerifying what was just written:")
        return 0 if verify(db_out) else 1
    if args.command == "verify":
        return 0 if verify(Path(args.backup)) else 1
    restore(Path(args.backup), args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
