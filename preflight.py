"""
Проверка конфигурации при старте: печатает понятный отчёт по ВСЕМ переменным
(✓ ок / ⚠ предупреждение / ✗ критично).

`log_report()` возвращает число критичных проблем (✗). main НЕ стартует, если оно > 0 —
так «какая-то переменная не задана/неверна» → бот не поднимется, а в логах видно почему.
"""

import os
import string
from urllib.parse import urlparse

import texts
from config import (
    URL, BOT_USERNAME, MM_SCHEME, MM_PORT, MM_SITE_URL, MM_REQUEST_TIMEOUT_SEC, LOG_TRACEBACKS,
    BOT_PUBLIC_URL, BOT_HOST_PORT, BUTTON_SECRET, BUTTON_PORT,
    DB_PATH, IMAGES_DIR,
    DISPLAY_TZ_NAME, DISPLAY_TZ_ERROR,
    SCHEDULER_TICK_SEC, COUNTER_REFRESH_SEC, REMINDER_BEFORE_MIN,
    TITLE_MAX_LEN, PRIZE_MAX_LEN, MAX_WINNERS, MIN_DURATION_MIN, MAX_DURATION_DAYS,
    MAX_START_AHEAD_DAYS, MAX_OPEN_CONTESTS, WINNERS_PREVIEW_LIMIT,
    IMAGE_JPEG_QUALITY, CONTEST_RETENTION_DAYS,
    DRAFT_TTL_HOURS, MY_CONTESTS_LIMIT,
    log,
)

_OK, _WARN, _CRIT = "✓", "⚠", "✗"

# Предел длины поста в Mattermost (MaxPostSize по умолчанию).
_MM_MAX_POST_SIZE = 16383
_MM_OLD_MAX_POST_SIZE = 4000   # MaxPostSize серверов до 5.0
_MIN_SECRET_LEN = 16


