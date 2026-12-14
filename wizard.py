"""
Личка с ботом (§4 TZ.md): главное меню и мастер создания конкурса.

Анкета живёт в БД (таблица drafts): текущий шаг, режим правки, данные и id
сообщения текущего вопроса. Ответы приходят текстом или файлом по websocket
(handle_dm), нажатия — по HTTP /button. Оба пути для одного пользователя идут
под его asyncio.Lock, поэтому двойной клик или ответ «вперемешку» с кнопкой не
испортят анкету.

Кнопки мастера несут токен черновика `t`. Кнопка с другим токеном или нажатая не
на своём шаге — устаревшая: бот пишет «устарело» и повторяет текущий вопрос, чтобы
пользователь не потерялся. Повторное нажатие в первые секунды после ответа — это
двойной клик, его бот молча пропускает. Активны только кнопки текущего вопроса:
отправив новый вопрос, бот снимает кнопки с предыдущего.

Шаг меняется, только если новый вопрос реально доставлен: иначе (MM недоступен)
анкета остаётся на прежнем шаге, а пользователь получает «попробуйте ещё раз».

В ЛС эфемерные ответы не отображаются, поэтому на нажатия бот отвечает новыми
сообщениями и правкой нажатого поста.
"""

import asyncio
import functools
import os
import secrets
import shutil
import time
from datetime import timedelta

import common
import db
import dispatch
import giveaway
import image_utils
import interactive
import logutil
import render
import texts
import timeutil
import validators
from common import run_in_thread
from config import (
    ALLOWED_IMAGE_EXT, DRAFT_IMAGES_DIR, DRAFT_TTL_HOURS, IMAGES_DIR,
    MAX_OPEN_CONTESTS, MAX_WINNERS, MIN_DURATION_MIN, REMINDER_BEFORE_MIN, log,
)

# Нажатие устаревшей кнопки в первые секунды после изменения анкеты — двойной клик.
_DUPLICATE_WINDOW_SEC = 3
# Картинки в drafts/ без анкеты удаляются, если им больше часа (свежие могут быть
# ещё на пути в БД).
_ORPHAN_IMAGE_AGE_SEC = 3600
# Приветствие на «просто сообщение» — не чаще раза в столько секунд на человека:
# пачка сообщений подряд (или спам) не превращается в пачку одинаковых ответов.
_WELCOME_REPEAT_SEC = 10
# Сколько картинок обрабатывается одновременно: декодирование большого фото
# занимает сотни МБ памяти, и десяток загрузок разом не должен уронить контейнер.
_IMAGE_SLOTS = asyncio.Semaphore(2)


class PromptNotDelivered(Exception):
    """Вопрос шага не удалось отправить — шаг не меняется."""

# Шаги анкеты по порядку (имя шага = имя поля в меню правки).
STEPS = ("channel", "title", "prize", "start", "end", "winners", "image")  # канал — первым (изм. 2026-10-28)
# Поле анкеты: на шаге 4 выбрано «Указать дату и время» — дальше спрашиваем только дату.
_START_DATE_CHOSEN = "start_date_chosen"
# Заполнено ли поле шага. Следующий вопрос — первый незаполненный шаг по порядку STEPS:
# так анкета, начатая до смены порядка шагов (раньше канал был третьим), не проскочит
# канал после обновления бота, а новая идёт ровно по порядку.
_FILLED = {
    "channel": lambda d: "channel_id" in d,
    "title": lambda d: "title" in d,
    "prize": lambda d: "prize" in d,
    "start": lambda d: "start_mode" in d,
    "end": lambda d: "end_at" in d,
    "winners": lambda d: "winners_count" in d,
    "image": lambda d: "image_path" in d,
}
# Номер шага «N из 7» для DRAFT_EXISTS; предпросмотр и меню правки — после 7-го.
_STEP_NUMBERS = {**{s: i for i, s in enumerate(STEPS, 1)}, "preview": 7, "edit_menu": 7}

CANCEL_WORDS = {"отмена", "отменить", "cancel", "стоп"}
# Набранное текстом на шаге 7 работает как кнопка «Пропустить».
SKIP_WORDS = {"пропустить", "без картинки", "skip"}

_ALLOWED_IMAGE_MIME = {"image/jpeg", "image/png", "image/webp"}

_locks: dict[str, asyncio.Lock] = {}
# user_id -> time.monotonic() последнего обработанного нажатия кнопки мастера.
_last_click: dict[str, float] = {}
# Ссылки на фоновые задачи немедленной публикации (иначе их может собрать GC).
_background: set[asyncio.Task] = set()
# user_id -> time.monotonic() последнего приветствия.
_last_welcome: dict[str, float] = {}


