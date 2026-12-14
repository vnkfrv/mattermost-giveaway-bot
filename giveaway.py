"""
Конкурс в канале (§5 TZ.md): публикация анонса, «Я участвую!», счётчик участников.

Публикация идемпотентна и переживает сбои:
- переход scheduled → publishing атомарен, поэтому публикацию начинает ровно один
  обработчик;
- пост анонса несёт метку props.giveaway_id. Если бот упал между созданием поста и
  записью в БД, конкурс остаётся в publishing, и следующий вызов publish ищет пост
  по метке, а не публикует второй. Пост не нашёлся — статус возвращается в
  scheduled, и публикация идёт заново;
- публикации одного конкурса сериализуются его asyncio.Lock: немедленная
  публикация из мастера и шаг планировщика могут совпасть по времени.

Счётчик в анонсе обновляет фоновая задача (refresh_counters), а не ответ на
нажатие: так параллельные нажатия не перезаписывают анонс устаревшим числом.

Завершение (finish) устроено так же: active → drawing атомарно, победители
записываются в БД одной транзакцией до публикации итогов (после сбоя повторного
розыгрыша нет), пост итогов несёт метку giveaway_result_id — после сбоя второй
пост не публикуется. До WINNERS_PREVIEW_LIMIT победителей пост их упоминает,
больше — к нему прикладывается файл со списком. Итоги выходят ответом на анонс
в общей ленте канала, не в треде (props.in_reply_to — свойство Tag; обычный
Mattermost его просто хранит). Сводка организатору в ЛС несёт
метку giveaway_summary_id: повторная попытка (ответ сервера потерялся, бот
перезапустился) сначала ищет её и второй раз не отправляет.
"""

import asyncio
import os
import secrets
import time
from datetime import timedelta

import common
import db
import dispatch
import interactive
import logutil
import render
import report
import texts
import timeutil
from common import run_in_thread
from config import CONTEST_RETENTION_DAYS, IMAGES_DIR, MM_SITE_URL, WINNERS_PREVIEW_LIMIT, log

_UPLOAD_ATTEMPTS = 3
# Свойство поста Tag «ответ на сообщение» в общей ленте: {"id": id поста}.
_IN_REPLY_TO = "in_reply_to"
# Сколько шагов планировщика пытаемся опубликовать итоги, когда Mattermost отвечает,
# но пост не создаётся, прежде чем отдать итоги организатору в ЛС (при явной потере
# доступа к каналу — сразу). Пока Mattermost недоступен, ждём без ограничений:
# перезапуск сервера на несколько минут не должен оставить канал без итогов.
_RESULT_ATTEMPTS = 3
# Сколько шагов пытаемся доставить организатору сводку, прежде чем завершить конкурс
# без неё (сбои, когда Mattermost недоступен целиком, не считаются).
_NOTIFY_ATTEMPTS = 3
# Пауза перед повторной отправкой сводки, с. Отказ бывает и тогда, когда сервер
# сообщение всё же создал (таймаут ответа, ошибка прокси перед MM): ему нужно время
# дописать его, чтобы повтор нашёл его по метке, а не отправил второе.
_NOTIFY_RETRY_SEC = 60
# Сколько последних сообщений лички организатора просматриваем в поисках сводки.
_SUMMARY_SEARCH_DEPTH = 50
# Анонс или пост итогов не создался «по ответу сервера» — раньше чем через столько
# секунд не делаем вывод, что его нет: сервер мог создать его, а ответ потерялся.
_LOST_POST_GRACE_SEC = 60
# Название канала берём из Tag по ID не чаще раза в столько секунд на канал.
_CHANNEL_NAME_TTL_SEC = 60
# Картинка в IMAGES_DIR без конкурса удаляется не раньше, чем через столько секунд.
_ORPHAN_IMAGE_AGE_SEC = 3600
# Размер пачки для проверки победителей через POST /users/ids.
_USERS_BATCH = 200

_locks: dict[int, asyncio.Lock] = {}
_team_names: dict[str, str] = {}
# channel_id -> (название канала ссылкой, time.monotonic() получения).
_channel_names: dict[str, tuple[str, float]] = {}
# (user_id, contest_id) -> time.monotonic() последнего ответа на «Я участвую!» в личку.
_last_join_reply: dict[tuple[str, int], float] = {}
_JOIN_REPLY_REPEAT_SEC = 60
# Сколько ждём отправки ответа в личку, прежде чем ответить на нажатие: если Mattermost
# тормозит, кнопка не должна упасть с «ошибкой интеграции» — письмо дойдёт чуть позже.
_JOIN_DM_WAIT_SEC = 5
# Ссылки на фоновые отправки ответов (иначе задачу может собрать GC).
_background: set[asyncio.Task] = set()
# contest_id -> число участников, которое сейчас нарисовано в анонсе.
_rendered_counts: dict[int, int] = {}
# contest_id -> сколько раз подряд не удалось опубликовать итоги.
_result_failures: dict[int, int] = {}
# contest_id -> чем кончилась публикация итогов (пока ждём доставки сводки организатору).
_result_status: dict[int, str] = {}
# contest_id -> сколько раз не удалось доставить организатору сводку.
_notify_failures: dict[int, int] = {}
# contest_id -> time.monotonic(), раньше которого сводку повторно не отправляем.
_notify_retry_at: dict[int, float] = {}
# contest_id -> time.monotonic(), раньше которого пост итогов повторно не публикуем.
_result_retry_at: dict[int, float] = {}