# Подстановки, которые код передаёт в шаблоны texts.py (сверено с вызовами .format).
# texts.py правят руками: лишняя {подстановка} или одиночная скобка сломали бы
# сообщение только в момент отправки — preflight ловит это при старте.
_TEXT_FIELDS = {
    "ANNOUNCE": {"count", "end", "footer", "prize", "start", "winners_count"}, "ANNOUNCE_HEADING": {"title"},
    "CANCEL_CONFIRM": {"title"}, "CANCEL_DONE": {"title"}, "CANCEL_KEPT": {"title"},
    "CANCEL_TOO_LATE_STATUS": {"status"},
    "CHANNEL_ARCHIVED": {"channel"}, "CHANNEL_BOT_NOT_MEMBER": {"channel"},
    "ANNOUNCE_GONE": {"channel", "title"}, "CHANNEL_NOT_ADMIN": {"channel"}, "CHANNEL_OK": {"channel"},
    "CREATED": {"channel", "date", "time"}, "CREATED_IMMEDIATE": {"channel"},
    "DELETE_CONFIRM": {"channel", "title"}, "DELETE_DONE": {"channel", "title"},
    "DELETE_POST_FAILED": {"channel", "title"},
    "DELETE_TOO_LATE": {"status", "title"},
    "DATE_FORMAT": {"example"}, "DATE_TOO_FAR": {"days", "max_date"}, "DRAFT_EXISTS": {"n"},
    "END_BEFORE_START": {"min", "start"}, "END_PASSED_ON_CONFIRM": {"end", "min"},
    "END_TOO_FAR": {"days", "max_date"}, "END_TOO_SOON": {"min"},
    "FAILED": {"end", "title"}, "FINISHED_TO_CREATOR": {"count", "k", "title"},
    "FINISHED_WINNERS": {"winners"}, "FINISHED_WINNERS_MORE": {"n"},
    "JOIN_ALREADY": {"title"}, "JOIN_CLOSED": {"title"}, "JOIN_NOT_MEMBER": {"title"},
    "JOIN_OK": {"end_date", "end_time", "permalink", "title"}, "JOIN_RETRY": {"title"},
    "MY_CARD": {"channel", "channel_id", "count", "end", "icon", "start", "status", "title", "winners_count"},
    "PREVIEW_HEADER": {"channel"}, "RESULTS_FILE_NOT_ATTACHED": {"channel"}, "RESULTS_NOT_POSTED": {"channel"},
    "RESULTS_NOT_POSTED_NO_FILE": {"channel"},
    "MY_CARD_WINNERS": {"winners"}, "MY_HEADER": {"n"},
    "PRIZE_INVALID": {"max"}, "PUBLISHED": {"channel", "end", "permalink", "title"},
    "PUBLISH_BLOCKED": {"channel", "end", "title"}, "REMINDER": {"channel", "date", "time", "title", "when"},
    "REMINDER_WHEN_MIN": {"n"}, "RESULTS_FILE": {"count", "k"}, "RESULTS_FILE_FAILED": {"count", "k"},
    "RESULTS_HEADER": {"title"}, "RESULTS_MANY": {"count", "winners"}, "RESULTS_ONE": {"count", "winner"},
    "IMAGE_EXPECTED": {"skip"}, "START_PASSED_ON_CONFIRM": {"start"}, "STEP_END": {"example"},
    "STEP_IMAGE": {"skip"}, "STEP_START_DATE": {"example"},
    "STEP_WINNERS": {"max_winners"}, "TITLE_INVALID": {"max"}, "TOO_MANY_OPEN_CONTESTS": {"n"},
    "WINNERS_INVALID": {"max"},
}
# Тексты без подстановок, которые использует код (WIZARD_INTRO выводится как есть).
_PLAIN_TEXTS = (
    "ANNOUNCE_FOOTER_ACTIVE", "ANNOUNCE_FOOTER_CLOSED", "ANNOUNCE_START_IMMEDIATE",
    "BTN_BACK_TO_PREVIEW", "BTN_CANCEL", "BTN_CANCEL_NO", "BTN_CANCEL_YES",
    "BTN_CONFIRM", "BTN_CONTEST_CANCEL", "BTN_CONTEST_DELETE", "BTN_CREATE", "BTN_DELETE_YES", "BTN_DRAFT_CONTINUE", "BTN_DRAFT_RESTART",
    "BTN_EDIT", "BTN_JOIN", "BTN_MY_CONTESTS", "BTN_NO_IMAGE", "BTN_RETRY_CHANNEL", "BTN_SKIP_IMAGE",
    "BTN_START_DATE", "BTN_START_NOW", "CANCEL_TOO_LATE", "CHANNEL_BAD_FORMAT", "CHANNEL_CHECK_FAILED",
    "CHANNEL_NOT_FOUND", "CHANNEL_WRONG_TYPE", "CREATED_REMINDER_LINE", "CREATE_CANCELLED", "DATE_PAST", "EDIT_MENU", "FINISHED_CSV_NOTE",
    "FINISHED_NO_PARTICIPANTS", "GENERIC_ERROR", "IMAGE_BROKEN", "IMAGE_DOWNLOAD_FAILED",
    "IMAGE_FIRST_TAKEN", "JOIN_GONE", "MY_EMPTY",
    "MY_HEADER_ALL", "NOT_YOURS", "PREVIEW_IMAGE_UNAVAILABLE", "PREVIEW_JOIN_NOTE",
    "PREVIEW_USE_BUTTONS", "REMINDER_NO_ACCESS", "REMINDER_WHEN_HOUR", "RESULTS_EMPTY",
    "RESULTS_FOOTER", "STALE_ACTION", "STALE_RESUME",
    "START_IMMEDIATE_CHOSEN", "STEP_CHANNEL", "STEP_START", "STEP_PRIZE", "STEP_TITLE", "TEXT_EXPECTED",
    "WELCOME", "WIZARD_INTRO",
)
_STATUSES = ("scheduled", "publishing", "active", "drawing", "finished", "cancelled", "failed", "deleted")
_EDIT_FIELDS = ("title", "prize", "channel", "start", "end", "winners", "image")


