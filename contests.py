"""
Конкурсы организатора в ЛС (§4.8–4.9 TZ.md): «Мои конкурсы», напоминание перед
стартом, отмена конкурса до публикации анонса (решение заказчика — после старта
отменить нельзя) и удаление идущего розыгрыша (изм. 2026-10-28).

Отменить можно только из статуса scheduled: переход scheduled → cancelled атомарен,
поэтому гонка «Отменить» против публикации даёт ровно один исход.

Кнопка «Отменить конкурс» несёт origin — откуда её нажали («reminder» или «card»),
чтобы по «Нет» вернуть исходное сообщение.
"""

import functools
import math

import db
import dispatch
import giveaway
import interactive
import logutil
import render
import texts
import timeutil
from config import MY_CONTESTS_LIMIT, WINNERS_PREVIEW_LIMIT, log

# Если до старта осталось столько минут или больше — пишем «через 1 час».
_HOUR_WINDOW = range(55, 66)


def register_actions():
    dispatch.register("menu_list", _dm_safe(_on_my_contests))
    dispatch.register("contest_cancel", _dm_safe(_on_cancel))
    dispatch.register("contest_cancel_yes", _dm_safe(_on_cancel_yes))
    dispatch.register("contest_cancel_no", _dm_safe(_on_cancel_no))
    dispatch.register("contest_delete", _dm_safe(_on_delete))
    dispatch.register("contest_delete_yes", _dm_safe(_on_delete_yes))
    dispatch.register("contest_delete_no", _dm_safe(_on_delete_no))


def _dm_safe(handler):
    """В ЛС эфемерка из dispatch не видна — о сбое сообщаем обычным сообщением."""
    @functools.wraps(handler)
    async def wrapper(payload: dict) -> dict:
        try:
            return await handler(payload) or {}
        except Exception as e:
            log.error("Ошибка кнопки %r у %s: %s", (payload.get("context") or {}).get("action"),
                      payload.get("user_id"), logutil.brief(e), exc_info=logutil.tracebacks_enabled())
            await interactive.send(payload.get("channel_id"), texts.GENERIC_ERROR)
            return {}
    return wrapper


def cancel_action(contest_id: int, origin: str) -> dict:
    return interactive.make_action(texts.BTN_CONTEST_CANCEL,
                                   {"action": "contest_cancel", "contest_id": contest_id, "origin": origin},
                                   style="danger")


def delete_action(contest_id: int) -> dict:
    return interactive.make_action(texts.BTN_CONTEST_DELETE,
                                   {"action": "contest_delete", "contest_id": contest_id, "origin": "card"},
                                   style="danger")


def card_actions(c: dict) -> list | None:
    """Кнопка карточки: запланированный — отменить, идущий — удалить (изм. 2026-10-28)."""
    if c["status"] == "scheduled":
        return [cancel_action(c["id"], "card")]
    if c["status"] == "active":
        return [delete_action(c["id"])]
    return None


# ---------------------------------------------------------------------------
# «Мои конкурсы»
# ---------------------------------------------------------------------------

async def _on_my_contests(payload: dict):
    await show_my_contests(payload.get("user_id"), payload.get("channel_id"))


async def show_my_contests(user_id: str, channel_id: str):
    """Заголовок и по карточке на конкурс (у каждой — свои кнопки)."""
    rows = await db.my_contests(user_id, MY_CONTESTS_LIMIT)
    if not rows:
        create = interactive.make_action(texts.BTN_CREATE, {"action": "menu_create"}, style="good")
        await interactive.send(channel_id, texts.MY_EMPTY, [create])
        return
    total = await db.count_my_contests(user_id)
    header = texts.MY_HEADER.format(n=len(rows)) if total > len(rows) else texts.MY_HEADER_ALL
    await interactive.send(channel_id, header)
    for c in rows:
        await interactive.send(channel_id, await card_text(c), card_actions(c), card=True)
    log.info("Мои конкурсы %s: показано %d из %d", user_id, len(rows), total)


async def card_text(c: dict) -> str:
    participants = c["participants"] if "participants" in c else await db.count_participants(c["id"])
    winners, winners_total = [], 0
    if c["status"] == "finished":
        winners, winners_total = await db.winners_preview(c["id"], WINNERS_PREVIEW_LIMIT)
    return render.card_text(c, participants, winners, winners_total, await giveaway.channel_title(c))


# ---------------------------------------------------------------------------
# Напоминание за час до старта
# ---------------------------------------------------------------------------

async def reminder_text(c: dict, now, no_access: bool) -> str:
    start = timeutil.from_iso(c["start_at"])
    minutes = max(1, math.ceil((start - now).total_seconds() / 60))
    when = texts.REMINDER_WHEN_HOUR if minutes in _HOUR_WINDOW else texts.REMINDER_WHEN_MIN.format(n=minutes)
    text = texts.REMINDER.format(when=when, date=timeutil.fmt_date(start), time=timeutil.fmt_time(start),
                                 title=c["title"], channel=await giveaway.channel_title(c))
    if no_access:
        text += "\n" + texts.REMINDER_NO_ACCESS
    return text


