"""Ответы на ответы Комментатора (задача 15.10).

`comment_log` получает адрес сообщения человека, на которое мы отвечаем:
`reply_to_message_id` (id в группе обсуждения), `reply_to_sender_id` (кто
написал — по нему держится потолок «одному человеку в ветке один ответ») и
`reply_to_text` (его реплика: её цитирует бот подтверждения и видит модель
при правке).

Ключ «на это сообщение уже отвечали» держит БАЗА — частичный уникальный
индекс `(user_id, discussion_chat_id, reply_to_message_id) WHERE kind =
'reply'`: Telegram повторяет обновления при переподключении, и проверка в
коде между SELECT и INSERT пропустила бы второй ответ. `user_id` в ключе —
граница тенанта: строки разных аккаунтов друг друга не блокируют.

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): колонки NULL, старый код о них не
знает; у старых строк `reply_to_message_id` пуст, а NULL в уникальном
индексе ничему не равен — индекс им не мешает.
"""

import sqlalchemy as sa

from alembic import op

revision = "0027_comment_replies"
down_revision = "0026_commenter_bot"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "comment_log", sa.Column("reply_to_message_id", sa.BigInteger(), nullable=True)
    )
    op.add_column(
        "comment_log", sa.Column("reply_to_sender_id", sa.BigInteger(), nullable=True)
    )
    op.add_column("comment_log", sa.Column("reply_to_text", sa.Text(), nullable=True))
    op.create_index(
        "uq_comment_log_one_reply_per_message",
        "comment_log",
        ["user_id", "discussion_chat_id", "reply_to_message_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'reply'"),
        sqlite_where=sa.text("kind = 'reply'"),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эти колонки"
    )
