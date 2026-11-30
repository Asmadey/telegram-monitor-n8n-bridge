"""Модель автора Комментатора привязана к провайдеру (задача 15.14).

`commenter_settings.writer_provider` — провайдер, для которого выбрана
`writer_model`. Без него переключение провайдера кабинета делало модель
источника чужой: в Ollama уходил ID OpenRouter, и автор падал с 404.

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): колонка NULL, старый код о ней не
знает. У старых строк она пуста — провайдер выводится по форме ID (есть `/` —
OpenRouter, нет — Ollama), заполнять задним числом не нужно.
"""

import sqlalchemy as sa

from alembic import op

revision = "0028_writer_provider"
down_revision = "0027_comment_replies"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "commenter_settings",
        sa.Column("writer_provider", sa.String(16), nullable=True),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эту колонку"
    )
