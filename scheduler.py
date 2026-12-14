"""
Планировщик (§9 TZ.md).

run() — раз в SCHEDULER_TICK_SEC выполняет шаг tick():
  1) напоминания организаторам (старт в ближайшие REMINDER_BEFORE_MIN минут);
  2) публикация анонсов, время которых пришло, и продолжение прерванных
     публикаций (статус publishing);
  3) розыгрыш и итоги конкурсов, приём которых закончился, и продолжение
     прерванных розыгрышей (статус drawing);
  4) раз в 10 минут — удаление просроченных черновиков и брошенных картинок, а также
     конкурсов, закончившихся больше CONTEST_RETENTION_DAYS (7) дней назад.
run_counters() — раз в COUNTER_REFRESH_SEC обновляет счётчики участников в анонсах.

Всё состояние — в БД, поэтому после перезапуска шаг продолжает с того места, где
бот остановился. Сбой одного конкурса не мешает остальным. Повторяющийся сбой
(например, MM недоступен) пишется в лог не каждые 10 с, а раз в 5 минут.
"""

import asyncio
import time
from datetime import timedelta

import contests
import db
import giveaway
import health
import logutil
import timeutil
import wizard
from config import COUNTER_REFRESH_SEC, REMINDER_BEFORE_MIN, SCHEDULER_TICK_SEC, log

_CLEANUP_INTERVAL_SEC = 600
_last_cleanup: float | None = None


async def tick():
    global _last_cleanup
    health.mark_tick()
    now = timeutil.now_utc()

    horizon = now + timedelta(minutes=REMINDER_BEFORE_MIN)
    for c in await db.due_reminders(timeutil.to_iso(now), timeutil.to_iso(horizon)):
        await _step(f"reminder:{c['id']}", f"напоминание по конкурсу #{c['id']}",
                    contests.send_reminder(c, now))

    for contest_id in await db.due_publications(timeutil.to_iso(now)):
        await _step(f"publish:{contest_id}", f"публикация конкурса #{contest_id}",
                    giveaway.publish(contest_id))

    for contest_id in await db.due_finishes(timeutil.to_iso(now)):
        await _step(f"finish:{contest_id}", f"итоги конкурса #{contest_id}", giveaway.finish(contest_id))

    if _last_cleanup is None or time.monotonic() - _last_cleanup >= _CLEANUP_INTERVAL_SEC:
        _last_cleanup = time.monotonic()
        await _guarded("cleanup", "уборка черновиков", wizard.cleanup_expired_drafts())
        await _guarded("purge", "удаление старых конкурсов", giveaway.purge_old_contests())
        await _guarded("undelete", "удаление анонсов удалённых розыгрышей", giveaway.retry_deleted_announcements())


async def _step(key: str, what: str, coro):
    """Шаг планировщика по одному конкурсу: _guarded + отметка «планировщик жив» —
    длинный шаг (много конкурсов разом) не должен выглядеть зависанием в /health."""
    await _guarded(key, what, coro)
    health.mark_tick()


async def _guarded(key: str, what: str, coro):
    """Выполняет шаг; неожиданная ошибка — одна строка в лог (повторы — раз в 5 мин)."""
    try:
        await coro
    except Exception as e:  # noqa: BLE001 — один конкурс не должен останавливать остальные
        logutil.warn_throttled(log, f"scheduler:{key}", "Планировщик: ошибка (%s): %s", what, logutil.brief(e))
    else:
        logutil.reset_throttle(f"scheduler:{key}")


async def run():
    log.info("Планировщик запущен: шаг %d с", SCHEDULER_TICK_SEC)
    while True:
        await _guarded("tick", "шаг планировщика", tick())
        await asyncio.sleep(SCHEDULER_TICK_SEC)


async def run_counters():
    log.info("Счётчики участников обновляются раз в %d с", COUNTER_REFRESH_SEC)
    while True:
        await _guarded("counters", "обновление счётчиков", giveaway.refresh_counters())
        await asyncio.sleep(COUNTER_REFRESH_SEC)