def _lock(user_id: str) -> asyncio.Lock:
    return _locks.setdefault(user_id, asyncio.Lock())


def register_actions():
    # «Посмотреть мои конкурсы» (menu_list) регистрирует contests.
    handlers = {
        "menu_create": _on_menu_create,
        "draft_continue": _on_draft_continue,
        "draft_restart": _on_draft_restart,
        "wiz_cancel": _on_cancel,
        "wiz_start_now": _on_start_now,
        "wiz_start_date": _on_start_date,
        "wiz_skip_image": _on_no_image,
        "wiz_no_image": _on_no_image,
        "wiz_retry_channel": _on_retry_channel,
        "wiz_confirm": _on_confirm,
        "wiz_edit": _on_edit,
        "wiz_edit_field": _on_edit_field,
        "wiz_back_preview": _on_back_preview,
    }
    for action, handler in handlers.items():
        dispatch.register(action, _button(handler))


def _button(handler):
    """Обёртка обработчика кнопки: блокировка пользователя, понятный ответ на сбой
    (эфемерка из dispatch в ЛС не видна — пишем обычным сообщением) и отметка времени
    нажатия (по ней распознаём двойной клик, даже когда анкеты уже нет)."""
    @functools.wraps(handler)
    async def wrapper(payload: dict) -> dict:
        user_id = payload.get("user_id") or ""
        action = (payload.get("context") or {}).get("action")
        async with _lock(user_id):
            try:
                return await handler(payload) or {}
            except PromptNotDelivered:
                log.warning("Мастер %s: вопрос не доставлен (кнопка %r) — шаг не изменён", user_id, action)
                await interactive.send(payload.get("channel_id"), texts.GENERIC_ERROR)
                return {}
            except Exception as e:
                log.error("Ошибка кнопки %r у %s: %s", action, user_id, logutil.brief(e),
                          exc_info=logutil.tracebacks_enabled())
                await interactive.send(payload.get("channel_id"), texts.GENERIC_ERROR)
                return {}
            finally:
                _last_click[user_id] = time.monotonic()
    return wrapper


def menu_actions() -> list:
    """Кнопки главного меню (их же прикрепляем после создания или отмены конкурса)."""
    return [
        interactive.make_action(texts.BTN_CREATE, {"action": "menu_create"}, style="good"),
        interactive.make_action(texts.BTN_MY_CONTESTS, {"action": "menu_list"}),
    ]


async def send_welcome(channel_id: str) -> str | None:
    return await interactive.send(channel_id, texts.WELCOME, menu_actions())


# ---------------------------------------------------------------------------
# Сообщения в ЛС (websocket)
# ---------------------------------------------------------------------------

async def handle_dm(post: dict, user_id: str, username: str, message: str, channel_id: str):
    """Маршрутизация личного сообщения: нет анкеты — приветствие, есть — ответ на шаг."""
    async with _lock(user_id):
        try:
            draft = await _get_draft(user_id)
            if draft is None:
                if time.monotonic() - _last_welcome.get(user_id, float("-inf")) < _WELCOME_REPEAT_SEC:
                    log.info("Мастер %s: приветствие только что отправлено — не повторяю", user_id)
                    return
                if await send_welcome(channel_id):
                    _last_welcome[user_id] = time.monotonic()
                return
            draft["data"]["dm"] = channel_id
            text = (message or "").strip()
            if text.lower() in CANCEL_WORDS:
                await _cancel_draft(draft)
                return
            if draft["step"] == "preview":
                await _prompt(draft, texts.PREVIEW_USE_BUTTONS, _preview_actions(draft))
            elif draft["step"] == "edit_menu":
                await _show_edit_menu(draft)
            elif draft["step"] == "image":
                if text.lower() in SKIP_WORDS and not post.get("file_ids"):
                    await _set_no_image(draft)
                else:
                    await _input_image(draft, post)
            else:
                await _input_text(draft, post, text)
        except PromptNotDelivered:
            log.warning("Мастер %s: вопрос не доставлен — шаг не изменён", user_id)
            await interactive.send(channel_id, texts.GENERIC_ERROR)
        except Exception as e:
            log.error("Ошибка мастера у %s: %s", user_id, logutil.brief(e), exc_info=logutil.tracebacks_enabled())
            await interactive.send(channel_id, texts.GENERIC_ERROR)


