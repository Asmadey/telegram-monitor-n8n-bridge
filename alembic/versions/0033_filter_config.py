"""commenter_settings.filter_config — единый фильтр перед ответом (задача 15.31)

Revision ID: 0033_filter_config
Revises: 0032_comment_drafts

Только expand: колонка NULL (старый код вставляет строки без неё), старые
`precheck_enabled` и `skip_categories` остаются — убираются отдельным релизом.

В той же ревизии — перенос сохранённых настроек (решение владельца, оба
Комментатора переходят автоматически, поведение не меняется):

- precheck_enabled → «Модель», тип «Варианты»: категории пропуска —
  «Пропускать», «Обычный пост» — без отметки, порог 7, «Отсеивает»;
- без проверки, но со стоп-словами источника — «Стоп-слова»;
- иначе — «Без фильтра».

Правило переписано здесь, а не импортировано из `app.services.post_filter`:
ревизия — снимок, и будущая правка кода не должна менять то, что она делала.
Совпадение с кодом держит test_197.
"""

import sqlalchemy as sa

from alembic import op

revision = "0033_filter_config"
down_revision = "0032_comment_drafts"
branch_labels = None
depends_on = None

NORMAL = "Обычный пост"
QUESTION = (
    "Определи, к какой категории относится пост Telegram-канала. "
    "Выбери ровно одну категорию. Если пост не подходит ни под одну "
    f"категорию пропуска, выбери «{NORMAL}»."
)
MAX_CATEGORIES = 9  # + «Обычный пост» = 10 вариантов, потолок конструктора
MAX_CATEGORY_LEN = 100
MAX_WORDS = 100


def _categories(text):
    out, seen = [], set()
    for line in (text or "").splitlines():
        name = " ".join(line.split())[:MAX_CATEGORY_LEN].strip()
        key = name.casefold()
        if not name or key in seen:
            continue
        seen.add(key)
        out.append(name)
        if len(out) >= 20:
            break
    return [c for c in out if c.casefold() != NORMAL.casefold()][:MAX_CATEGORIES]


def _words(text):
    out, seen = [], set()
    for line in (text or "").splitlines():
        for raw in line.split(","):
            word = " ".join(raw.split())
            if word and word.casefold() not in seen:
                seen.add(word.casefold())
                out.append(word)
    return ", ".join(out[:MAX_WORDS])


def _config(precheck, categories, stop_words):
    cats = _categories(categories)
    words = _words(stop_words)
    if precheck and cats:
        mode = "model"
    else:
        mode = "words" if words else "none"
    options = [{"label": c, "when": "", "marked": True} for c in cats]
    options.append({"label": NORMAL, "when": "", "marked": False})
    return {
        "mode": mode,
        "words": words,
        "type": "choice",
        "question": QUESTION,
        "yes": "",
        "no": "",
        "options": options,
        "levels": [],
        "threshold": 7.0,
        "direction": "exclude",
    }


def upgrade():
    op.add_column("commenter_settings", sa.Column("filter_config", sa.JSON))

    settings = sa.table(
        "commenter_settings",
        sa.column("id", sa.BigInteger),
        sa.column("monitor_id", sa.BigInteger),
        sa.column("precheck_enabled", sa.Boolean),
        sa.column("skip_categories", sa.Text),
        sa.column("filter_config", sa.JSON),
    )
    monitors = sa.table(
        "monitors", sa.column("id", sa.BigInteger), sa.column("stop_words", sa.Text)
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.select(
            settings.c.id,
            settings.c.precheck_enabled,
            settings.c.skip_categories,
            monitors.c.stop_words,
        ).select_from(
            settings.outerjoin(monitors, monitors.c.id == settings.c.monitor_id)
        )
    ).all()
    for row in rows:
        bind.execute(
            settings.update()
            .where(settings.c.id == row.id)
            .values(
                filter_config=_config(
                    bool(row.precheck_enabled), row.skip_categories, row.stop_words
                )
            )
        )


def downgrade():
    raise RuntimeError(
        "миграции только вперёд: откат уронил бы работающий код, "
        "который уже читает filter_config"
    )
