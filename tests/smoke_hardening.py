"""Smoke-тест исправлений комплексного ревью 2026-10-20 (сбои Mattermost, гонки, злоупотребления).
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_hardening.py"""

import asyncio
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_hard_")
os.environ.update({
    "URL": "mm.example.local", "BOT_TOKEN": "tok", "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087", "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"), "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

from PIL import Image  # noqa: E402
from mattermostdriver.exceptions import NotEnoughPermissions, ResourceNotFound  # noqa: E402

import common  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import http_server  # noqa: E402
import image_utils  # noqa: E402
import interactive  # noqa: E402
import main  # noqa: E402
import health  # noqa: E402
import preflight  # noqa: E402
import scheduler  # noqa: E402
import ssl_patch  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402
import wizard  # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}  {detail}")


BOT = "bot0000000000000000000000x"
ORG = "org0000000000000000000000x"
GOOD = "a" * 26


class MMDown(ConnectionError):
    pass


class State:
    mm_down = False          # весь Mattermost не отвечает
    dm_fail = False          # не создаются посты в ЛС (при живом MM)
    dm_lost_response = False  # пост в ЛС создаётся, но ответ до бота не доходит (таймаут, 504 прокси)
    chan_lost_response = False  # то же для постов в канале (анонс, итоги)
    slow_server = False       # «потерянный» пост становится виден не сразу, а после flush()


class FakePosts:
    def __init__(self):
        self.posts, self.order, self.n = {}, [], 0
        self.pending = []  # созданные «медленным сервером» и пока не видимые посты

    def create_post(self, options):
        if State.mm_down:
            raise MMDown("Connection refused")
        is_dm = str(options.get("channel_id", "")).startswith("dm-")
        if State.dm_fail and is_dm:
            raise NotEnoughPermissions("нельзя писать в ЛС")
        self.n += 1
        pid = f"p{self.n}"
        post = {"id": pid, "user_id": BOT, "root_id": options.get("root_id", ""),
                "create_at": int(time.time() * 1000), "delete_at": 0, **options}
        lost = (State.dm_lost_response and is_dm) or (State.chan_lost_response and not is_dm)
        if lost and State.slow_server:
            self.pending.append(post)
            raise MMDown("Read timed out (пост на сервере создаётся)")
        self.posts[pid] = post
        self.order.append(pid)
        if lost:
            raise MMDown("Read timed out (пост на сервере создан)")
        return dict(post)

    def flush(self):
        """«Медленный сервер» дописал посты."""
        for post in self.pending:
            self.posts[post["id"]] = post
            self.order.append(post["id"])
        self.pending = []

    def patch_post(self, post_id, options=None):
        if State.mm_down:
            raise MMDown("Connection refused")
        if post_id not in self.posts:
            raise ResourceNotFound("пост удалён")
        self.posts[post_id].update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def get_posts_for_channel(self, channel_id, params=None):
        if State.mm_down:
            raise MMDown("Connection refused")
        since = (params or {}).get("since")
        ids = [p for p in self.order if self.posts[p]["channel_id"] == channel_id
               and (since is None or self.posts[p]["create_at"] >= since)][::-1]
        return {"order": ids, "posts": {p: self.posts[p] for p in ids}}

    def in_channel(self, ch):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == ch]


class FakeChannels:
    def __init__(self):
        self.member_calls = 0

    def get_channel(self, cid):
        if State.mm_down:
            raise MMDown("Connection refused")
        return {"id": cid, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0}

    def get_channel_member(self, cid, uid):
        if State.mm_down:
            raise MMDown("Connection refused")
        self.member_calls += 1
        return {"user_id": uid, "roles": "channel_user channel_admin"}

    def create_direct_message_channel(self, ids):
        if State.mm_down:
            raise MMDown("Connection refused")
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class FakeFiles:
    def __init__(self):
        self.files = {}

    def get_file_metadata(self, fid):
        return self.files[fid][0]

    def get_file(self, fid):
        if self.files[fid][1] is None:
            raise MMDown("обрыв при скачивании")

        class R:
            content = self.files[fid][1]
        return R()

    def upload_file(self, channel_id, files):
        if State.mm_down:
            raise MMDown("Connection refused")
        return {"file_infos": [{"id": "up"}]}


class FakeUsers:
    def get_user(self, uid):
        if State.mm_down:
            raise MMDown("Connection refused")
        return {"id": BOT if uid == "me" else uid, "username": uid}

    def get_users_by_ids(self, options=None):
        if State.mm_down:
            raise MMDown("Connection refused")
        return [{"id": u, "username": u, "delete_at": 0} for u in options]