async def _input_text(draft: dict, post: dict, text: str):
    step = draft["step"]
    if not text:  # прислали только файл
        await _ask(draft, step, prefix=texts.TEXT_EXPECTED)
        return
    if step == "channel":
        await _input_channel(draft, text)
        return

    d = draft["data"]
    now = timeutil.now_utc()
    if step == "title":
        value, err = validators.title(text)
    elif step == "prize":
        value, err = validators.prize(text)
    elif step == "start":
        value, err = validators.start(text, now)
    elif step == "end":
        value, err = validators.end(text, _start_at(d), now)
    else:  # winners
        value, err = validators.winners(text)
    if err:
        log.info("Мастер %s: шаг %s — ошибка ввода", draft["user_id"], step)
        await _ask(draft, step, prefix=err)
        return

    if step == "start":
        d["start_mode"] = "scheduled"
        d["start_at"] = timeutil.to_iso(value)
    elif step == "end":
        d["end_at"] = timeutil.to_iso(value)
    elif step == "winners":
        d["winners_count"] = value
    else:
        d[step] = value
    await _after_field(draft, step)


async def _input_channel(draft: dict, text: str):
    info, err = await _check_channel(draft["user_id"], text)
    if err:
        log.info("Мастер %s: канал не подошёл", draft["user_id"])
        retry = interactive.make_action(texts.BTN_RETRY_CHANNEL,
                                        {"action": "wiz_retry_channel", "t": draft["token"]})
        await _prompt(draft, err, [retry] + _tail_actions(draft))
        return
    draft["data"].update(info)
    await _after_field(draft, "channel", prefix=texts.CHANNEL_OK.format(channel=render.draft_channel(info)))


async def _input_image(draft: dict, post: dict):
    file_ids = post.get("file_ids") or []
    chosen = None
    for file_id in file_ids:
        meta = await interactive.get_file_metadata(file_id)
        if meta and _looks_like_image(meta):
            chosen = (file_id, meta)
            break
    if chosen is None:
        await _ask(draft, "image", prefix=texts.IMAGE_EXPECTED.format(skip=_skip_label(draft)))
        return

    # Размер файла не ограничиваем (изм. 2026-10-28): normalize ужмёт до 1920×1080 и 3 МБ.
    # Скачивание — тоже под слотом: файл может быть большим, а одновременно в памяти
    # держим не больше _IMAGE_SLOTS исходников.
    file_id = chosen[0]
    async with _IMAGE_SLOTS:
        content = await interactive.download_file(file_id)
        result = await asyncio.to_thread(image_utils.normalize, content) if content else None
    if not content:
        await _ask(draft, "image", prefix=texts.IMAGE_DOWNLOAD_FAILED)
        return
    if result is None:
        await _ask(draft, "image", prefix=texts.IMAGE_BROKEN)
        return

    data, ext = result
    d = draft["data"]
    old = d.get("image_path")
    # У каждой загрузки своё имя: старую картинку не перезаписываем и удаляем только
    # после того, как анкета с новой сохранена (если вопрос не дойдёт — в БД остаётся
    # прежняя картинка, а новая станет брошенной и её уберёт уборка).
    rel = f"drafts/{draft['user_id']}_{secrets.token_hex(4)}.{ext}"
    with open(_abs_image(rel), "wb") as f:
        f.write(data)
    d["image_path"] = rel
    note = texts.IMAGE_FIRST_TAKEN if len(file_ids) > 1 else None
    await _after_field(draft, "image", prefix=note)
    if old and old != rel:
        _remove_image(old)


def _looks_like_image(meta: dict) -> bool:
    ext = (meta.get("extension") or "").lower().lstrip(".")
    mime = (meta.get("mime_type") or "").lower()
    return ext in ALLOWED_IMAGE_EXT or mime in _ALLOWED_IMAGE_MIME


# ---------------------------------------------------------------------------
# Проверка канала (шаг 1, §4.4 TZ.md)
# ---------------------------------------------------------------------------

async def _check_channel(user_id: str, text: str):
    """(данные канала, None) или (None, текст ошибки). Любой сбой API = отказ.
    В ошибках канал называем по имени (ссылкой), а не по ID (изм. 2026-10-30). Исключение —
    закрытый канал, в котором человек не состоит (изм. 2026-12-15): бот состоит и в закрытых
    каналах, и по одному ID постороннему нельзя узнавать их названия. Ему — ID, который он
    сам прислал. Названия открытых каналов и так видны в списке каналов команды."""
    channel_id, err = validators.channel_id(text)
    if err:
        return None, err
    try:
        channel = await run_in_thread(common.get_channel, channel_id)
        if not channel:
            return None, texts.CHANNEL_NOT_FOUND
        info = {
            "channel_id": channel_id,
            "channel_name": channel.get("name") or channel_id,
            "channel_display_name": channel.get("display_name") or "",
            "team_id": channel.get("team_id") or "",
            "team_name": await giveaway.team_name(channel.get("team_id")),
        }
        member = await run_in_thread(common.get_channel_member, channel_id, user_id)
        name = render.draft_channel(info) if member or channel.get("type") == "O" \
            else render.channel_text(channel_id)
        if not await run_in_thread(common.get_channel_member, channel_id, common.BOT_ID):
            return None, texts.CHANNEL_BOT_NOT_MEMBER.format(channel=name)
        if channel.get("type") not in ("O", "P"):
            return None, texts.CHANNEL_WRONG_TYPE
        if channel.get("delete_at"):
            return None, texts.CHANNEL_ARCHIVED.format(channel=name)
        if not common.member_is_channel_admin(member):
            return None, texts.CHANNEL_NOT_ADMIN.format(channel=name)
    except Exception as e:
        log.warning("Не удалось проверить канал %s для %s: %s", channel_id, user_id, logutil.brief(e))
        return None, texts.CHANNEL_CHECK_FAILED
    return info, None


