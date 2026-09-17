"""
api_platform/database.py  (Phase B1 — SQLAlchemy + Alembic behind the seam)
===========================================================================
The function signatures in this module are the seam the whole platform is
written against: `runner.py`, all five route modules, `main.py` and three test
suites call them, and none of those changed when the storage underneath did.
Only the bodies here were reimplemented.

What changed
------------
  - Storage is SQLAlchemy (`api_platform/db/`), not hand-written sqlite3.
  - `DATABASE_URL` selects the backend. Unset, it is derived from `DB_PATH`
    exactly as before, so the local workflow and the existing
    `generated_projects/platform.db` are untouched. Postgres is opt-in.
  - Schema changes are Alembic revisions. The old
    `ALTER TABLE ... except OperationalError` block could add a column but never
    rename, drop, backfill or re-type one, and left no record of what any given
    database had been through. `initialize_db()` still reconciles legacy columns
    on an unstamped database, because a database that predates Alembic has to be
    brought up to the baseline before it can be stamped at it.
  - `datetime.utcnow()` (deprecated in 3.12) is `datetime.now(timezone.utc)`.
    The stored format is unchanged: a naive ISO-8601 string, so existing rows
    and new ones sort and compare against each other exactly as before.

What deliberately did NOT change
--------------------------------
  - Every function returns plain `dict`s with the same keys, in the same types.
    `created_at` and friends stay ISO strings — see `db/models.py` for why
    turning them into `datetime` objects would be a silent API change.
  - `DB_PATH` remains a module-level name that can be reassigned. Three test
    suites do exactly that, and the engine is resolved lazily so it keeps
    working.
"""

import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, insert, select, text, update

from api_platform.db import (
    AuthCode, Base, BuildProgress, Project, ProjectFile, PROJECT_COLUMNS, User,
    UserGroqKey, dispose_all, get_engine, session_scope,
)

try:
    from config import OUTPUT_DIR
except ImportError:
    OUTPUT_DIR = "generated_projects"

logger = logging.getLogger(__name__)

DB_PATH = Path(OUTPUT_DIR) / "platform.db"


def utcnow() -> datetime:
    """
    Now, in UTC, as the platform has always stored it: a NAIVE datetime.

    `datetime.utcnow()` is deprecated from 3.12. Its replacement is
    timezone-aware, and `.isoformat()` on an aware datetime appends "+00:00" —
    which would make new rows sort and compare differently from the rows
    already on disk. Worse, the routes subtract stored timestamps from "now",
    and subtracting a naive datetime from an aware one raises TypeError.
    Dropping the tzinfo keeps both the format and the arithmetic unchanged.
    """
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _utcnow_iso() -> str:
    """Now, as the ISO string every timestamp column holds."""
    return utcnow().isoformat()


# ── Legacy reconciliation ─────────────────────────────────────────────────────
# Columns added after the Phase 14 baseline, in the order they arrived. A
# database created before Alembic may be missing any suffix of this list, and
# has to be brought to the baseline before it can be stamped at it — stamping an
# out-of-date database would tell Alembic a lie it never re-checks.
_LEGACY_COLUMNS = [
    ("prompt_tokens",     "INTEGER DEFAULT 0"),
    ("completion_tokens", "INTEGER DEFAULT 0"),
    ("total_tokens",      "INTEGER DEFAULT 0"),
    ("completion_reason", "TEXT"),
    ("progress_percent",  "REAL"),
    ("tokens_by_model",   "TEXT"),
    ("smoke_summary",     "TEXT"),
    ("verification",      "TEXT"),
    ("build_shape",       "TEXT"),
]


def _reconcile_legacy_columns(engine) -> list[str]:
    """Add any baseline column an Alembic-less database is missing."""
    added: list[str] = []
    if engine.dialect.name != "sqlite":
        return added
    with engine.begin() as conn:
        have = {
            row[1] for row in conn.exec_driver_sql(
                "PRAGMA table_info(projects)"
            ).fetchall()
        }
        if not have:
            return added
        for name, ddl in _LEGACY_COLUMNS:
            if name in have:
                continue
            try:
                conn.exec_driver_sql(
                    f"ALTER TABLE projects ADD COLUMN {name} {ddl}"
                )
                added.append(name)
            except Exception:
                # Another process may have added it between the read and here.
                pass
    return added


