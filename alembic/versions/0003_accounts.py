"""Accounts: users, emailed codes, and an owner on every project.

Phase 28 (ROADMAP_TO_LAUNCH.md). Three changes:

  * `users` and `auth_codes`, new tables.
  * `projects.owner_id`, a nullable column plus an index. Existing builds keep
    NULL — "predates accounts" — and are visible to admins only until
    `python -m api_platform.manage create-admin --claim-legacy` assigns them.
    No backfill here: at migration time there is no user to assign them to.

Idempotent, like 0002, and for the same reason. `initialize_db()` runs
`Base.metadata.create_all()` BEFORE migrating, so a fresh database already has
all of this when the revision runs, while the live one (stamped at 0002) has
none of it. Both must end in the same place.

Revision ID: 0003_accounts
Revises: 0002_indexes
Create Date: 2026-09-12
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_accounts"
down_revision = "0002_indexes"
branch_labels = None
depends_on = None


def _tables(bind) -> set[str]:
    return set(sa.inspect(bind).get_table_names())


def _columns(bind, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(bind).get_columns(table)}


def _indexes(bind, table: str) -> set[str]:
    try:
        return {ix["name"] for ix in sa.inspect(bind).get_indexes(table)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    tables = _tables(bind)

    if "users" not in tables:
        op.create_table(
            "users",
            sa.Column("id", sa.String(32), primary_key=True),
            sa.Column("email", sa.String(320), nullable=False, unique=True),
            sa.Column("password_hash", sa.String(100), nullable=False),
            sa.Column("role", sa.String(16), nullable=False,
                      server_default="user"),
            sa.Column("display_name", sa.String(80)),
            sa.Column("email_verified_at", sa.String()),
            sa.Column("disabled", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("token_version", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("created_at", sa.String(), nullable=False),
        )

    if "auth_codes" not in tables:
        op.create_table(
            "auth_codes",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.String(32),
                      sa.ForeignKey("users.id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("purpose", sa.String(32), nullable=False),
            sa.Column("code_hash", sa.String(64), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False,
                      server_default="0"),
            sa.Column("created_at", sa.String(), nullable=False),
            sa.Column("expires_at", sa.String(), nullable=False),
            sa.Column("consumed_at", sa.String()),
        )
    if "ix_auth_codes_user_purpose" not in _indexes(bind, "auth_codes"):
        op.create_index("ix_auth_codes_user_purpose", "auth_codes",
                        ["user_id", "purpose"])

    if "owner_id" not in _columns(bind, "projects"):
        # A plain nullable ADD COLUMN — SQLite does this in place, no rebuild.
        op.add_column("projects", sa.Column("owner_id", sa.String(32)))
    if "ix_projects_owner_id" not in _indexes(bind, "projects"):
        op.create_index("ix_projects_owner_id", "projects", ["owner_id"])


def downgrade() -> None:
    bind = op.get_bind()
    if "ix_projects_owner_id" in _indexes(bind, "projects"):
        op.drop_index("ix_projects_owner_id", table_name="projects")
    if "owner_id" in _columns(bind, "projects"):
        with op.batch_alter_table("projects") as batch:
            batch.drop_column("owner_id")
    tables = _tables(bind)
    if "auth_codes" in tables:
        op.drop_table("auth_codes")
    if "users" in tables:
        op.drop_table("users")