class FakeTeams:
    def get_team(self, tid):
        return {"id": tid, "name": "team1"}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.files = FakePosts(), FakeChannels(), FakeFiles()
        self.users, self.teams = FakeUsers(), FakeTeams()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)


async def no_sleep(_):
    return None
giveaway._sleep = no_sleep
giveaway._NOTIFY_RETRY_SEC = 0  # в тестах повтор сводки — на следующем шаге (кроме test_summary_once)


def jpeg(size=(60, 40)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buf, "JPEG")
    return buf.getvalue()


fake.files.files["img"] = ({"extension": "jpg", "mime_type": "image/jpeg", "size": 900}, jpeg())
fake.files.files["broken_dl"] = ({"extension": "jpg", "mime_type": "image/jpeg", "size": 900}, None)

_n = 0


async def make_contest(status="active", end_in=timedelta(hours=1), winners=2, n_participants=3, creator=ORG):
    global _n
    _n += 1
    now = timeutil.now_utc()
    t = timeutil.now_iso()
    row = {"creator_id": creator, "creator_username": "org", "title": f"приза {_n}", "prize": "Описание",
           "channel_id": GOOD, "channel_name": "general", "team_id": "t1", "start_mode": "scheduled",
           "start_at": timeutil.to_iso(now - timedelta(minutes=5)), "end_at": timeutil.to_iso(now + end_in),
           "winners_count": winners, "status": status, "created_at": t, "updated_at": t}
    if status == "active":
        row["announce_post_id"] = fake.posts.create_post({"channel_id": GOOD, "message": "анонс",
                                                          "props": {"giveaway_id": "x"}})["id"]
    cid = await db.create_contest(row, "nobody")
    async with db.transaction() as c:
        await c.executemany("INSERT INTO participants VALUES (?, ?, ?, ?)",
                            [(cid, f"u{_n}_{i}", f"u{_n}_{i}", t) for i in range(n_participants)])
    return cid


async def close(cid):
    await db.execute("UPDATE contests SET end_at = ? WHERE id = ?",
                     (timeutil.to_iso(timeutil.now_utc() - timedelta(seconds=1)), cid))


def results_posts(cid):
    return [p for p in fake.posts.posts.values()
            if str((p.get("props") or {}).get("giveaway_result_id")) == str(cid)]


def dms():
    return fake.posts.in_channel(f"dm-{ORG}")


async def status(cid):
    return (await db.get_contest(cid))["status"]


# ---------------------------------------------------------------------------

async def test_dirty_read():
    print("БД: чтение не видит незакоммиченную транзакцию")
    await db.execute("CREATE TABLE IF NOT EXISTS t_probe (x INTEGER)")
    seen = []
    started = asyncio.Event()

    async def writer():
        try:
            async with db.transaction() as c:
                await c.execute("INSERT INTO t_probe VALUES (1)")
                started.set()
                await asyncio.sleep(0.2)
                raise RuntimeError("откат")
        except RuntimeError:
            pass

    async def reader():
        await started.wait()
        seen.append(await db.fetchval("SELECT COUNT(*) FROM t_probe"))

    await asyncio.gather(writer(), reader())
    check("пока транзакция открыта, чтение ждёт и видит итог после отката (0)", seen == [0], str(seen))


async def test_results_outage():
    print("Итоги: Mattermost лежит дольше трёх шагов — итоги всё равно выходят")
    cid = await make_contest()
    await close(cid)
    State.mm_down = True
    for _ in range(6):
        await scheduler.tick()
    still = await status(cid)
    State.mm_down = False
    check("6 шагов без связи → конкурс ждёт в drawing, итоги не «сданы»", still == "drawing" and not results_posts(cid))
    await scheduler.tick()
    check("связь вернулась → итоги в канале, сводка организатору, finished",
          await status(cid) == "finished" and len(results_posts(cid)) == 1
          and dms() and dms()[-1]["message"].startswith("🏁 Розыгрыш"))