def _alembic_config(engine):
    """The Alembic config, pointed at the database this process is using."""
    try:
        from alembic.config import Config
    except Exception:
        return None
    ini = Path(__file__).resolve().parent.parent / "alembic.ini"
    if not ini.is_file():
        return None
    cfg = Config(str(ini))
    cfg.set_main_option("sqlalchemy.url", str(engine.url))
    # Do not let alembic configure logging for us. `env.py` calls `fileConfig`,
    # which replaces the ROOT handlers with alembic.ini's — and this runs during
    # app startup, so every log line the platform emits afterwards goes nowhere.
    # Five session logs in this repo stop at exactly the line before this call,
    # and two live rows were assessed with no build log at all.
    cfg.attributes["configure_logger"] = False
    cfg.attributes["connection"] = None
    return cfg


def _under_version_control(engine) -> bool:
    try:
        with engine.connect() as conn:
            if engine.dialect.name == "sqlite":
                row = conn.exec_driver_sql(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name='alembic_version'"
                ).fetchone()
            else:
                row = conn.exec_driver_sql(
                    "SELECT to_regclass('alembic_version')"
                ).fetchone()
        return bool(row and row[0])
    except Exception:
        return False


def _migrate(engine) -> None:
    """
    Bring the database under Alembic, then up to head.

    The ~50 live builds in `platform.db` must survive, so a database that
    already carries the baseline schema is *stamped* at the baseline rather than
    migrated to it — re-running the baseline would try to create tables that
    hold real data. Only after that does it get the revisions that came later.

    Both halves matter. Stamping alone leaves a database sitting at the
    baseline forever; `create_all` cannot help, because it creates indexes only
    for tables it creates, so the live database had none of the lookup indexes
    revision 0002 adds.
    """
    # Fail loudly, not with a warning. Until revision 0003 a skipped migration
    # was survivable, because `create_all` had already produced every column
    # the models use. 0003 ADDS a column to an existing table (projects.owner_id),
    # so a database that did not migrate makes every project query raise "no
    # such column" — a server that starts anyway is broken on every request.
    # Found when test_phase23 ran the new code against an unmigrated database.
    from alembic import command

    cfg = _alembic_config(engine)
    if cfg is None:
        raise RuntimeError("alembic.ini not found; the database cannot be migrated")

    try:
        if not _under_version_control(engine):
            command.stamp(cfg, "0001_baseline")
            logger.info(
                "🗃️  Existing database stamped at the Alembic baseline"
            )
        command.upgrade(cfg, "head")
    except Exception as e:
        logger.error(f"❌ Database migration failed: {e}")
        raise RuntimeError(f"database migration failed: {e}") from e


def initialize_db():
    """Create tables if they don't exist and bring an old schema up to date."""
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    engine = get_engine()

    Base.metadata.create_all(engine)

    added = _reconcile_legacy_columns(engine)
    if added:
        logger.info(
            f"🗃️  Added {len(added)} legacy column(s) predating Alembic: "
            f"{', '.join(added)}"
        )

    _migrate(engine)


@contextmanager
def get_connection():
    """
    A raw DBAPI connection, kept for anything that still wants one.

    The platform's own code no longer uses this — every function below goes
    through SQLAlchemy — but it was public, and a caller holding a
    `sqlite3.Row`-shaped cursor should not break because the layer underneath
    changed.
    """
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
    finally:
        conn.close()


def _as_dict(obj) -> dict:
    """A mapped row as the plain dict every caller of this module expects."""
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


# ── Projects ──────────────────────────────────────────────────────────────────

def create_project(build_id: str, prompt: str, owner_id: str | None = None) -> dict:
    now = _utcnow_iso()
    with session_scope() as s:
        s.add(Project(
            build_id=build_id, prompt=prompt, status="pending", created_at=now,
            prompt_tokens=0, completion_tokens=0, total_tokens=0,
            owner_id=owner_id,
        ))
    # The same four keys as always: this is the seam, and no caller reads the
    # owner back from here (test_phase23 pins the shape).
    return {
        "build_id":  build_id,
        "prompt":    prompt,
        "status":    "pending",
        "created_at": now,
    }


def get_project(build_id: str) -> dict | None:
    with session_scope() as s:
        row = s.get(Project, build_id)
        return _as_dict(row) if row else None