# ---------------------------------------------------------------------------
# Переходы между шагами
# ---------------------------------------------------------------------------

async def _after_field(draft: dict, step: str, prefix: str | None = None):
    """Поле принято: в мастере — следующий шаг, в правке — предпросмотр.
    Новое начало в правке может «сломать» окончание — тогда спрашиваем и его."""
    if draft["edit_mode"]:
        if step == "start":
            d = draft["data"]
            err = validators.end_problem(timeutil.from_iso(d["end_at"]), _start_at(d), timeutil.now_utc())
            if err:
                await _ask(draft, "end", prefix=_join(prefix, err))
                return
        await _show_preview(draft, prefix=prefix)
        return
    nxt = _next_step(draft["data"])
    if nxt == "preview":
        await _show_preview(draft, prefix=prefix)
    else:
        await _ask(draft, nxt, prefix=prefix)


def _next_step(d: dict) -> str:
    return next((s for s in STEPS if not _FILLED[s](d)), "preview")


async def _ask(draft: dict, step: str, prefix: str | None = None):
    """Задаёт вопрос шага (текущим становится это сообщение)."""
    draft["step"] = step
    await _prompt(draft, _join(prefix, _step_text(draft, step)), _step_actions(draft, step))


def _step_text(draft: dict, step: str) -> str:
    d = draft["data"]
    if step == "start":
        return _start_date_text() if d.get(_START_DATE_CHOSEN) else texts.STEP_START
    if step == "end":
        return texts.STEP_END.format(example=timeutil.fmt(timeutil.example_end(_start_at(d))))
    if step == "winners":
        return texts.STEP_WINNERS.format(max_winners=render.fmt_int(MAX_WINNERS))
    if step == "image":
        return texts.STEP_IMAGE.format(skip=_skip_label(draft))
    return {
        "title": texts.STEP_TITLE,
        "prize": texts.STEP_PRIZE,
        "channel": texts.STEP_CHANNEL,
    }[step]


def _skip_label(draft: dict) -> str:
    """Кнопка шага 7: в анкете картинку пропускают, при правке — убирают."""
    return texts.BTN_NO_IMAGE if draft["edit_mode"] else texts.BTN_SKIP_IMAGE


def _step_actions(draft: dict, step: str) -> list:
    t = draft["token"]
    actions = []
    if step == "start":
        if not draft["data"].get(_START_DATE_CHOSEN):
            actions.append(interactive.make_action(texts.BTN_START_NOW, {"action": "wiz_start_now", "t": t},
                                                   style="good"))
            actions.append(interactive.make_action(texts.BTN_START_DATE, {"action": "wiz_start_date", "t": t}))
    elif step == "image":
        action = "wiz_no_image" if draft["edit_mode"] else "wiz_skip_image"
        actions.append(interactive.make_action(_skip_label(draft), {"action": action, "t": t}))
    return actions + _tail_actions(draft)


def _start_date_text() -> str:
    return texts.STEP_START_DATE.format(example=timeutil.fmt(timeutil.example_start()))


def _tail_actions(draft: dict) -> list:
    """«Назад к предпросмотру» в режиме правки. Кнопки «Отменить создание конкурса» на
    шагах нет (изм. 2026-10-28): отменить можно на предпросмотре или словом «отмена»."""
    if draft["edit_mode"]:
        return [interactive.make_action(texts.BTN_BACK_TO_PREVIEW, {"action": "wiz_back_preview", "t": draft["token"]})]
    return []


def _preview_actions(draft: dict) -> list:
    t = draft["token"]
    return [
        interactive.make_action(texts.BTN_CONFIRM, {"action": "wiz_confirm", "t": t}, style="good"),
        interactive.make_action(texts.BTN_EDIT, {"action": "wiz_edit", "t": t}),
        interactive.make_action(texts.BTN_CANCEL, {"action": "wiz_cancel", "t": t}, style="danger"),
    ]