async def test_notify_retry():
    print("Сводка организатору: не дошла — повтор, итоги второй раз не публикуются")
    cid = await make_contest()
    await close(cid)
    State.dm_fail = True
    await scheduler.tick()
    s1 = await status(cid)
    State.dm_fail = False
    await scheduler.tick()
    check("ЛС не создалась → остаёмся в drawing", s1 == "drawing")
    check("следующий шаг: сводка дошла, finished, пост итогов один",
          await status(cid) == "finished" and len(results_posts(cid)) == 1
          and dms()[-1]["message"].startswith("🏁 Розыгрыш"))

    cid = await make_contest()
    await close(cid)
    State.dm_fail = True
    for _ in range(3):
        await scheduler.tick()
    State.dm_fail = False
    check("ЛС не создаётся при живом MM → после 3 попыток конкурс завершён без сводки",
          await status(cid) == "finished" and len(results_posts(cid)) == 1)

    cid = await make_contest()
    await close(cid)
    await scheduler.tick()  # итоги опубликованы, сводка дошла — эталон
    cid = await make_contest()
    await close(cid)
    real = giveaway._notify_creator
    calls = {"n": 0}

    async def notify_while_mm_down(*a, **k):
        calls["n"] += 1
        State.mm_down = True
        try:
            return await real(*a, **k)
        finally:
            State.mm_down = False if calls["n"] > 4 else State.mm_down

    giveaway._notify_creator = notify_while_mm_down
    try:
        for _ in range(4):
            await scheduler.tick()
            State.mm_down = False
        s = await status(cid)
    finally:
        giveaway._notify_creator = real
        State.mm_down = False
    check("MM недоступен целиком во время сводки → попытки не считаются (4 шага — всё ещё drawing)",
          s == "drawing" and calls["n"] == 4, f"{s} {calls}")
    await scheduler.tick()
    check("связь есть → сводка дошла, finished", await status(cid) == "finished")


async def test_reminder_outage():
    print("Напоминание: Mattermost моргнул в момент напоминания — не теряется")
    now = timeutil.now_utc()
    t = timeutil.now_iso()
    row = {"creator_id": ORG, "creator_username": "org", "title": "наушников", "prize": "Описание",
           "channel_id": GOOD, "channel_name": "general", "team_id": "t1", "start_mode": "scheduled",
           "start_at": timeutil.to_iso(now + timedelta(minutes=59)), "end_at": timeutil.to_iso(now + timedelta(days=1)),
           "winners_count": 1, "status": "scheduled", "reminder_due": 1, "created_at": t, "updated_at": t}
    cid = await db.create_contest(row, "nobody")
    n = len(dms())
    State.mm_down = True
    await scheduler.tick()
    State.mm_down = False
    flag = (await db.get_contest(cid))["reminder_sent"]
    check("MM недоступен → флаг «напомнил» не поднят", flag == 0 and len(dms()) == n)
    await scheduler.tick()
    await scheduler.tick()
    sent = [p for p in dms()[n:] if p["message"].startswith("⏰ Напоминание") and "наушников" in p["message"]]
    check("связь вернулась → напоминание ушло ровно один раз", len(sent) == 1, str(len(sent)))
    await db.execute("UPDATE contests SET status = 'cancelled' WHERE id = ?", (cid,))


async def test_summary_once():
    print("Сводка организатору: ответ сервера потерялся — второй раз не отправляется")
    orig = giveaway._NOTIFY_RETRY_SEC
    giveaway._NOTIFY_RETRY_SEC = 60
    try:
        cid = await make_contest(winners=3, n_participants=3)
        await close(cid)
        n0 = len([p for p in dms() if p["message"].startswith("🏁")])
        State.dm_lost_response = State.slow_server = True
        await scheduler.tick()                     # сводка создаётся, бот получил «таймаут» и пока её не видит
        State.dm_lost_response = State.slow_server = False
        fake.posts.flush()                         # сервер дописал сводку
        s1 = await status(cid)
        for _ in range(3):
            await scheduler.tick()                 # минута ещё не прошла — не повторяем
        s2 = await status(cid)
        sent_early = len([p for p in dms() if p["message"].startswith("🏁")]) - n0
        giveaway._notify_retry_at[cid] = 0          # «прошла минута»
        await scheduler.tick()
        total = len([p for p in dms() if p["message"].startswith("🏁")]) - n0
        check("ответ потерян → конкурс ждёт в drawing, повтор не раньше чем через минуту",
              s1 == "drawing" and s2 == "drawing" and sent_early == 1, f"{s1} {s2} {sent_early}")
        check("повтор нашёл сводку по метке → не отправил второй раз, конкурс finished",
              total == 1 and await status(cid) == "finished", f"сводок: {total}")
        check("у сводки есть метка конкурса",
              any((p.get("props") or {}).get("giveaway_summary_id") == str(cid) for p in dms()))

        cid = await make_contest(winners=3, n_participants=3)
        await close(cid)
        n0 = len([p for p in dms() if p["message"].startswith("🏁")])
        State.dm_lost_response = State.slow_server = True
        await scheduler.tick()
        State.dm_lost_response = State.slow_server = False
        fake.posts.flush()
        for state in (giveaway._result_status, giveaway._notify_failures, giveaway._notify_retry_at):
            state.clear()                          # «бот перезапустили» — память пуста
        await scheduler.tick()
        total = len([p for p in dms() if p["message"].startswith("🏁")]) - n0
        check("перезапуск между попытками → всё равно одна сводка", total == 1 and await status(cid) == "finished",
              f"сводок: {total}")
    finally:
        giveaway._NOTIFY_RETRY_SEC = orig
        State.dm_lost_response = State.slow_server = False