async def send_reminder(c: dict, now):
    """Напоминание организатору. Флаг ставится ДО отправки: лучше не напомнить,
    чем напомнить дважды. Но если Mattermost сейчас недоступен, флаг не ставим —
    напомним на следующем шаге планировщика (окно — до самого старта)."""
    access = await giveaway.channel_access(c)
    if access is None:
        return
    if not await db.set_flag_once(c["id"], "reminder_sent", extra_where="status = 'scheduled'"):
        return
    log.info("Конкурс #%s: напоминание организатору %s", c["id"], c["creator_id"])
    await interactive.send_dm(c["creator_id"], await reminder_text(c, now, no_access=access is False),
                              [cancel_action(c["id"], "reminder")])


# ---------------------------------------------------------------------------
# Отмена до старта
# ---------------------------------------------------------------------------

async def _own_contest(payload: dict):
    """(конкурс, None) или (None, ответ кнопки), если конкурса нет или он чужой."""
    try:
        contest_id = int((payload.get("context") or {}).get("contest_id"))
    except (TypeError, ValueError):
        return None, interactive.update_response(texts.STALE_ACTION)
    c = await db.get_contest(contest_id)
    if c is None:
        return None, interactive.update_response(texts.STALE_ACTION)
    if c["creator_id"] != payload.get("user_id"):
        log.warning("Конкурс #%s: %s пытался управлять чужим конкурсом", contest_id, payload.get("user_id"))
        return None, {"ephemeral_text": texts.NOT_YOURS}
    return c, None


def _too_late_text(c: dict) -> str:
    if c["status"] in ("publishing", "active", "drawing"):
        return texts.CANCEL_TOO_LATE
    return texts.CANCEL_TOO_LATE_STATUS.format(status=render.status_label(c)[1])


def _origin(payload: dict) -> str:
    return (payload.get("context") or {}).get("origin") or ""


def _reply(payload: dict, text: str, actions: list | None = None) -> dict:
    """Ответ кнопки: карточка из «Моих конкурсов» остаётся карточкой (одной рамкой)."""
    return interactive.update_response(text, actions, card=_origin(payload) == "card")


async def _on_cancel(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    if c["status"] != "scheduled":
        return _reply(payload, _too_late_text(c))
    ctx = {"contest_id": c["id"], "origin": _origin(payload)}
    actions = [
        interactive.make_action(texts.BTN_CANCEL_YES, {"action": "contest_cancel_yes", **ctx}, style="danger"),
        interactive.make_action(texts.BTN_CANCEL_NO, {"action": "contest_cancel_no", **ctx}),
    ]
    return _reply(payload, texts.CANCEL_CONFIRM.format(title=c["title"]), actions)


async def _on_cancel_yes(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    if await db.set_status(c["id"], "scheduled", "cancelled", cancelled_at=timeutil.now_iso()):
        log.info("Конкурс #%s отменён организатором %s", c["id"], c["creator_id"])
        return _reply(payload, texts.CANCEL_DONE.format(title=c["title"]))
    c = await db.get_contest(c["id"])
    return _reply(payload, _too_late_text(c))


async def _on_cancel_no(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    if c["status"] != "scheduled":
        return _reply(payload, _too_late_text(c))
    origin = _origin(payload)
    if origin == "reminder":
        access = await giveaway.channel_access(c)
        text = await reminder_text(c, timeutil.now_utc(), no_access=access is False)
    elif origin == "card":
        text = await card_text(c)
    else:
        text = texts.CANCEL_KEPT.format(title=c["title"])
    return _reply(payload, text, [cancel_action(c["id"], origin)])


# ---------------------------------------------------------------------------
# Удаление идущего розыгрыша (кнопка в карточке «Мои конкурсы», изм. 2026-10-28)
# ---------------------------------------------------------------------------

def _delete_too_late(c: dict) -> str:
    return texts.DELETE_TOO_LATE.format(title=c["title"], status=render.status_label(c)[1])


async def _on_delete(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    if c["status"] != "active":
        return _reply(payload, _delete_too_late(c))
    ctx = {"contest_id": c["id"], "origin": "card"}
    actions = [
        interactive.make_action(texts.BTN_DELETE_YES, {"action": "contest_delete_yes", **ctx}, style="danger"),
        interactive.make_action(texts.BTN_CANCEL_NO, {"action": "contest_delete_no", **ctx}),
    ]
    return _reply(payload, texts.DELETE_CONFIRM.format(title=c["title"], channel=await giveaway.channel_title(c)),
                  actions)


async def _on_delete_yes(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    done = await giveaway.delete_contest(c["id"])
    if done is None:
        return _reply(payload, _delete_too_late(await db.get_contest(c["id"])))
    text = texts.DELETE_DONE if done else texts.DELETE_POST_FAILED
    return _reply(payload, text.format(title=c["title"], channel=await giveaway.channel_title(c)))


async def _on_delete_no(payload: dict) -> dict:
    c, error = await _own_contest(payload)
    if error:
        return error
    return _reply(payload, await card_text(c), card_actions(c))
