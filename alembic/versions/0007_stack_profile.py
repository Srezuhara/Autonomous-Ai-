"""Stack profiles: each build records the prompts it was generated with.

Phase 27.1 (docs/PLAN_27_TO_35.md).

  * `projects.stack_profile`: NOT NULL, server default `default`. Every
    existing build was generated with today's prompts, which is exactly what
    `default` means, so the server default is the true value for those rows
    and not a guess.
  * `projects.preflight`: the pre-build label as JSON (Phase 27.2). NULL on
    every existing row: nothing was labelled before this, and a backfill would
    invent a label no user was shown.

Idempotent, like 0002-0006: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has these columns when the revision
runs, while the live one does not.

Revision ID: 0007_stack_profile
Revises: 0006_gallery
Create Date: 2026-09-19
"""
from alembic import op
import sqlalchemy as sa

revision = "0007_stack_profile"
down_revision = "0006_gallery"
branch_labels = None
depends_on = None

_COLUMNS = ("stack_profile", "preflight")


def _columns(bind, table: str) -> set[str]:
    try:
        return {c["name"] for c in sa.inspect(bind).get_columns(table)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind, "projects")
    # Plain ADD COLUMNs: SQLite does these in place, without a table rebuild.
    if "stack_profile" not in existing:
        op.add_column("projects", sa.Column(
            "stack_profile", sa.String(16), nullable=False,
            server_default="default"))
    if "preflight" not in existing:
        op.add_column("projects", sa.Column("preflight", sa.Text()))


def downgrade() -> None:
    bind = op.get_bind()
    existing = _columns(bind, "projects")
    with op.batch_alter_table("projects") as batch:
        for name in _COLUMNS:
            if name in existing:
                batch.drop_column(name)