async def test_lost_response_recognized():
    print("Ответ сервера потерялся, а сообщение создано — бот это видит сразу")
    orig = interactive.LOST_RESPONSE_CHECK_SEC
    interactive.LOST_RESPONSE_CHECK_SEC = 0
    try:
        u = U("lostresp00000000000000000000")
        wizard._last_welcome.pop(u.id, None)
        await u.dm("привет")
        await u.press(texts.BTN_CREATE)
        State.dm_lost_response = True
        await u.dm(GOOD)                              # вопрос «Шаг 2» создан, ответ потерян
        State.dm_lost_response = False
        d = await db.get_draft(u.id)
        msgs = [p["message"] for p in u.posts()]
        check("вопрос мастера создан при «ошибке» → анкета перешла на шаг 2, без «Что-то пошло не так»",
              d["step"] == "title" and texts.GENERIC_ERROR not in msgs and texts.STEP_TITLE in msgs[-1]
              and d["prompt_post_id"] == u.posts()[-1]["id"], f"{d['step']} {msgs[-2:]}")

        cid = await make_contest(winners=2, n_participants=3)
        await close(cid)
        State.chan_lost_response = True
        await scheduler.tick()                        # пост итогов создан, ответ потерян
        State.chan_lost_response = False
        check("пост итогов создан при «ошибке» → найден сразу, итоги один раз, конкурс finished",
              len(results_posts(cid)) == 1 and await status(cid) == "finished"
              and (await db.get_contest(cid))["result_post_id"] == results_posts(cid)[0]["id"])

        cid = await make_contest(winners=2, n_participants=3)
        await close(cid)
        n0 = len([p for p in dms() if p["message"].startswith("🏁")])
        State.dm_lost_response = True
        await scheduler.tick()                        # сводка создана, ответ потерян
        State.dm_lost_response = False
        check("сводка создана при «ошибке» → сразу засчитана, одна, конкурс finished",
              len([p for p in dms() if p["message"].startswith("🏁")]) - n0 == 1 and await status(cid) == "finished")
    finally:
        interactive.LOST_RESPONSE_CHECK_SEC = orig
        State.dm_lost_response = State.chan_lost_response = False


async def test_lost_response_card():
    print("Карточки («Мои конкурсы»): message у всех пустой — своя карточка узнаётся по тексту в рамке")
    orig = interactive.LOST_RESPONSE_CHECK_SEC
    interactive.LOST_RESPONSE_CHECK_SEC = 0
    try:
        ch = "dm-cardtest"
        started = int(time.time() * 1000)
        a = await interactive.create_post(ch, "🕒 Розыгрыш А — запланирован", card=True)
        found_a = await interactive.created_despite_error(ch, "🕒 Розыгрыш А — запланирован", None, started, card=True)
        found_b = await interactive.created_despite_error(ch, "🕒 Розыгрыш Б — запланирован", None, started, card=True)
        found_plain = await interactive.created_despite_error(ch, "", None, started)
        check("карточка А создана → найдена по своему тексту", found_a == a["id"], str(found_a))
        check("карточки Б нет → не найдена (не путается с А, хотя message у обеих пустой)", found_b is None, str(found_b))
        check("обычное сообщение с пустым текстом карточку не находит", found_plain is None, str(found_plain))
    finally:
        interactive.LOST_RESPONSE_CHECK_SEC = orig


async def test_draw_waits_for_mm():
    print("Розыгрыш откладывается, пока Mattermost недоступен")
    cid = await make_contest(winners=2, n_participants=4)
    await close(cid)
    State.mm_down = True
    await scheduler.tick()
    State.mm_down = False
    no_winners = await db.list_winners(cid) == []
    st = await status(cid)
    await scheduler.tick()
    check("MM недоступен в момент окончания → приём закрыт (drawing), победители ещё не выбраны",
          st == "drawing" and no_winners, st)
    check("связь вернулась → розыгрыш с проверкой деактивированных, итоги, finished",
          len(await db.list_winners(cid)) == 2 and await status(cid) == "finished" and len(results_posts(cid)) == 1)


async def test_scheduler_progress():
    print("Планировщик: длинный шаг с многими конкурсами — /health видит, что он жив")
    marks = []
    real_finish = giveaway.finish

    async def slow_finish(cid):
        await asyncio.sleep(0.01)
        marks.append(health._state["last_tick"])
    ids = [await make_contest() for _ in range(3)]
    for cid in ids:
        await close(cid)
    giveaway.finish = slow_finish
    try:
        await scheduler.tick()
    finally:
        giveaway.finish = real_finish
        await scheduler.tick()
    check("отметка «планировщик жив» обновляется после каждого конкурса",
          len(marks) >= 3 and marks == sorted(marks) and len(set(marks)) == len(marks), str(marks))


