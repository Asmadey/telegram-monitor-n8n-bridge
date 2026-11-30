"""Плашки каналов начинаются в одной точке у карточек всех типов.

Найдено владельцем 2026-11-30 на «Источниках»: у Комментатора серые плашки
каналов уехали вправо относительно Сводки. Причина — `flex: 1.2` у левой
колонки: свободное место делилось пропорционально, а у Комментатора справа
меньше кнопок (нет «Запустить» и «Разобрать заново»), значит больше места и
шире левая колонка. Воспроизведено в headless Chrome на настоящем main.css:
516 px у Сводки против 634 px у Комментатора; после правки — 493 и 493.

Левой колонке нужна доля ширины карточки без роста (`flex-grow: 0`):
тогда её ширина не зависит от соседей.
"""

import re
from pathlib import Path

CSS = (
    Path(__file__).resolve().parent.parent / "static" / "css" / "main.css"
).read_text(encoding="utf-8")


def _rule(selector: str) -> str:
    match = re.search(rf"(?m)^\s*{re.escape(selector)}\s*\{{([^}}]*)\}}", CSS)
    assert match, f"нет правила {selector}"
    return match.group(1)


def test_the_left_column_does_not_grow_with_free_space():
    flex = re.search(r"(?m)^\s*flex:\s*([^;]+);", _rule(".channel-main-info"))
    assert flex, "у левой колонки карточки нет flex"
    parts = flex.group(1).split()
    assert len(parts) == 3 and parts[0] == "0", (
        f"левая колонка растёт со свободным местом (`flex: {flex.group(1)}`): "
        "у карточки с меньшим числом кнопок плашки каналов уедут вправо"
    )