# Чем кончилась публикация итогов в канале (_post_results; None — повторить позже).
_POSTED = "posted"
_POSTED_NO_FILE = "posted_no_file"   # пост вышел, а файл со списком победителей — нет
_NOT_POSTED = "not_posted"


def register_actions():
    dispatch.register("join", _on_join)


def _lock(contest_id: int) -> asyncio.Lock:
    return _locks.setdefault(contest_id, asyncio.Lock())


async def _sleep(seconds: float):
    """Пауза между повторами (отдельная функция — тесты подменяют её на мгновенную)."""
    await asyncio.sleep(seconds)


def join_action(contest_id: int) -> dict:
    # Постоянный id: анонс перерисовывается счётчиком каждые несколько секунд.
    return interactive.make_action(texts.BTN_JOIN, {"action": "join", "contest_id": contest_id},
                                   style="good", action_id="join")


def _announce_props(c: dict) -> dict:
    # patch_post заменяет props целиком — метку передаём при каждой перерисовке.
    return {"giveaway_id": str(c["id"])}


async def render_announcement(c: dict, count: int, footer: str, with_button: bool) -> bool:
    """Перерисовывает опубликованный анонс (текст, кнопка, метка; файл не трогается).
    Анонс — заголовок и под ним карточка: текст и кнопка в одной рамке; после окончания
    рамка остаётся без кнопки."""
    return await interactive.patch_post(
        c["announce_post_id"],
        render.announce_text(c, count, footer),
        [join_action(c["id"])] if with_button else None,
        props=_announce_props(c),
        card=True,
        heading=render.announce_heading(c),
    )


# ---------------------------------------------------------------------------
# Публикация анонса (§5.2 TZ.md)
# ---------------------------------------------------------------------------

async def publish(contest_id: int):
    """Публикует анонс, если пора; продолжает прерванную публикацию. Безопасно
    вызывать повторно и параллельно — лишнего поста не будет."""
    async with _lock(contest_id):
        c = await db.get_contest(contest_id)
        if c is None:
            return
        if c["status"] == "publishing":
            if not await _recover(c):
                return
            c = await db.get_contest(contest_id)
        if c["status"] != "scheduled":
            return

        now = timeutil.now_utc()
        if timeutil.from_iso(c["start_at"]) > now:
            return
        if timeutil.from_iso(c["end_at"]) <= now:
            await _fail(c, "время окончания наступило, а анонс не опубликован")
            return
        access = await channel_access(c)
        if access is None:
            return  # сбой проверки — попробуем на следующем шаге планировщика
        if not access:
            await _warn_no_access(c)
            return
        if not await db.set_status(contest_id, "scheduled", "publishing"):
            return
        await _post_announcement(c)


async def _post_announcement(c: dict):
    started_ms = int(time.time() * 1000)
    file_ids = None
    if c.get("image_path"):
        file_id = await _upload_image(c)
        file_ids = [file_id] if file_id else None
    try:
        post = await interactive.create_post(
            c["channel_id"],
            render.announce_text(c, 0, texts.ANNOUNCE_FOOTER_ACTIVE),
            [join_action(c["id"])],
            file_ids=file_ids,
            props=_announce_props(c),
            card=True,
            heading=render.announce_heading(c),
        )
    except Exception as e:
        # Пост мог и создаться (таймаут ответа, ошибка прокси) — ищем его по метке.
        await _sleep(interactive.LOST_RESPONSE_CHECK_SEC)
        try:
            found = await _find_announcement(c, started_ms)
        except Exception:  # noqa: BLE001 — не нашли сейчас — проверит следующий шаг
            found = None
        if found is not None:
            log.warning("Конкурс #%s: создание анонса вернуло ошибку (%s), но пост создан (%s)",
                        c["id"], logutil.brief(e), found["id"])
            await _finalize(c, found["id"])
            return
        logutil.warn_throttled(log, f"announce:{c['id']}",
                               "Конкурс #%s: не удалось создать пост анонса: %s — проверю по метке",
                               c["id"], logutil.brief(e))
        return
    logutil.reset_throttle(f"announce:{c['id']}")
    await _finalize(c, post["id"])


async def _finalize(c: dict, post_id: str):
    if not await db.set_status(c["id"], "publishing", "active",
                               announce_post_id=post_id, published_at=timeutil.now_iso()):
        return
    _rendered_counts[c["id"]] = 0
    log.info("Конкурс #%s: анонс опубликован в %s (пост %s)", c["id"], c["channel_name"], post_id)
    permalink = await _permalink(c, post_id)
    end = timeutil.fmt(timeutil.from_iso(c["end_at"]))
    await interactive.send_dm(c["creator_id"], texts.PUBLISHED.format(
        title=c["title"], channel=await channel_title(c), permalink=permalink, end=end))


