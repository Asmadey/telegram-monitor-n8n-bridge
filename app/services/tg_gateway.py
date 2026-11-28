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

from app.db import TenantRepo
from app.models import TelegramAccount
from app.security.crypto import decrypt
from app.services.messages import fetch_channel_messages
from app.services.tg_credentials import require_credentials

logger = logging.getLogger(__name__)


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

    # --- Запись от аккаунта (15.4). Заслоны — в app/services/outbound.py:
    # шлюз только делает вызов, решать, можно ли писать, — не его дело.

    async def send_comment(self, client, channel, post_id: int, text: str):
        """Комментарий под постом канала.

        `comment_to` Telethon сам находит группу обсуждения канала, и
        вернувшееся сообщение лежит В ГРУППЕ: его `chat_id` — группа, а не
        канал. `parse_mode=None`: текст публикуется дословно — разметка
        Markdown съела бы подчёркивания и звёздочки из текста модели.
        """
        return await client.send_message(
            channel, text, comment_to=post_id, parse_mode=None, link_preview=False
        )

    async def edit_comment(self, client, chat_id: int, message_id: int, text: str):
        """Правка своего сообщения в группе обсуждения.

        Голый id группы разрешается только из кэша сущностей, а
        `StringSession` его не хранит: после перезапуска воркера кэш пуст и
        Telethon бросает ValueError, не сходив в Telegram. Тогда — прогрев
        диалогами (аккаунт в группе состоит) и вторая попытка; повтором
        запроса к Telegram это не является.
        """
        try:
            return await client.edit_message(
                chat_id, message_id, text, parse_mode=None, link_preview=False
            )
        except ValueError:
            await self.prime(client)
            return await client.edit_message(
                chat_id, message_id, text, parse_mode=None, link_preview=False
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
