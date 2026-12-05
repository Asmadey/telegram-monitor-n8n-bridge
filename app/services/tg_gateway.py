"""Шлюз к Telegram для воркера: клиент тенанта, цель, посты, аватарка.

Зачем отдельный объект, а не прямые вызовы из цикла: воркер обязан быть
проверяемым без живого MTProto. Шлюз — единственная граница с Telegram,
и в тестах он заменяется двойником целиком; всё остальное (очередь,
расписание, дедупликация, доставка) гоняется по-настоящему.

Долгоживущие клиенты берутся из пула (3.5) и принадлежат ТОЛЬКО воркеру:
второй процесс на том же auth-key даёт AUTH_KEY_DUPLICATED, а это выбивает
пользователя из его собственного аккаунта.
"""

import logging

from telethon.tl import functions, types

from app.db import TenantRepo
from app.models import TelegramAccount
from app.security.crypto import decrypt
from app.services.channels import DiscussionStatus, GroupStatus
from app.services.messages import fetch_channel_messages
from app.services.tg_credentials import require_credentials

logger = logging.getLogger(__name__)


def _forbids(rights) -> bool:
    """Права запрещают писать: читать или слать сообщения/текст."""
    return bool(
        rights is not None
        and (
            getattr(rights, "view_messages", False)
            or getattr(rights, "send_messages", False)
            or getattr(rights, "send_plain", False)
        )
    )


def _write_banned(group) -> bool:
    """Личный запрет или общий (создатель и админ общий обходят)."""
    privileged = bool(
        getattr(group, "creator", False) or getattr(group, "admin_rights", None)
    )
    return _forbids(getattr(group, "banned_rights", None)) or (
        not privileged and _forbids(getattr(group, "default_banned_rights", None))
    )


def _mode(html: bool) -> str | None:
    """`parse_mode` записи: дословно или HTML со ссылками на источники."""
    return "html" if html else None


