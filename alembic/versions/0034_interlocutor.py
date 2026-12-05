"""Поля «Собеседника» — третьего типа источника (задача 15.34)

Revision ID: 0034_interlocutor
Revises: 0033_filter_config

Только expand: миграции поднимаются ДО старта нового кода, и старый процесс
продолжает вставлять строки без новых колонок — поэтому у каждой NOT NULL
колонки серверное умолчание, а журнальные колонки — NULL.

- `commenter_settings`: сколько сообщений контекста видят фильтр и автор
  (5, от 0 до 20), не чаще 1 ответа в чате в N минут (10), одному человеку —
  не чаще 1 ответа в N часов (24). Настройки Собеседника — та же таблица,
  что у Комментатора: режим, автор, пресеты, проверка фактов, лимит, задержка
  и фильтр у них общие.
- `comment_log`: имя автора сообщения группы (id — в `reply_to_sender_id`) и
  контекст беседы; ключ «одно решение на сообщение группы» —
  частичный уникальный индекс по `kind = 'chat'`.

Фильтр Собеседника — в `filter_config` (JSON): режим «Ключевые слова» колонок
не требует.
"""

import sqlalchemy as sa

from alembic import op

revision = "0034_interlocutor"
down_revision = "0033_filter_config"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "commenter_settings",
        sa.Column("context_messages", sa.Integer, nullable=False, server_default="5"),
    )
    op.add_column(
        "commenter_settings",
        sa.Column(
            "chat_cooldown_minutes", sa.Integer, nullable=False, server_default="10"
        ),
    )
    op.add_column(
        "commenter_settings",
        sa.Column(
            "person_cooldown_hours", sa.Integer, nullable=False, server_default="24"
        ),
    )
    op.create_check_constraint(
        "ck_commenter_settings_context_messages",
        "commenter_settings",
        "context_messages >= 0 AND context_messages <= 20",
    )
    op.create_check_constraint(
        "ck_commenter_settings_cooldowns",
        "commenter_settings",
        "chat_cooldown_minutes >= 0 AND person_cooldown_hours >= 0",
    )
    op.add_column(
        "comment_log", sa.Column("reply_to_sender_name", sa.String(255), nullable=True)
    )
    op.add_column("comment_log", sa.Column("chat_context", sa.Text(), nullable=True))
    op.create_index(
        "uq_comment_log_one_chat_answer",
        "comment_log",
        ["monitor_id", "chat_id", "post_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'chat'"),
        sqlite_where=sa.text("kind = 'chat'"),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает поля Собеседника"
    )