async def test_join_no_rest_for_repeat():
    print("«Я участвую!»: повторные нажатия не ходят в Mattermost")
    cid = await make_contest(n_participants=0)
    ctx = dispatch.sign({"action": "join", "contest_id": str(cid)})
    r = await dispatch.handle_button({"user_id": "clicker", "user_name": "clicker", "channel_id": GOOD, "context": ctx})
    before = fake.channels.member_calls
    for _ in range(20):
        r2 = await dispatch.handle_button({"user_id": "clicker", "user_name": "clicker", "channel_id": GOOD,
                                           "context": ctx})
    replies = fake.posts.in_channel("dm-clicker")
    check("первое нажатие — в канале ничего, JOIN_OK в личку", r == {} and len(replies) == 1
          and replies[0]["message"].startswith("✅"), str(r))
    check("20 повторов → без запросов членства и без потока сообщений в личку",
          r2 == {} and fake.channels.member_calls == before and len(fake.posts.in_channel("dm-clicker")) == 1)


class U:
    def __init__(self, uid):
        self.id, self.ch = uid, f"dm-{uid}"

    async def dm(self, text, files=None):
        await wizard.handle_dm({"message": text, "file_ids": files or []}, self.id, self.id, text, self.ch)

    def posts(self):
        return fake.posts.in_channel(self.ch)

    def last(self):
        return self.posts()[-1]

    async def press(self, name):
        for p in reversed(self.posts()):
            for att in (p.get("props") or {}).get("attachments") or []:
                for a in att.get("actions", []):
                    if a["name"] == name:
                        wizard._last_click.pop(self.id, None)
                        return await dispatch.handle_button({"user_id": self.id, "user_name": self.id,
                                                             "channel_id": self.ch, "post_id": p["id"],
                                                             "context": a["integration"]["context"]})
        raise AssertionError(name)