class TelegramGateway:
    def __init__(self, pool):
        self.pool = pool

    async def client_for(self, db, user_id: int):
        """Клиент пользователя или None, если аккаунт не подключён.

        None — штатный случай (зарегистрировался, каналы не добавил), а не
        ошибка: цикл просто пропускает такого пользователя.
        """
        account = (
            await db.scalars(TenantRepo(db, user_id).query(TelegramAccount))
        ).first()
        if account is None or account.status != "active":
            return None
        # Ключи приложения — владельца, а не сервиса (открытый вопрос №1):
        # без них клиент поднимать нечем, и это не молчаливый пропуск.
        api_id, api_hash = await require_credentials(db, user_id)
        return await self.pool.get(
            user_id,
            decrypt(account.session_string_encrypted),
            api_id=api_id,
            api_hash=api_hash,
        )

    async def resolve(self, client, target: str):
        return await client.get_entity(target)

    async def prime(self, client) -> None:
        """Наполнить кэш сущностей списком диалогов.

        По голому числовому id канал не разрешить без `access_hash`: Telethon
        пробует `GetChannelsRequest` с нулём и для приватного канала получает
        `ChannelInvalidError`. Кэш живёт в сессии, а `StringSession` его **не
        сохраняет** — после каждого перезапуска воркера он пуст.

        `get_dialogs` кладёт в кэш всё, куда аккаунт и так входит, и после
        этого id начинает разрешаться. Вызывается только когда обычный путь
        уже не сработал: это лишний запрос к Telegram, и платить им за каждый
        здоровый канал незачем.
        """
        await client.get_dialogs(limit=200)

    async def fetch(self, client, entity, *, limit: int, offset_hours: int | None):
        return await fetch_channel_messages(
            client, entity, limit=limit, offset_hours=offset_hours
        )

    async def recent_posts(self, client, entity, *, limit: int) -> list:
        """Последние посты канала СЫРЫМИ сообщениями Telethon (догон 15.7).

        Не `fetch`: тот отдаёт словари для разбора и теряет `fwd_from` и
        `post`, а догон фильтрует теми же правилами, что и push-обработчик, —
        по полям настоящего сообщения.
        """
        return list(await client.get_messages(entity, limit=limit))

    async def discussion_status(self, client, channel) -> DiscussionStatus:
        """Что аккаунт может под постами канала: факты для проверки 15.6.

        ОДИН запрос `channels.getFullChannel`: в `full_chat.linked_chat_id` —
        группа обсуждения (0/None — комментарии выключены), а в `chats`
        ответа лежат и сам канал, и эта группа — свежими, от сервера, со
        всеми флагами членства и прав.

        Подписка — флаг `left` у канала ИЗ ЭТОГО ЖЕ ответа, а не
        `GetParticipantRequest` себя: тот стоит второго запроса (лишний шаг к
        FloodWait на каждом канале) и отвечает о неподписке исключением
        `UserNotParticipantError`, неотличимым по пути от прочих отказов.
        Сущность, разрешённая раньше, тоже несёт `left`, но могла прийти из
        кэша — поэтому она только запасной ход.

        Право писать — у группы: `ChannelForbidden` (аккаунт забанен), личный
        запрет `banned_rights` или общий `default_banned_rights` на
        `send_messages`/`send_plain`. Создатель и админ общий запрет обходят.
        `join_to_send` — группа пускает писать только участников.

        Тайм-аут и FloodWait — у вызывающего (воркер), как у соседних методов.
        """
        result = await client(functions.channels.GetFullChannelRequest(channel))
        linked = getattr(result.full_chat, "linked_chat_id", None) or None
        chats = {getattr(chat, "id", None): chat for chat in result.chats or []}
        own = chats.get(getattr(channel, "id", None), channel)
        subscribed = not getattr(own, "left", False)
        if linked is None:
            return DiscussionStatus(linked_chat_id=None, subscribed=subscribed)

        group = chats.get(linked)
        if group is None:
            raise LookupError("группа обсуждения не пришла в ответе Telegram")
        title = getattr(group, "title", None)
        if isinstance(group, types.ChannelForbidden):
            return DiscussionStatus(
                linked_chat_id=linked,
                subscribed=subscribed,
                group_title=title,
                write_banned=True,
            )

        banned = _write_banned(group)
        return DiscussionStatus(
            linked_chat_id=linked,
            subscribed=subscribed,
            group_title=title,
            in_group=not getattr(group, "left", False),
            join_to_send=bool(getattr(group, "join_to_send", False)),
            write_banned=banned,
        )

    async def group_status(self, client, entity) -> GroupStatus:
        """Что аккаунт может в группе Собеседника: факты для проверки 15.36.

        Свежие флаги — из ответа сервера (`getFullChannel` у супергруппы,
        `getFullChat` у обычной группы), а не из кэша сущностей: `left` и
        права в кэше могли устареть. Сущность — запасной ход. Тайм-аут и
        FloodWait — у вызывающего (воркер)."""
        if isinstance(entity, types.Channel):
            result = await client(functions.channels.GetFullChannelRequest(entity))
        else:
            result = await client(
                functions.messages.GetFullChatRequest(chat_id=entity.id)
            )
        chats = {getattr(chat, "id", None): chat for chat in result.chats or []}
        own = chats.get(getattr(entity, "id", None), entity)
        if isinstance(own, (types.ChannelForbidden, types.ChatForbidden)):
            return GroupStatus(in_group=False, write_banned=True)
        left = bool(getattr(own, "left", False) or getattr(own, "deactivated", False))
        return GroupStatus(in_group=not left, write_banned=_write_banned(own))

    async def chat_history(self, client, chat_id: int, *, limit: int, max_id: int):
        """Сообщения группы раньше `max_id` — дочитка контекста Собеседника
        (15.36), новые сначала. Голый кэш после перезапуска — прогрев и
        вторая попытка, как у ответа."""
        try:
            return list(await client.get_messages(chat_id, limit=limit, max_id=max_id))
        except ValueError:
            await self.prime(client)
            return list(await client.get_messages(chat_id, limit=limit, max_id=max_id))

    async def chat_message(self, client, chat_id: int, message_id: int):
        """Одно сообщение группы (на которое ответили) или None."""
        try:
            return await client.get_messages(chat_id, ids=message_id)
        except ValueError:
            await self.prime(client)
            return await client.get_messages(chat_id, ids=message_id)

    # --- Запись от аккаунта (15.4). Заслоны — в app/services/outbound.py:
    # шлюз только делает вызов, решать, можно ли писать, — не его дело.

    async def send_comment(
        self, client, channel, post_id: int, text: str, *, html: bool = False
    ):
        """Комментарий под постом канала.

        `comment_to` Telethon сам находит группу обсуждения канала, и
        вернувшееся сообщение лежит В ГРУППЕ: его `chat_id` — группа, а не
        канал. `parse_mode=None`: текст публикуется дословно — разметка
        Markdown съела бы подчёркивания и звёздочки из текста модели.
        `html=True` — только для текста, собранного слоем 15.4 из меток
        источников (15.20): весь прочий текст в нём уже экранирован.
        """
        return await client.send_message(
            channel,
            text,
            comment_to=post_id,
            parse_mode=_mode(html),
            link_preview=False,
        )

    async def send_reply(
        self, client, chat_id: int, reply_to: int, text: str, *, html: bool = False
    ):
        """Ответ человеку в группе обсуждения (15.10): `reply_to` — id его
        сообщения, поэтому ответ ложится в ту же ветку под постом.

        Голый id группы — из кэша сущностей, которого у `StringSession`
        после перезапуска нет: как у правки, ValueError без похода в
        Telegram → прогрев диалогами и вторая попытка.
        """
        try:
            return await client.send_message(
                chat_id,
                text,
                reply_to=reply_to,
                parse_mode=_mode(html),
                link_preview=False,
            )
        except ValueError:
            await self.prime(client)
            return await client.send_message(
                chat_id,
                text,
                reply_to=reply_to,
                parse_mode=_mode(html),
                link_preview=False,
            )

    async def edit_comment(
        self, client, chat_id: int, message_id: int, text: str, *, html: bool = False
    ):
        """Правка своего сообщения в группе обсуждения.

        Голый id группы разрешается только из кэша сущностей, а
        `StringSession` его не хранит: после перезапуска воркера кэш пуст и
        Telethon бросает ValueError, не сходив в Telegram. Тогда — прогрев
        диалогами (аккаунт в группе состоит) и вторая попытка; повтором
        запроса к Telegram это не является.
        """
        try:
            return await client.edit_message(
                chat_id, message_id, text, parse_mode=_mode(html), link_preview=False
            )
        except ValueError:
            await self.prime(client)
            return await client.edit_message(
                chat_id, message_id, text, parse_mode=_mode(html), link_preview=False
            )

    async def avatar(self, client, entity) -> bytes | None:
        """Аватарка канала. Отсутствие фото — не ошибка, поэтому None."""
        try:
            return await client.download_profile_photo(
                entity, file=bytes, download_big=False
            )
        except Exception:  # noqa: BLE001 — картинка не стоит падения опроса
            logger.debug("аватарка канала недоступна", exc_info=True)
            return None
