"""Gallery: a lineage can be published, pinned to one build, and reported.

Phase 32 (ROADMAP_TO_LAUNCH.md, docs/PLAN_31F_32_27.md §32.1).

  * `project_lineages` gains `visibility` (NOT NULL, default `private`),
    `published_at`, `published_build_id`, `title`, `description` and
    `published_verified`, plus an index on `(visibility, published_at)`.
  * `gallery_reports`, a new table, indexed on `lineage_id`.

**No backfill, on purpose.** Every existing lineage is private, and the NOT
NULL server default says exactly that for the rows already there. Publishing is
an owner's decision, so a migration that published anything would be making it
for them.

`published_build_id` PINS the build the gallery shows. It is deliberately not
`current_build_id`: a later refine — possibly regressed, possibly unverified —
must not go public until the owner republishes.

Idempotent, like 0002-0005: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has all of this when the revision runs,
while the live one has none of it.

Revision ID: 0006_gallery
Revises: 0005_versions
Create Date: 2026-09-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0006_gallery"
down_revision = "0005_versions"
branch_labels = None
depends_on = None

_LINEAGE_COLUMNS = ("visibility", "published_at", "published_build_id",
                    "title", "description", "published_verified")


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

    existing = _columns(bind, "project_lineages")
    # Plain ADD COLUMNs — SQLite does these in place, no table rebuild. The two
    # NOT NULL ones carry server defaults, which SQLite applies to the rows that
    # already exist: every existing lineage is private and unverified-for-the-
    # gallery, which is the right answer for a project nobody has published.
    if "visibility" not in existing:
        op.add_column("project_lineages", sa.Column(
            "visibility", sa.String(16), nullable=False,
            server_default="private"))
    if "published_at" not in existing:
        op.add_column("project_lineages", sa.Column("published_at", sa.String()))
    if "published_build_id" not in existing:
        op.add_column("project_lineages",
                      sa.Column("published_build_id", sa.String()))
    if "title" not in existing:
        op.add_column("project_lineages", sa.Column("title", sa.String(120)))
    if "description" not in existing:
        op.add_column("project_lineages", sa.Column("description", sa.Text()))
    if "published_verified" not in existing:
        op.add_column("project_lineages", sa.Column(
            "published_verified", sa.Integer(), nullable=False,
            server_default="0"))

    if ("ix_project_lineages_visibility_published"
            not in _indexes(bind, "project_lineages")):
        op.create_index("ix_project_lineages_visibility_published",
                        "project_lineages", ["visibility", "published_at"])

    if "gallery_reports" not in _tables(bind):
        op.create_table(
            "gallery_reports",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("lineage_id", sa.String(32), nullable=False),
            sa.Column("reporter_id", sa.String(32)),
            sa.Column("reason", sa.String(500), nullable=False),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("resolved_at", sa.String()),
        )
    if "ix_gallery_reports_lineage_id" not in _indexes(bind, "gallery_reports"):
        op.create_index("ix_gallery_reports_lineage_id", "gallery_reports",
                        ["lineage_id"])


def downgrade() -> None:
    bind = op.get_bind()

    if "gallery_reports" in _tables(bind):
        if "ix_gallery_reports_lineage_id" in _indexes(bind, "gallery_reports"):
            op.drop_index("ix_gallery_reports_lineage_id",
                          table_name="gallery_reports")
        op.drop_table("gallery_reports")

    if ("ix_project_lineages_visibility_published"
            in _indexes(bind, "project_lineages")):
        op.drop_index("ix_project_lineages_visibility_published",
                      table_name="project_lineages")
    existing = _columns(bind, "project_lineages")
    with op.batch_alter_table("project_lineages") as batch:
        for name in _LINEAGE_COLUMNS:
            if name in existing:
                batch.drop_column(name)