def _text_problems() -> list[str]:
    """Проблемы в texts.py, из-за которых сообщение упало бы при отправке."""
    problems = []
    for name in (*_TEXT_FIELDS, *_PLAIN_TEXTS):
        value = getattr(texts, name, None)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{name}: текст отсутствует или пустой")
            continue
        if name == "WIZARD_INTRO":
            continue
        allowed = _TEXT_FIELDS.get(name, set())
        try:
            fields = {f for _, f, _, _ in string.Formatter().parse(value) if f is not None}
        except ValueError as e:
            problems.append(f"{name}: {e} — фигурную скобку как символ пишите удвоенной: {{{{ и }}}}")
            continue
        unknown = fields - allowed
        if unknown:
            hint = ", ".join("{%s}" % f for f in sorted(allowed)) or "подстановок нет"
            problems.append(f"{name}: неизвестная подстановка {', '.join('{%s}' % f for f in sorted(unknown))}"
                            f" (доступно: {hint})")
            continue
        try:
            value.format(**{f: "X" for f in allowed})
        except (ValueError, KeyError, IndexError) as e:
            problems.append(f"{name}: шаблон не форматируется — {e}")
    labels = getattr(texts, "STATUS_LABELS", None)
    if not isinstance(labels, dict) or any(
            not isinstance(labels.get(st), (tuple, list)) or len(labels[st]) != 2 for st in _STATUSES):
        problems.append("STATUS_LABELS: нужен (значок, подпись) для каждого статуса: " + ", ".join(_STATUSES))
    fields = getattr(texts, "BTN_EDIT_FIELDS", None)
    if not isinstance(fields, dict) or any(not fields.get(f) for f in _EDIT_FIELDS):
        problems.append("BTN_EDIT_FIELDS: нужна подпись для каждого поля: " + ", ".join(_EDIT_FIELDS))
    return problems


def _public_port_problem(public_url: str, host_port: str) -> str | None:
    """Сверка BOT_PUBLIC_URL с BOT_HOST_PORT — портом, на котором docker-compose
    публикует контейнер. Бот сам принимает только обычный HTTP:
    - http://…:порт — порт должен совпадать с BOT_HOST_PORT, иначе Mattermost стучится
      туда, где никого нет («Action integration error», в логе бота пусто);
    - https:// прямо на порт бота — Mattermost заговорит с ним по TLS, и каждое
      нажатие даст «Action integration error» (в логе бота "UNKNOWN / HTTP/1.0" 400).
      https:// на другой порт — значит, перед ботом стоит TLS-прокси (nginx): ок.
    Без явного порта в http-адресе (бот за прокси на 80) не сверяем."""
    try:
        parsed = urlparse(public_url)
        url_port = parsed.port
    except ValueError:
        return f"BOT_PUBLIC_URL: неверный порт в адресе {public_url}"
    if not host_port:
        return None
    if not host_port.isdigit():
        return f"BOT_HOST_PORT={host_port!r} — нужен номер порта"
    if parsed.scheme == "https":
        if (url_port or 443) == int(host_port):
            return (f"BOT_PUBLIC_URL начинается с https://, но ведёт прямо на порт бота ({host_port}), а бот "
                    "принимает только обычный HTTP: каждое нажатие даст «Action integration error» (в логе бота — "
                    f"\"UNKNOWN / HTTP/1.0\" 400). Пишите http://…:{host_port} (или поставьте перед ботом nginx с HTTPS)")
        return None
    if url_port is not None and url_port != int(host_port):
        return (f"BOT_PUBLIC_URL ведёт на порт {url_port}, а контейнер опубликован на BOT_HOST_PORT={host_port}: "
                "Mattermost будет стучаться не туда («Action integration error»). Сделайте порты одинаковыми в .env")
    return None


def _dir_writable(path: str) -> str | None:
    """None, если в каталог можно писать (создаёт его при необходимости), иначе текст ошибки."""
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as e:
        return str(e)
    if not os.access(path, os.W_OK):
        return "нет прав на запись"
    return None


def _check_range(c, name: str, value: int, lo: int, hi: int | None = None):
    if value < lo or (hi is not None and value > hi):
        bounds = f"{lo}..{hi}" if hi is not None else f"≥ {lo}"
        c.append((_CRIT, f"{name}={value} вне допустимого диапазона ({bounds})"))


