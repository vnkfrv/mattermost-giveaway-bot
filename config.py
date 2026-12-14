"""
Конфигурация бота розыгрышей: логирование, чтение .env, подключение к Mattermost,
хранилище, часовой пояс и лимиты конкурса (§14 TZ.md).

Валидация в два слоя:
  1) здесь при импорте — жёстко обязательные для старта процесса (URL/BOT_TOKEN/
     BOT_USERNAME): без них клиент MM не создать, сразу выходим;
  2) `preflight.log_report()` при старте main — полная проверка ВСЕХ переменных с
     понятным отчётом (✓/⚠/✗); при ошибках (✗) бот не стартует.

Время: в БД и во всех сравнениях — UTC (стенд работает в UTC). Пользователь вводит
и видит время в DISPLAY_TZ (по умолчанию Europe/Moscow) — см. timeutil.py.
"""

import logging
import os
import sys
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import logutil

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("giveaway-bot")

# ---------------------------------------------------------------------------
# Жёстко обязательные переменные (без них не создать MM-клиент) — проверяем сразу
# ---------------------------------------------------------------------------

_REQUIRED_ENV_VARS = ["URL", "BOT_TOKEN", "BOT_USERNAME"]

_missing = [v for v in _REQUIRED_ENV_VARS if not (os.getenv(v) or "").strip()]
if _missing:
    for _v in _missing:
        log.critical("Отсутствует обязательная переменная окружения: %s", _v)
    log.critical("Проверьте .env — обязательны: %s", ", ".join(_REQUIRED_ENV_VARS))
    sys.exit(1)


def _env_str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name, str(default))
    try:
        return int(raw)
    except ValueError:
        log.error("Некорректное значение %s=%r — использую %s", name, raw, default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name, "true" if default else "false").lower()
    if raw in ("1", "true", "yes", "on", "да"):
        return True
    if raw in ("0", "false", "no", "off", "нет", ""):
        return False
    log.error("Некорректное значение %s=%r (ожидается true/false) — использую %s",
              name, raw, default)
    return default


# ---------------------------------------------------------------------------
# Логи: ошибки одной строкой; полные трейсбеки — только по LOG_TRACEBACKS=true
# ---------------------------------------------------------------------------

LOG_TRACEBACKS = _env_bool("LOG_TRACEBACKS", False)
logutil.install(LOG_TRACEBACKS)

# ---------------------------------------------------------------------------
# Mattermost
# ---------------------------------------------------------------------------

URL = _env_str("URL")
BOT_TOKEN = _env_str("BOT_TOKEN")
# username в MM всегда в нижнем регистре — сравниваем строчные.
BOT_USERNAME = _env_str("BOT_USERNAME").lstrip("@").lower()
MM_SCHEME = _env_str("MM_SCHEME", "https").lower()
MM_PORT = _env_int("MM_PORT", 443)
# Таймаут одного REST-запроса к MM, с. Без него зависший запрос навсегда занял бы
# поток из пула, и бот со временем перестал бы отвечать.
MM_REQUEST_TIMEOUT_SEC = _env_int("MM_REQUEST_TIMEOUT_SEC", 30)


def _default_site_url() -> str:
    default_port = {"https": 443, "http": 80}.get(MM_SCHEME)
    port = "" if MM_PORT == default_port else f":{MM_PORT}"
    return f"{MM_SCHEME}://{URL}{port}"


# Адрес MM для ссылок на посты ({MM_SITE_URL}/{team}/pl/{post_id}) и каналы
# ({MM_SITE_URL}/{team}/channels/{имя}). Должен совпадать с адресом Tag у пользователей
# (прод: https://mattermost.example.com): иначе приложение откроет ссылку во внешнем браузере.
MM_SITE_URL = (_env_str("MM_SITE_URL") or _default_site_url()).rstrip("/")

# ---------------------------------------------------------------------------
# HTTP-сервер (health-check + кнопки)
# ---------------------------------------------------------------------------

BUTTON_PORT = _env_int("BUTTON_PORT", 8081)
# Адрес бота, доступный С СЕРВЕРА MM (со схемой и портом, без /button).
BOT_PUBLIC_URL = _env_str("BOT_PUBLIC_URL").rstrip("/")
# Ключ HMAC-подписи контекста кнопок (dispatch.sign/verify). Обязателен.
BUTTON_SECRET = _env_str("BUTTON_SECRET")
# Внешний порт на хосте (docker-compose публикует его на BUTTON_PORT контейнера).
# Сам бот его не слушает — preflight сверяет его с портом в BOT_PUBLIC_URL.
BOT_HOST_PORT = _env_str("BOT_HOST_PORT")