async def _recover(c: dict) -> bool:
    """Прерванная публикация. Пост с меткой нашёлся — завершаем её (False: делать
    больше нечего). Не нашёлся — возвращаем статус в scheduled (True: публиковать
    заново). Сбой поиска — False, повторим на следующем шаге."""
    try:
        # updated_at — момент перехода в publishing, то есть начала попытки.
        post = await _find_announcement(c, _ms(c["updated_at"]))
    except Exception as e:
        logutil.warn_throttled(log, f"recover:{c['id']}", "Конкурс #%s: не удалось проверить, создан ли анонс: %s",
                               c["id"], logutil.brief(e))
        return False
    if post is not None:
        log.info("Конкурс #%s: анонс найден по метке (пост %s) — публикация завершена", c["id"], post["id"])
        await _finalize(c, post["id"])
        return False
    # В publishing конкурс перешёл прямо перед попыткой (updated_at): если она была
    # недавно, сервер мог ещё не дописать пост — подождём, а не опубликуем второй.
    since_attempt = (timeutil.now_utc() - timeutil.from_iso(c["updated_at"])).total_seconds()
    if since_attempt < _LOST_POST_GRACE_SEC:
        return False
    log.info("Конкурс #%s: анонс по метке не найден — публикую заново", c["id"])
    return await db.set_status(c["id"], "publishing", "scheduled")


def _ms(iso: str) -> int:
    return int(timeutil.from_iso(iso).timestamp() * 1000)


async def _find_announcement(c: dict, since_ms: int) -> dict | None:
    """Анонс конкурса в канале по метке; since_ms — когда началась попытка публикации."""
    try:
        return await interactive.find_own_post(
            c["channel_id"], since_ms,
            lambda post: str((post.get("props") or {}).get("giveaway_id")) == str(c["id"]))
    except common.NOT_AVAILABLE:
        return None  # доступа к каналу нет — значит, и анонса там нет


async def channel_title(c: dict) -> str:
    """Название канала конкурса для сообщений в ЛС: ссылка на канал (render.channel_link).
    Берётся у Tag по ID канала (значит, точно этот канал и актуальное, если канал
    переименовали); не вышло (сбой, бота убрали из канала) — сохранённое при создании."""
    channel_id = c["channel_id"]
    cached = _channel_names.get(channel_id)
    if cached and time.monotonic() - cached[1] < _CHANNEL_NAME_TTL_SEC:
        return cached[0]
    team, name, slug = _team_names.get(c.get("team_id")), None, None
    try:
        channel = await run_in_thread(common.get_channel, channel_id) or {}
        name, slug = channel.get("display_name") or None, channel.get("name") or None
        team = await team_name(c.get("team_id"))
    except Exception as e:  # noqa: BLE001 — покажем сохранённое название
        logutil.warn_throttled(log, f"chname:{channel_id}", "Не удалось получить название канала %s: %s",
                               channel_id, logutil.brief(e))
    slug = slug or c.get("channel_name")
    if not name:
        return render.channel_link(c.get("channel_display_name") or c.get("channel_name") or channel_id, team, slug)
    title = render.channel_link(name, team, slug)
    _channel_names[channel_id] = (title, time.monotonic())
    return title


async def channel_access(c: dict) -> bool | None:
    """True — бот в канале и канал не в архиве; False — доступа нет; None — сбой проверки."""
    key = f"access:{c['id']}"
    try:
        channel = await run_in_thread(common.get_channel, c["channel_id"])
        if not channel or channel.get("delete_at"):
            return False
        member = await run_in_thread(common.get_channel_member, c["channel_id"], common.BOT_ID)
    except Exception as e:
        # Пока MM недоступен, проверка повторяется каждые 10 с — в лог раз в 5 мин.
        logutil.warn_throttled(log, key, "Конкурс #%s: не удалось проверить доступ к каналу %s: %s",
                               c["id"], c["channel_id"], logutil.brief(e))
        return None
    logutil.reset_throttle(key)
    return member is not None


async def _warn_no_access(c: dict):
    if not await db.set_flag_once(c["id"], "access_warned"):
        return
    log.warning("Конкурс #%s: нет доступа к каналу %s — анонс ждёт", c["id"], c["channel_id"])
    await interactive.send_dm(c["creator_id"], texts.PUBLISH_BLOCKED.format(
        title=c["title"], channel=await channel_title(c), end=timeutil.fmt(timeutil.from_iso(c["end_at"]))))


async def _fail(c: dict, reason: str):
    if not await db.set_status(c["id"], "scheduled", "failed", fail_reason=reason):
        return
    log.warning("Конкурс #%s не состоялся: %s", c["id"], reason)
    await interactive.send_dm(c["creator_id"], texts.FAILED.format(
        title=c["title"], end=timeutil.fmt(timeutil.from_iso(c["end_at"]))))


async def _upload_image(c: dict) -> str | None:
    path = os.path.join(IMAGES_DIR, c["image_path"])
    if not os.path.exists(path):
        log.warning("Конкурс #%s: файл картинки %s не найден — анонс без картинки", c["id"], path)
        return None
    for attempt in range(1, _UPLOAD_ATTEMPTS + 1):
        file_id = await interactive.upload_file(c["channel_id"], path)
        if file_id:
            return file_id
        if attempt < _UPLOAD_ATTEMPTS:
            await _sleep(attempt)
    log.warning("Конкурс #%s: картинку загрузить не удалось — анонс без картинки", c["id"])
    return None


async def _permalink(c: dict, post_id: str) -> str:
    team = await team_name(c.get("team_id"))
    # /_redirect/pl/ MM сам перенаправит в нужную команду, если её имя неизвестно.
    return f"{MM_SITE_URL}/{team or '_redirect'}/pl/{post_id}"


