"""
Политика логов: ошибки — одной понятной строкой, без простыней трейсбеков.

- brief(e) — «Тип: сообщение [файл.py:строка функция]»: место берётся из самого
  глубокого кадра НАШЕГО кода (не библиотеки), этого хватает, чтобы найти причину.
- install() вешает на корневой логгер фильтр: любая запись с exc_info (наш
  log.exception, «Error handling request» из aiohttp и т.п.) сворачивается в одну
  строку с brief(). Полные трейсбеки включаются переменной LOG_TRACEBACKS=true.
- warn_throttled() — для повторяющихся сбоев (MM недоступен, а планировщик
  пытается каждые 10 с): одна строка раз в N секунд с числом скрытых повторов.
- silence_mattermostdriver() — драйвер пишет ERROR на каждый ответ 4xx (в том
  числе ожидаемые 404 «не участник канала»); мы логируем такие случаи сами, с
  контекстом.

Модуль не импортирует config (config сам вызывает install при старте).
"""

import logging
import os
import time
import traceback

_PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
_MAX_MESSAGE = 300

_log_tracebacks = False
_throttle: dict[str, list] = {}  # key -> [время последней записи, скрыто повторов]


def _is_plumbing(frame) -> bool:
    """Служебная обёртка (запуск вызова драйвера в потоке) — место ошибки не она."""
    return os.path.basename(frame.filename) == "common.py" and frame.name in ("<lambda>", "run_in_thread")


def brief(e: BaseException | None) -> str:
    """Исключение одной строкой: тип, сообщение (≤300 симв.) и место — два
    последних кадра нашего кода: «[giveaway.py:450 _post_results > interactive.py:76 create_post]»."""
    if e is None:
        return "нет данных об ошибке"
    where = ""
    frames = traceback.extract_tb(e.__traceback__) if e.__traceback__ else []
    ours = [f for f in frames
            if f.filename.startswith(_PROJECT_DIR) and "site-packages" not in f.filename
            and not _is_plumbing(f)]
    if ours:
        where = " [" + " > ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in ours[-2:]) + "]"
    msg = " ".join(str(e).split())
    if len(msg) > _MAX_MESSAGE:
        msg = msg[:_MAX_MESSAGE] + "…"
    return f"{type(e).__name__}: {msg}{where}" if msg else f"{type(e).__name__}{where}"


def tracebacks_enabled() -> bool:
    return _log_tracebacks


class _CondenseTracebacks(logging.Filter):
    """Сворачивает exc_info в одну строку (если трейсбеки не включены явно)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and not _log_tracebacks:
            exc = record.exc_info[1]
            try:
                text = record.getMessage()
            except Exception:  # noqa: BLE001 — кривые аргументы записи не должны ронять лог
                text = str(record.msg)
            record.msg = f"{text} — {brief(exc)}"
            record.args = None
            record.exc_info = None
            record.exc_text = None
        return True


class _DropHealthAccess(logging.Filter):
    """Не пишем в лог каждую проверку /health (Docker делает её раз в 30 с). И
    подсказываем, если на порт бота пришёл не HTTP-запрос: aiohttp пишет его как
    "UNKNOWN / HTTP/1.0" 400 — так выглядит HTTPS (TLS) на HTTP-порту, то есть
    BOT_PUBLIC_URL начинается с https://, а перед ботом нет TLS-прокси."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            text = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        if '"UNKNOWN / HTTP/1.0" 400' in text:
            warn_throttled(logging.getLogger("giveaway-bot"), "access:not_http",
                           "На порт бота пришёл не HTTP-запрос (\"UNKNOWN / HTTP/1.0\" 400) — скорее всего, "
                           "Mattermost стучится по HTTPS. Бот принимает обычный HTTP: BOT_PUBLIC_URL должен "
                           "начинаться с http:// (затем docker compose up -d и новое сообщение боту)")
        return "/health" not in text


def install(log_tracebacks: bool):
    global _log_tracebacks
    _log_tracebacks = log_tracebacks
    condense = _CondenseTracebacks()
    for handler in logging.getLogger().handlers:
        handler.addFilter(condense)
    logging.getLogger("aiohttp.access").addFilter(_DropHealthAccess())
    logging.captureWarnings(True)


def silence_mattermostdriver():
    """Вызывать ПОСЛЕ импорта mattermostdriver: его websocket.py при импорте сам
    ставит своему логгеру INFO."""
    for name in ("mattermostdriver", "mattermostdriver.api", "mattermostdriver.websocket"):
        logging.getLogger(name).setLevel(logging.CRITICAL)


def warn_throttled(logger: logging.Logger, key: str, msg: str, *args, every: int = 300):
    """Предупреждение не чаще раза в every секунд на ключ; скрытые повторы считаем."""
    now = time.monotonic()
    state = _throttle.get(key)
    if state is not None and now - state[0] < every:
        state[1] += 1
        return
    hidden = state[1] if state else 0
    suffix = f" (повторов за последние {every // 60} мин скрыто: {hidden})" if hidden else ""
    logger.warning(msg + suffix, *args)
    _throttle[key] = [now, 0]


def reset_throttle(key: str):
    """Сбой прошёл — следующий сбой с этим ключом снова залогируется сразу."""
    _throttle.pop(key, None)


def asyncio_exception_handler(logger: logging.Logger):
    """Обработчик необработанных ошибок event loop (вместо трейсбека в stderr)."""
    def handler(loop, context):
        exc = context.get("exception")
        message = context.get("message") or "ошибка в event loop"
        if exc is not None:
            logger.error("asyncio: %s — %s", message, brief(exc), exc_info=exc if _log_tracebacks else None)
        else:
            logger.error("asyncio: %s", message)
    return handler
