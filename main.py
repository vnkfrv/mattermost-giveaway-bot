"""
Точка входа бота розыгрышей.

Порядок старта: preflight (при ✗ не стартуем) → login в Mattermost → БД (схема и
миграции) → HTTP-сервер (/health, /button) → websocket (личные сообщения) +
планировщик (напоминания, публикация анонсов, итоги) + счётчики участников.
Остановка — по SIGTERM/SIGINT: гасим websocket, фоновые задачи, HTTP и БД.

Обработка личного сообщения идёт ОТДЕЛЬНОЙ задачей: драйвер вызывает обработчик
событий внутри asyncio.wait_for с таймаутом и каждые 30 с отменяет его вместе со
всем, что он делает. Порядок сообщений одного пользователя сохраняет его замок в
мастере (asyncio.Lock отдаёт доступ в порядке очереди).
"""

import asyncio
import errno
import json
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor

import common
import contests
import db
import giveaway
import logutil
import preflight
import scheduler
import wizard
from common import driver, run_in_thread, validate_connection, is_direct_channel
from config import BOT_USERNAME, DB_PATH, log

from mattermostdriver.websocket import Websocket

# Потоки для синхронных вызовов mattermostdriver: по умолчанию их CPU+4, и при
# всплеске нажатий «Я участвую!» запросы встают в очередь.
_EXECUTOR_THREADS = 32

# Задачи обработки личных сообщений (держим ссылки, иначе их может собрать GC).
_dm_tasks: set[asyncio.Task] = set()
# Открытый файл блокировки «один экземпляр на БД» (держим до конца процесса).
_instance_lock = None


def _lock_single_instance(db_path: str) -> bool:
    """Не даёт запустить второй экземпляр бота на той же БД (второй `docker compose
    up` под другим именем проекта, ручной `python main.py` рядом с контейнером):
    два бота опубликовали бы анонсы и итоги дважды. False — БД уже занята."""
    global _instance_lock
    path = os.path.abspath(db_path) + ".lock"
    try:
        import fcntl
        os.makedirs(os.path.dirname(path), exist_ok=True)
        f = open(path, "a+")
    except (ImportError, OSError) as e:
        log.warning("Блокировка от второго экземпляра недоступна (%s) — продолжаю без неё", logutil.brief(e))
        return True
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        f.close()
        if e.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
            return False
        # Файловая система не умеет блокировки (бывает у сетевых/виртуальных томов).
        log.warning("Блокировка от второго экземпляра недоступна (%s) — продолжаю без неё", logutil.brief(e))
        return True
    _instance_lock = f
    return True


# ---------------------------------------------------------------------------
# Приём событий websocket
# ---------------------------------------------------------------------------

def _is_foreign_or_service(post: dict, sender: str) -> bool:
    """True для постов, на которые бот не отвечает: свои, других ботов и
    вебхуков, системные (вход в канал, смена заголовка и т.п.)."""
    if post.get("user_id") == common.BOT_ID or sender in (BOT_USERNAME, f"@{BOT_USERNAME}"):
        return True
    if post.get("type"):
        return True
    props = post.get("props") or {}
    return str(props.get("from_bot", "")).lower() == "true" or bool(props.get("from_webhook"))


async def _on_ws_event(raw):
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if data.get("event") != "posted":
            return
        meta = data.get("data") or {}
        raw_post = meta.get("post")
        if not raw_post:
            return
        post = json.loads(raw_post)
        sender = (meta.get("sender_name") or "").lower()
        if _is_foreign_or_service(post, sender):
            return

        message = post.get("message") or ""
        channel_id = post.get("channel_id")
        user_id = post.get("user_id")
        has_files = bool(post.get("file_ids"))
        if not user_id or not channel_id or (not message.strip() and not has_files):
            return
        # Реагируем только на личку. Тип канала приходит в событии (без лишнего REST).
        channel_type = meta.get("channel_type")
        if channel_type and channel_type != "D":
            return
        task = asyncio.create_task(_handle_dm(post, user_id, sender.lstrip("@"), message, channel_id,
                                              check_type=not channel_type))
        _dm_tasks.add(task)
        task.add_done_callback(_dm_tasks.discard)
    except Exception as e:
        log.error("Ошибка разбора события websocket: %s", logutil.brief(e))


async def _handle_dm(post, user_id, username, message, channel_id, check_type: bool):
    try:
        if check_type and not await is_direct_channel(channel_id):
            return
        # Текст сообщения в лог не пишем — только факт и размер.
        log.info("[%s] сообщение в ЛС (%d симв.)%s", username, len(message),
                 " [+файл]" if post.get("file_ids") else "")
        await wizard.handle_dm(post, user_id, username, message, channel_id)
    except Exception as e:
        log.error("Ошибка обработки ЛС от %s: %s", user_id, logutil.brief(e),
                  exc_info=logutil.tracebacks_enabled())