async def team_name(team_id: str | None) -> str | None:
    if not team_id:
        return None
    if team_id not in _team_names:
        try:
            team = await run_in_thread(common.get_team, team_id)
        except Exception as e:
            log.warning("Не удалось получить команду %s: %s", team_id, logutil.brief(e))
            return None
        if not team or not team.get("name"):
            return None
        _team_names[team_id] = team["name"]
    return _team_names[team_id]


# ---------------------------------------------------------------------------
# «Я участвую!» (§5.3 TZ.md)
# ---------------------------------------------------------------------------

def _ephemeral(text: str) -> dict:
    return {"ephemeral_text": text}


async def _on_join(payload: dict) -> dict:
    """«Я участвую!»: ответ — сообщением в личку нажавшему, в канале ничего не появляется
    (изм. 2026-10-28). Не удалось написать в личку — тогда эфемерный ответ под кнопкой."""
    user_id = payload.get("user_id") or ""
    try:
        text = await _join(payload)
    except Exception as e:
        log.error("Ошибка «Я участвую!» (%s): %s", user_id, logutil.brief(e),
                  exc_info=logutil.tracebacks_enabled())
        text = texts.GENERIC_ERROR
    if text is None:
        return {}
    task = asyncio.create_task(interactive.send_dm(user_id, text))
    _background.add(task)
    task.add_done_callback(_background.discard)
    done, _ = await asyncio.wait({task}, timeout=_JOIN_DM_WAIT_SEC)
    if not done:
        return {}  # Mattermost отвечает медленно — ответ уйдёт в личку, как только сможет
    if task.exception() is None and task.result():
        return {}
    return _ephemeral(text)  # в личку написать не вышло — хотя бы ответ под кнопкой


async def _join(payload: dict) -> str | None:
    """Записывает участника; текст ответа или None — промолчать (повторное нажатие
    вскоре после ответа: «закликивание» не превращается в поток сообщений в личку)."""
    user_id = payload.get("user_id") or ""
    try:
        contest_id = int((payload.get("context") or {}).get("contest_id"))
    except (TypeError, ValueError):
        return _once(user_id, -1, texts.JOIN_GONE)

    c = await db.get_contest(contest_id)
    now = timeutil.now_utc()
    # Удалён из БД, отменён, удалён организатором, не состоялся — анонса в канале нет
    # (или не должно быть): «недоступен», а не «приём завершён».
    if c is None or c["status"] in ("cancelled", "failed"):
        return _once(user_id, contest_id, texts.JOIN_GONE)
    end_at = timeutil.from_iso(c["end_at"])
    if c["status"] == "publishing" and end_at > now:
        # Анонс уже в канале, а запись о публикации ещё нет (ответ сервера потерялся,
        # бот перезапускался) — это до шага планировщика: «приём завершён» здесь неправда.
        return _once(user_id, contest_id, texts.JOIN_RETRY.format(title=c["title"]))
    if c["status"] != "active" or end_at <= now:
        return _once(user_id, contest_id, texts.JOIN_CLOSED.format(title=c["title"]))
    # Повторные нажатия (в том числе «закликивание» кнопки) не нагружают Mattermost.
    if await db.is_participant(contest_id, user_id):
        return _once(user_id, contest_id, texts.JOIN_ALREADY.format(title=c["title"]))

    try:
        member = await run_in_thread(common.get_channel_member, c["channel_id"], user_id)
    except Exception as e:
        log.warning("Конкурс #%s: не удалось проверить членство %s: %s", contest_id, user_id, logutil.brief(e))
        return texts.JOIN_RETRY.format(title=c["title"])
    if member is None:
        return _once(user_id, contest_id, texts.JOIN_NOT_MEMBER.format(title=c["title"]))

    username = payload.get("user_name") or await _username(user_id)
    if await db.add_participant(contest_id, user_id, username, timeutil.to_iso(now)):
        log.info("Конкурс #%s: новый участник %s (@%s)", contest_id, user_id, username)
        _remember_reply((user_id, contest_id), time.monotonic())
        return texts.JOIN_OK.format(title=c["title"], permalink=await _permalink(c, c["announce_post_id"]),
                                    end_date=timeutil.fmt_date(end_at),
                                    end_time=timeutil.fmt_time(end_at))
    if await db.is_participant(contest_id, user_id):
        return _once(user_id, contest_id, texts.JOIN_ALREADY.format(title=c["title"]))
    return _once(user_id, contest_id, texts.JOIN_CLOSED.format(title=c["title"]))  # приём закрылся между проверкой и записью


def _once(user_id: str, contest_id: int, text: str) -> str | None:
    """Повторный ответ тому же человеку по тому же розыгрышу — не чаще раза в
    _JOIN_REPLY_REPEAT_SEC; чаще — None (промолчать)."""
    key = (user_id, contest_id)
    now = time.monotonic()
    if now - _last_join_reply.get(key, float("-inf")) < _JOIN_REPLY_REPEAT_SEC:
        return None
    _remember_reply(key, now)
    return text


def _remember_reply(key: tuple[str, int], now: float):
    # Старые отметки не нужны: чистим, чтобы словарь не рос месяцами.
    if len(_last_join_reply) >= 10000:
        for k in [k for k, t in _last_join_reply.items() if now - t >= _JOIN_REPLY_REPEAT_SEC]:
            del _last_join_reply[k]
    _last_join_reply[key] = now


