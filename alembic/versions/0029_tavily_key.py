"""Ключ Tavily для проверки фактов Комментатора (задача 15.17).

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): колонка NULL, старый код о ней не
знает и вставляет строки интеграций без неё. NULL значит «ключа нет».

Ключ — как ключи OpenRouter и Ollama Cloud — только зашифрованным
`APP_ENCRYPTION_KEY`, запись и чтение — через `app/services/integrations.py`.
"""

import sqlalchemy as sa

from alembic import op

revision = "0029_tavily_key"
down_revision = "0028_writer_provider"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "integrations",
        sa.Column("tavily_api_key_encrypted", sa.Text(), nullable=True),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эту колонку"
    )
