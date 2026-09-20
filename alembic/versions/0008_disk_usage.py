"""Per-build disk usage, so a per-account quota can be a SQL sum.

Phase 33 (docs/PLAN_27_TO_35.md).

  * `projects.disk_bytes`: the size of the build's output directory, measured
    once when the build finishes. NULL on every existing row, and NULL means
    "never measured", not "empty" — a backfill would have to walk every
    directory on disk during a migration, and a build whose directory is
    already gone would get an invented zero either way.

Why a column and not a walk at check time: the quota is consulted on the path
that queues work, where a few hundred milliseconds of directory walking per
request is exactly the cost an abuse control is supposed to avoid. The
`files` table cannot stand in for it — it skips `node_modules` and stops at
500 entries, so a React build would be recorded as a fraction of its size.

Idempotent, like 0002-0007: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has the column when the revision runs,
while the live one does not.

Revision ID: 0008_disk_usage
Revises: 0007_stack_profile
Create Date: 2026-09-20
"""
from alembic import op
import sqlalchemy as sa

revision = "0008_disk_usage"
down_revision = "0007_stack_profile"
branch_labels = None
depends_on = None


def _columns(bind, table: str) -> set[str]:
    try:
        return {c["name"] for c in sa.inspect(bind).get_columns(table)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    if "disk_bytes" not in _columns(bind, "projects"):
        # Plain ADD COLUMN: SQLite does it in place, without a table rebuild.
        op.add_column("projects", sa.Column("disk_bytes", sa.BigInteger()))


def downgrade() -> None:
    bind = op.get_bind()
    if "disk_bytes" in _columns(bind, "projects"):
        with op.batch_alter_table("projects") as batch:
            batch.drop_column("disk_bytes")
