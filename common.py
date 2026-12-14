"""
Слой Mattermost: клиент driver (с SSL-патчем под корп-сервер), проверка
соединения и утилиты над REST API — каналы, участники и их роли, пользователи,
команды, личные каналы, отправка сообщений.

Синхронные функции дёргают driver напрямую — из async-кода их нужно вызывать
через run_in_thread, чтобы не блокировать общий event loop.
"""

import asyncio
import sys

from mattermostdriver import Driver
from mattermostdriver.exceptions import (
    InvalidOrMissingParameters,
    NoAccessTokenProvided,
    NotEnoughPermissions,
    ResourceNotFound,
)

import logutil
import ssl_patch

ssl_patch.sslapply()

import urllib3

urllib3.disable_warnings()

from config import URL, BOT_TOKEN, MM_SCHEME, MM_PORT, MM_REQUEST_TIMEOUT_SEC, log

# Драйвер пишет ERROR на каждый ответ 4xx (и на ожидаемые 404) — глушим, логируем сами.
logutil.silence_mattermostdriver()

# ID самого бота — заполняется в main после driver.login().
BOT_ID: str | None = None

# Ответы MM «нет такого / нет доступа / кривой id» — это не сбой, а отрицательный
# ответ. Всё остальное (сеть, 5xx, 429) пробрасываем: вызывающий решает, отказать
# (fail closed) или попросить повторить.
NOT_AVAILABLE = (ResourceNotFound, NotEnoughPermissions, InvalidOrMissingParameters)

try:
    driver = Driver(
        {
            "url": URL,
            "token": BOT_TOKEN,
            "scheme": MM_SCHEME,
            "port": MM_PORT,
            "verify": False,
            # По умолчанию у драйвера таймаута нет вовсе (requests ждёт бесконечно).
            "request_timeout": MM_REQUEST_TIMEOUT_SEC,
        }
    )
except Exception as e:
    log.critical("Не удалось инициализировать клиент Mattermost: %s", e)
    sys.exit(1)


async def run_in_thread(func, *args, **kwargs):
    """Выполняет синхронный вызов driver в пуле потоков."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, lambda: func(*args, **kwargs))


def set_bot_id(bot_id: str):
    global BOT_ID
    BOT_ID = bot_id


def validate_connection():
    """Проверяет токен и соединение сразу после driver.login()."""
    try:
        me = driver.users.get_user("me")
        if not me or not me.get("id"):
            log.critical("Токен принят, но данные бота не получены. Проверьте права токена.")
            sys.exit(1)
        log.info("Подключение к Mattermost как @%s (id=%s)", me.get("username"), me.get("id"))
        return me
    except Exception as e:
        explain_connection_error(e)
        sys.exit(1)


def explain_connection_error(e: Exception):
    """Понятная причина, почему не удалось подключиться к MM (одной строкой)."""
    err = str(e).lower()
    if isinstance(e, NoAccessTokenProvided) or "401" in err or "unauthorized" in err:
        log.critical("Ошибка авторизации (401): BOT_TOKEN недействителен или устарел.")
    elif isinstance(e, NotEnoughPermissions) or "403" in err or "forbidden" in err:
        log.critical("Доступ запрещён (403): у бота нет прав на операцию.")
    elif "ssl" in err or "certificate" in err:
        log.critical("Ошибка SSL при подключении к Mattermost: %s", logutil.brief(e))
    elif "connection" in err or "refused" in err or "timeout" in err or "resolve" in err:
        log.critical("Не удалось соединиться с Mattermost (%s:%s). Проверьте URL/MM_PORT и сеть: %s",
                     URL, MM_PORT, logutil.brief(e))
    else:
        log.critical("Ошибка подключения к Mattermost: %s", logutil.brief(e))


# ---------------------------------------------------------------------------
# Каналы, участники, роли (синхронные — звать через run_in_thread)
# ---------------------------------------------------------------------------

def get_channel(channel_id: str) -> dict | None:
    """Канал или None, если его нет или у бота нет к нему доступа."""
    try:
        return driver.channels.get_channel(channel_id)
    except NOT_AVAILABLE:
        return None


def get_channel_member(channel_id: str, user_id: str) -> dict | None:
    """Объект участника канала или None, если пользователь не состоит в канале
    (или у бота нет доступа к каналу)."""
    try:
        return driver.channels.get_channel_member(channel_id, user_id)
    except NOT_AVAILABLE:
        return None


def member_is_channel_admin(member: dict | None) -> bool:
    """True, если участник — администратор канала.

    При стандартной схеме прав MM админство помечается булевым scheme_admin, а не
    всегда строкой в roles — проверяем оба. Роль system_admin пользователя НЕ
    засчитывается (решение заказчика, §20 в.11 TZ.md).
    """
    if not member:
        return False
    if member.get("scheme_admin"):
        return True
    return "channel_admin" in (member.get("roles") or "").split()


def get_team(team_id: str) -> dict | None:
    try:
        return driver.teams.get_team(team_id)
    except NOT_AVAILABLE:
        return None


def get_users_by_ids(user_ids: list[str]) -> list[dict]:
    """Профили пользователей пачкой (POST /users/ids). Несуществующие id MM пропускает."""
    if not user_ids:
        return []
    return driver.users.get_users_by_ids(options=list(user_ids)) or []


def get_dm_channel_id(user_id: str) -> str:
    """ID личного канала бот<->пользователь (создаётся, если его ещё нет)."""
    channel = driver.channels.create_direct_message_channel([BOT_ID, user_id])
    return channel["id"]


# ---------------------------------------------------------------------------
# Каналы (async). Отправка сообщений — в interactive.
# ---------------------------------------------------------------------------

async def is_direct_channel(channel_id: str) -> bool:
    """True, если канал — личка (тип 'D')."""
    try:
        channel = await run_in_thread(driver.channels.get_channel, channel_id)
        return channel.get("type") == "D"
    except Exception as e:
        log.warning("Не удалось определить тип канала %s: %s", channel_id, logutil.brief(e))
        return False