#: The columns `list_projects` has always returned. It is a strict subset of the
#: table — `prompt` aside, the heavy JSON blobs (verification, smoke_summary)
#: are deliberately not in the list view.
_LIST_COLUMNS = (
    "build_id", "prompt", "app_name", "app_type", "complexity", "status",
    "debug_score", "review_score", "test_score", "output_path",
    "created_at", "completed_at", "duration_seconds",
    "prompt_tokens", "completion_tokens", "total_tokens",
    "completion_reason", "progress_percent", "tokens_by_model", "owner_id",
)


def list_projects(
    limit: int = 100, offset: int = 0, owner_id: str | None = None,
) -> list[dict]:
    """
    Newest first. With `owner_id`, only that user's builds.

    Without it, EVERY build — which only an admin view or a platform-wide
    aggregate may ask for. The routes decide which; this layer cannot know.
    """
    cols = [getattr(Project, name) for name in _LIST_COLUMNS]
    q = select(*cols)
    if owner_id is not None:
        q = q.where(Project.owner_id == owner_id)
    with session_scope() as s:
        rows = s.execute(
            q.order_by(Project.created_at.desc()).limit(limit).offset(offset)
        ).all()
    return [dict(zip(_LIST_COLUMNS, r)) for r in rows]


def list_projects_filtered(
    limit: int = 100, offset: int = 0, owner_id: str | None = None,
    status: str | None = None,
) -> tuple[list[dict], int]:
    """
    `list_projects`, with the status filter applied in SQL, plus the real total.

    Returns `(rows, total)` where `total` counts everything matching the filter
    — not the length of this page. `/projects/` filtered a fetched page in
    Python, which cannot be made correct by any caller: the rows that match are
    already gone by then. (Phase 30)
    """
    cols = [getattr(Project, name) for name in _LIST_COLUMNS]
    q = select(*cols)
    count_q = select(func.count()).select_from(Project)
    if owner_id is not None:
        q = q.where(Project.owner_id == owner_id)
        count_q = count_q.where(Project.owner_id == owner_id)
    if status:
        q = q.where(Project.status == status)
        count_q = count_q.where(Project.status == status)

    with session_scope() as s:
        total = int(s.execute(count_q).scalar_one())
        rows = s.execute(
            q.order_by(Project.created_at.desc()).limit(limit).offset(offset)
        ).all()
    return [dict(zip(_LIST_COLUMNS, r)) for r in rows], total


def update_project(build_id: str, **fields) -> bool:
    if not fields:
        return False

    # The previous implementation interpolated caller-supplied keys directly
    # into the SET clause. Every real call passes a literal column name, so
    # rejecting anything else costs nothing and closes the hole.
    unknown = set(fields) - PROJECT_COLUMNS
    if unknown:
        raise ValueError(
            f"update_project received column(s) that do not exist: "
            f"{', '.join(sorted(unknown))}"
        )

    with session_scope() as s:
        result = s.execute(
            update(Project)
            .where(Project.build_id == build_id)
            .values(**fields)
        )
        return result.rowcount > 0


def delete_project(build_id: str) -> bool:
    with session_scope() as s:
        # ON DELETE CASCADE covers files/build_progress, but only when the
        # sqlite pragma is on — which `db/__init__` sets per connection. The
        # explicit deletes make the behaviour independent of that, because a
        # half-deleted build is worse than a slow one.
        s.execute(delete(ProjectFile).where(ProjectFile.build_id == build_id))
        s.execute(delete(BuildProgress).where(BuildProgress.build_id == build_id))
        result = s.execute(delete(Project).where(Project.build_id == build_id))
        return result.rowcount > 0


# ── Files ─────────────────────────────────────────────────────────────────────

def add_project_file(
    build_id: str, file_path: str, file_type: str | None = None
):
    with session_scope() as s:
        s.add(ProjectFile(
            build_id=build_id, file_path=file_path, file_type=file_type,
        ))


def get_project_files(build_id: str) -> list[dict]:
    cols = ("id", "build_id", "file_path", "file_type")
    with session_scope() as s:
        rows = s.execute(
            select(*[getattr(ProjectFile, c) for c in cols])
            .where(ProjectFile.build_id == build_id)
        ).all()
    return [dict(zip(cols, r)) for r in rows]


# ── Build progress ────────────────────────────────────────────────────────────

def add_build_step(
    build_id:  str,
    step:      int,
    step_name: str,
    status:    str,
    data:      str | None = None,
):
    with session_scope() as s:
        s.add(BuildProgress(
            build_id=build_id, step=step, step_name=step_name, status=status,
            timestamp=_utcnow_iso(), data=data,
        ))