async def _username(user_id: str) -> str:
    try:
        user = await run_in_thread(common.driver.users.get_user, user_id)
        return user.get("username") or user_id
    except Exception as e:
        log.warning("Не удалось получить username %s: %s", user_id, logutil.brief(e))
        return user_id


# ---------------------------------------------------------------------------
# Счётчик участников в анонсе (§5.4 TZ.md)
# ---------------------------------------------------------------------------

async def refresh_counters():
    """Перерисовывает анонсы, где число участников изменилось с прошлой отрисовки.
    После перезапуска бота (память пуста) каждый активный анонс перерисуется один раз.

    Перерисовка идёт под замком конкурса с повторной проверкой статуса: иначе
    запоздавший патч счётчика мог бы вернуть кнопку на уже закрытый анонс."""
    for c in await db.active_with_counts():
        if _rendered_counts.get(c["id"]) == c["participants"]:
            continue
        async with _lock(c["id"]):
            current = await db.get_contest(c["id"])
            if current is None or current["status"] != "active":
                continue
            count = await db.count_participants(c["id"])
            # Запоминаем число и при неудаче: если анонс удалили вручную (или бота
            # убрали из канала), иначе повторяли бы правку каждые 5 с. Временный
            # сбой исправит следующая перерисовка — при новом участнике.
            _rendered_counts[c["id"]] = count
            await render_announcement(current, count, texts.ANNOUNCE_FOOTER_ACTIVE, with_button=True)


# ---------------------------------------------------------------------------
# Завершение: розыгрыш и итоги (§5.5–5.6 TZ.md)
# ---------------------------------------------------------------------------

async def finish(contest_id: int):
    """Закрывает приём, проводит розыгрыш и публикует итоги, если пора; продолжает
    прерванное завершение (статус drawing). Безопасно вызывать повторно."""
    async with _lock(contest_id):
        c = await db.get_contest(contest_id)
        if c is None:
            return
        if c["status"] == "active":
            if timeutil.from_iso(c["end_at"]) > timeutil.now_utc():
                return
            if not await db.set_status(contest_id, "active", "drawing"):
                return
            log.info("Конкурс #%s: приём заявок закрыт", contest_id)
            c = await db.get_contest(contest_id)
        if c["status"] != "drawing":
            return
        if await _announcement_gone(c):
            await _drop_without_results(c)
            return

        winners = await _ensure_winners(c)
        if winners is None:
            return  # MM недоступен — розыгрыш позже: нужна проверка деактивированных
        usernames = [w["username"] for w in winners]
        participants = await db.count_participants(contest_id)
        status = _result_status.get(contest_id)
        if status is None:
            if time.monotonic() < _result_retry_at.get(contest_id, 0):
                return  # прошлая попытка «не удалась» недавно — пост мог ещё дописываться
            status = await _post_results(c, winners, usernames, participants)
        if status is None:
            _result_retry_at[contest_id] = time.monotonic() + _LOST_POST_GRACE_SEC
            return  # временный сбой — повторим позже
        _result_status[contest_id] = status
        if time.monotonic() < _notify_retry_at.get(contest_id, 0):
            return  # ждём, пока сервер допишет сводку прошлой попытки (если он её всё же создал)
        if c.get("announce_post_id"):
            await render_announcement(c, participants, texts.ANNOUNCE_FOOTER_CLOSED, with_button=False)
        # Сводку организатору — ДО перехода в finished: не дошла (Mattermost моргнул,
        # бот перезапустился) — повторим позже. Повтор не дублирует: сводка несёт метку,
        # и перед отправкой бот ищет её в личке организатора.
        if not await _notify_creator(c, winners, usernames, participants, status):
            _notify_retry_at[contest_id] = time.monotonic() + _NOTIFY_RETRY_SEC
            if not await _mm_reachable():
                logutil.warn_throttled(log, f"notify:{contest_id}", "Конкурс #%s: сводка организатору не "
                                       "доставлена — Mattermost недоступен, повторю", contest_id)
                return
            failures = _notify_failures[contest_id] = _notify_failures.get(contest_id, 0) + 1
            if failures < _NOTIFY_ATTEMPTS:
                log.warning("Конкурс #%s: сводка организатору не доставлена (попытка %d из %d) — повторю",
                            contest_id, failures, _NOTIFY_ATTEMPTS)
                return
            log.error("Конкурс #%s: сводку организатору %s доставить не удалось — завершаю без неё",
                      contest_id, c["creator_id"])
        if not await db.set_status(contest_id, "drawing", "finished", finished_at=timeutil.now_iso()):
            return
        _forget(contest_id)
        logutil.reset_throttle(f"results:{contest_id}")
        logutil.reset_throttle(f"notify:{contest_id}")
        log.info("Конкурс #%s завершён: участников %d, победителей %d, итоги в канале: %s",
                 contest_id, participants, len(winners), "НЕТ" if status == _NOT_POSTED else "да")


