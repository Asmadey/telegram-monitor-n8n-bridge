"""Id группы обсуждения у записи журнала Комментатора (задача 15.4).

Комментарий к посту канала лежит не в канале, а в связанной с ним группе
обсуждения: `send_message(..., comment_to=...)` возвращает сообщение ГРУППЫ.
Править заготовку (способ Б) можно только там, и без id группы её не найти —
`comment_message_id` без своего чата ничего не адресует.

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): колонка NULL, старый код о ней не знает.
"""

import sqlalchemy as sa

from alembic import op

revision = "0025_comment_discussion_chat"
down_revision = "0024_llm_providers"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "comment_log",
        sa.Column("discussion_chat_id", sa.BigInteger(), nullable=True),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эту колонку"
    )