def get_build_progress(build_id: str) -> list[dict]:
    cols = ("id", "build_id", "step", "step_name", "status", "timestamp", "data")
    with session_scope() as s:
        rows = s.execute(
            select(*[getattr(BuildProgress, c) for c in cols])
            .where(BuildProgress.build_id == build_id)
            .order_by(BuildProgress.step.asc())
        ).all()
    return [dict(zip(cols, r)) for r in rows]


# ── Users (Phase 28) ──────────────────────────────────────────────────────────
#
# Every function here returns the PUBLIC view of a user — no password hash —
# except `get_user_credentials`, which exists only for the login check. A route
# that serialises a user dict therefore cannot leak the hash by accident.

_USER_PUBLIC = (
    "id", "email", "role", "display_name", "email_verified_at", "disabled",
    "token_version", "created_at",
)

#: Columns `update_user` may set. `email` and `id` are identity, not settings.
_USER_UPDATABLE = frozenset({
    "password_hash", "role", "display_name", "email_verified_at", "disabled",
    "token_version",
})


def normalise_email(email: str) -> str:
    return (email or "").strip().lower()


def _user_public(row) -> dict:
    return {c: getattr(row, c) for c in _USER_PUBLIC}


def create_user(
    email: str, password_hash: str, *,
    display_name: str | None = None, role: str = "user",
) -> dict:
    import uuid
    with session_scope() as s:
        row = User(
            id=uuid.uuid4().hex, email=normalise_email(email),
            password_hash=password_hash, role=role,
            display_name=(display_name or None), disabled=0, token_version=0,
            created_at=_utcnow_iso(),
        )
        s.add(row)
        s.flush()
        return _user_public(row)


def get_user(user_id: str) -> dict | None:
    with session_scope() as s:
        row = s.get(User, user_id)
        return _user_public(row) if row else None


def get_user_by_email(email: str) -> dict | None:
    with session_scope() as s:
        row = s.execute(
            select(User).where(User.email == normalise_email(email))
        ).scalar_one_or_none()
        return _user_public(row) if row else None


def get_user_credentials(email: str) -> dict | None:
    """The public view plus `password_hash`. For the login check only."""
    with session_scope() as s:
        row = s.execute(
            select(User).where(User.email == normalise_email(email))
        ).scalar_one_or_none()
        if not row:
            return None
        out = _user_public(row)
        out["password_hash"] = row.password_hash
        return out


def update_user(user_id: str, **fields) -> bool:
    unknown = set(fields) - _USER_UPDATABLE
    if unknown:
        raise ValueError(f"update_user cannot set: {', '.join(sorted(unknown))}")
    if not fields:
        return False
    with session_scope() as s:
        result = s.execute(
            update(User).where(User.id == user_id).values(**fields)
        )
        return result.rowcount > 0


def bump_token_version(user_id: str) -> None:
    """Invalidate every token issued to this user so far."""
    with session_scope() as s:
        s.execute(
            update(User).where(User.id == user_id)
            .values(token_version=User.token_version + 1)
        )


def count_users(role: str | None = None) -> int:
    from sqlalchemy import func
    with session_scope() as s:
        q = select(func.count()).select_from(User)
        if role:
            q = q.where(User.role == role)
        return int(s.execute(q).scalar_one())


def delete_user(user_id: str) -> list[dict]:
    """
    Delete a user and every project they own, in one transaction.

    Returns the deleted projects (`build_id`, `output_path`) so the caller can
    remove their directories — files on disk are not this module's business.
    `owner_id` has no database-level foreign key (see `db/models.py`), which is
    why the projects are deleted here explicitly rather than by cascade.
    """
    with session_scope() as s:
        owned = s.execute(
            select(Project.build_id, Project.output_path)
            .where(Project.owner_id == user_id)
        ).all()
        ids = [r[0] for r in owned]
        if ids:
            s.execute(delete(ProjectFile).where(ProjectFile.build_id.in_(ids)))
            s.execute(delete(BuildProgress).where(BuildProgress.build_id.in_(ids)))
            s.execute(delete(Project).where(Project.build_id.in_(ids)))
        s.execute(delete(AuthCode).where(AuthCode.user_id == user_id))
        s.execute(delete(UserGroqKey).where(UserGroqKey.user_id == user_id))
        s.execute(delete(User).where(User.id == user_id))
    return [{"build_id": b, "output_path": p} for b, p in owned]


