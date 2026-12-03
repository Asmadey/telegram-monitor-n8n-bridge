"""Проверка фактов Комментатора: настройки и журнал (задача 15.20).

`commenter_settings`: `factcheck_enabled` (проверка включена),
`factcheck_links` (ссылки «(источник)» в комментарии), `factcheck_max_claims`
(1..5, по умолчанию 3 — CHECK держит база: настройки пишут и кабинет, и n8n),
`factcheck_prompt` (промпт стиля; пусто — умолчание платформы).
`comment_log.factcheck_json` — пакет проверки поста: утверждения, источники,
вердикты, причина сбоя, кредиты. Ответы на ответы читают его у корня ветки.

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): все колонки с серверными умолчаниями
или NULL — старый код, который о них не знает, вставляет строки как раньше.
CHECK не нарушает ни одна существующая строка: у всех будет умолчание 3.
"""

import sqlalchemy as sa

from alembic import op

revision = "0030_factcheck"
down_revision = "0029_tavily_key"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "commenter_settings",
        sa.Column(
            "factcheck_enabled", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "commenter_settings",
        sa.Column(
            "factcheck_links", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "commenter_settings",
        sa.Column(
            "factcheck_max_claims", sa.Integer(), nullable=False, server_default="3"
        ),
    )
    op.add_column(
        "commenter_settings",
        sa.Column("factcheck_prompt", sa.Text(), nullable=False, server_default=""),
    )
    op.create_check_constraint(
        "ck_commenter_settings_factcheck_max_claims",
        "commenter_settings",
        "factcheck_max_claims >= 1 AND factcheck_max_claims <= 5",
    )
    op.add_column("comment_log", sa.Column("factcheck_json", sa.JSON(), nullable=True))


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эти колонки"
    )
