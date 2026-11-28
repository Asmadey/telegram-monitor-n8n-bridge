"""Заслон публикуемого текста: ссылки, @-упоминания, телефоны (15.4, 15.6).

Отдельным модулем, а не в `outbound.py`: заготовку канала (15.6) проверяет
web при сохранении, а `outbound` тянет пул Telethon-клиентов — web его
импортировать не вправе (долгоживущие клиенты только у воркера, иначе
`AUTH_KEY_DUPLICATED`; трипваер — `test_web_never_imports_tg_pool`).
Чистая функция без зависимостей годится обоим процессам.
"""

import re

_SCHEME = re.compile(r"(?i)(?:\b(?:https?|ftp|tg)://|\bwww\.)\S*")
# Домены — по списку зон, а не «слово.слово»: иначе под запрет попадают
# Node.js, «т.е.», «3.14» и опечатка без пробела после точки. Зоны из двух
# букв, совпадающие с частыми словами (in, it, to, is, at…), в список не
# входят: «do.it» в тексте — опечатка, а не адрес.
_ZONES = (
    "ru|su|ua|by|kz|uz|am|ge|com|net|org|info|biz|io|me|co|ai|app|dev|xyz|"
    "online|site|store|shop|pro|tv|cc|top|club|link|ly|gl|gg|uk|eu|de|fr|es|"
    "pl|nl|cn|jp|ws|fm|live|tech|space|website|blog|news|world|today|ink|page|"
    "one|lol|fun|life|art|cloud|digital|email|group|media|network|studio|dog"
)
_DOMAIN = re.compile(
    rf"(?i)(?<![\w.\-])(?:[a-z0-9](?:[a-z0-9\-]{{0,61}}[a-z0-9])?\.)+"
    rf"(?:{_ZONES})(?![\w\-])"
)
_CYR_DOMAIN = re.compile(
    r"(?i)(?<![\w.\-])(?:[а-яё0-9][а-яё0-9\-]*\.)+(?:рф|рус|онлайн|сайт|москва)"
    r"(?![\w\-])"
)
# Упоминание — «@» в начале слова. Адрес почты (`name@mail.ru`) ловит
# правило домена (поэтому «@» не в его просмотре назад), одинокое «@ 10 утра» — не упоминание.
_MENTION = re.compile(r"(?<![\w@])@\w")
# Телефон: 10–15 цифр, разделённых пробелом, дефисом или скобками. Точка в
# разделители не входит — иначе «28.11.2026 10.30» превращался в номер.
_PHONE = re.compile(r"(?<![\w+])\+?\d[\d  ()\-]{7,}\d(?![\w])")
_GROUPS = re.compile(r"\d+")


def _looks_like_phone(fragment: str) -> bool:
    groups = _GROUPS.findall(fragment)
    digits = sum(len(g) for g in groups)
    if not 10 <= digits <= 15:
        return False
    if fragment.startswith("+"):
        return True
    # «1 000 000 000» — разряды числа, «2023 2024 2025» — перечень годов
    thousands = len(groups) > 1 and all(len(g) == 3 for g in groups[1:])
    years = len(groups) > 1 and all(len(g) == 4 for g in groups)
    return not (thousands and len(groups[0]) <= 3) and not years


def forbidden_content(text: str) -> str | None:
    """Причина, по которой текст нельзя публиковать, или None.

    Решение владельца: в публикуемом тексте (комментарий, заготовка, правка)
    нет ссылок, `@`-упоминаний и телефонов — за них Telegram и модераторы
    групп банят аккаунт как спамера.
    """
    for pattern in (_SCHEME, _DOMAIN, _CYR_DOMAIN):
        found = pattern.search(text)
        if found:
            return f"в тексте ссылка «{found.group(0)}»"
    found = _MENTION.search(text)
    if found:
        word = re.match(r"@\w+", text[found.start() :])
        return f"в тексте упоминание «{word.group(0) if word else '@'}»"
    for found in _PHONE.finditer(text):
        if _looks_like_phone(found.group(0)):
            return f"в тексте телефон «{found.group(0).strip()}»"
    return None
