"""Бот подтверждения Комментатора (задача 15.9).

`integrations`: путь входящего webhook бота (случайный токен в URL, по нему
web находит тенанта — уникальный индекс) и зашифрованный секрет заголовка
`X-Telegram-Bot-Api-Secret-Token`. `comment_log`: id сообщения бота с
кнопками и шаг диалога (`awaiting_input` после «Изменить»).

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): все колонки NULL, старый код о них не
знает; уникальный индекс по NULL ничему не мешает — NULL ничему не равен.
"""

import sqlalchemy as sa

from alembic import op

revision = "0026_commenter_bot"
down_revision = "0025_comment_discussion_chat"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "integrations", sa.Column("bot_webhook_path", sa.String(64), nullable=True)
    )
    op.add_column(
        "integrations",
        sa.Column("bot_webhook_secret_encrypted", sa.Text(), nullable=True),
    )
    op.create_index(
        "uq_integrations_bot_webhook_path",
        "integrations",
        ["bot_webhook_path"],
        unique=True,
    )
    op.add_column(
        "comment_log", sa.Column("bot_message_id", sa.BigInteger(), nullable=True)
    )
    op.add_column("comment_log", sa.Column("bot_state", sa.String(16), nullable=True))


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эти колонки"
    )
