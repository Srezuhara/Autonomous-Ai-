"""Several Groq keys per user, in fallback order.

`user_groq_keys` held one row per user (`user_id` was the primary key). A user
may now save several keys; a build spends the first working one and falls back
to the next when Groq refuses it or it is out of today's quota.

  * a surrogate `id` primary key, `user_id` an indexed foreign key;
  * `position`, the fallback order (lowest first);
  * `created_at`;
  * UNIQUE (user_id, key_id): the same key cannot be saved twice.

SQLite cannot change a primary key in place, so the table is rebuilt: rows are
copied across with `position = 0` and `created_at = updated_at`. Every existing
user keeps their key, as their first.

Idempotent, like 0002-0008: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has the new shape (it has an `id`
column) and nothing is done.

Revision ID: 0009_multiple_groq_keys
Revises: 0008_disk_usage
Create Date: 2026-12-13
"""
from alembic import op
import sqlalchemy as sa

revision = "0009_multiple_groq_keys"
down_revision = "0008_disk_usage"
branch_labels = None
depends_on = None

_OLD = "user_groq_keys_pre_0009"


def _columns(bind, table: str) -> set[str]:
    try:
        return {c["name"] for c in sa.inspect(bind).get_columns(table)}
    except Exception:
        return set()


def upgrade() -> None:
    bind = op.get_bind()
    cols = _columns(bind, "user_groq_keys")
    if not cols or "id" in cols:
        return   # no table (create_all will make it) or already the new shape

    op.rename_table("user_groq_keys", _OLD)
    op.create_table(
        "user_groq_keys",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("user_id", sa.String(32),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("last4", sa.String(4), nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("verified_at", sa.String()),
        sa.Column("created_at", sa.String()),
        sa.Column("updated_at", sa.String(), nullable=False),
        sa.UniqueConstraint("user_id", "key_id", name="uq_user_groq_keys_user_key"),
    )
    op.create_index("ix_user_groq_keys_user_id", "user_groq_keys", ["user_id"])
    op.execute(
        f"INSERT INTO user_groq_keys "
        f"(user_id, position, ciphertext, last4, key_id, verified_at, created_at, updated_at) "
        f"SELECT user_id, 0, ciphertext, last4, key_id, verified_at, updated_at, updated_at "
        f"FROM {_OLD}"
    )
    op.drop_table(_OLD)


def downgrade() -> None:
    """Back to one key per user: each user keeps their FIRST key only."""
    bind = op.get_bind()
    cols = _columns(bind, "user_groq_keys")
    if not cols or "id" not in cols:
        return
    op.rename_table("user_groq_keys", _OLD)
    op.create_table(
        "user_groq_keys",
        sa.Column("user_id", sa.String(32),
                  sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("last4", sa.String(4), nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("verified_at", sa.String()),
        sa.Column("updated_at", sa.String(), nullable=False),
    )
    op.execute(
        f"INSERT INTO user_groq_keys (user_id, ciphertext, last4, key_id, verified_at, updated_at) "
        f"SELECT k.user_id, k.ciphertext, k.last4, k.key_id, k.verified_at, k.updated_at "
        f"FROM {_OLD} k WHERE k.id = (SELECT k2.id FROM {_OLD} k2 "
        f"WHERE k2.user_id = k.user_id ORDER BY k2.position, k2.id LIMIT 1)"
    )
    op.drop_table(_OLD)
