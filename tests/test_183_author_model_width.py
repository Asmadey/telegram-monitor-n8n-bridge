"""Контракт ширины поля модели автора в обеих формах Комментатора."""

import re
from pathlib import Path


def test_author_model_field_has_a_responsive_width():
    css_path = Path(__file__).resolve().parents[1] / "static" / "css" / "main.css"
    css = css_path.read_text(encoding="utf-8")
    rule = re.search(r'input\[data-cf="writer_model"\]\s*\{([^}]+)\}', css)
    assert rule
    assert re.search(r"\bmax-width:\s*500px;", rule[1])
