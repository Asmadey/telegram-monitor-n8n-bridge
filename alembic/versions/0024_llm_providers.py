"""Реестр LLM-провайдеров: OpenRouter и Ollama Cloud (задача 15.2).

Колонки только ДОБАВЛЯЮТСЯ: миграции идут до старта нового кода, старый
процесс о них не знает (факт 2 CLAUDE.md). Умолчание `openrouter` на стороне
базы: каждый существующий кабинет продолжает работать через OpenRouter, а
старый код, создающий строку интеграций без этой колонки, получает то же.

Ключ Ollama — как и ключ OpenRouter, только зашифрованным
(`app/services/integrations.py`); NULL значит «ключа нет».
"""

import sqlalchemy as sa

from alembic import op

revision = "0024_llm_providers"
down_revision = "0023_commenter_schema"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "integrations",
        sa.Column(
            "llm_provider",
            sa.String(16),
            nullable=False,
            server_default="openrouter",
        ),
    )
    op.add_column(
        "integrations", sa.Column("ollama_api_key_encrypted", sa.Text(), nullable=True)
    )
    op.add_column(
        "integrations", sa.Column("ollama_model", sa.String(255), nullable=True)
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эти колонки"
    )