async def _announcement_gone(c: dict) -> bool:
    """Анонс удалили из канала не через бота (изм. 2026-10-28)? Проверяем, пока итоги не
    опубликованы. Выяснить не удалось (сбой MM, нет доступа) — False: идём обычным путём."""
    if not c.get("announce_post_id") or c.get("result_post_id") or c["id"] in _result_status:
        return False
    if await interactive.post_exists(c["announce_post_id"]) is not False:
        return False
    # Итоги могли успеть выйти до перезапуска бота (а result_post_id — не записаться):
    # тогда это не «удалённый анонс», а обычное завершение.
    try:
        return await _find_result_post(c) is None
    except Exception:  # noqa: BLE001 — не выяснили — обычный путь
        return False


async def _drop_without_results(c: dict):
    """Анонса в канале нет — итоги не подводим, в канале молчим, организатору одна строка."""
    if not await db.set_status(c["id"], "drawing", "cancelled", cancelled_at=timeutil.now_iso(),
                               fail_reason="announce_deleted"):
        return
    _forget(c["id"])
    log.info("Конкурс #%s: анонс %s удалён из канала — итоги не подводятся", c["id"], c["announce_post_id"])
    if not await interactive.send_dm(c["creator_id"], texts.ANNOUNCE_GONE.format(title=c["title"],
                                                                                 channel=await channel_title(c))):
        log.warning("Конкурс #%s: организатору не доставлено, что анонс удалён", c["id"])


async def delete_contest(contest_id: int) -> bool | None:
    """«Удалить розыгрыш» из «Мои конкурсы»: идущий розыгрыш снимается без итогов, анонс
    удаляется из канала. None — розыгрыш уже не идёт (удалить нельзя); False — розыгрыш
    снят, но пост анонса удалить не удалось; True — всё сделано."""
    async with _lock(contest_id):
        c = await db.get_contest(contest_id)
        if c is None or not await db.set_status(contest_id, "active", "cancelled", cancelled_at=timeutil.now_iso(),
                                                fail_reason="deleted"):
            return None
        _forget(contest_id)
        log.info("Конкурс #%s удалён организатором %s", contest_id, c["creator_id"])
        # Пост удалён — забываем его id. Не удалось (или бот упал до удаления) — id
        # остаётся, и уборка будет пытаться удалить анонс снова (retry_deleted_announcements).
        if not await interactive.delete_post(c.get("announce_post_id")):
            return False
        await db.clear_announce_post(contest_id)
        return True


async def retry_deleted_announcements():
    """Шаг уборки: анонсы удалённых организатором розыгрышей, которые не удалось убрать
    из канала сразу (нет прав, сбой, перезапуск бота посередине), — пробуем снова."""
    for c in await db.deleted_with_announcement():
        if await interactive.delete_post(c["announce_post_id"], quiet=True):
            await db.clear_announce_post(c["id"])
            log.info("Конкурс #%s: анонс удалённого розыгрыша убран из канала", c["id"])
        else:
            logutil.warn_throttled(log, f"undelete:{c['id']}", "Конкурс #%s: анонс удалённого розыгрыша "
                                   "всё ещё не удаётся убрать из канала (пост %s)", c["id"], c["announce_post_id"],
                                   every=3600)


async def purge_old_contests():
    """Шаг уборки: конкурсы, закончившиеся больше CONTEST_RETENTION_DAYS назад, удаляются
    из БД вместе с участниками, победителями и картинкой анонса (изм. 2026-10-28).
    Старые кнопки на них дальше отвечают «розыгрыш недоступен» / «действие устарело»."""
    cutoff = timeutil.to_iso(timeutil.now_utc() - timedelta(days=CONTEST_RETENTION_DAYS))
    rows = await db.purge_old_contests(cutoff)
    for r in rows:
        _forget(r["id"])
        _locks.pop(r["id"], None)
        if r.get("image_path"):
            _remove_contest_image(r["image_path"])
    if rows:
        log.info("Уборка: удалено конкурсов старше %d дн.: %d (#%s)", CONTEST_RETENTION_DAYS, len(rows),
                 ", #".join(str(r["id"]) for r in rows[:20]) + (" …" if len(rows) > 20 else ""))
    # Подстраховка: всё в IMAGES_DIR, на что не ссылается ни один конкурс (например, бот
    # упал между удалением строки и файла), убирается через час.
    await _remove_orphan_contest_images()


def _remove_contest_image(rel: str):
    try:
        os.remove(os.path.join(IMAGES_DIR, rel))
    except FileNotFoundError:
        pass
    except OSError as e:
        log.warning("Не удалось удалить картинку %s: %s", rel, logutil.brief(e))


async def _remove_orphan_contest_images():
    referenced = await db.contest_image_paths()
    now = time.time()
    try:
        names = [n for n in os.listdir(IMAGES_DIR) if os.path.isfile(os.path.join(IMAGES_DIR, n))]
    except OSError as e:
        log.warning("Не удалось просмотреть %s: %s", IMAGES_DIR, logutil.brief(e))
        return
    for name in names:
        path = os.path.join(IMAGES_DIR, name)
        try:
            # Свежие не трогаем: картинку нового конкурса копируют до коммита его строки.
            if name not in referenced and now - os.path.getmtime(path) > _ORPHAN_IMAGE_AGE_SEC:
                os.remove(path)
                log.info("Уборка: удалена картинка без конкурса %s", name)
        except OSError as e:
            log.warning("Не удалось удалить картинку %s: %s", name, logutil.brief(e))