async def _show_preview(draft: dict, prefix: str | None = None):
    draft["step"] = "preview"
    draft["edit_mode"] = 0
    d = draft["data"]
    d.pop(_START_DATE_CHOSEN, None)  # при правке начала выбор предлагается заново
    file_ids = None
    text = render.preview_text(d)
    if d.get("image_path"):
        file_id = await interactive.upload_file(d["dm"], _abs_image(d["image_path"]))
        if file_id:
            file_ids = [file_id]
        else:
            text += "\n" + texts.PREVIEW_IMAGE_UNAVAILABLE
    await _prompt(draft, _join(prefix, text), _preview_actions(draft), file_ids=file_ids)


async def _show_edit_menu(draft: dict, prefix: str | None = None):
    draft["step"] = "edit_menu"
    t = draft["token"]
    actions = [interactive.make_action(label, {"action": "wiz_edit_field", "t": t, "field": field})
               for field, label in texts.BTN_EDIT_FIELDS.items()]
    actions.append(interactive.make_action(texts.BTN_BACK_TO_PREVIEW, {"action": "wiz_back_preview", "t": t}))
    await _prompt(draft, _join(prefix, texts.EDIT_MENU), actions)


async def _reask(draft: dict, prefix: str | None = None):
    """Повторить текущий вопрос («Продолжить», устаревшая кнопка)."""
    if draft["step"] == "preview":
        await _show_preview(draft, prefix=prefix)
    elif draft["step"] == "edit_menu":
        await _show_edit_menu(draft, prefix=prefix)
    else:
        await _ask(draft, draft["step"], prefix=prefix)


async def _prompt(draft: dict, text: str, actions: list, file_ids: list | None = None):
    """Отправляет новый «текущий» вопрос, снимает кнопки с предыдущего и сохраняет
    анкету. Не доставлено — анкету НЕ сохраняем (в БД остаётся прежний шаг, старые
    кнопки на месте) и бросаем PromptNotDelivered: обработчик скажет «попробуйте ещё раз»."""
    old_post_id = draft.get("prompt_post_id")
    post_id = await interactive.send(draft["data"]["dm"], text, actions, file_ids=file_ids)
    if not post_id:
        raise PromptNotDelivered()
    if old_post_id and old_post_id != post_id:
        await interactive.remove_buttons(old_post_id)
    draft["prompt_post_id"] = post_id
    await db.save_draft(draft)


# ---------------------------------------------------------------------------
# Кнопки
# ---------------------------------------------------------------------------

async def _actual_draft(payload: dict, steps=None) -> dict | None:
    """Черновик нажавшего, если кнопка актуальна (свой токен, свой шаг).
    Иначе — _stale() и None."""
    ctx = payload.get("context") or {}
    draft = await _get_draft(payload.get("user_id") or "")
    if draft and ctx.get("t") == draft["token"] and (steps is None or draft["step"] in steps):
        draft["data"]["dm"] = payload.get("channel_id") or draft["data"].get("dm")
        return draft
    await _stale(payload, draft)
    return None


async def _stale(payload: dict, draft: dict | None):
    """Устаревшая кнопка: снимаем с неё кнопки и возвращаем пользователя к делу —
    повторяем текущий вопрос анкеты или показываем меню. Двойной клик (анкету
    только что изменили) пропускаем молча: на первое нажатие уже ответили."""
    await interactive.remove_buttons(payload.get("post_id"))
    channel_id = payload.get("channel_id")
    user_id = payload.get("user_id") or ""
    clicked_ago = time.monotonic() - _last_click.get(user_id, float("-inf"))
    if (draft is not None and _recently_updated(draft)) or clicked_ago < _DUPLICATE_WINDOW_SEC:
        # Двойной клик (в т.ч. «Всё верно» / «Отменить», после которых анкеты уже нет):
        # на первое нажатие уже ответили.
        log.info("Мастер %s: повторное нажатие устаревшей кнопки — пропускаю", user_id)
        return
    if draft is None:
        await interactive.send(channel_id, texts.STALE_ACTION, menu_actions())
        return
    draft["data"]["dm"] = channel_id or draft["data"].get("dm")
    await _reask(draft, prefix=texts.STALE_RESUME)


def _recently_updated(draft: dict) -> bool:
    age = timeutil.now_utc() - timeutil.from_iso(draft["updated_at"])
    return age.total_seconds() < _DUPLICATE_WINDOW_SEC


