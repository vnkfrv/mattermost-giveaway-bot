"""
Проверка и нормализация ответов мастера (§4.3, §6 TZ.md).

Чистые функции без обращений к Mattermost и БД: возвращают (значение, None) или
(None, текст ошибки для пользователя). Проверку прав на канал (нужен REST) делает
wizard; здесь — только формат ID.
"""

import re
from datetime import datetime, timedelta

import texts
from config import (
    TITLE_MAX_LEN, PRIZE_MAX_LEN, MAX_WINNERS,
    MIN_DURATION_MIN, MAX_DURATION_DAYS, MAX_START_AHEAD_DAYS,
)
from render import fmt_int
from timeutil import parse_local, fmt, example_start, example_end

CHANNEL_ID_RE = re.compile(r"^[a-z0-9]{26}$")
_MASS_MENTION_RE = re.compile(r"@(all|channel|here)\b", re.IGNORECASE)
# Пробелы, которыми пишут разряды: обычный, неразрывный, узкий неразрывный, тонкий.
_DIGIT_GROUP_SPACES_RE = re.compile(r"[ \u00a0\u202f\u2009]")
# Число победителей длиннее этого — заведомо больше MAX_WINNERS (с запасом на ведущие нули).
_WINNERS_MAX_DIGITS = 12
# Кавычки и обратные апострофы вокруг скопированного ID.
_ID_WRAPPERS = " \t\r\n`'\"«»"


def neutralize_mass_mentions(text: str) -> str:
    """@all/@channel/@here -> «@», символ нулевой ширины, «all»: анонс от бота не разбудит весь канал."""
    return _MASS_MENTION_RE.sub(lambda m: "@\u200b" + m.group(1), text)


def title(text: str):
    """Название — заголовок анонса как ввёл организатор: регистр и знаки препинания
    сохраняются (изм. 2026-10-28). Только одна строка и без лишних пробелов."""
    value = " ".join((text or "").split())
    if not 1 <= len(value) <= TITLE_MAX_LEN:
        return None, texts.TITLE_INVALID.format(max=TITLE_MAX_LEN)
    return neutralize_mass_mentions(value), None


def prize(text: str):
    value = (text or "").strip()
    if not 1 <= len(value) <= PRIZE_MAX_LEN:
        return None, texts.PRIZE_INVALID.format(max=PRIZE_MAX_LEN)
    return neutralize_mass_mentions(value), None


def channel_id(text: str):
    value = (text or "").strip(_ID_WRAPPERS).lower()
    if not CHANNEL_ID_RE.match(value):
        return None, texts.CHANNEL_BAD_FORMAT
    return value, None


def start(text: str, now: datetime):
    dt = parse_local(text)
    if dt is None:
        return None, texts.DATE_FORMAT.format(example=fmt(example_start(now)))
    if dt <= now:
        return None, texts.DATE_PAST
    latest = now + timedelta(days=MAX_START_AHEAD_DAYS)
    if dt > latest:
        return None, texts.DATE_TOO_FAR.format(days=MAX_START_AHEAD_DAYS, max_date=fmt(latest))
    return dt, None


def end_problem(end_dt: datetime, start_at: datetime | None, now: datetime) -> str | None:
    """Ошибка для окончания относительно старта (start_at=None — режим «сразу»:
    отсчёт от текущего момента) или None, если окончание подходит."""
    base = start_at or now
    if end_dt < base + timedelta(minutes=MIN_DURATION_MIN):
        if start_at is None:
            return texts.END_TOO_SOON.format(min=MIN_DURATION_MIN)
        return texts.END_BEFORE_START.format(min=MIN_DURATION_MIN, start=fmt(start_at))
    latest = base + timedelta(days=MAX_DURATION_DAYS)
    if end_dt > latest:
        return texts.END_TOO_FAR.format(days=MAX_DURATION_DAYS, max_date=fmt(latest))
    return None


def end(text: str, start_at: datetime | None, now: datetime):
    dt = parse_local(text)
    if dt is None:
        return None, texts.DATE_FORMAT.format(example=fmt(example_end(start_at or now)))
    err = end_problem(dt, start_at, now)
    if err:
        return None, err
    return dt, None


def winners(text: str):
    value = _DIGIT_GROUP_SPACES_RE.sub("", (text or "").strip())
    error = texts.WINNERS_INVALID.format(max=fmt_int(MAX_WINNERS))
    # Длину — до int(): строку длиннее 4300 цифр Python не переводит в число (ValueError).
    if not value.isascii() or not value.isdigit() or len(value) > _WINNERS_MAX_DIGITS:
        return None, error
    n = int(value)
    if not 1 <= n <= MAX_WINNERS:
        return None, error
    return n, None
