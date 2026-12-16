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
from uuid import uuid4
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, insert, select, text, update

from api_platform.db import (
    AuthCode, Base, BuildProgress, GalleryReport, Project, ProjectFile,
    ProjectLineage, PROJECT_COLUMNS, User, UserGroqKey, dispose_all, get_engine,
    session_scope,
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

def create_project(
    build_id: str,
    prompt: str,
    owner_id: str | None = None,
    *,
    project_id: str | None = None,
    parent_build_id: str | None = None,
    change_request: str | None = None,
    remixed_from: str | None = None,
    stack_profile: str | None = None,
    preflight: str | None = None,
) -> dict:
    """
    A new build row, and the lineage bookkeeping that goes with it (Phase 31).

    With no `project_id` this is a from-scratch build: it becomes version 1 of
    a brand-new lineage. With one, it is a refine — the next version of that
    lineage, with `parent_build_id` naming the version it was built from.

    The lineage is created HERE rather than by the caller on purpose. Every
    reader downstream is written against "`project_id` is always present", and
    the way that invariant breaks is a new call site that forgets to make one.
    There is exactly one place a build row is created, so there is exactly one
    place the lineage can be missed.

    The lineage's `current_build_id` is NOT moved here. A version becomes
    current when it has been built and has passed the regression gate, which is
    the pipeline's answer, not this function's — see `set_current_version`.

    `remixed_from` (Phase 32) names the BUILD a remix copied. It only means
    something on a new lineage: a refine continues its own lineage, whose
    origin was fixed when version 1 was made.

    `stack_profile` (Phase 27.1) is the prompt set the build is generated
    with; None means `default`. It is validated HERE, the one place a row is
    created, so no row can name a profile the pipeline would refuse to run.
    `preflight` is the pre-build label as JSON text (Phase 27.2).
    """
    from tools.stack_profile import normalize as _normalize_profile
    stack_profile = _normalize_profile(stack_profile)
    if remixed_from is not None and project_id is not None:
        raise ValueError("remixed_from starts a new lineage; it cannot be "
                         "combined with project_id")
    now = _utcnow_iso()
    with session_scope() as s:
        if project_id is None:
            project_id = uuid4().hex
            version = 1
            s.add(ProjectLineage(
                id=project_id, owner_id=owner_id,
                # Version 1 is current from the moment it exists: there is no
                # earlier version for "current" to stay on if it fails, and a
                # lineage whose current is NULL would be a project the user
                # cannot open.
                current_build_id=build_id, root_build_id=build_id,
                remixed_from=remixed_from,
                created_at=now, updated_at=now,
            ))
        else:
            highest = s.execute(
                select(func.max(Project.version))
                .where(Project.project_id == project_id)
            ).scalar()
            version = int(highest or 0) + 1
            s.execute(
                update(ProjectLineage)
                .where(ProjectLineage.id == project_id)
                .values(updated_at=now)
            )

        s.add(Project(
            build_id=build_id, prompt=prompt, status="pending", created_at=now,
            prompt_tokens=0, completion_tokens=0, total_tokens=0,
            owner_id=owner_id,
            project_id=project_id, version=version,
            parent_build_id=parent_build_id, change_request=change_request,
            regressed=0, stack_profile=stack_profile, preflight=preflight,
        ))
    # The same four keys as always: this is the seam, and no caller reads the
    # owner back from here (test_phase23 pins the shape). `project_id` and
    # `version` are read back through `get_project`, which returns every column.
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
    # Phase 33: the lineage, so the retention sweep can forget a deleted
    # build's chunks in the vector store. Without it `row["project_id"]` was
    # None and forgetting was a silent no-op.
    "project_id",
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


def list_projects_by_status_oldest_first(statuses) -> list[dict]:
    """Every build in `statuses`, OLDEST first, with no row cap.

    For the retention sweep. It used to read `list_projects(limit=10_000)`,
    which is NEWEST first: past ten thousand builds the oldest ones, exactly
    the ones that expire, were never even looked at.
    """
    cols = [getattr(Project, name) for name in _LIST_COLUMNS]
    q = (select(*cols).where(Project.status.in_(list(statuses)))
         .order_by(Project.created_at.asc()))
    with session_scope() as s:
        rows = s.execute(q).all()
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
        # Phase 31: read the lineage BEFORE the row goes, because afterwards
        # there is nothing left to say which lineage this build belonged to.
        lineage_id = s.execute(
            select(Project.project_id).where(Project.build_id == build_id)
        ).scalar()

        # ON DELETE CASCADE covers files/build_progress, but only when the
        # sqlite pragma is on — which `db/__init__` sets per connection. The
        # explicit deletes make the behaviour independent of that, because a
        # half-deleted build is worse than a slow one.
        s.execute(delete(ProjectFile).where(ProjectFile.build_id == build_id))
        s.execute(delete(BuildProgress).where(BuildProgress.build_id == build_id))
        result = s.execute(delete(Project).where(Project.build_id == build_id))
        if result.rowcount > 0 and lineage_id:
            _reseat_lineage(s, lineage_id, deleted_build_id=build_id)
        return result.rowcount > 0


def _reseat_lineage(session, project_id: str, deleted_build_id: str) -> None:
    """
    Keep a lineage pointing at something real after one of its versions is
    deleted. Caller supplies the session, so this happens inside the delete's
    own transaction.

    Deleting the version that happened to be current is the case that matters.
    A dangling `current_build_id` is exactly the defect Phase 30 found in the
    landing page: a pointer to data that is not there renders as nothing, and
    reads as "this project has no versions" rather than as an error. The
    lineage falls back to the newest surviving NON-regressed version — the same
    rule the regression gate uses — and the lineage itself goes only when its
    last version does.
    """
    remaining = session.execute(
        select(Project.build_id, Project.regressed)
        .where(Project.project_id == project_id)
        .order_by(Project.version.desc())
    ).all()

    if not remaining:
        session.execute(
            delete(ProjectLineage).where(ProjectLineage.id == project_id)
        )
        return

    lineage = session.get(ProjectLineage, project_id)
    if lineage is None:
        return

    now = _utcnow_iso()
    if lineage.current_build_id == deleted_build_id:
        successor = next(
            (bid for bid, regressed in remaining if not regressed), None)
        # Every survivor regressed: point at the newest anyway rather than at
        # nothing. A regressed version the user can open and read a report on
        # beats a project that appears empty.
        lineage.current_build_id = successor or remaining[0][0]
        lineage.updated_at = now
    if lineage.root_build_id == deleted_build_id:
        lineage.root_build_id = remaining[-1][0]
        lineage.updated_at = now
    if lineage.published_build_id == deleted_build_id:
        # Phase 32: the gallery shows exactly the pinned build. With it gone
        # there is nothing honest to show, and silently re-pinning to another
        # version would publish a build the owner never chose to publish.
        _clear_publication(lineage)
        lineage.updated_at = now


# ── Lineages and versions (Phase 31) ──────────────────────────────────────────
#
# A lineage is what a user calls "my project"; a build is one of its versions.
# Everything here is deliberately dumb: it moves pointers and reads rows. The
# decision of WHICH build should be current belongs to the regression gate in
# `agents/pipeline.py`, and burying that decision in a query — "the highest
# version", say — would make a rejected refine indistinguishable from an
# accepted one at every call site that reads it back.

#: The per-version columns the timeline shows. A strict subset, matching
#: `_LIST_COLUMNS`' reasoning: the heavy JSON blobs are not in a list view.
_VERSION_COLUMNS = (
    "build_id", "project_id", "version", "parent_build_id", "change_request",
    "regressed", "status", "app_name", "app_type", "build_shape",
    "created_at", "completed_at", "duration_seconds", "total_tokens",
    "owner_id", "output_path",
)


def get_lineage(project_id: str) -> dict | None:
    with session_scope() as s:
        row = s.get(ProjectLineage, project_id)
        return _as_dict(row) if row else None


def get_lineage_for_build(build_id: str) -> dict | None:
    """The lineage a build belongs to, or None if the build does not exist."""
    with session_scope() as s:
        lineage_id = s.execute(
            select(Project.project_id).where(Project.build_id == build_id)
        ).scalar()
        if not lineage_id:
            return None
        row = s.get(ProjectLineage, lineage_id)
        return _as_dict(row) if row else None


def list_versions(project_id: str) -> list[dict]:
    """
    Every version of a lineage, OLDEST first — this is a timeline, not a feed.

    `version` is the sort key rather than `created_at`: two refines started in
    the same second would otherwise order by whichever row the clock rounded
    first, and the timeline's whole job is to show what came from what.
    """
    cols = [getattr(Project, name) for name in _VERSION_COLUMNS]
    with session_scope() as s:
        rows = s.execute(
            select(*cols)
            .where(Project.project_id == project_id)
            .order_by(Project.version.asc())
        ).all()
    return [dict(zip(_VERSION_COLUMNS, r)) for r in rows]


def list_lineages(
    limit: int = 100, offset: int = 0, owner_id: str | None = None,
) -> list[dict]:
    """
    Newest-touched first, with the current version's summary folded in.

    Filtering and counting happen in SQL. Phase 30 fixed exactly this shape of
    bug in `/projects/`: a status filter applied in Python AFTER the LIMIT
    returned short pages and a wrong total.
    """
    q = (
        select(ProjectLineage, Project)
        .join(Project, Project.build_id == ProjectLineage.current_build_id,
              isouter=True)
    )
    if owner_id is not None:
        q = q.where(ProjectLineage.owner_id == owner_id)
    with session_scope() as s:
        rows = s.execute(
            q.order_by(ProjectLineage.updated_at.desc())
             .limit(limit).offset(offset)
        ).all()
        counts = dict(s.execute(
            select(Project.project_id, func.count())
            .group_by(Project.project_id)
        ).all())

    out = []
    for lineage, current in rows:
        row = _as_dict(lineage)
        row["version_count"] = int(counts.get(lineage.id, 0))
        row["current"] = _as_dict(current) if current is not None else None
        out.append(row)
    return out


def current_build_ids() -> set:
    """
    Every lineage's current version.

    The retention sweep asks this so it can leave them alone: "the current
    version of a lineage never auto-expires" (Phase 31). A project the user is
    actually using is exactly the build most likely to be old — it is old
    BECAUSE it works and has not needed refining — so an age-based sweep
    without this deletes working projects in preference to broken ones.
    """
    with session_scope() as s:
        return {
            bid for (bid,) in s.execute(
                select(ProjectLineage.current_build_id)
                .where(ProjectLineage.current_build_id.isnot(None))
            ).all()
        }


def count_lineages(owner_id: str | None = None) -> int:
    q = select(func.count()).select_from(ProjectLineage)
    if owner_id is not None:
        q = q.where(ProjectLineage.owner_id == owner_id)
    with session_scope() as s:
        return int(s.execute(q).scalar_one())


def set_current_version(project_id: str, build_id: str) -> bool:
    """
    Point a lineage at the version a visitor should be shown.

    Refuses a build that is not in this lineage, and refuses one marked
    `regressed`. Both are refusals rather than assertions because the caller is
    the pipeline, mid-build: a wrong pointer here would silently publish a
    broken version as the project, which is worse than a refine that ends with
    the parent still current. Each refusal logs WHICH refusal it is — a refusal
    that says nothing is indistinguishable from never having run (26.5).
    """
    with session_scope() as s:
        row = s.execute(
            select(Project.project_id, Project.regressed)
            .where(Project.build_id == build_id)
        ).first()
        if not row:
            logger.warning(
                f"set_current_version: no build {build_id}; lineage "
                f"{project_id} left as it was")
            return False
        belongs_to, regressed = row
        if belongs_to != project_id:
            logger.warning(
                f"set_current_version: build {build_id} belongs to lineage "
                f"{belongs_to}, not {project_id}; refusing")
            return False
        if regressed:
            logger.warning(
                f"set_current_version: build {build_id} is marked regressed; "
                f"refusing to make it current")
            return False
        result = s.execute(
            update(ProjectLineage)
            .where(ProjectLineage.id == project_id)
            .values(current_build_id=build_id, updated_at=_utcnow_iso())
        )
        return result.rowcount > 0


def mark_regressed(build_id: str, regressed: bool = True) -> bool:
    """
    Record that the regression gate rejected this version.

    The build row is KEPT, and its files stay on disk. A refine that broke
    something is the one case where the user most needs to see what happened,
    and deleting it would leave only a lineage that mysteriously did not move.

    If the build being marked is its lineage's current version, the lineage is
    walked back to the newest version that is not regressed. In the pipeline's
    own order this never fires — the gate marks the child before it would have
    made it current — but `set_current_version` refuses a regressed build and
    this is the other half of that same guarantee. Enforcing an invariant in
    one direction only is how it stops being one.
    """
    with session_scope() as s:
        result = s.execute(
            update(Project)
            .where(Project.build_id == build_id)
            .values(regressed=1 if regressed else 0)
        )
        if result.rowcount == 0:
            return False

        if regressed:
            lineage_id = s.execute(
                select(Project.project_id).where(Project.build_id == build_id)
            ).scalar()
            lineage = s.get(ProjectLineage, lineage_id) if lineage_id else None
            if lineage is not None and lineage.current_build_id == build_id:
                fallback = s.execute(
                    select(Project.build_id)
                    .where(Project.project_id == lineage_id,
                           Project.regressed == 0)
                    .order_by(Project.version.desc())
                ).scalars().first()
                if fallback:
                    logger.info(
                        f"mark_regressed: lineage {lineage_id} was on "
                        f"{build_id}; moving current back to {fallback}")
                    lineage.current_build_id = fallback
                    lineage.updated_at = _utcnow_iso()
                else:
                    # Version 1 itself regressed. There is nowhere to fall back
                    # to, and a lineage with no current is a project the user
                    # cannot open, so it stays — the build's own `regressed`
                    # flag is what the report reads.
                    logger.info(
                        f"mark_regressed: lineage {lineage_id} has no "
                        f"non-regressed version; current stays on {build_id}")
        return True


def delete_lineage(project_id: str) -> list[dict]:
    """
    Delete a lineage and every version in it.

    Returns each deleted build's `build_id` and `output_path`, like
    `delete_user`, because removing directories is not this module's business.
    """
    with session_scope() as s:
        owned = s.execute(
            select(Project.build_id, Project.output_path)
            .where(Project.project_id == project_id)
        ).all()
        ids = [r[0] for r in owned]
        if ids:
            s.execute(delete(ProjectFile).where(ProjectFile.build_id.in_(ids)))
            s.execute(delete(BuildProgress).where(BuildProgress.build_id.in_(ids)))
            s.execute(delete(Project).where(Project.build_id.in_(ids)))
        s.execute(delete(GalleryReport)
                  .where(GalleryReport.lineage_id == project_id))
        s.execute(delete(ProjectLineage).where(ProjectLineage.id == project_id))
    return [{"build_id": b, "output_path": p} for b, p in owned]


# ── The public gallery (Phase 32) ─────────────────────────────────────────────
#
# Publication lives on the LINEAGE — publishing a project is not publishing one
# of its versions — but it pins one build, `published_build_id`, and that is
# the only build a visitor ever sees. A later refine moves `current_build_id`
# and leaves the pin alone.
#
# The readers here return NARROW dicts built from named columns, never a whole
# row: the gallery is the first thing in this platform a stranger can read,
# and `_LIST_COLUMNS`/`_VERSION_COLUMNS` both carry `output_path` and
# `owner_id`. The route's serializer is a second allowlist on top of this one.

PUBLIC = "public"
PRIVATE = "private"

#: Sort orders `list_public` accepts. Anything else is refused rather than
#: silently mapped to a default, so a typo in a caller shows up as an error.
PUBLIC_SORTS = ("newest", "remixed")


def _clear_publication(lineage) -> None:
    lineage.visibility = PRIVATE
    lineage.published_at = None
    lineage.published_build_id = None
    lineage.published_verified = 0


def publish_lineage(
    lineage_id: str, build_id: str, *, title: str, description: str | None,
    verified: bool,
) -> bool:
    """
    Make a lineage public, pinned to `build_id`.

    Refuses a build that is not a version of this lineage, and a regressed
    one — the same two refusals `set_current_version` makes, for the same
    reason. Whether the build is FINISHED, and whether its files are clean of
    secrets, are the route's checks; this layer cannot see either.

    Republishing re-pins and re-stamps `published_at`, so a republished
    project reappears at the top of "newest" — it is, to a visitor, new.
    """
    with session_scope() as s:
        row = s.execute(
            select(Project.project_id, Project.regressed)
            .where(Project.build_id == build_id)
        ).first()
        if not row or row[0] != lineage_id:
            logger.warning(f"publish_lineage: build {build_id} is not a version "
                           f"of lineage {lineage_id}; refusing")
            return False
        if row[1]:
            logger.warning(f"publish_lineage: build {build_id} is regressed; "
                           f"refusing to publish it")
            return False
        lineage = s.get(ProjectLineage, lineage_id)
        if lineage is None:
            return False
        now = _utcnow_iso()
        lineage.visibility = PUBLIC
        lineage.published_at = now
        lineage.published_build_id = build_id
        lineage.published_verified = 1 if verified else 0
        lineage.title = title
        lineage.description = description or None
        lineage.updated_at = now
        return True


def unpublish_lineage(lineage_id: str) -> bool:
    """
    Take a lineage out of the gallery. `title`/`description` are KEPT, so a
    republish does not make the owner type them again; they are not readable
    by anyone else while the lineage is private.
    """
    with session_scope() as s:
        lineage = s.get(ProjectLineage, lineage_id)
        if lineage is None:
            return False
        was_public = lineage.visibility == PUBLIC
        _clear_publication(lineage)
        lineage.updated_at = _utcnow_iso()
        return was_public


def user_disk_bytes(user_id: str) -> int:
    """
    How much disk this account's builds are recorded as occupying (Phase 33).

    A SUM over `projects.disk_bytes`, not a walk of the filesystem: this is
    asked on the path that queues work, where walking a few dozen directories
    per request is the cost an abuse control exists to avoid.

    Builds with NULL `disk_bytes` — made before the column, or never finished —
    count as zero. That makes the figure a LOWER BOUND, which is the safe
    direction for a quota that refuses: it can let an old account through, it
    cannot lock a new one out over builds nobody measured.
    """
    with session_scope() as s:
        total = s.execute(
            select(func.coalesce(func.sum(Project.disk_bytes), 0))
            .where(Project.owner_id == user_id)
        ).scalar()
    return int(total or 0)


def lineage_ids_for_owner(user_id: str) -> list[str]:
    """
    Every lineage this account owns. Read BEFORE deleting the account, because
    the vector store is keyed by lineage and `delete_user` takes the rows away.
    """
    with session_scope() as s:
        return [lid for (lid,) in s.execute(
            select(ProjectLineage.id).where(ProjectLineage.owner_id == user_id)
        ).all()]


def published_build_ids() -> set:
    """
    Every pinned public build. The retention sweep keeps these for the same
    reason it keeps current versions: deleting one silently empties a gallery
    entry (see `_reseat_lineage`).
    """
    with session_scope() as s:
        return {
            bid for (bid,) in s.execute(
                select(ProjectLineage.published_build_id)
                .where(ProjectLineage.visibility == PUBLIC,
                       ProjectLineage.published_build_id.isnot(None))
            ).all()
        }


def _public_query():
    """
    `(select, count_select)` over public lineages joined to their pinned build.

    An INNER join on purpose: a public lineage whose pinned build is gone is
    not listed, rather than listed with nothing behind it. `_reseat_lineage`
    unpublishes that case anyway; this is the reader refusing it too.
    """
    from sqlalchemy.orm import aliased

    remix_lineage = aliased(ProjectLineage)
    remix_source = aliased(Project)
    version = aliased(Project)

    remix_count = (
        select(func.count())
        .select_from(remix_lineage)
        .join(remix_source, remix_source.build_id == remix_lineage.remixed_from)
        .where(remix_source.project_id == ProjectLineage.id)
        .correlate(ProjectLineage)
        .scalar_subquery()
    )
    version_count = (
        select(func.count())
        .select_from(version)
        .where(version.project_id == ProjectLineage.id)
        .correlate(ProjectLineage)
        .scalar_subquery()
    )

    q = (
        select(
            ProjectLineage.id, ProjectLineage.title, ProjectLineage.description,
            ProjectLineage.published_at, ProjectLineage.published_build_id,
            ProjectLineage.published_verified,
            Project.prompt, Project.build_shape, Project.verification,
            User.display_name,
            version_count.label("version_count"),
            remix_count.label("remix_count"),
        )
        .join(Project, Project.build_id == ProjectLineage.published_build_id)
        .outerjoin(User, User.id == ProjectLineage.owner_id)
        .where(ProjectLineage.visibility == PUBLIC)
    )
    count_q = (
        select(func.count())
        .select_from(ProjectLineage)
        .join(Project, Project.build_id == ProjectLineage.published_build_id)
        .where(ProjectLineage.visibility == PUBLIC)
    )
    return q, count_q, remix_count


_PUBLIC_FIELDS = (
    "id", "title", "description", "published_at", "published_build_id",
    "published_verified", "prompt", "build_shape", "verification",
    "display_name", "version_count", "remix_count",
)


def list_public(
    shape: str | None = None, verified_only: bool = False,
    sort: str = "newest", limit: int = 24, offset: int = 0,
) -> tuple[list[dict], int]:
    """
    Published lineages, filtered and counted in SQL. Returns `(rows, total)`,
    where `total` counts everything matching the filters — not this page.
    """
    if sort not in PUBLIC_SORTS:
        raise ValueError(f"unknown sort {sort!r}; expected one of {PUBLIC_SORTS}")
    q, count_q, remix_count = _public_query()
    if shape:
        # A shape is `+`-joined components (`web_api+static_frontend`), so the
        # filter matches a COMPONENT. An exact match would hide every web app
        # that also ships a frontend from "web apps".
        from sqlalchemy import or_
        col = Project.build_shape
        match = or_(col == shape, col.like(f"{shape}+%"),
                    col.like(f"%+{shape}"), col.like(f"%+{shape}+%"))
        q = q.where(match)
        count_q = count_q.where(match)
    if verified_only:
        q = q.where(ProjectLineage.published_verified == 1)
        count_q = count_q.where(ProjectLineage.published_verified == 1)

    if sort == "remixed":
        order = (remix_count.desc(), ProjectLineage.published_at.desc())
    else:
        order = (ProjectLineage.published_at.desc(),)
    # The id is a final tie-break so paging is stable when two entries share a
    # timestamp: without it, the same entry can appear on two pages.
    order = order + (ProjectLineage.id.asc(),)

    with session_scope() as s:
        total = int(s.execute(count_q).scalar_one())
        rows = s.execute(q.order_by(*order).limit(limit).offset(offset)).all()
    return [dict(zip(_PUBLIC_FIELDS, r)) for r in rows], total


def get_public(lineage_id: str) -> dict | None:
    """One published lineage, or None — for private and unknown alike."""
    q, _count, _remix = _public_query()
    with session_scope() as s:
        row = s.execute(q.where(ProjectLineage.id == lineage_id)).first()
    return dict(zip(_PUBLIC_FIELDS, row)) if row else None


def create_report(lineage_id: str, reporter_id: str | None, reason: str) -> dict:
    now = _utcnow_iso()
    with session_scope() as s:
        row = GalleryReport(lineage_id=lineage_id, reporter_id=reporter_id,
                            reason=(reason or "")[:500], created_at=now)
        s.add(row)
        s.flush()
        return {"id": row.id, "lineage_id": lineage_id, "created_at": now}


def list_reports(include_resolved: bool = False) -> list[dict]:
    """
    Reports, newest first, each with the lineage's title and visibility — the
    admin needs to know whether the thing reported is still public.
    """
    with session_scope() as s:
        q = (
            select(GalleryReport, ProjectLineage.title,
                   ProjectLineage.visibility, User.email)
            .outerjoin(ProjectLineage,
                       ProjectLineage.id == GalleryReport.lineage_id)
            .outerjoin(User, User.id == GalleryReport.reporter_id)
        )
        if not include_resolved:
            q = q.where(GalleryReport.resolved_at.is_(None))
        rows = s.execute(
            q.order_by(GalleryReport.created_at.desc(), GalleryReport.id.desc())
        ).all()
        out = []
        for report, title, visibility, email in rows:
            row = _as_dict(report)
            row["title"] = title
            row["visibility"] = visibility
            row["reporter_email"] = email
            out.append(row)
        return out


def resolve_reports(lineage_id: str) -> int:
    """Mark every open report against a lineage resolved."""
    with session_scope() as s:
        return s.execute(
            update(GalleryReport)
            .where(GalleryReport.lineage_id == lineage_id,
                   GalleryReport.resolved_at.is_(None))
            .values(resolved_at=_utcnow_iso())
        ).rowcount or 0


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
            # `id` breaks the tie: one slot holds several events (running,
            # then done; or two agents), and the LAST one per step name is that
            # step's current status — see api_platform/step_plan.py.
            .order_by(BuildProgress.step.asc(), BuildProgress.id.asc())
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
        # Phase 31: the lineages go too. Phase 33's "account deletion removes
        # builds, the key, the Chroma collection and gallery entries" is tested
        # for COMPLETENESS, and a surviving lineage row is a project record for
        # a user who no longer exists. Matched on owner_id rather than on the
        # deleted builds, so a lineage whose versions were already gone is
        # collected as well.
        # Phase 32: reports go with the lineages they were filed against, and
        # with the user who filed them. Published entries need no extra step —
        # publication lives ON the lineage row, so it goes with it.
        lineage_ids = select(ProjectLineage.id).where(
            ProjectLineage.owner_id == user_id).scalar_subquery()
        s.execute(delete(GalleryReport).where(
            (GalleryReport.reporter_id == user_id)
            | GalleryReport.lineage_id.in_(lineage_ids)))
        s.execute(delete(ProjectLineage).where(ProjectLineage.owner_id == user_id))
        s.execute(delete(AuthCode).where(AuthCode.user_id == user_id))
        s.execute(delete(UserGroqKey).where(UserGroqKey.user_id == user_id))
        s.execute(delete(User).where(User.id == user_id))
    return [{"build_id": b, "output_path": p} for b, p in owned]


# ── A user's own Groq key (Phase 29) ──────────────────────────────────────────
#
# Only `get_groq_key_ciphertext` ever returns the ciphertext, and only the
# runner and the build-start check call it. Everything a response or a page
# can see goes through `get_groq_key_meta`.

#
# Since migration 0009 a user may hold several keys, in `position` order. A
# build spends the first VERIFIED one and falls back to the next. The
# single-key functions below keep their old meaning for their callers: "the
# key" is the one a build would spend first.

#: How many keys one account may save.
MAX_GROQ_KEYS = 5


def _key_rows(s, user_id: str):
    return s.execute(
        select(UserGroqKey).where(UserGroqKey.user_id == user_id)
        .order_by(UserGroqKey.position, UserGroqKey.id)
    ).scalars().all()


def _key_meta(row, primary: bool = False) -> dict:
    return {"key_id": row.key_id, "last4": row.last4, "position": row.position,
            "verified_at": row.verified_at, "created_at": row.created_at,
            "updated_at": row.updated_at, "primary": primary}


def list_groq_keys(user_id: str) -> list[dict]:
    """Every saved key's metadata, in fallback order — never the ciphertext.
    `primary` marks the key a build would spend first (the first verified)."""
    with session_scope() as s:
        rows = _key_rows(s, user_id)
        first = next((r.key_id for r in rows if r.verified_at), None)
        return [_key_meta(r, primary=(r.key_id == first)) for r in rows]


def get_groq_key_meta(user_id: str) -> dict | None:
    """The key a build would spend first: the first verified key, else the
    first saved one (unverified). last4, key_id, verified_at, updated_at, and
    `count` (how many keys are saved) — never the ciphertext."""
    keys = list_groq_keys(user_id)
    if not keys:
        return None
    meta = next((k for k in keys if k["verified_at"]), keys[0])
    return {**meta, "count": len(keys)}


def list_groq_key_ciphertexts(user_id: str) -> list[dict]:
    """The VERIFIED keys' ciphertexts, in fallback order. Only the runner and
    the build-start check read these."""
    with session_scope() as s:
        return [{"ciphertext": r.ciphertext, "key_id": r.key_id,
                 "verified_at": r.verified_at}
                for r in _key_rows(s, user_id) if r.verified_at]


def get_groq_key_ciphertext(user_id: str) -> dict | None:
    """The first verified key's ciphertext, or the first saved one."""
    with session_scope() as s:
        rows = _key_rows(s, user_id)
        row = next((r for r in rows if r.verified_at), rows[0] if rows else None)
        if not row:
            return None
        return {"ciphertext": row.ciphertext, "key_id": row.key_id,
                "verified_at": row.verified_at}


def add_groq_key(user_id: str, ciphertext: str, last4: str, key_id: str) -> dict:
    """Save one more key at the END of the fallback order, verified as of now.
    The same key saved again is re-verified in place, keeping its position."""
    now = _utcnow_iso()
    with session_scope() as s:
        rows = _key_rows(s, user_id)
        row = next((r for r in rows if r.key_id == key_id), None)
        if row is None:
            position = (max(r.position for r in rows) + 1) if rows else 0
            s.add(UserGroqKey(user_id=user_id, position=position, ciphertext=ciphertext,
                              last4=last4, key_id=key_id, verified_at=now,
                              created_at=now, updated_at=now))
        else:
            row.ciphertext, row.last4 = ciphertext, last4
            row.verified_at, row.updated_at = now, now
    return next(k for k in list_groq_keys(user_id) if k["key_id"] == key_id)


def set_groq_key(user_id: str, ciphertext: str, last4: str, key_id: str) -> dict:
    """Replace ALL of the user's keys with this one, verified as of now."""
    with session_scope() as s:
        s.execute(delete(UserGroqKey).where(UserGroqKey.user_id == user_id))
    add_groq_key(user_id, ciphertext, last4, key_id)
    return get_groq_key_meta(user_id)


def make_groq_key_primary(user_id: str, key_id: str) -> bool:
    """Move a key to the front of the fallback order."""
    with session_scope() as s:
        rows = _key_rows(s, user_id)
        target = next((r for r in rows if r.key_id == key_id), None)
        if target is None:
            return False
        for i, r in enumerate([target] + [r for r in rows if r is not target]):
            r.position = i
        return True


def mark_groq_key_unverified(user_id: str, key_id: str | None = None) -> None:
    """Groq refused a key: keep the row, stop spending it. With no `key_id`,
    every key of the user. Once none is verified the user is back at the gate."""
    with session_scope() as s:
        stmt = update(UserGroqKey).where(UserGroqKey.user_id == user_id)
        if key_id is not None:
            stmt = stmt.where(UserGroqKey.key_id == key_id)
        s.execute(stmt.values(verified_at=None, updated_at=_utcnow_iso()))


def delete_groq_key(user_id: str, key_id: str | None = None) -> bool:
    """Forget one key, or with no `key_id` every key of the user."""
    with session_scope() as s:
        stmt = delete(UserGroqKey).where(UserGroqKey.user_id == user_id)
        if key_id is not None:
            stmt = stmt.where(UserGroqKey.key_id == key_id)
        return s.execute(stmt).rowcount > 0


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


def check_auth_code(user_id: str, purpose: str, matches, max_attempts: int,
                    daily_failures: int | None = None) -> bool:
    """
    Consume the user's live code for `purpose` if `matches(code_hash)` is True.

    A wrong guess counts against the code, and a code that has used up its
    attempts or expired is dead even if the next guess would be right — so
    the million possible codes cannot be walked through.

    `daily_failures` (security review 2026-12-15, F7): once the account has
    made that many wrong guesses at this purpose's codes in the last 24 hours
    — summed over every code, retired ones included — no guess is checked at
    all, the right one included. Requesting fresh codes no longer buys fresh
    guesses.
    """
    from datetime import datetime as _dt
    from datetime import timedelta
    from sqlalchemy import func
    now = utcnow()
    with session_scope() as s:
        if daily_failures is not None:
            since = (now - timedelta(hours=24)).isoformat()
            wrong = int(s.execute(
                select(func.coalesce(func.sum(AuthCode.attempts), 0))
                .where(AuthCode.user_id == user_id, AuthCode.purpose == purpose,
                       AuthCode.created_at >= since)
            ).scalar_one())
            if wrong >= daily_failures:
                return False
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
        row["key_count"] = (meta or {}).get("count", 0)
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