async def _on_menu_create(payload: dict):
    user_id = payload.get("user_id")
    channel_id = payload.get("channel_id")
    draft = await _get_draft(user_id)
    if draft is not None and draft["step"] == STEPS[0] and _recently_updated(draft):
        return  # двойной клик «Создать конкурс»: анкету только что начали
    if draft is not None:
        t = draft["token"]
        actions = [
            interactive.make_action(texts.BTN_DRAFT_CONTINUE, {"action": "draft_continue", "t": t}, style="good"),
            interactive.make_action(texts.BTN_DRAFT_RESTART, {"action": "draft_restart", "t": t}),
        ]
        await interactive.send(channel_id, texts.DRAFT_EXISTS.format(n=_STEP_NUMBERS[draft["step"]]), actions)
        return
    limit_text = await _open_contests_limit_text(user_id)
    if limit_text:
        my_list = interactive.make_action(texts.BTN_MY_CONTESTS, {"action": "menu_list"})
        await interactive.send(channel_id, limit_text, [my_list])
        return
    await _start_draft(user_id, channel_id, await _username(payload))


async def _open_contests_limit_text(user_id: str) -> str | None:
    """Текст отказа, если у организатора уже MAX_OPEN_CONTESTS незавершённых конкурсов."""
    if MAX_OPEN_CONTESTS <= 0:
        return None
    n = await db.count_open_contests(user_id)
    if n < MAX_OPEN_CONTESTS:
        return None
    log.info("Мастер %s: лимит незавершённых конкурсов (%d из %d)", user_id, n, MAX_OPEN_CONTESTS)
    return texts.TOO_MANY_OPEN_CONTESTS.format(n=n)


async def _on_draft_continue(payload: dict):
    draft = await _actual_draft(payload)
    if draft:
        await interactive.remove_buttons(payload.get("post_id"))
        await _reask(draft)


async def _on_draft_restart(payload: dict):
    draft = await _actual_draft(payload)
    if draft:
        await interactive.remove_buttons(payload.get("post_id"))
        await _discard_draft(draft)
        await _start_draft(draft["user_id"], payload.get("channel_id"), draft["data"].get("creator_username"))


async def _on_cancel(payload: dict):
    draft = await _actual_draft(payload)
    if draft:
        await interactive.remove_buttons(payload.get("post_id"))
        await _cancel_draft(draft)


async def _on_start_now(payload: dict):
    draft = await _actual_draft(payload, steps={"start"})
    if not draft:
        return
    d = draft["data"]
    d["start_mode"] = "immediate"
    d["start_at"] = None
    # Нажатое сообщение перепишет update-ответ ниже — снимать с него кнопки не нужно.
    if draft.get("prompt_post_id") == payload.get("post_id"):
        draft["prompt_post_id"] = None
    await _after_field(draft, "start")
    return interactive.update_response(texts.START_IMMEDIATE_CHOSEN)


async def _on_start_date(payload: dict):
    """«Указать дату и время» (шаг 4): выбор сделан, поэтому на месте нажатого вопроса —
    формат и пример даты, без «Опубликовать сразу» (изм. 2026-10-30). Передумать можно
    на предпросмотре: «Редактировать» → «Начало» снова предложит выбор. Дату можно
    написать и без кнопки — она тоже принимается."""
    draft = await _actual_draft(payload, steps={"start"})
    if not draft:
        return
    draft["data"][_START_DATE_CHOSEN] = True
    if draft.get("prompt_post_id") == payload.get("post_id"):
        await db.save_draft(draft)
        return interactive.update_response(_step_text(draft, "start"), _step_actions(draft, "start"))
    await _ask(draft, "start")


async def _on_no_image(payload: dict):
    """«Пропустить» (мастер) и «Без картинки» (правка): анонс без картинки."""
    draft = await _actual_draft(payload, steps={"image"})
    if draft:
        await _set_no_image(draft)


async def _set_no_image(draft: dict):
    d = draft["data"]
    old = d.get("image_path")
    d["image_path"] = None
    await _after_field(draft, "image")
    if old:
        _remove_image(old)  # только после того, как анкета без картинки сохранена


async def _on_retry_channel(payload: dict):
    draft = await _actual_draft(payload, steps={"channel"})
    if draft:
        await _ask(draft, "channel")


async def _on_edit(payload: dict):
    draft = await _actual_draft(payload, steps={"preview"})
    if draft:
        await _show_edit_menu(draft)


async def _on_edit_field(payload: dict):
    draft = await _actual_draft(payload, steps={"edit_menu"})
    if not draft:
        return
    field = (payload.get("context") or {}).get("field")
    if field not in STEPS:
        await _stale(payload, draft)
        return
    draft["edit_mode"] = 1
    await _ask(draft, field)


async def _on_back_preview(payload: dict):
    draft = await _actual_draft(payload, steps=set(STEPS) | {"edit_menu"})
    if not draft:
        return
    # Назад можно только из правки: при первом проходе анкета ещё не заполнена.
    if not draft["edit_mode"] and draft["step"] != "edit_menu":
        await _stale(payload, draft)
        return
    await _show_preview(draft)


