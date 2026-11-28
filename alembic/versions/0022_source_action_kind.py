"""Тип действия у источника (задача 15.1).

Колонка только ДОБАВЛЯЕТСЯ: миграции идут до старта нового кода, старый
процесс о ней не знает (факт 2 CLAUDE.md). Умолчание `digest` на стороне
базы: каждый существующий источник — сводка, и старый код, создающий
источник без этой колонки, получает тот же тип.
"""

import sqlalchemy as sa

from alembic import op

revision = "0022_source_action_kind"
down_revision = "0021_source_last_outcome"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "monitors",
        sa.Column(
            "action_kind", sa.String(16), nullable=False, server_default="digest"
        ),
    )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает эту колонку"
    )
