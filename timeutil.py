"""
Время (§7 TZ.md): в БД и во всех сравнениях — UTC; пользователь вводит и видит
время в DISPLAY_TZ (Москва). Формат ввода и вывода — ДД.ММ.ГГГГ ЧЧ:ММ.

В БД даты хранятся строкой ISO-8601 одного вида ('2026-10-16T09:30:00+00:00'),
поэтому их можно сравнивать в SQL как строки.
"""

import re
from datetime import datetime, timedelta

from config import UTC, DISPLAY_TZ

# Д.М.ГГГГ Ч:ММ — однозначные день/месяц/час допустимы, пробелы по краям и между
# датой и временем — любые. Прощаем частые вольности: «25.06.2026, 14:00»,
# «25.06.2026 в 14:00», «25.06.2026 14.00».
_INPUT_RE = re.compile(
    r"^\s*(\d{1,2})\.(\d{1,2})\.(\d{4})\s*(?:,|\s)\s*(?:в\s+)?(\d{1,2})[:.](\d{2})\s*$",
    re.IGNORECASE,
)

_ISO_FMT = "%Y-%m-%dT%H:%M:%S+00:00"


def now_utc() -> datetime:
    return datetime.now(UTC)


def parse_local(text: str) -> datetime | None:
    """'25.06.2026 14:00' (время DISPLAY_TZ) -> aware datetime в UTC.
    None, если формат не тот или такой даты нет (31.02, 25:00)."""
    m = _INPUT_RE.match(text or "")
    if not m:
        return None
    day, month, year, hour, minute = (int(g) for g in m.groups())
    try:
        local = datetime(year, month, day, hour, minute, tzinfo=DISPLAY_TZ)
        return local.astimezone(UTC)
    except (ValueError, OverflowError):  # OverflowError — «01.01.0001 00:00» уходит за 1-й год в UTC
        return None


def to_local(dt: datetime) -> datetime:
    return dt.astimezone(DISPLAY_TZ)


def fmt(dt: datetime) -> str:
    """'25.06.2026 14:00' во времени DISPLAY_TZ."""
    return to_local(dt).strftime("%d.%m.%Y %H:%M")


def fmt_date(dt: datetime) -> str:
    return to_local(dt).strftime("%d.%m.%Y")


def fmt_time(dt: datetime) -> str:
    return to_local(dt).strftime("%H:%M")


def to_iso(dt: datetime) -> str:
    """aware datetime -> строка для БД (всегда UTC, секундная точность)."""
    return dt.astimezone(UTC).strftime(_ISO_FMT)


def from_iso(value: str) -> datetime:
    """Строка из БД -> aware datetime в UTC."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def now_iso() -> str:
    return to_iso(now_utc())


def _local_at(day: datetime, hour: int, minute: int = 0) -> datetime:
    local = to_local(day)
    return local.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(UTC)


def example_start(now: datetime | None = None) -> datetime:
    """Пример для шага «Начало»: завтра в 14:00 (DISPLAY_TZ)."""
    return _local_at((now or now_utc()) + timedelta(days=1), 14)


def example_end(base: datetime | None = None) -> datetime:
    """Пример для шага «Окончание»: база (старт или сейчас) + 7 дней, 18:00 (DISPLAY_TZ)."""
    return _local_at((base or now_utc()) + timedelta(days=7), 18)