# ── A user's own Groq key (Phase 29) ──────────────────────────────────────────
#
# Only `get_groq_key_ciphertext` ever returns the ciphertext, and only the
# runner and the build-start check call it. Everything a response or a page
# can see goes through `get_groq_key_meta`.

def get_groq_key_meta(user_id: str) -> dict | None:
    """last4, key_id, verified_at, updated_at — never the ciphertext."""
    with session_scope() as s:
        row = s.get(UserGroqKey, user_id)
        if not row:
            return None
        return {"last4": row.last4, "key_id": row.key_id,
                "verified_at": row.verified_at, "updated_at": row.updated_at}


def get_groq_key_ciphertext(user_id: str) -> dict | None:
    with session_scope() as s:
        row = s.get(UserGroqKey, user_id)
        if not row:
            return None
        return {"ciphertext": row.ciphertext, "key_id": row.key_id,
                "verified_at": row.verified_at}


def set_groq_key(user_id: str, ciphertext: str, last4: str, key_id: str) -> dict:
    """Store (or replace) the user's key, verified as of now."""
    now = _utcnow_iso()
    with session_scope() as s:
        row = s.get(UserGroqKey, user_id)
        if row is None:
            row = UserGroqKey(user_id=user_id, ciphertext=ciphertext, last4=last4,
                              key_id=key_id, verified_at=now, updated_at=now)
            s.add(row)
        else:
            row.ciphertext, row.last4, row.key_id = ciphertext, last4, key_id
            row.verified_at, row.updated_at = now, now
    return get_groq_key_meta(user_id)


def mark_groq_key_unverified(user_id: str) -> None:
    """Groq refused the key: keep the row, send the user back to the gate."""
    with session_scope() as s:
        s.execute(update(UserGroqKey).where(UserGroqKey.user_id == user_id)
                  .values(verified_at=None, updated_at=_utcnow_iso()))


def delete_groq_key(user_id: str) -> bool:
    with session_scope() as s:
        return s.execute(
            delete(UserGroqKey).where(UserGroqKey.user_id == user_id)
        ).rowcount > 0


# ── Emailed codes (Phase 28) ──────────────────────────────────────────────────

def create_auth_code(
    user_id: str, purpose: str, code_hash: str, ttl_seconds: int,
) -> None:
    """
    Store a new code and retire every earlier live one for the same purpose,
    so only the most recent email ever works.
    """
    from datetime import timedelta
    now = utcnow()
    with session_scope() as s:
        s.execute(
            update(AuthCode)
            .where(AuthCode.user_id == user_id, AuthCode.purpose == purpose,
                   AuthCode.consumed_at.is_(None))
            .values(consumed_at=now.isoformat())
        )
        s.add(AuthCode(
            user_id=user_id, purpose=purpose, code_hash=code_hash, attempts=0,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=ttl_seconds)).isoformat(),
        ))