# ---------------------------------------------------------------------------
# Жизненный цикл
# ---------------------------------------------------------------------------

async def _cancel_task(task):
    if task is None:
        return
    task.cancel()
    try:
        await task
    except (asyncio.CancelledError, Exception):
        pass


# Сколько при остановке ждём начатую обработку ЛС и публикации (Docker даёт 20 с).
_DRAIN_SEC = 5


async def _drain(tasks: set, timeout: float):
    """Дождаться задач (не дольше timeout), оставшиеся отменить."""
    if not tasks:
        return
    log.info("Остановка: жду завершения начатых задач (%d, до %d с)", len(tasks), timeout)
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        await _cancel_task(task)
    if pending:
        log.warning("Остановка: %d задач не успели завершиться и отменены", len(pending))


async def run_bot():
    wizard.register_actions()
    giveaway.register_actions()
    contests.register_actions()

    from http_server import start_http_server
    http_runner = await start_http_server()

    driver.websocket = Websocket(driver.options, driver.client.token)

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    # ssl_patch держит вечный авто-реконнект: обрыв связи не завершает ws_task.
    ws_task = asyncio.create_task(driver.websocket.connect(_on_ws_event))
    stop_task = asyncio.create_task(stop_event.wait())
    # Планировщик и счётчики ходят только в REST и БД — websocket им не нужен.
    background = [asyncio.create_task(scheduler.run()), asyncio.create_task(scheduler.run_counters())]

    log.info("Бот розыгрышей запущен.")
    try:
        await asyncio.wait({ws_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if ws_task.done() and not ws_task.cancelled():
            exc = ws_task.exception()
            if exc is not None:
                log.error("Websocket завершился с ошибкой: %s", exc)
    finally:
        try:
            disconnect = getattr(driver.websocket, "disconnect", None)
            if callable(disconnect):
                disconnect()
        except Exception as e:
            log.warning("Ошибка при отключении websocket: %s", e)
        await _cancel_task(ws_task)
        await _cancel_task(stop_task)
        for task in background:
            await _cancel_task(task)
        # Начатую обработку ЛС и немедленную публикацию даём довести до конца (иначе
        # она упала бы на уже закрытой БД); не успели за _DRAIN_SEC — отменяем.
        await _drain(set(_dm_tasks) | set(wizard._background), _DRAIN_SEC)
        try:
            # Ждёт и начатые нажатия кнопок (они тоже пишут в БД, закрываемую после).
            await http_runner.cleanup()
        except Exception as e:
            log.warning("Ошибка при остановке HTTP-сервера: %s", logutil.brief(e))
        log.info("Бот розыгрышей остановлен.")


async def main() -> int:
    """Код выхода процесса: 0 — штатная остановка, 1 — не удалось стартовать."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=_EXECUTOR_THREADS, thread_name_prefix="mm"))
    loop.set_exception_handler(logutil.asyncio_exception_handler(log))

    # 1) Проверка конфигурации: при критичных проблемах (✗) НЕ стартуем.
    if preflight.log_report() > 0:
        log.critical("Запуск прерван: исправьте отмеченные (✗) переменные в .env.")
        return 1

    # 2) Login в Mattermost.
    try:
        await run_in_thread(driver.login)
    except Exception as e:
        common.explain_connection_error(e)
        return 1
    me = validate_connection()  # при неудаче сама пишет причину и завершает процесс (код 1)
    common.set_bot_id(me["id"])

    # 3) БД (схема и миграции); сводка по конкурсам.
    if not _lock_single_instance(DB_PATH):
        log.critical("БД %s уже использует другой запущенный экземпляр бота — второй не стартует. "
                     "Остановите лишний (docker ps / ps aux | grep main.py).", DB_PATH)
        return 1
    try:
        await db.connect()
    except Exception as e:
        log.critical("Не удалось открыть БД %s: %s", DB_PATH, logutil.brief(e))
        await db.close()
        return 1
    try:
        summary = await db.contests_summary()
        log.info("Конкурсы в БД: %s", ", ".join(f"{k}={v}" for k, v in summary.items()) or "нет")
    except Exception as e:
        log.warning("Не удалось посчитать конкурсы: %s", logutil.brief(e))

    # 4) Работа бота (до сигнала остановки).
    try:
        await run_bot()
    except OSError as e:
        # Порт занят и т.п. — причина уже в логе (http_server), трейсбек не нужен.
        log.critical("Бот не запустился: %s", logutil.brief(e))
        return 1
    finally:
        await db.close()
    return 0


if __name__ == "__main__":
    exit_code = 0
    try:
        exit_code = asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as e:  # noqa: BLE001 — не даём процессу упасть «сырым» трейбеком
        log.critical("Необработанная ошибка — процесс завершается: %s", logutil.brief(e),
                     exc_info=logutil.tracebacks_enabled())
        exit_code = 1
    sys.exit(exit_code)