# ---------------------------------------------------------------------------
# Хранилище: SQLite + папка картинок
# ---------------------------------------------------------------------------

DB_PATH = _env_str("DB_PATH", "./data/giveaway.db")
IMAGES_DIR = _env_str("IMAGES_DIR", "./data/images")
DRAFT_IMAGES_DIR = os.path.join(IMAGES_DIR, "drafts")

# ---------------------------------------------------------------------------
# Часовой пояс
# ---------------------------------------------------------------------------

UTC = timezone.utc
DISPLAY_TZ_NAME = _env_str("DISPLAY_TZ", "Europe/Moscow")
DISPLAY_TZ_ERROR: str | None = None  # текст ошибки для preflight (✗), если пояс не найден
try:
    DISPLAY_TZ = ZoneInfo(DISPLAY_TZ_NAME)
except Exception as _e:  # noqa: BLE001 — ZoneInfoNotFoundError / ValueError на кривое имя
    if DISPLAY_TZ_NAME == "Europe/Moscow":
        # Нет базы часовых поясов в образе — Москва без перехода на летнее время,
        # фиксированное смещение UTC+3 даёт тот же результат.
        DISPLAY_TZ = timezone(timedelta(hours=3), "MSK")
        log.warning("База часовых поясов недоступна — использую фиксированный UTC+3 для Москвы")
    else:
        DISPLAY_TZ = UTC
        DISPLAY_TZ_ERROR = f"часовой пояс {DISPLAY_TZ_NAME!r} не найден: {_e}"

# ---------------------------------------------------------------------------
# Планировщик и уведомления
# ---------------------------------------------------------------------------

SCHEDULER_TICK_SEC = _env_int("SCHEDULER_TICK_SEC", 10)
COUNTER_REFRESH_SEC = _env_int("COUNTER_REFRESH_SEC", 5)
REMINDER_BEFORE_MIN = _env_int("REMINDER_BEFORE_MIN", 60)

# ---------------------------------------------------------------------------
# Лимиты конкурса (решения заказчика — §20 TZ.md)
# ---------------------------------------------------------------------------

TITLE_MAX_LEN = _env_int("TITLE_MAX_LEN", 100)
# Описание розыгрыша (шаг 3; в БД — колонка prize, исторически «приз»).
PRIZE_MAX_LEN = _env_int("PRIZE_MAX_LEN", 1000)
MAX_WINNERS = _env_int("MAX_WINNERS", 10000)
MIN_DURATION_MIN = _env_int("MIN_DURATION_MIN", 5)
MAX_DURATION_DAYS = _env_int("MAX_DURATION_DAYS", 90)
MAX_START_AHEAD_DAYS = _env_int("MAX_START_AHEAD_DAYS", 7)
# Сколько незавершённых (запланированных и идущих) конкурсов может быть у одного
# организатора одновременно; 0 — без ограничения. Защита от засыпания каналов
# анонсами и планировщика — тысячами конкурсов.
MAX_OPEN_CONTESTS = _env_int("MAX_OPEN_CONTESTS", 20)

# Сколько победителей перечислять в сообщениях: в посте итогов (если победителей
# больше — к посту прикладывается файл со списком, упоминаний нет), в карточке
# «Мои конкурсы» и в ЛС организатору (дальше — «… и ещё N»).
WINNERS_PREVIEW_LIMIT = _env_int("WINNERS_PREVIEW_LIMIT", 10)

# ---------------------------------------------------------------------------
# Картинка анонса
# ---------------------------------------------------------------------------

# Ограничения на размер присланного файла нет (изм. 2026-10-28): бот сам ужимает
# картинку до 1920×1080 (для вертикальной — 1080×1920) и не больше 3 МБ.
IMAGE_MAX_LONG_SIDE = 1920
IMAGE_MAX_SHORT_SIDE = 1080
IMAGE_MAX_BYTES = 3 * 1024 * 1024
IMAGE_JPEG_QUALITY = _env_int("IMAGE_JPEG_QUALITY", 88)
ALLOWED_IMAGE_EXT = {"jpg", "jpeg", "png", "webp"}

# ---------------------------------------------------------------------------
# Черновики и «Мои конкурсы»
# ---------------------------------------------------------------------------

DRAFT_TTL_HOURS = _env_int("DRAFT_TTL_HOURS", 24)
# Завершённые, отменённые, удалённые и несостоявшиеся конкурсы удаляются из БД
# (вместе с участниками, победителями и картинкой) через столько дней (изм. 2026-10-28).
CONTEST_RETENTION_DAYS = _env_int("CONTEST_RETENTION_DAYS", 7)
MY_CONTESTS_LIMIT = _env_int("MY_CONTESTS_LIMIT", 10)
