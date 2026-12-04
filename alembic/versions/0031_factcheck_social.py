"""Соцсети в поиске проверки фактов (задача 15.26).

`commenter_settings.factcheck_social` — JSON-список ключей соцсетей
(`tavily.SOCIAL_NETWORKS`), в которых поиску проверки разрешено искать.
Пусто — ни одной: домены всех соцсетей уходят в `exclude_domains` Tavily
(решение владельца 2026-12-04: по умолчанию поиск в соцсетях не идёт).

Только РАСШИРЕНИЕ (факт 2 CLAUDE.md): колонка с серверным умолчанием `[]` —
старый код, который о ней не знает, вставляет строки как раньше, а у
существующих источников соцсети выключены.
"""

import sqlalchemy as sa

from alembic import op

revision = "0031_factcheck_social"
down_revision = "0030_factcheck"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "commenter_settings",
        sa.Column(
            "factcheck_social",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'"),
        ),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эту колонку"
    )
