"""Each user's own Groq key, encrypted.

Phase 29 (ROADMAP_TO_LAUNCH.md). One new table, `user_groq_keys`, one row per
user at most. A separate table rather than columns on `users` on purpose: the
users row is loaded on every authenticated request and will be listed by the
admin console, and the ciphertext belongs in neither. Deleting a user cascades.

`ciphertext` is Fernet under KEY_ENCRYPTION_SECRET; `key_id` is the key's
sha256 fingerprint (what the ledger and logs carry); `last4` is all the UI
ever shows.

Idempotent, like 0002 and 0003: `initialize_db()` runs `create_all()` before
migrating, so a fresh database already has the table when this runs.

Revision ID: 0004_user_groq_key
Revises: 0003_accounts
Create Date: 2026-09-13
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_user_groq_key"
down_revision = "0003_accounts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "user_groq_keys" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "user_groq_keys",
            sa.Column("user_id", sa.String(32),
                      sa.ForeignKey("users.id", ondelete="CASCADE"),
                      primary_key=True),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("last4", sa.String(4), nullable=False),
            sa.Column("key_id", sa.String(16), nullable=False),
            sa.Column("verified_at", sa.String()),
            sa.Column("updated_at", sa.String(), nullable=False),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if "user_groq_keys" in set(sa.inspect(bind).get_table_names()):
        op.drop_table("user_groq_keys")