def _collect() -> list[tuple[str, str]]:
    c: list[tuple[str, str]] = []

    # --- Mattermost ---
    c.append((_OK, f"Mattermost URL: {URL}"))
    c.append((_OK, "BOT_TOKEN: задан"))  # наличие уже проверено в config при импорте
    c.append((_OK, f"BOT_USERNAME: {BOT_USERNAME}"))
    c.append((_OK if MM_SCHEME in ("http", "https") else _CRIT,
              f"MM_SCHEME: {MM_SCHEME or 'НЕ ЗАДАН'} (ожидается http/https)"))
    c.append((_OK if 1 <= MM_PORT <= 65535 else _CRIT, f"MM_PORT: {MM_PORT}"))
    if MM_SITE_URL.startswith(("http://", "https://")):
        c.append((_OK, f"MM_SITE_URL (ссылки на посты и каналы): {MM_SITE_URL}"))
    else:
        c.append((_CRIT, f"MM_SITE_URL без схемы (нужно https://…): {MM_SITE_URL}"))
    _check_range(c, "MM_REQUEST_TIMEOUT_SEC", MM_REQUEST_TIMEOUT_SEC, 5, 300)
    if LOG_TRACEBACKS:
        c.append((_WARN, "LOG_TRACEBACKS=true — в логах будут полные трейсбеки (для отладки)"))

    # --- Кнопки ---
    if not BOT_PUBLIC_URL:
        c.append((_CRIT, "BOT_PUBLIC_URL не задан — интерактивные кнопки работать НЕ будут"))
    elif not BOT_PUBLIC_URL.startswith(("http://", "https://")):
        c.append((_CRIT, f"BOT_PUBLIC_URL без схемы (нужно http://…): {BOT_PUBLIC_URL}"))
    else:
        c.append((_OK, f"BOT_PUBLIC_URL: {BOT_PUBLIC_URL} (нажатия кнопок → {BOT_PUBLIC_URL}/button)"))
        problem = _public_port_problem(BOT_PUBLIC_URL, BOT_HOST_PORT)
        if problem:
            c.append((_CRIT, problem))
    if not BUTTON_SECRET:
        c.append((_CRIT, "BUTTON_SECRET пуст — без него кнопки можно подделать (задайте длинную "
                         "случайную строку)"))
    elif len(BUTTON_SECRET) < _MIN_SECRET_LEN:
        # Короткий ключ подбирается перебором через порт бота: каждая попытка — один
        # запрос /button с подписью, посчитанной на своём ключе.
        c.append((_CRIT, f"BUTTON_SECRET короче {_MIN_SECRET_LEN} символов — его можно подобрать "
                         "перебором (сгенерируйте: openssl rand -hex 32)"))
    else:
        c.append((_OK, "BUTTON_SECRET: задан"))
    _check_range(c, "BUTTON_PORT", BUTTON_PORT, 1, 65535)

    # --- Хранилище ---
    db_dir = os.path.dirname(os.path.abspath(DB_PATH))
    err = _dir_writable(db_dir)
    c.append((_CRIT, f"Каталог БД {db_dir}: {err}") if err else (_OK, f"БД: {DB_PATH}"))
    err = _dir_writable(IMAGES_DIR)
    c.append((_CRIT, f"Каталог картинок {IMAGES_DIR}: {err}") if err
             else (_OK, f"Картинки: {IMAGES_DIR}"))

    # --- Время ---
    if DISPLAY_TZ_ERROR:
        c.append((_CRIT, f"DISPLAY_TZ: {DISPLAY_TZ_ERROR}"))
    else:
        c.append((_OK, f"Часовой пояс пользователей: {DISPLAY_TZ_NAME} (в БД — UTC)"))
        if DISPLAY_TZ_NAME != "Europe/Moscow":
            c.append((_WARN, "Тексты бота говорят «по Москве» / «(МСК)» — при другом поясе "
                             "поправьте texts.py"))

    # --- Планировщик ---
    _check_range(c, "SCHEDULER_TICK_SEC", SCHEDULER_TICK_SEC, 1, 300)
    _check_range(c, "COUNTER_REFRESH_SEC", COUNTER_REFRESH_SEC, 1, 300)
    _check_range(c, "REMINDER_BEFORE_MIN", REMINDER_BEFORE_MIN, 1)
    if REMINDER_BEFORE_MIN != 60:
        c.append((_WARN, f"REMINDER_BEFORE_MIN={REMINDER_BEFORE_MIN}, а тексты говорят «за 1 час» — "
                         "поправьте texts.py"))

    # --- Лимиты конкурса ---
    _check_range(c, "TITLE_MAX_LEN", TITLE_MAX_LEN, 1, 1000)
    _check_range(c, "PRIZE_MAX_LEN", PRIZE_MAX_LEN, 1, 5000)
    _check_range(c, "MAX_WINNERS", MAX_WINNERS, 1)
    _check_range(c, "MIN_DURATION_MIN", MIN_DURATION_MIN, 1)
    _check_range(c, "MAX_DURATION_DAYS", MAX_DURATION_DAYS, 1)
    _check_range(c, "MAX_START_AHEAD_DAYS", MAX_START_AHEAD_DAYS, 1)
    _check_range(c, "MAX_OPEN_CONTESTS", MAX_OPEN_CONTESTS, 0, 1000)
    if MAX_OPEN_CONTESTS == 0:
        c.append((_WARN, "MAX_OPEN_CONTESTS=0 — число незавершённых конкурсов у организатора не ограничено"))
    if MIN_DURATION_MIN >= MAX_DURATION_DAYS * 24 * 60:
        c.append((_CRIT, "MIN_DURATION_MIN не меньше MAX_DURATION_DAYS — конкурс создать невозможно"))
    # Самый длинный пост бота — анонс: название + описание + ~300 символов строк.
    announce_max = TITLE_MAX_LEN + PRIZE_MAX_LEN + 300
    if announce_max > _MM_MAX_POST_SIZE:
        c.append((_CRIT, f"TITLE_MAX_LEN + PRIZE_MAX_LEN: анонс до {announce_max} символов не влезет "
                         f"в пост Mattermost ({_MM_MAX_POST_SIZE})"))
    elif announce_max > _MM_OLD_MAX_POST_SIZE:
        c.append((_WARN, f"Анонс может быть до {announce_max} символов: на серверах со старым лимитом "
                         f"поста ({_MM_OLD_MAX_POST_SIZE}) длинное описание не опубликуется"))
    # Упоминания в посте итогов: 100 × ник до 64 символов ≈ 7 000 символов.
    _check_range(c, "WINNERS_PREVIEW_LIMIT", WINNERS_PREVIEW_LIMIT, 1, 100)
    c.append((_OK, f"Лимиты: победителей 1..{MAX_WINNERS}; длительность {MIN_DURATION_MIN} мин.."
                   f"{MAX_DURATION_DAYS} дн.; старт не дальше {MAX_START_AHEAD_DAYS} дн.; "
                   f"в итогах перечисляются до {WINNERS_PREVIEW_LIMIT} победителей, больше — файлом"))

    # --- Картинка ---
    _check_range(c, "IMAGE_JPEG_QUALITY", IMAGE_JPEG_QUALITY, 1, 100)

    # --- Прочее ---
    _check_range(c, "DRAFT_TTL_HOURS", DRAFT_TTL_HOURS, 1)
    _check_range(c, "CONTEST_RETENTION_DAYS", CONTEST_RETENTION_DAYS, 1, 3650)
    _check_range(c, "MY_CONTESTS_LIMIT", MY_CONTESTS_LIMIT, 1, 50)

    # --- Тексты ---
    problems = _text_problems()
    for p in problems:
        c.append((_CRIT, f"texts.py — {p}"))
    if not problems:
        c.append((_OK, f"Тексты (texts.py): {len(_TEXT_FIELDS) + len(_PLAIN_TEXTS)} шт., подстановки в порядке"))

    return c


def log_report() -> int:
    """Печатает отчёт; возвращает число критичных проблем (✗)."""
    checks = _collect()
    log.info("══════════════ Проверка конфигурации (бот розыгрышей) ══════════════")
    for sym, msg in checks:
        line = "  %s %s" % (sym, msg)
        if sym == _CRIT:
            log.error(line)
        elif sym == _WARN:
            log.warning(line)
        else:
            log.info(line)
    n_crit = sum(1 for s, _ in checks if s == _CRIT)
    n_warn = sum(1 for s, _ in checks if s == _WARN)
    if n_crit:
        log.error("Итог: %d критично (✗), %d предупреждений (⚠).", n_crit, n_warn)
    elif n_warn:
        log.warning("Итог: %d предупреждений (⚠). Критичных проблем нет.", n_warn)
    else:
        log.info("Итог: конфигурация в порядке ✓")
    log.info("════════════════════════════════════════════════════════════════════")
    return n_crit