async def _on_confirm(payload: dict):
    draft = await _actual_draft(payload, steps={"preview"})
    if not draft:
        return
    d = draft["data"]
    now = timeutil.now_utc()

    # Время могло уйти, пока заполнялась анкета (§4.6 TZ.md): конкурс создаётся,
    # только если все проверки пройдены разом; иначе — вопрос нужного поля.
    start_at = _start_at(d)
    if start_at is not None and start_at <= now:
        draft["edit_mode"] = 1
        await _ask(draft, "start", prefix=texts.START_PASSED_ON_CONFIRM.format(start=timeutil.fmt(start_at)))
        return
    end_at = timeutil.from_iso(d["end_at"])
    if end_at < (start_at or now) + timedelta(minutes=MIN_DURATION_MIN):
        draft["edit_mode"] = 1
        await _ask(draft, "end", prefix=texts.END_PASSED_ON_CONFIRM.format(
            end=timeutil.fmt(end_at), min=MIN_DURATION_MIN))
        return
    info, err = await _check_channel(draft["user_id"], d["channel_id"])
    if err == texts.CHANNEL_CHECK_FAILED:
        # Временный сбой Mattermost — канал вводить заново незачем: остаёмся на предпросмотре.
        await _show_preview(draft, prefix=err)
        return
    if err:
        draft["edit_mode"] = 1
        await _ask(draft, "channel", prefix=err)
        return
    d.update(info)
    limit_text = await _open_contests_limit_text(draft["user_id"])
    if limit_text:
        await _show_preview(draft, prefix=limit_text)
        return

    contest_id = await _create_contest(draft, now)
    if d.get("image_path"):
        _remove_image(d["image_path"])  # копия уже лежит под id конкурса
    await interactive.remove_buttons(draft.get("prompt_post_id"))
    await interactive.send(d["dm"], _created_text(d, start_at, now), menu_actions())
    if start_at is None:
        task = asyncio.create_task(_publish_now(contest_id))
        _background.add(task)
        task.add_done_callback(_background.discard)


# ---------------------------------------------------------------------------
# Создание конкурса
# ---------------------------------------------------------------------------