def _forget(contest_id: int):
    for state in (_rendered_counts, _result_failures, _result_status, _notify_failures, _notify_retry_at,
                  _result_retry_at):
        state.pop(contest_id, None)


async def _ensure_winners(c: dict) -> list[dict] | None:
    """Победители конкурса: уже сохранённые или новый розыгрыш (сохраняется сразу).
    None — Mattermost недоступен: розыгрыш откладываем, иначе не проверить, кто из
    выбранных деактивирован (они заменяются следующими)."""
    existing = await db.list_winners(c["id"])
    if existing:
        return existing
    participants = await db.list_participants(c["id"])
    k = min(c["winners_count"], len(participants))
    if k == 0:
        log.info("Конкурс #%s: участников нет — победителей не будет", c["id"])
        return []
    if not await _mm_reachable():
        logutil.warn_throttled(log, f"draw:{c['id']}", "Конкурс #%s: Mattermost недоступен — розыгрыш "
                               "отложен до восстановления связи", c["id"])
        return None

    # Случайная перестановка (криптостойкий генератор) и проход по ней: первые k
    # активных — победители, деактивированных заменяют следующие по порядку.
    pool = list(participants)
    secrets.SystemRandom().shuffle(pool)
    chosen: list[dict] = []
    replaced = 0
    pos = 0
    while len(chosen) < k and pos < len(pool):
        batch = pool[pos:pos + (k - len(chosen))]
        pos += len(batch)
        inactive, usernames = await _check_users(batch)
        for p in batch:
            if p["user_id"] in inactive:
                replaced += 1
            else:
                # Username мог смениться после участия — упоминаем актуальный.
                chosen.append({**p, "username": usernames.get(p["user_id"]) or p["username"]})
    await db.save_winners(c["id"], chosen)
    log.info("Конкурс #%s: розыгрыш — %d победителей из %d участников (заменено деактивированных: %d)",
             c["id"], len(chosen), len(participants), replaced)
    return await db.list_winners(c["id"])


async def _check_users(batch: list[dict]) -> tuple[set[str], dict[str, str]]:
    """(user_id деактивированных (delete_at > 0), актуальные username по user_id).
    Если пачку проверить не удалось, её пользователи считаются активными (исключаем
    только при достоверном признаке), а username остаются из заявки."""
    ids = [p["user_id"] for p in batch]
    inactive: set[str] = set()
    usernames: dict[str, str] = {}
    for i in range(0, len(ids), _USERS_BATCH):
        chunk = ids[i:i + _USERS_BATCH]
        try:
            users = await run_in_thread(common.get_users_by_ids, chunk)
        except Exception as e:
            log.warning("Не удалось проверить %d пользователей (деактивация, username): %s",
                        len(chunk), logutil.brief(e))
            continue
        for u in users or []:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            if u.get("delete_at"):
                inactive.add(u["id"])
            if u.get("username"):
                usernames[u["id"]] = u["username"]
    return inactive, usernames


async def _post_results(c: dict, winners: list[dict], usernames: list[str], participants: int) -> str | None:
    """Публикует итоги, возвращает _POSTED / _POSTED_NO_FILE / _NOT_POSTED (не получилось
    и ждать больше нечего: доступа нет или исчерпаны попытки) или None (временный сбой)."""
    marker = {"giveaway_result_id": str(c["id"])}
    try:
        main_id = c.get("result_post_id") or await _find_result_post(c)
        status = _POSTED
        if not main_id:
            file_ids = None
            if render.needs_winners_file(usernames, WINNERS_PREVIEW_LIMIT):
                file_id = await _upload_winners_file(c, winners)
                if file_id:
                    file_ids = [file_id]
                else:
                    status = _POSTED_NO_FILE
            text = render.results_text(c, usernames, participants, WINNERS_PREVIEW_LIMIT,
                                       file_attached=status == _POSTED)
            props = dict(marker)
            if c.get("announce_post_id"):
                props[_IN_REPLY_TO] = {"id": c["announce_post_id"]}
            main_id = await _create_results_post(c, text, file_ids, props)
        if main_id != c.get("result_post_id"):
            await db.set_result_post(c["id"], main_id)
        log.info("Конкурс #%s: итоги опубликованы (пост %s%s)", c["id"], main_id,
                 ", без файла победителей" if status == _POSTED_NO_FILE else "")
        return status
    except Exception as e:
        access = await channel_access(c)
        if access is None:
            # Mattermost недоступен целиком — это не провал публикации: ждём, сколько нужно.
            logutil.warn_throttled(log, f"results:{c['id']}", "Конкурс #%s: итоги пока не опубликованы — "
                                   "Mattermost недоступен (%s), повторю", c["id"], logutil.brief(e))
            return None
        failures = _result_failures[c["id"]] = _result_failures.get(c["id"], 0) + 1
        if access is False or failures >= _RESULT_ATTEMPTS:
            log.error("Конкурс #%s: итоги в канал не опубликованы (попыток %d, доступ: %s): %s",
                      c["id"], failures, access, logutil.brief(e))
            return _NOT_POSTED
        log.warning("Конкурс #%s: не удалось опубликовать итоги (попытка %d из %d): %s — повторю",
                    c["id"], failures, _RESULT_ATTEMPTS, logutil.brief(e))
        return None


