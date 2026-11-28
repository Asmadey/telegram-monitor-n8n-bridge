"""Идентификатор канала у API и у интерфейса — один и тот же (9.10).

Найдено владельцем: кнопка «Редактировать» не открывает модалку, а
переключатель мониторинга не показывает подтверждения.

Обе поломки — одна причина. API отдаёт карточку канала с ключом
`public_id` (переименование Фазы 1: `id` в новой схеме — внутренний BIGINT,
наружу он не уходит). Интерфейс остался с монолитным `m.id`, которого в
ответе нет. Дальше по цепочке:

- `data-monitor-id="${m.id}"` превращается в строку `"undefined"`;
- `toggleMonitor("undefined")` слал PATCH на `/api/monitors/undefined`,
  получает 404, и подтверждения не показывает — оно за `res.ok`;
- `openEditModal("undefined")` не находит канал и молча выходит.

Почему это не всплыло раньше: до задачи 9.8 обработчики были инлайновыми и
CSP их не исполняла — кнопки не работали ВООБЩЕ. Починка обработчиков не
сломала ничего, она обнажила следующий дефект, ждавший под ним.

Тесты API этого поймать не могли: там всё верно. Тесты интерфейса
проверяли наличие кнопок. Разошлись не части, а их СТЫК — и проверять надо
именно его: имя поля, которым интерфейс адресует канал.
"""

import pathlib
import re

import pytest
from conftest import act_as

ROOT = pathlib.Path(__file__).resolve().parents[1]
# Файл переименован в 11.7 вместе с самим понятием: канал стал входом
# источника, а не объектом. Свип смотрит на модуль источников.
# Кнопки карточки строит `sourceActionsMarkup` в `render.js` (15.11: у
# Комментатора их другой набор, и разметка исполняется в node test_180),
# поэтому контракт сверяется по обоим модулям, а не по одному.
CHANNELS_JS = "\n".join(
    (ROOT / "static" / "js" / name).read_text(encoding="utf-8")
    for name in ("sources.js", "render.js")
)
INDEX_HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")


def test_interface_addresses_monitors_by_the_key_api_returns():
    """`m.id` в карточке канала — поле, которого в ответе нет."""
    offenders = [
        line.strip()[:100]
        for line in CHANNELS_JS.splitlines()
        if re.search(r"\bs\.id\b|item\.id\b|\bdata\.id\b", line)
    ]
    assert not offenders, (
        "интерфейс адресует канал полем, которого API не отдаёт "
        "(нужен public_id):\n" + "\n".join(offenders)
    )
    assert 'data-source-id="${s.public_id}"' in CHANNELS_JS, (
        "кнопки карточки источника не получают идентификатор"
    )


@pytest.mark.asyncio
async def test_api_answers_with_public_id_and_nothing_else(anon_client, db, user):
    """Ответ несёт ровно тот ключ, которым интерфейс потом адресует канал."""
    await act_as(anon_client, db, user)
    # Канал больше не разрешается при добавлении (11.6): его разрешает
    # конвейер при первом опросе, поэтому подменять Telegram незачем.
    created = await anon_client.post(
        "/api/sources", json={"title": "Вакансии", "interval_minutes": 60}
    )

    assert created.status_code in (200, 201), created.text
    body = created.json()
    assert body.get("public_id"), "в ответе нет public_id — адресовать канал нечем"
    assert "id" not in body, (
        "в ответе появился `id` — интерфейс снова начнёт адресовать им, "
        "а это внутренний ключ строки, наружу он не уходит"
    )


def test_twelve_hours_is_offered_everywhere_intervals_are_chosen():
    """Интервал 12 часов — и при добавлении, и при редактировании.

    Два независимых списка в разметке уже расходились по смыслу один раз;
    проверка держит их одинаковыми, иначе канал, созданный с интервалом,
    которого нет в модалке, при первом же редактировании молча съедет на
    соседнее значение.
    """
    selects = re.findall(
        r'<select id="(?:sourceInterval|editSourceInterval)">(.*?)</select>',
        INDEX_HTML,
        re.S,
    )
    assert len(selects) == 2, "списков интервалов должно быть два: создание и правка"
    for options in selects:
        values = set(re.findall(r'value="(\d+)"', options))
        assert "720" in values, "нет варианта «каждые 12 часов»"
    assert set(re.findall(r'value="(\d+)"', selects[0])) == set(
        re.findall(r'value="(\d+)"', selects[1])
    ), "списки интервалов разошлись между формой создания и модалкой правки"