async def _create_contest(draft: dict, now) -> int:
    d = draft["data"]
    start_at = _start_at(d)
    immediate = start_at is None
    start_final = now if immediate else start_at
    reminder_due = (not immediate) and (start_at - now) > timedelta(minutes=REMINDER_BEFORE_MIN)
    now_iso = timeutil.to_iso(now)
    row = {
        "creator_id": draft["user_id"],
        "creator_username": d.get("creator_username") or draft["user_id"],
        "title": d["title"],
        "prize": d["prize"],
        "channel_id": d["channel_id"],
        "channel_name": d["channel_name"],
        "channel_display_name": d.get("channel_display_name"),
        "team_id": d.get("team_id"),
        "start_mode": "immediate" if immediate else "scheduled",
        "start_at": timeutil.to_iso(start_final),
        "end_at": d["end_at"],
        "winners_count": d["winners_count"],
        "status": "scheduled",
        "reminder_due": int(reminder_due),
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    place_image = (lambda cid: _finalize_image(d["image_path"], cid)) if d.get("image_path") else None
    contest_id = await db.create_contest(row, draft["user_id"], place_image)
    log.info("Конкурс #%s создан: @%s, канал %s (%s), старт %s (%s), финиш %s, победителей %s, картинка %s",
             contest_id, row["creator_username"], row["channel_name"], row["channel_id"],
             row["start_at"], row["start_mode"], row["end_at"], row["winners_count"],
             "да" if place_image else "нет")
    return contest_id


def _finalize_image(draft_rel: str, contest_id: int) -> str | None:
    """Копирует картинку черновика в IMAGES_DIR/{id}.{ext}; путь для БД или None.
    Копия (а не перенос), потому что вызывается внутри транзакции: если она
    откатится, картинка черновика останется на месте. Оригинал удаляется после
    успешного создания конкурса."""
    src = _abs_image(draft_rel)
    if not os.path.exists(src):
        log.warning("Картинка черновика пропала (%s) — конкурс #%s будет без картинки", src, contest_id)
        return None
    rel = f"{contest_id}{os.path.splitext(draft_rel)[1]}"
    shutil.copyfile(src, _abs_image(rel))
    return rel


def _created_text(d: dict, start_at, now) -> str:
    channel = render.draft_channel(d)
    if start_at is None:
        return texts.CREATED_IMMEDIATE.format(channel=channel)
    text = texts.CREATED.format(date=timeutil.fmt_date(start_at), time=timeutil.fmt_time(start_at), channel=channel)
    if (start_at - now) > timedelta(minutes=REMINDER_BEFORE_MIN):
        text += "\n" + texts.CREATED_REMINDER_LINE
    return text


async def _publish_now(contest_id: int):
    try:
        await giveaway.publish(contest_id)
    except Exception as e:  # noqa: BLE001 — планировщик подхватит конкурс на следующем шаге
        log.warning("Немедленная публикация конкурса #%s не удалась (повторит планировщик): %s",
                    contest_id, logutil.brief(e))


# ---------------------------------------------------------------------------
# Черновики
# ---------------------------------------------------------------------------

async def _start_draft(user_id: str, channel_id: str, username: str | None):
    draft = {
        "user_id": user_id,
        "token": secrets.token_hex(8),
        "step": STEPS[0],
        "edit_mode": 0,
        "data": {"dm": channel_id, "creator_username": username or user_id},
        "prompt_post_id": None,
    }
    log.info("Мастер %s: новая анкета", user_id)
    await interactive.send(channel_id, texts.WIZARD_INTRO)
    await _ask(draft, STEPS[0])


async def _get_draft(user_id: str) -> dict | None:
    """Черновик пользователя; просроченный (DRAFT_TTL_HOURS без активности) удаляется."""
    draft = await db.get_draft(user_id)
    if draft is None:
        return None
    if timeutil.from_iso(draft["updated_at"]) < timeutil.now_utc() - timedelta(hours=DRAFT_TTL_HOURS):
        log.info("Мастер %s: анкета просрочена — удаляю", user_id)
        await _discard_draft(draft)
        return None
    return draft


async def cleanup_expired_drafts():
    """Шаг планировщика: удаляет черновики без активности дольше DRAFT_TTL_HOURS
    и брошенные картинки черновиков (например, вопрос после загрузки не дошёл)."""
    cutoff = timeutil.to_iso(timeutil.now_utc() - timedelta(hours=DRAFT_TTL_HOURS))
    for user_id in await db.expired_draft_users(cutoff):
        async with _lock(user_id):
            await _get_draft(user_id)  # просроченный черновик _get_draft удаляет сам
    referenced = await db.draft_image_paths()
    removed = 0
    now = time.time()
    try:
        names = os.listdir(DRAFT_IMAGES_DIR)
    except OSError as e:
        log.warning("Не удалось просмотреть %s: %s", DRAFT_IMAGES_DIR, logutil.brief(e))
        return
    for name in names:
        rel = f"drafts/{name}"
        path = _abs_image(rel)
        try:
            if rel not in referenced and now - os.path.getmtime(path) > _ORPHAN_IMAGE_AGE_SEC:
                os.remove(path)
                removed += 1
        except OSError as e:
            log.warning("Не удалось удалить брошенную картинку %s: %s", rel, logutil.brief(e))
    if removed:
        log.info("Уборка: удалено брошенных картинок черновиков: %d", removed)


async def _discard_draft(draft: dict):
    """Удаляет черновик, его картинку и кнопки текущего вопроса."""
    if draft["data"].get("image_path"):
        _remove_image(draft["data"]["image_path"])
    await db.delete_draft(draft["user_id"])
    await interactive.remove_buttons(draft.get("prompt_post_id"))


async def _cancel_draft(draft: dict):
    log.info("Мастер %s: создание отменено на шаге %s", draft["user_id"], draft["step"])
    await _discard_draft(draft)
    await interactive.send(draft["data"]["dm"], texts.CREATE_CANCELLED, menu_actions())


# ---------------------------------------------------------------------------
# Мелочи
# ---------------------------------------------------------------------------

def _start_at(d: dict):
    """Старт по расписанию (datetime) или None для режима «Опубликовать сразу»."""
    if d.get("start_mode") == "scheduled" and d.get("start_at"):
        return timeutil.from_iso(d["start_at"])
    return None


def _abs_image(rel: str) -> str:
    return os.path.join(IMAGES_DIR, rel)


def _remove_image(rel: str):
    """Удаляет только картинки черновиков (картинки созданных конкурсов не трогаем)."""
    if not rel.startswith("drafts/"):
        return
    try:
        os.remove(_abs_image(rel))
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("Не удалось удалить картинку черновика %s: %s", rel, logutil.brief(e))


def _join(prefix: str | None, text: str) -> str:
    return f"{prefix}\n\n{text}" if prefix else text


async def _username(payload: dict) -> str | None:
    name = payload.get("user_name")
    if name:
        return name
    try:
        user = await run_in_thread(common.driver.users.get_user, payload.get("user_id"))
        return user.get("username")
    except Exception as e:
        log.warning("Не удалось получить username %s: %s", payload.get("user_id"), logutil.brief(e))
        return None
