"""Схема Комментатора (задача 15.5).

Только РАСШИРЕНИЕ: две новые таблицы и три колонки с серверными умолчаниями.
Миграция идёт до старта нового кода (факт 2 CLAUDE.md) — старый процесс
про новые колонки не знает и вставляет строки без них, поэтому у каждой
NOT NULL-колонки умолчание на стороне базы.

«Один комментарий на пост» держит частичный уникальный индекс, а не код:
повторный апдейт от Telegram после переподключения иначе дал бы второй
комментарий под тем же постом.
"""

import sqlalchemy as sa

from alembic import op

revision = "0023_commenter_schema"
down_revision = "0022_source_action_kind"
branch_labels = None
depends_on = None

# Копия app.models.DEFAULT_SKIP_CATEGORIES: ревизия не импортирует модели —
# модели завтра изменятся, а применённая ревизия обязана остаться прежней.
DEFAULT_SKIP_CATEGORIES = (
    "Реклама\nРозыгрыш\nПродажа курса или услуги\nРепост чужого канала"
)

BigIntPK = sa.BigInteger().with_variant(sa.Integer, "sqlite")


def upgrade():
    op.create_table(
        "commenter_settings",
        sa.Column("id", BigIntPK, sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "monitor_id",
            sa.BigInteger,
            sa.ForeignKey("monitors.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("mode", sa.String(16), nullable=False, server_default="approve"),
        sa.Column(
            "precheck_enabled", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "skip_categories",
            sa.Text,
            nullable=False,
            server_default=DEFAULT_SKIP_CATEGORIES,
        ),
        sa.Column("writer_model", sa.String(255)),
        sa.Column("writer_prompt", sa.Text, nullable=False, server_default=""),
        sa.Column("daily_limit", sa.Integer, nullable=False, server_default="20"),
        sa.Column("delay_min_seconds", sa.Integer, nullable=False, server_default="2"),
        sa.Column("delay_max_seconds", sa.Integer, nullable=False, server_default="8"),
        sa.Column(
            "replies_enabled", sa.Boolean, nullable=False, server_default=sa.false()
        ),
        sa.Column("replies_prompt", sa.Text, nullable=False, server_default=""),
        sa.Column("paused_until", sa.DateTime(timezone=True)),
        sa.Column("pause_reason", sa.String(64)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "mode IN ('approve', 'auto')", name="ck_commenter_settings_mode"
        ),
        sa.CheckConstraint(
            "daily_limit >= 1", name="ck_commenter_settings_daily_limit"
        ),
        sa.CheckConstraint(
            "delay_min_seconds >= 0 AND delay_min_seconds <= delay_max_seconds",
            name="ck_commenter_settings_delay",
        ),
    )
    op.create_index("ix_commenter_settings_user_id", "commenter_settings", ["user_id"])

    op.create_table(
        "comment_log",
        sa.Column("id", BigIntPK, sa.Identity(), primary_key=True),
        sa.Column("user_id", sa.BigInteger, sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "monitor_id",
            sa.BigInteger,
            sa.ForeignKey("monitors.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "channel_id",
            sa.BigInteger,
            sa.ForeignKey("monitor_channels.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "parent_id",
            sa.BigInteger,
            sa.ForeignKey("comment_log.id", ondelete="SET NULL"),
        ),
        sa.Column("kind", sa.String(16), nullable=False, server_default="comment"),
        sa.Column("chat_id", sa.BigInteger, nullable=False),
        sa.Column("chat_title", sa.String(512)),
        sa.Column("channel_url", sa.Text),
        sa.Column("post_id", sa.Integer, nullable=False),
        sa.Column("post_url", sa.Text),
        sa.Column("post_date", sa.DateTime(timezone=True)),
        sa.Column("post_summary", sa.Text),
        sa.Column("precheck_verdict", sa.String(64)),
        sa.Column("precheck_probability", sa.Float),
        sa.Column("skip_reason", sa.Text),
        sa.Column("placeholder_text", sa.Text),
        sa.Column("comment_text", sa.Text),
        sa.Column("mode", sa.String(16), nullable=False, server_default="approve"),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("comment_message_id", sa.Integer),
        sa.Column("comment_url", sa.Text),
        sa.Column("sent_at", sa.DateTime(timezone=True)),
        sa.Column("latency_ms", sa.Integer),
        sa.Column("provider", sa.String(16)),
        sa.Column("model", sa.String(255)),
        sa.Column("tokens", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index("ix_comment_log_user_id", "comment_log", ["user_id"])
    op.create_index("ix_comment_log_monitor_id", "comment_log", ["monitor_id"])
    op.create_index(
        "ix_comment_log_user_created", "comment_log", ["user_id", "created_at"]
    )
    op.create_index(
        "uq_comment_log_one_comment_per_post",
        "comment_log",
        ["monitor_id", "chat_id", "post_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'comment'"),
        sqlite_where=sa.text("kind = 'comment'"),
    )

    op.add_column(
        "monitor_channels",
        sa.Column("publish_way", sa.String(16), nullable=False, server_default="ready"),
    )
    op.add_column(
        "monitor_channels",
        sa.Column("placeholder_text", sa.Text, nullable=False, server_default=""),
    )
    op.add_column(
        "logs",
        sa.Column("scenario", sa.String(16), nullable=False, server_default="digest"),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эти таблицы и колонки"
    )