async def to_preview(u):
    wizard._last_welcome.pop(u.id, None)
    await u.dm("привет")
    await u.press(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("мерча")
    await u.dm("Описание")
    s = timeutil.now_utc() + timedelta(days=1)
    await u.dm(timeutil.fmt(s))
    await u.dm(timeutil.fmt(s + timedelta(days=1)))
    await u.dm("2")
    await u.press(texts.BTN_SKIP_IMAGE)


async def test_open_contests_limit():
    print("Лимит незавершённых конкурсов у организатора")
    u = U("limited00000000000000000000")
    orig = wizard.MAX_OPEN_CONTESTS
    wizard.MAX_OPEN_CONTESTS = 2
    try:
        await to_preview(u)
        await make_contest(status="scheduled", end_in=timedelta(days=2), creator=u.id)
        await make_contest(status="active", end_in=timedelta(days=2), creator=u.id)
        await u.press(texts.BTN_CONFIRM)
        n = await db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id = ?", (u.id,))
        last = u.last()["message"]
        check("на «Всё верно» при 2 из 2 → конкурс не создан, анкета на предпросмотре с объяснением",
              n == 2 and last.startswith(texts.TOO_MANY_OPEN_CONTESTS.format(n=2))
              and (await db.get_draft(u.id))["step"] == "preview", last[:80])
        await u.press(texts.BTN_CANCEL)
        wizard._last_welcome.pop(u.id, None)
        await u.dm("привет")
        await u.press(texts.BTN_CREATE)
        p = u.last()
        btns = [a["name"] for a in p["props"]["attachments"][0]["actions"]]
        check("«Создать конкурс» при лимите → отказ сразу и кнопка «Мои конкурсы», анкеты нет",
              p["message"] == texts.TOO_MANY_OPEN_CONTESTS.format(n=2) and btns == [texts.BTN_MY_CONTESTS]
              and await db.get_draft(u.id) is None)
        await db.execute("UPDATE contests SET status = 'finished' WHERE creator_id = ? AND status = 'active'", (u.id,))
        await u.press(texts.BTN_CREATE)
        check("один конкурс завершился → создавать снова можно", (await db.get_draft(u.id)) is not None)
        wizard.MAX_OPEN_CONTESTS = 0
        check("MAX_OPEN_CONTESTS=0 → без ограничения", await wizard._open_contests_limit_text(u.id) is None)
    finally:
        wizard.MAX_OPEN_CONTESTS = orig


async def test_confirm_check_failed():
    print("«Всё верно» при временном сбое проверки канала")
    u = U("flaky0000000000000000000000")
    await to_preview(u)
    real = fake.channels.get_channel_member

    def flaky(cid, uid):
        raise MMDown("таймаут")
    fake.channels.get_channel_member = flaky
    try:
        await u.press(texts.BTN_CONFIRM)
    finally:
        fake.channels.get_channel_member = real
    d = await db.get_draft(u.id)
    check("сбой MM → не просим ID канала заново: снова предпросмотр с «попробуйте ещё раз»",
          d["step"] == "preview" and u.last()["message"].startswith(texts.CHANNEL_CHECK_FAILED)
          and not d["edit_mode"])
    await u.press(texts.BTN_CONFIRM)
    check("повторное «Всё верно» → конкурс создан",
          await db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id = ?", (u.id,)) == 1)


async def test_image_limits():
    print("Картинка: размер файла не ограничен, результат ≤ 1920×1080 и ≤ 3 МБ")
    import image_utils
    from io import BytesIO
    from PIL import Image

    def noise(w, h, mode="RGB", fmt="JPEG"):
        img = Image.frombytes(mode, (w, h), os.urandom(w * h * len(mode)))
        buf = BytesIO()
        img.save(buf, fmt, **({"quality": 95} if fmt == "JPEG" else {}))
        return buf.getvalue()

    for name, data, box, ext in (
        ("горизонтальное 6000×4000", noise(6000, 4000), (1920, 1080), "jpg"),
        ("вертикальное 3000×4000", noise(3000, 4000), (1080, 1920), "jpg"),
        ("панорама 8000×1000", noise(8000, 1000), (1920, 1080), "jpg"),
        ("PNG с прозрачностью 2500×2500 (не сжимается)", noise(2500, 2500, "RGBA", "PNG"), (1920, 1080), "png"),
    ):
        out, got_ext = image_utils.normalize(data)
        with Image.open(BytesIO(out)) as im:
            w, h = im.size
        fits = (w <= box[0] and h <= box[1]) if box[0] > box[1] else (w <= box[0] and h <= box[1])
        fits = fits or (min(w, h) <= 1080 and max(w, h) <= 1920)
        check(f"{name}: {len(data) // 1024} КБ → {w}×{h}, {len(out) // 1024} КБ",
              got_ext == ext and len(out) <= 3 * 1024 * 1024 and max(w, h) <= 1920 and min(w, h) <= 1080 and fits)
    small = noise(640, 480)
    out, _ = image_utils.normalize(small)
    with Image.open(BytesIO(out)) as im:
        check("маленькую картинку не увеличиваем", im.size == (640, 480))


async def test_image_download_and_slots():
    print("Картинка: сбой скачивания и не больше двух обработок одновременно")
    u = U("imgdl00000000000000000000000")
    await to_preview(u)
    await u.press(texts.BTN_EDIT)
    await u.press(texts.BTN_EDIT_FIELDS["image"])
    await u.dm("", files=["broken_dl"])
    check("файл не скачался → IMAGE_DOWNLOAD_FAILED (а не «битое изображение»)",
          u.last()["message"].startswith(texts.IMAGE_DOWNLOAD_FAILED))

    active, peak = [0], [0]
    lock = threading.Lock()
    real = image_utils.normalize

    def slow_normalize(data):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.15)
        with lock:
            active[0] -= 1
        return real(data)
    image_utils.normalize = slow_normalize
    users = [U(f"slot{i}".ljust(26, "0")) for i in range(5)]
    try:
        for x in users:
            await to_preview(x)
            await x.press(texts.BTN_EDIT)
            await x.press(texts.BTN_EDIT_FIELDS["image"])
        await asyncio.gather(*(x.dm("", files=["img"]) for x in users))
    finally:
        image_utils.normalize = real
    drafts = [await db.get_draft(x.id) for x in users]
    ok = all(d["data"].get("image_path") and d["step"] == "preview" for d in drafts)
    check(f"5 загрузок разом → одновременно обрабатывалось не больше 2 (пик {peak[0]}), все картинки приняты",
          peak[0] <= 2 and ok)


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


async def test_log_throttling():
    print("Логи: повторяющиеся сбои — одной строкой")
    cap = _Capture()
    logging.getLogger("giveaway-bot").addHandler(cap)
    try:
        for _ in range(10):
            await interactive.patch_post("gone-post", "текст")
        patch_lines = [m for m in cap.records if "gone-post" in m]
        for i in range(20):
            await dispatch.handle_button({"user_id": f"scan{i}", "context": {"action": "join", "_sig": "0" * 64}})
        sig_lines = [m for m in cap.records if "неверной подписью" in m]
    finally:
        logging.getLogger("giveaway-bot").removeHandler(cap)
    check("10 неудачных правок одного поста → 1 строка в логе", len(patch_lines) == 1, str(len(patch_lines)))
    check("20 поддельных /button → 1 строка в логе", len(sig_lines) == 1, str(len(sig_lines)))


async def test_shutdown_timeout():
    print("HTTP: остановка не дольше 8 с")
    runner = await http_server.start_http_server()
    try:
        check("shutdown_timeout = 8", runner._shutdown_timeout == 8, str(runner._shutdown_timeout))
    finally:
        await runner.cleanup()


async def test_ws_auth_timeout():
    print("Websocket: сервер молчит после авторизации — переподключение, а не вечное ожидание")
    attempts = {"n": 0}

    class FakeWS:
        options = {"url": "mm", "port": 443, "basepath": "/api/v4"}
        _alive = True

        async def _authenticate_websocket(self, websocket, handler):
            if attempts["n"] <= 2:
                await asyncio.sleep(10)  # «hello» не приходит
            return True

        async def _start_loop(self, websocket, handler):
            self._alive = False

    class Conn:
        async def __aenter__(self):
            attempts["n"] += 1
            return object()

        async def __aexit__(self, *a):
            return False

    cap = _Capture()
    logging.getLogger("giveaway-bot").addHandler(cap)
    orig = ssl_patch.websockets.connect, ssl_patch._RETRY_SEC, ssl_patch._AUTH_TIMEOUT_SEC
    ssl_patch.websockets.connect = lambda *a, **k: Conn()
    ssl_patch._RETRY_SEC, ssl_patch._AUTH_TIMEOUT_SEC = 0, 0.2
    t0 = time.monotonic()
    try:
        await asyncio.wait_for(ssl_patch.patched_connect(FakeWS(), None), 5)
    finally:
        ssl_patch.websockets.connect, ssl_patch._RETRY_SEC, ssl_patch._AUTH_TIMEOUT_SEC = orig
        logging.getLogger("giveaway-bot").removeHandler(cap)
    out = "\n".join(cap.records)
    check(f"2 зависшие авторизации → переподключение, на 3-й подключился ({time.monotonic() - t0:.1f} с)",
          attempts["n"] == 3 and "нет ответа на авторизацию" in out and "связь восстановлена" in out, out)


def test_preflight_texts():
    print("preflight: сломанный texts.py ловится при старте")
    check("текущий texts.py — без замечаний", preflight._text_problems() == [], str(preflight._text_problems()))
    saved = texts.JOIN_OK, texts.CANCEL_DONE, texts.GENERIC_ERROR
    texts.JOIN_OK += " {prize}"
    texts.CANCEL_DONE = "Отменён {розыгрыш"
    texts.GENERIC_ERROR = ""
    try:
        problems = preflight._text_problems()
        n_crit = sum(1 for sym, _ in preflight._collect() if sym == "✗")
    finally:
        texts.JOIN_OK, texts.CANCEL_DONE, texts.GENERIC_ERROR = saved
    check("лишняя {подстановка}, одиночная скобка, пустой текст → 3 критичных замечания",
          len(problems) == 3 and n_crit >= 3 and any("JOIN_OK" in p and "{prize}" in p for p in problems),
          str(problems))


def test_public_port_check():
    print("preflight: порт в BOT_PUBLIC_URL совпадает с BOT_HOST_PORT")
    f = preflight._public_port_problem
    check("8088 и 8088 → ок", f("http://192.0.2.100:8088", "8088") is None)
    bad = f("http://192.0.2.100:8087", "8088")
    check("8087 в адресе, 8088 опубликован → критично с подсказкой", bad and "8087" in bad and "8088" in bad
          and "Action integration error" in bad, str(bad))
    check("адрес без порта (бот за прокси) → не сверяем", f("https://bot.corp", "8088") is None)
    check("https на другой порт (TLS-прокси перед ботом) → ок", f("https://bot.corp:8443", "8088") is None)
    tls = f("https://192.0.2.100:8084", "8084")
    check("https:// прямо на порт бота → критично: бот принимает только HTTP", tls and "https://" in tls
          and "http://…:8084" in tls and "UNKNOWN / HTTP/1.0" in tls, str(tls))
    check("https:// без порта, а бот опубликован на 443 → тоже критично", bool(f("https://bot.corp", "443")))
    check("BOT_HOST_PORT не задан → не сверяем", f("http://192.0.2.100:8088", "") is None)
    orig = preflight.BOT_PUBLIC_URL, preflight.BOT_HOST_PORT
    preflight.BOT_PUBLIC_URL, preflight.BOT_HOST_PORT = "http://192.0.2.100:8087", "8088"
    try:
        crit = [m for sym, m in preflight._collect() if sym == "✗"]
    finally:
        preflight.BOT_PUBLIC_URL, preflight.BOT_HOST_PORT = orig
    check("в отчёте при старте — строка ✗ (бот не стартует)", any("BOT_HOST_PORT=8088" in m for m in crit), str(crit))


def test_button_shape():
    print("Кнопки: как в рабочих ботах — type и постоянный id из латиницы и цифр")
    import re
    draft = {"token": "t0ken", "edit_mode": 1, "data": {}}
    sets = {
        "предпросмотр": wizard._preview_actions(draft),
        "меню правки": [interactive.make_action(lbl, {"action": "wiz_edit_field", "t": "t0ken", "field": f})
                        for f, lbl in texts.BTN_EDIT_FIELDS.items()],
        "шаг «Начало» в правке": wizard._step_actions(draft, "start"),
        "главное меню": wizard.menu_actions(),
    }
    ok = True
    for name, acts in sets.items():
        ids = [a["id"] for a in acts]
        if len(set(ids)) != len(ids) or not all(re.fullmatch(r"[A-Za-z0-9]+", i) for i in ids) \
                or not all(a.get("type") == "button" for a in acts):
            ok = False
            print("   ", name, ids)
    check("у всех кнопок type=button, id — латиница/цифры, внутри сообщения без повторов", ok)
    a1 = wizard._preview_actions(draft)[0]["id"]
    check("id не меняется при повторной отрисовке того же сообщения", a1 == wizard._preview_actions(draft)[0]["id"])
    check("«Я участвую!» — постоянный id join", giveaway.join_action(5)["id"] == "join")


def test_single_instance():
    print("Второй экземпляр на той же БД не стартует")
    db_path = os.path.join(TMP, "inst", "giveaway.db")
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import fcntl, os, sys, time; os.makedirs(os.path.dirname(sys.argv[1]), exist_ok=True); "
         "f = open(sys.argv[1] + '.lock', 'a+'); fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); "
         "print('locked', flush=True); time.sleep(30)", db_path],
        stdout=subprocess.PIPE, text=True)
    try:
        holder.stdout.readline()
        check("БД занята другим процессом → False", main._lock_single_instance(db_path) is False)
    finally:
        holder.kill()
        holder.wait()
    check("процесс завершился → блокировка свободна → True", main._lock_single_instance(db_path) is True)

    env = dict(os.environ, DB_PATH=os.path.join(TMP, "inst2", "giveaway.db"), URL="127.0.0.1", MM_SCHEME="http",
               MM_PORT="9", BUTTON_PORT="18789", NO_PROXY="*")
    code = ("import asyncio, main, common\n"
            "async def fake_login(*a, **k): return None\n"
            "common.run_in_thread_orig = common.run_in_thread\n"
            "main.run_in_thread = lambda f, *a, **k: fake_login()\n"
            "main.validate_connection = lambda: {'id': 'bot0000000000000000000000x'}\n"
            "import fcntl, os\n"
            "p = os.path.abspath(os.environ['DB_PATH']) + '.lock'\n"
            "os.makedirs(os.path.dirname(p), exist_ok=True)\n"
            "import subprocess, sys\n"
            "h = subprocess.Popen([sys.executable, '-c', 'import fcntl,sys,time; f=open(sys.argv[1],\"a+\");"
            " fcntl.flock(f, fcntl.LOCK_EX); print(1, flush=True); time.sleep(30)', p], stdout=subprocess.PIPE)\n"
            "h.stdout.readline()\n"
            "try:\n"
            "    print('EXIT', asyncio.run(main.main()))\n"
            "finally:\n"
            "    h.kill()\n")
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60,
                       cwd=os.path.dirname(main.__file__))
    out = r.stdout + r.stderr
    check("настоящий main(): второй экземпляр → код 1 и понятная строка CRITICAL, без Traceback",
          "EXIT 1" in out and "уже использует другой запущенный экземпляр" in out and "Traceback" not in out,
          out[-600:])


async def amain():
    await db.connect()
    wizard.register_actions()
    giveaway.register_actions()
    import contests
    contests.register_actions()
    try:
        for t in (test_dirty_read, test_results_outage, test_notify_retry, test_summary_once, test_lost_response_recognized, test_lost_response_card, test_draw_waits_for_mm,
                  test_scheduler_progress, test_reminder_outage,
                  test_join_no_rest_for_repeat,
                  test_open_contests_limit, test_confirm_check_failed, test_image_limits, test_image_download_and_slots,
                  test_log_throttling, test_shutdown_timeout, test_ws_auth_timeout):
            try:
                await t()
            except Exception as e:  # noqa: BLE001
                global failed
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"  ✗ {t.__name__} упал: {e!r}")
    finally:
        await db.close()
    test_preflight_texts()
    test_public_port_check()
    test_button_shape()
    test_single_instance()


if __name__ == "__main__":
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