async def _create_results_post(c: dict, text: str, file_ids: list | None, props: dict) -> str:
    """Создаёт пост итогов и возвращает его id; ошибку пробрасывает. Если сервер отказал
    (400/403/404), а анонс на месте, итоги уходят обычным постом: ответ — оформление, итоги
    важнее. Анонс удалили только что — ошибка уходит наверх, и на следующем шаге finish
    снимет конкурс молча (_announcement_gone)."""
    started_ms = int(time.time() * 1000)
    try:
        return (await interactive.create_post(c["channel_id"], text, file_ids=file_ids, props=props))["id"]
    except Exception as e:
        # Сервер мог создать пост, а ответ потерялся — ищем его по тексту.
        main_id = await interactive.created_despite_error(c["channel_id"], text, None, started_ms)
        if main_id:
            log.warning("Конкурс #%s: публикация итогов вернула ошибку (%s), но пост создан (%s)",
                        c["id"], logutil.brief(e), main_id)
            return main_id
        if _IN_REPLY_TO not in props or not isinstance(e, common.NOT_AVAILABLE):
            raise
        if await interactive.post_exists(c["announce_post_id"]) is False:
            raise
        log.warning("Конкурс #%s: сервер не принял итоги ответом на анонс (%s) — публикую обычным постом",
                    c["id"], logutil.brief(e))
        plain = {k: v for k, v in props.items() if k != _IN_REPLY_TO}
        return await _create_results_post(c, text, file_ids, plain)


async def _upload_winners_file(c: dict, winners: list[dict]) -> str | None:
    """Загружает в канал CSV со списком победителей для поста итогов; None — не вышло.
    Если и пост не опубликуется (MM недоступен), всё повторится на следующем шаге."""
    name, data = report.public_csv_filename(c["id"]), report.public_winners_csv(winners)
    for attempt in range(1, _UPLOAD_ATTEMPTS + 1):
        file_id = await interactive.upload_bytes(c["channel_id"], name, data)
        if file_id:
            return file_id
        if attempt < _UPLOAD_ATTEMPTS:
            await _sleep(attempt)
    log.warning("Конкурс #%s: файл победителей к итогам не загружен — пост выйдет без него", c["id"])
    return None


async def _find_result_post(c: dict) -> str | None:
    """id поста итогов по метке. Итоги публикуются только после окончания приёма (end_at)."""
    try:
        post = await interactive.find_own_post(
            c["channel_id"], _ms(c["end_at"]),
            lambda p: not p.get("root_id")
            and str((p.get("props") or {}).get("giveaway_result_id")) == str(c["id"]))
    except common.NOT_AVAILABLE:
        return None
    return post["id"] if post else None


async def _mm_reachable() -> bool:
    """Отвечает ли Mattermost вообще (отличаем «сервер лежит» от «отказал в операции»)."""
    try:
        await run_in_thread(common.driver.users.get_user, "me")
        return True
    except Exception:  # noqa: BLE001 — любой сбой = недоступен
        return False


async def _summary_sent(c: dict, channel_id: str) -> bool:
    """Есть ли уже в личке организатора сводка этого конкурса (по метке
    props.giveaway_summary_id). Сбой поиска = «нет»: тогда сводка отправится."""
    try:
        resp = await run_in_thread(common.driver.posts.get_posts_for_channel, channel_id,
                                   params={"per_page": _SUMMARY_SEARCH_DEPTH})
    except Exception as e:
        log.warning("Конкурс #%s: не удалось проверить, отправлена ли сводка: %s", c["id"], logutil.brief(e))
        return False
    posts = resp.get("posts") or {}
    for post_id in resp.get("order") or []:
        post = posts.get(post_id) or {}
        if post.get("user_id") == common.BOT_ID and \
                str((post.get("props") or {}).get("giveaway_summary_id")) == str(c["id"]):
            return True
    return False


async def _notify_creator(c: dict, winners: list[dict], usernames: list[str], participants: int,
                          status: str) -> bool:
    """Сводка итогов организатору в ЛС (+ полный CSV). True — сообщение доставлено
    (в том числе раньше: сводка с меткой этого конкурса уже есть в личке)."""
    channel_id = await interactive.dm_channel(c["creator_id"])
    if not channel_id:
        return False
    if await _summary_sent(c, channel_id):
        log.info("Конкурс #%s: сводка организатору уже в личке — повторно не отправляю", c["id"])
        return True
    text = render.creator_summary(c, usernames, participants, WINNERS_PREVIEW_LIMIT)
    warning = None
    if status == _NOT_POSTED:
        warning = texts.RESULTS_NOT_POSTED if winners else texts.RESULTS_NOT_POSTED_NO_FILE
    elif status == _POSTED_NO_FILE:
        warning = texts.RESULTS_FILE_NOT_ATTACHED
    if warning:
        text = warning.format(channel=await channel_title(c)) + "\n\n" + text
    file_ids = None
    if winners:
        file_id = await interactive.upload_bytes(channel_id, report.csv_filename(c["id"]), report.winners_csv(winners))
        if file_id:
            file_ids = [file_id]
        else:
            log.warning("Конкурс #%s: CSV победителей не загружен — сводка уйдёт без файла", c["id"])
    marker = {"giveaway_summary_id": str(c["id"])}
    return await interactive.send(channel_id, text, file_ids=file_ids, props=marker) is not None
