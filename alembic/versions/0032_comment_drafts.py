"""comment_drafts и поля разбора ошибок в comment_log (задача 15.28)

Revision ID: 0032_comment_drafts
Revises: 0031_factcheck_social

Только expand: новые колонки — NULL или с server_default (старый код
вставляет строки без них), новая таблица — пустая. Удалять нечего.
"""

import sqlalchemy as sa

from alembic import op

revision = "0032_comment_drafts"
down_revision = "0031_factcheck_social"
branch_labels = None
depends_on = None

BigIntPK = sa.BigInteger().with_variant(sa.Integer, "sqlite")


def upgrade():
    op.add_column("comment_log", sa.Column("post_text", sa.Text))
    op.add_column("comment_log", sa.Column("original_draft", sa.Text))
    op.add_column("comment_log", sa.Column("sent_text", sa.Text))
    op.add_column(
        "comment_log",
        sa.Column("edits_count", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("comment_log", sa.Column("final_source", sa.String(16)))

    op.create_table(
        "comment_drafts",
        sa.Column("id", BigIntPK, sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "entry_id",
            sa.BigInteger,
            sa.ForeignKey("comment_log.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("n", sa.Integer, nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("instruction", sa.Text),
        sa.Column("text", sa.Text, nullable=False),
        sa.Column("provider", sa.String(16)),
        sa.Column("model", sa.String(255)),
        sa.Column("tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("entry_id", "n", name="uq_comment_drafts_entry_n"),
    )
    op.create_index("ix_comment_drafts_user_id", "comment_drafts", ["user_id"])
    op.create_index("ix_comment_drafts_entry_id", "comment_drafts", ["entry_id"])


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже пишет версии черновиков"
    )
