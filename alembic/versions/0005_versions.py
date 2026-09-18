"""Versions: a project is a lineage, a build is one of its versions.

Phase 31 (ROADMAP_TO_LAUNCH.md). Two changes plus a backfill:

  * `project_lineages`, a new table. `current_build_id` is a decision rather
    than a maximum — see `db/models.ProjectLineage`.
  * `projects` gains `project_id`, `version`, `parent_build_id`,
    `change_request` and `regressed`.
  * **A backfill, unlike 0003.** Every existing build becomes version 1 of a
    lineage containing only itself. 0003 could not backfill `owner_id` because
    at migration time there was no user to assign a build to; here there is
    nothing to look up — a pre-31 build IS a version 1, and that is knowable
    from the row alone.

    The backfill is what lets every reader treat `project_id` as always
    present. A nullable lineage would push the same "NULL means standalone"
    fallback into the API, the pipeline and the frontend, and one of the three
    would get it wrong.

`regressed` is added NOT NULL with a server default of 0, because the question
"did the regression gate reject this version?" has an answer for a build that
predates the gate: no.

Idempotent, like 0002/0003/0004: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has all of this when the revision runs,
while the live one has none of it.

The backfill's `project_id IS NULL` scope is defence in depth, not a rerun
guard — alembic records the revision and never runs it twice, so a server
restart cannot re-enter this. It matters when the revision is replayed by hand
onto a database that was stamped backwards, or when a future migration reuses
the function. Without it, a second pass rewrites every version into a lineage
of its own and flattens each project's history to nothing.

Revision ID: 0005_versions
Revises: 0004_user_groq_key
Create Date: 2026-09-18
"""
from uuid import uuid4

from alembic import op
import sqlalchemy as sa

revision = "0005_versions"
down_revision = "0004_user_groq_key"
branch_labels = None
depends_on = None


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    try:
        return {c["name"] for c in sa.inspect(bind).get_columns(table)}
    except Exception:
        return set()


def _indexes(bind, table: str) -> set[str]:
    try:
        return {ix["name"] for ix in sa.inspect(bind).get_indexes(table)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()

    if "project_lineages" not in _tables(bind):
        op.create_table(
            "project_lineages",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("owner_id", sa.String(32)),
            sa.Column("current_build_id", sa.String()),
            sa.Column("root_build_id", sa.String()),
            sa.Column("remixed_from", sa.String()),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("updated_at", sa.String(), nullable=False),
        )
    if "ix_project_lineages_owner_id" not in _indexes(bind, "project_lineages"):
        op.create_index("ix_project_lineages_owner_id", "project_lineages",
                        ["owner_id"])

    existing = _columns(bind, "projects")
    # Plain nullable ADD COLUMNs — SQLite does these in place, no table rebuild.
    if "project_id" not in existing:
        op.add_column("projects", sa.Column("project_id", sa.String(32)))
    if "version" not in existing:
        op.add_column("projects", sa.Column("version", sa.Integer()))
    if "parent_build_id" not in existing:
        op.add_column("projects", sa.Column("parent_build_id", sa.String()))
    if "change_request" not in existing:
        op.add_column("projects", sa.Column("change_request", sa.Text()))
    if "regressed" not in existing:
        # NOT NULL needs the server default: SQLite applies it to the rows that
        # already exist, which is exactly the right answer for them.
        op.add_column("projects", sa.Column(
            "regressed", sa.Integer(), nullable=False, server_default="0"))

    if "ix_projects_project_id" not in _indexes(bind, "projects"):
        op.create_index("ix_projects_project_id", "projects", ["project_id"])

    _backfill_lineages(bind)


def _backfill_lineages(bind) -> None:
    """
    Give every pre-31 build a lineage of its own, at version 1.

    Ordered by `created_at` so a re-run on a partially-migrated database
    produces the same assignment, and scoped to `project_id IS NULL` so it
    never rewrites a lineage a refine has already built.
    """
    rows = bind.execute(sa.text(
        "SELECT build_id, owner_id, created_at FROM projects "
        "WHERE project_id IS NULL ORDER BY created_at"
    )).fetchall()

    for build_id, owner_id, created_at in rows:
        lineage_id = uuid4().hex
        # `created_at` is NOT NULL on projects, but a hand-edited row could
        # still carry an empty string; the lineage's own NOT NULL columns must
        # not be the thing that fails the migration.
        stamp = created_at or "1970-01-01T00:00:00"
        bind.execute(
            sa.text(
                "INSERT INTO project_lineages "
                "(id, owner_id, current_build_id, root_build_id, remixed_from,"
                " created_at, updated_at) "
                "VALUES (:id, :owner, :cur, :root, NULL, :created, :created)"
            ),
            {"id": lineage_id, "owner": owner_id, "cur": build_id,
             "root": build_id, "created": stamp},
        )
        bind.execute(
            sa.text(
                "UPDATE projects SET project_id = :lineage, version = 1 "
                "WHERE build_id = :bid"
            ),
            {"lineage": lineage_id, "bid": build_id},
        )


def downgrade() -> None:
    bind = op.get_bind()

    if "ix_projects_project_id" in _indexes(bind, "projects"):
        op.drop_index("ix_projects_project_id", table_name="projects")
    existing = _columns(bind, "projects")
    with op.batch_alter_table("projects") as batch:
        for name in ("project_id", "version", "parent_build_id",
                     "change_request", "regressed"):
            if name in existing:
                batch.drop_column(name)

    if "project_lineages" in _tables(bind):
        if "ix_project_lineages_owner_id" in _indexes(bind, "project_lineages"):
            op.drop_index("ix_project_lineages_owner_id",
                          table_name="project_lineages")
        op.drop_table("project_lineages")