def check_auth_code(user_id: str, purpose: str, matches, max_attempts: int) -> bool:
    """
    Consume the user's live code for `purpose` if `matches(code_hash)` is True.

    A wrong guess counts against the code, and a code that has used up its
    attempts or expired is dead even if the next guess would be right — so
    the million possible codes cannot be walked through.
    """
    from datetime import datetime as _dt
    now = utcnow()
    with session_scope() as s:
        row = s.execute(
            select(AuthCode)
            .where(AuthCode.user_id == user_id, AuthCode.purpose == purpose,
                   AuthCode.consumed_at.is_(None))
            .order_by(AuthCode.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        if row is None:
            return False
        if row.attempts >= max_attempts or _dt.fromisoformat(row.expires_at) <= now:
            row.consumed_at = now.isoformat()
            return False
        if matches(row.code_hash):
            row.consumed_at = now.isoformat()
            return True
        row.attempts += 1
        if row.attempts >= max_attempts:
            row.consumed_at = now.isoformat()
        return False


def count_recent_codes(user_id: str, purpose: str, seconds: int) -> int:
    """How many codes were issued for `purpose` in the last `seconds`."""
    from datetime import timedelta
    from sqlalchemy import func
    since = (utcnow() - timedelta(seconds=seconds)).isoformat()
    with session_scope() as s:
        return int(s.execute(
            select(func.count()).select_from(AuthCode)
            .where(AuthCode.user_id == user_id, AuthCode.purpose == purpose,
                   AuthCode.created_at >= since)
        ).scalar_one())


# ── Ownership (Phase 28) ──────────────────────────────────────────────────────

def claim_legacy_projects(owner_id: str) -> int:
    """Assign every project that predates accounts (owner NULL) to `owner_id`."""
    with session_scope() as s:
        result = s.execute(
            update(Project).where(Project.owner_id.is_(None))
            .values(owner_id=owner_id)
        )
        return result.rowcount or 0


# ── The admin console (Phase 30) ──────────────────────────────────────────────

#: What `/admin/builds` shows. `_LIST_COLUMNS` deliberately omits the
#: verification columns — they are three JSON blobs no ordinary listing needs —
#: but the admin view exists precisely to show whether a build was verified, so
#: it asks for `build_shape` and `smoke_summary` by name. NOT `verification`:
#: that column is the full record and is read one build at a time.
_ADMIN_BUILD_COLUMNS = (
    "build_id", "app_name", "app_type", "status", "created_at",
    "completed_at", "duration_seconds", "total_tokens", "progress_percent",
    "completion_reason", "build_shape", "smoke_summary", "owner_id",
)


def list_builds_with_owners(
    limit: int = 100, offset: int = 0, status: str | None = None,
) -> tuple[list[dict], int]:
    """
    Every build, newest first, each carrying its owner's email.

    Returns `(rows, total)`. **`total` is the count of everything matching the
    filter, not the length of this page** — `/projects/` gets that wrong today
    (it filters a page in Python and reports the remainder as the total), which
    is the bug this signature exists to avoid repeating.

    The filter is applied in SQL for the same reason. Filtering after the LIMIT
    asks the database for 50 rows and then throws some away, so a page of
    `status=failed` comes back short, or empty, while later pages hold matches.
    """
    cols = [getattr(Project, name) for name in _ADMIN_BUILD_COLUMNS]
    with session_scope() as s:
        q = select(*cols, User.email).outerjoin(User, Project.owner_id == User.id)
        count_q = select(func.count()).select_from(Project)
        if status:
            q = q.where(Project.status == status)
            count_q = count_q.where(Project.status == status)

        total = int(s.execute(count_q).scalar_one())
        rows = s.execute(
            q.order_by(Project.created_at.desc()).limit(limit).offset(offset)
        ).all()

    out = []
    for r in rows:
        row = dict(zip(_ADMIN_BUILD_COLUMNS, r))
        # A build that predates accounts has no owner, and saying so is better
        # than an empty string that reads like a missing email.
        row["owner_email"] = r[-1] or None
        out.append(row)
    return out, total


def list_users_with_counts() -> list[dict]:
    """
    Every user, with build counts and key state, for the admin Users view.

    **Key state comes from `get_groq_key_meta` and never from
    `get_groq_key_ciphertext`.** The admin sees whether a key is there and
    whether it works; the admin never sees a key. A row whose `verified_at` is
    NULL is a key that was saved and then stopped verifying — "revoked" — which
    is a different thing from having none, and the console must not merge them.
    """
    with session_scope() as s:
        users = s.execute(select(User).order_by(User.created_at.asc())).scalars().all()
        counts = dict(s.execute(
            select(Project.owner_id, func.count())
            .group_by(Project.owner_id)
        ).all())
        latest = dict(s.execute(
            select(Project.owner_id, func.max(Project.created_at))
            .group_by(Project.owner_id)
        ).all())
        out = [_user_public(u) for u in users]

    for row in out:
        row["build_count"] = int(counts.get(row["id"], 0) or 0)
        row["last_build_at"] = latest.get(row["id"])
        meta = get_groq_key_meta(row["id"])
        if not meta:
            row["key_state"] = "missing"
            row["key_last4"] = None
        else:
            row["key_state"] = "ready" if meta.get("verified_at") else "revoked"
            row["key_last4"] = meta.get("last4")
        row["key_verified_at"] = (meta or {}).get("verified_at")
    return out


def verification_records() -> list[tuple]:
    """
    `(build_id, status, build_shape, verification)` for every build.

    Raw on purpose. The caller decides what an unreadable record means, and
    that decision is load-bearing: on 2026-09-17 a build stored 20,000 chars of
    JSON cut mid-string, and anything that treats "cannot parse" as "no
    findings" scores it a pass. `/admin/integrity` counts it as its own bucket.
    """
    with session_scope() as s:
        return [tuple(r) for r in s.execute(
            select(Project.build_id, Project.status, Project.build_shape,
                   Project.verification)
            .order_by(Project.created_at.desc())
        ).all()]
