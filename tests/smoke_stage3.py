"""Smoke-тест этапа 3 (планировщик, публикация, «Я участвую!», счётчик, напоминание, отмена).
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stage3.py"""

import asyncio
import time
import os
import re
import sys
import tempfile
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_smoke3_")
os.environ.update({
    "URL": "mm.example.local",
    "BOT_TOKEN": "tok",
    "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087",
    "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"),
    "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

from PIL import Image  # noqa: E402
from mattermostdriver.exceptions import ResourceNotFound, NotEnoughPermissions  # noqa: E402

import common  # noqa: E402
import config  # noqa: E402
import contests  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import interactive  # noqa: E402
import scheduler  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402
import wizard  # noqa: E402

passed = failed = 0


def link(name, slug="general"):
    """Название канала ссылкой (render.channel_link)."""
    return f"[{name}](https://mm.example.local/team1/channels/{slug})"



def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}  {detail}")


def body(p):
    """Текст поста: message и, у карточки (анонс, «Мои конкурсы»), текст вложения."""
    atts = (p.get("props") or {}).get("attachments") or []
    return "\n".join(t for t in (p.get("message"), atts[0].get("text") if atts else "") if t)


def buttons_of(p):
    return [a for att in (p.get("props") or {}).get("attachments") or [] for a in att.get("actions", [])]


def is_card(p):
    """Карточка: текст (и кнопки) — в одном вложении; message пустой или заголовок над рамкой."""
    atts = (p.get("props") or {}).get("attachments") or []
    return len(atts) == 1 and bool(atts[0].get("text"))


BOT = "bot0000000000000000000000x"
ORG = "org0000000000000000000000x"


def cid(ch):
    return ch * 26


GOOD, NOBOT, ARCH, FLAKY, OTHER = (cid(c) for c in "abcde")


# ---------------------------------------------------------------------------
# Фейковый Mattermost
# ---------------------------------------------------------------------------

class FakePosts:
    def __init__(self):
        self.posts = {}
        self.order = []
        self.patches = []
        self.n = 0
        self.fail_next = None  # None | "before" | "after"

    def create_post(self, options):
        mode, self.fail_next = self.fail_next, None
        if mode == "before":
            raise RuntimeError("таймаут до создания")
        self.n += 1
        pid = f"p{self.n}"
        post = {"id": pid, "user_id": BOT, **{k: (dict(v) if isinstance(v, dict) else v) for k, v in options.items()}}
        self.posts[pid] = post
        self.order.append(pid)
        if mode == "after":
            raise RuntimeError("таймаут ответа (пост создан)")
        return dict(post)

    def patch_post(self, post_id, options=None):
        self.patches.append((post_id, options))
        post = self.posts.get(post_id)
        if post is not None:
            post.update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def get_posts_for_channel(self, channel_id, params=None):
        if channel_id in fake.channels.no_bot:
            raise NotEnoughPermissions("no access")
        ids = [p for p in reversed(self.order) if self.posts[p]["channel_id"] == channel_id]
        return {"order": ids, "posts": {p: self.posts[p] for p in ids}}

    def in_channel(self, channel_id):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == channel_id]


class FakeChannels:
    def __init__(self):
        self.channels = {
            GOOD: {"id": GOOD, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0},
            NOBOT: {"id": NOBOT, "type": "O", "name": "nobot", "team_id": "t1", "delete_at": 0},
            ARCH: {"id": ARCH, "type": "O", "name": "old", "team_id": "t1", "delete_at": 99},
            OTHER: {"id": OTHER, "type": "P", "name": "other", "team_id": "zz", "delete_at": 0},
        }
        self.no_bot = {NOBOT}
        self.members = {GOOD: set(), OTHER: set()}  # обычные участники каналов
        self.flaky_users = set()

    def get_channel(self, channel_id):
        if channel_id == FLAKY:
            raise RuntimeError("MM недоступен")
        if channel_id not in self.channels:
            raise ResourceNotFound("nf")
        return self.channels[channel_id]

    def get_channel_member(self, channel_id, user_id):
        if user_id == BOT:
            if channel_id in self.no_bot:
                raise ResourceNotFound("bot not member")
            return {"user_id": BOT}
        if user_id in self.flaky_users:
            raise RuntimeError("таймаут")
        if user_id in self.members.get(channel_id, set()) or user_id.startswith("member"):
            return {"user_id": user_id, "roles": "channel_user"}
        raise ResourceNotFound("not member")

    def create_direct_message_channel(self, ids):
        other = [i for i in ids if i != BOT][0]
        return {"id": f"dm-{other}"}


class FakeFiles:
    def __init__(self):
        self.uploads = []
        self.fail_uploads = 0

    def upload_file(self, channel_id, files):
        if self.fail_uploads:
            self.fail_uploads -= 1
            raise RuntimeError("upload failed")
        self.uploads.append(channel_id)
        return {"file_infos": [{"id": f"up{len(self.uploads)}"}]}


class FakeTeams:
    def get_team(self, team_id):
        if team_id == "t1":
            return {"id": "t1", "name": "team1"}
        raise ResourceNotFound("nf")


class FakeUsers:
    def get_user(self, user_id):
        return {"id": user_id, "username": f"user_{user_id}"}


class FakeDriver:
    def __init__(self):
        self.posts = FakePosts()
        self.channels = FakeChannels()
        self.files = FakeFiles()
        self.teams = FakeTeams()
        self.users = FakeUsers()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)
# Ревью 2026-10-26: повтор публикации/итогов — не раньше чем через минуту, проверка
# «создан ли пост при ошибке» — через 1,5 с. В старых сценариях — сразу.
giveaway._LOST_POST_GRACE_SEC = 0
interactive.LOST_RESPONSE_CHECK_SEC = 0


async def _no_sleep(*_a, **_k):
    return None



def dms(user_id):
    return fake.posts.in_channel(f"dm-{user_id}")


def last_dm(user_id):
    posts = dms(user_id)
    return posts[-1] if posts else None


now = timeutil.now_utc
iso = timeutil.to_iso

IMG = "test.jpg"


def put_image(rel=IMG):
    path = os.path.join(config.IMAGES_DIR, rel)
    buf = BytesIO()
    Image.new("RGB", (100, 80), (10, 200, 10)).save(buf, "JPEG")
    with open(path, "wb") as f:
        f.write(buf.getvalue())
    return rel


_n = 0


async def make_contest(start_delta, end_delta, channel=GOOD, image=None, reminder_due=0, title=None,
                       status="scheduled", creator=ORG):
    global _n
    _n += 1
    t = timeutil.now_iso()
    row = {
        "creator_id": creator, "creator_username": "org", "title": title or f"Конкурс {_n}", "prize": "Приз",
        "channel_id": channel, "channel_name": fake.channels.channels.get(channel, {}).get("name", "x"),
        "team_id": fake.channels.channels.get(channel, {}).get("team_id", "t1"), "start_mode": "scheduled",
        "start_at": iso(now() + start_delta), "end_at": iso(now() + end_delta),
        "winners_count": 2, "status": status, "reminder_due": reminder_due, "created_at": t, "updated_at": t,
    }
    contest_id = await db.create_contest(row, "nobody")
    if image:
        await db.execute("UPDATE contests SET image_path = ? WHERE id = ?", (image, contest_id))
    return contest_id


async def status(contest_id):
    return (await db.get_contest(contest_id))["status"]


def announce_posts(contest_id):
    return [p for p in fake.posts.posts.values()
            if (p.get("props") or {}).get("giveaway_id") == str(contest_id)]


def button_ctx(post, name):
    for att in (post.get("props") or {}).get("attachments") or []:
        for a in att.get("actions", []):
            if a["name"] == name:
                return a["integration"]["context"]
    return None


async def click(user_id, channel_id, post, name):
    ctx = button_ctx(post, name)
    assert ctx is not None, f"нет кнопки {name}"
    return await dispatch.handle_button({"user_id": user_id, "user_name": f"user_{user_id}",
                                         "channel_id": channel_id, "post_id": post["id"], "context": ctx})


async def join(user_id, contest_id, ctx=None):
    ctx = ctx or dispatch.sign({"action": "join", "contest_id": str(contest_id)})
    return await dispatch.handle_button({"user_id": user_id, "user_name": f"user_{user_id}",
                                         "channel_id": GOOD, "post_id": "x", "context": ctx})


# ---------------------------------------------------------------------------
# Сценарии
# ---------------------------------------------------------------------------

async def scenario_publish():
    print("Публикация по расписанию")
    put_image()
    c1 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), image=IMG, title="Мерч")
    c2 = await make_contest(timedelta(hours=2), timedelta(hours=3))
    await scheduler.tick()
    check("пора → active", await status(c1) == "active")
    check("рано → scheduled", await status(c2) == "scheduled")
    posts = announce_posts(c1)
    check("ровно один анонс в канале", len(posts) == 1 and posts[0]["channel_id"] == GOOD)
    a = posts[0]
    check("текст анонса", "**🎁 Мерч**" in body(a) and "👥 Участников: 0" in body(a)
          and body(a).endswith(texts.ANNOUNCE_FOOTER_ACTIVE) and "🏆 Победителей: 2" in body(a))
    check("анонс — одна рамка: текст и кнопка «Я участвую!» в одном вложении",
          is_card(a) and [b["name"] for b in buttons_of(a)] == [texts.BTN_JOIN], str(a.get("props")))
    check("заголовок — текстом сообщения над рамкой (его покажет цитата в итогах), в рамке его нет",
          a["message"] == "**🎁 Мерч**" and "🎁" not in a["props"]["attachments"][0]["text"], str(a))
    ctx = button_ctx(a, texts.BTN_JOIN)
    check("кнопка «Я участвую!» с id конкурса", ctx and ctx["action"] == "join" and ctx["contest_id"] == str(c1)
          and dispatch.verify(ctx))
    check("картинка загружена в канал конкурса", a.get("file_ids") == ["up1"] and fake.files.uploads == [GOOD])
    c = await db.get_contest(c1)
    check("announce_post_id и published_at", c["announce_post_id"] == a["id"] and c["published_at"])
    m = last_dm(ORG)
    check("организатору ссылка на анонс", m and m["message"].startswith(f"📣 Анонс розыгрыша «Мерч» опубликован в канале «{link('general')}»: "
                                                                       f"[открыть анонс](https://mm.example.local/team1/pl/{a['id']})."),
          m and m["message"])
    check("адрес анонса спрятан: в тексте нет открытой ссылки",
          m and re.sub(r"\]\([^)]*\)", "]", m["message"]).count("http") == 0, m and m["message"])
    await scheduler.tick()
    check("повторный шаг — без дубля", len(announce_posts(c1)) == 1 and len(dms(ORG)) == 1)


async def scenario_access():
    print("Нет доступа к каналу / архив / сбой / время вышло")
    c3 = await make_contest(-timedelta(minutes=1), timedelta(hours=1), channel=NOBOT, title="Без доступа")
    await scheduler.tick()
    await scheduler.tick()
    c = await db.get_contest(c3)
    blocked = [p for p in dms(ORG) if p["message"].startswith("⚠️ Не могу опубликовать анонс розыгрыша «Без доступа»:")]
    check("нет доступа → scheduled, предупреждение один раз", c["status"] == "scheduled" and c["access_warned"] == 1
          and len(blocked) == 1)
    fake.channels.no_bot.discard(NOBOT)
    await scheduler.tick()
    check("доступ появился → опубликовано", await status(c3) == "active" and len(announce_posts(c3)) == 1)

    c4 = await make_contest(-timedelta(minutes=1), timedelta(hours=1), channel=ARCH, title="Архив")
    await scheduler.tick()
    check("архивный канал → предупреждение", (await db.get_contest(c4))["access_warned"] == 1)

    c5 = await make_contest(-timedelta(minutes=1), timedelta(hours=1), channel=FLAKY, title="Флаки")
    await scheduler.tick()
    c = await db.get_contest(c5)
    check("сбой проверки → без предупреждения, ждём", c["status"] == "scheduled" and c["access_warned"] == 0)

    c6 = await make_contest(-timedelta(hours=2), -timedelta(minutes=1), title="Опоздали")
    await scheduler.tick()
    c = await db.get_contest(c6)
    check("окончание прошло до публикации → failed", c["status"] == "failed" and c["fail_reason"])
    check("организатору FAILED, анонса нет", last_dm(ORG)["message"].startswith("❌ Розыгрыш «Опоздали» не состоялся")
          and not announce_posts(c6))
    await db.execute("UPDATE contests SET status = 'cancelled' WHERE id IN (?, ?)", (c4, c5))


async def scenario_recovery():
    print("Сбой при создании поста и восстановление по метке")
    c7 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), title="Сбой до")
    fake.posts.fail_next = "before"
    await scheduler.tick()
    check("пост не создан → publishing", await status(c7) == "publishing" and not announce_posts(c7))
    await scheduler.tick()
    check("метки нет → публикация заново, один анонс", await status(c7) == "active" and len(announce_posts(c7)) == 1)

    c8 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), title="Сбой после")
    fake.posts.fail_next = "after"
    n_dm = len(dms(ORG))
    await scheduler.tick()
    c = await db.get_contest(c8)
    check("пост создан, ответ потерян → сразу найден по метке: active без дубля",
          c["status"] == "active" and len(announce_posts(c8)) == 1
          and c["announce_post_id"] == announce_posts(c8)[0]["id"])
    await scheduler.tick()
    check("следующий шаг ничего не дублирует", len(announce_posts(c8)) == 1)

    giveaway._LOST_POST_GRACE_SEC = 60
    try:
        c7b = await make_contest(-timedelta(seconds=1), timedelta(hours=1), title="Сбой до, пауза")
        fake.posts.fail_next = "before"
        await scheduler.tick()
        await scheduler.tick()
        check("ответ «не создан» был только что → не публикуем второй раз минуту (сервер мог дописывать)",
              await status(c7b) == "publishing" and not announce_posts(c7b))
        await db.execute("UPDATE contests SET updated_at = ? WHERE id = ?",
                         (timeutil.to_iso(timeutil.now_utc() - timedelta(minutes=2)), c7b))
        await scheduler.tick()
        check("минута прошла, метки нет → публикация заново, один анонс",
              await status(c7b) == "active" and len(announce_posts(c7b)) == 1)
    finally:
        giveaway._LOST_POST_GRACE_SEC = 0
    check("PUBLISHED отправлен один раз",
          len([p for p in dms(ORG)[n_dm:] if p["message"].startswith("📣") and "Сбой после" in p["message"]]) == 1)

    c9 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), title="Гонка")
    await asyncio.gather(giveaway.publish(c9), giveaway.publish(c9), scheduler.tick())
    check("параллельные публикации → один анонс", len(announce_posts(c9)) == 1 and await status(c9) == "active")

    put_image("c10.jpg")
    c10 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), image="c10.jpg", title="Без файла")
    fake.files.fail_uploads = 3
    orig_sleep = giveaway._sleep
    giveaway._sleep = _no_sleep
    try:
        await scheduler.tick()
    finally:
        giveaway._sleep = orig_sleep
    a = announce_posts(c10)
    check("картинка не загрузилась 3 раза → анонс без картинки", len(a) == 1 and not a[0].get("file_ids"))

    c11 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), image="missing.jpg", title="Пропал файл")
    await scheduler.tick()
    a = announce_posts(c11)
    check("файла картинки нет на диске → анонс без картинки", len(a) == 1 and not a[0].get("file_ids"))

    c12 = await make_contest(-timedelta(seconds=1), timedelta(hours=1), channel=OTHER, title="Чужая команда")
    await scheduler.tick()
    a = announce_posts(c12)
    check("команда не найдена → ссылка через /_redirect/pl/",
          f"https://mm.example.local/_redirect/pl/{a[0]['id']}" in last_dm(ORG)["message"])


async def scenario_reminders_and_cancel():
    print("Напоминание и отмена до старта")
    r1 = await make_contest(timedelta(minutes=30), timedelta(days=1), reminder_due=1, title="Через полчаса")
    r2 = await make_contest(timedelta(minutes=59, seconds=30), timedelta(days=1), reminder_due=1, title="Через час")
    r3 = await make_contest(timedelta(minutes=30), timedelta(days=1), reminder_due=0, title="Не обещали")
    r4 = await make_contest(timedelta(hours=2), timedelta(days=1), reminder_due=1, title="Рано")
    fake.channels.no_bot.add(NOBOT)
    r5 = await make_contest(timedelta(minutes=20), timedelta(days=1), reminder_due=1, channel=NOBOT, title="Нет бота")
    before = len(dms(ORG))
    await scheduler.tick()
    new = [p["message"] for p in dms(ORG)[before:]]
    check("напоминание с опозданием: «через 30 мин»",
          any(m.startswith("⏰ Напоминание: через 30 мин,") and "розыгрыша «Через полчаса»." in m for m in new), str(new))
    check("напоминание вовремя: «через 1 час»",
          any(m.startswith("⏰ Напоминание: через 1 час,") and "розыгрыша «Через час»." in m for m in new))
    check("без reminder_due и рано — не напоминаем", not any("«Не обещали»" in m or "«Рано»" in m for m in new))
    check("бот не в канале → предупреждение в напоминании",
          any("розыгрыша «Нет бота»." in m and texts.REMINDER_NO_ACCESS.format(channel_name="nobot") in m for m in new))
    check("флаги reminder_sent", all([(await db.get_contest(i))["reminder_sent"] == 1 for i in (r1, r2, r5)])
          and (await db.get_contest(r3))["reminder_sent"] == 0)
    await scheduler.tick()
    check("повторный шаг — без повторных напоминаний", len(dms(ORG)) == before + 3)

    rem = next(p for p in dms(ORG)[before:] if "розыгрыша «Через полчаса»." in p["message"])
    check("в напоминании кнопка «Отменить конкурс»", button_ctx(rem, texts.BTN_CONTEST_CANCEL) is not None)
    r = await click("stranger", "dm-stranger", rem, texts.BTN_CONTEST_CANCEL)
    check("чужой → NOT_YOURS, конкурс цел", r == {"ephemeral_text": texts.NOT_YOURS} and await status(r1) == "scheduled")
    r = await click(ORG, f"dm-{ORG}", rem, texts.BTN_CONTEST_CANCEL)
    upd = r["update"]
    check("подтверждение отмены", upd["message"] == texts.CANCEL_CONFIRM.format(title="Через полчаса")
          and [a["name"] for a in upd["props"]["attachments"][0]["actions"]] == [texts.BTN_CANCEL_YES, texts.BTN_CANCEL_NO])
    confirm_post = {"id": rem["id"], "props": upd["props"]}
    r = await click(ORG, f"dm-{ORG}", confirm_post, texts.BTN_CANCEL_NO)
    check("«Нет» → снова напоминание с кнопкой", r["update"]["message"].startswith("⏰ Напоминание:")
          and "розыгрыша «Через полчаса»." in r["update"]["message"] and await status(r1) == "scheduled")
    r = await click(ORG, f"dm-{ORG}", confirm_post, texts.BTN_CANCEL_YES)
    check("«Да, отменить» → отменён", r["update"]["message"] == texts.CANCEL_DONE.format(title="Через полчаса")
          and await status(r1) == "cancelled")
    await db.execute("UPDATE contests SET start_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), r1))
    await scheduler.tick()
    check("отменённый не публикуется", not announce_posts(r1) and await status(r1) == "cancelled")
    r = await click(ORG, f"dm-{ORG}", confirm_post, texts.BTN_CANCEL_YES)
    check("повторная отмена → «уже отменён»", r["update"]["message"] == "Конкурс уже отменён — отменить нельзя.")

    rem2 = next(p for p in dms(ORG)[before:] if "розыгрыша «Через час»." in p["message"])
    r = await click(ORG, f"dm-{ORG}", rem2, texts.BTN_CONTEST_CANCEL)
    await db.execute("UPDATE contests SET start_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), r2))
    await scheduler.tick()
    r = await click(ORG, f"dm-{ORG}", {"id": rem2["id"], "props": r["update"]["props"]}, texts.BTN_CANCEL_YES)
    check("старт наступил, пока открыто подтверждение → CANCEL_TOO_LATE",
          r["update"]["message"] == texts.CANCEL_TOO_LATE and await status(r2) == "active")
    for i in (r3, r4, r5):
        await db.execute("UPDATE contests SET status = 'cancelled' WHERE id = ?", (i,))


async def scenario_join_and_counter():
    print("«Я участвую!» и счётчик")
    c = await make_contest(-timedelta(seconds=1), timedelta(hours=2), title="Участие")
    await scheduler.tick()
    a = announce_posts(c)[0]
    ctx = button_ctx(a, texts.BTN_JOIN)
    r = await join("member1", c, ctx)
    end = timeutil.from_iso((await db.get_contest(c))["end_at"])
    a_link = f"https://mm.example.local/team1/pl/{a['id']}"
    ok_text = texts.JOIN_OK.format(title="Участие", permalink=a_link, end_date=timeutil.fmt_date(end),
                                   end_time=timeutil.fmt_time(end))
    check("участник канала → в канале ничего, JOIN_OK с датой итогов в личку",
          r == {} and last_dm("member1")["message"] == ok_text, f"{r} {last_dm('member1')}")
    check("«в розыгрыше» — ссылка на анонс этого розыгрыша, адреса в тексте не видно",
          last_dm("member1")["message"].startswith(f"✅ Вы участвуете [в розыгрыше]({a_link}) «Участие»\nИтоги подведём "),
          last_dm("member1")["message"])
    check("записан в participants", await db.is_participant(c, "member1"))
    n_dm = len(dms("member1"))
    r = await join("member1", c, ctx)
    check("сразу повторно → молча (закликивание не превращается в поток ЛС)", r == {} and len(dms("member1")) == n_dm)
    giveaway._last_join_reply.clear()
    r = await join("member1", c, ctx)
    check("повторно позже → JOIN_ALREADY в личку", r == {}
          and last_dm("member1")["message"] == texts.JOIN_ALREADY.format(title="Участие"))
    r = await join("outsider", c, ctx)
    check("не участник канала → JOIN_NOT_MEMBER в личку", r == {}
          and last_dm("outsider")["message"] == texts.JOIN_NOT_MEMBER.format(title="Участие"))
    fake.channels.flaky_users.add("member_flaky")
    r = await join("member_flaky", c, ctx)
    check("сбой проверки членства → JOIN_RETRY в личку", r == {}
          and last_dm("member_flaky")["message"] == texts.JOIN_RETRY.format(title="Участие"))
    r = await join("member2", 99999)
    check("неизвестный конкурс → JOIN_GONE в личку", r == {} and last_dm("member2")["message"] == texts.JOIN_GONE)
    n = len(dms("member2"))
    for _ in range(5):
        await join("member2", 99999)
    check("повторные нажатия на недоступный розыгрыш → без потока сообщений", len(dms("member2")) == n)
    r = await join("member3", "abc")
    check("кривой id → JOIN_GONE", r == {} and last_dm("member3")["message"] == texts.JOIN_GONE)
    sched = await make_contest(timedelta(hours=1), timedelta(hours=2))
    r = await join("member4", sched)
    check("ещё не опубликован → JOIN_CLOSED с названием", r == {} and last_dm("member4")["message"]
          == texts.JOIN_CLOSED.format(title=(await db.get_contest(sched))["title"]))
    r = await join("member1", c, dict(ctx, contest_id=str(sched)))
    check("подмена id в кнопке → отказ подписи", "ephemeral_text" in r and "проверку подлинности" in r["ephemeral_text"])

    orig_send_dm = interactive.send_dm

    async def no_dm(*a, **k):
        return None
    interactive.send_dm = no_dm
    try:
        r = await join("member_nodm", c, ctx)
    finally:
        interactive.send_dm = orig_send_dm
    check("личка недоступна → запасной ответ под кнопкой", r.get("ephemeral_text", "").startswith(f"✅ Вы участвуете [в розыгрыше]({a_link}) «Участие»\n"), str(r))

    orig_wait = giveaway._JOIN_DM_WAIT_SEC

    async def slow_dm(user_id, text, *a, **k):
        await asyncio.sleep(0.5)
        return await orig_send_dm(user_id, text, *a, **k)
    giveaway._JOIN_DM_WAIT_SEC = 0.1
    interactive.send_dm = slow_dm
    try:
        t0 = time.monotonic()
        r = await join("member_slow", c, ctx)
        dt = time.monotonic() - t0
        check(f"Tag тормозит: кнопка отвечает сразу ({dt:.2f} с), без ошибки интеграции", r == {} and dt < 0.4, str(r))
        await asyncio.sleep(0.6)
        check("…а подтверждение доходит в личку чуть позже", last_dm("member_slow")
              and last_dm("member_slow")["message"].startswith("✅"))
    finally:
        interactive.send_dm = orig_send_dm
        giveaway._JOIN_DM_WAIT_SEC = orig_wait

    results = await asyncio.gather(*(join(f"member_{i}", c, ctx) for i in range(50)))
    check("50 параллельных нажатий → 50 участников, каждому JOIN_OK в личку",
          all(r == {} for r in results) and await db.count_participants(c) == 53
          and all(last_dm(f"member_{i}")["message"].startswith("✅") for i in range(50)))

    patches_before = len(fake.posts.patches)
    await giveaway.refresh_counters()
    mine = [o for pid, o in fake.posts.patches[patches_before:] if pid == a["id"]]
    check("счётчик перерисован: 53", len(mine) == 1 and "👥 Участников: 53" in body(mine[0]))
    check("после перерисовки анонс остаётся одной рамкой, заголовок над ней",
          mine and is_card(mine[0]) and mine[0]["message"] == a["message"] != "", str(mine))
    check("при перерисовке метка и кнопка на месте", mine and mine[0]["props"].get("giveaway_id") == str(c)
          and mine[0]["props"]["attachments"][0]["actions"][0]["name"] == texts.BTN_JOIN)
    check("у кнопки постоянный id «join» и в анонсе, и после перерисовки",
          a["props"]["attachments"][0]["actions"][0].get("id") == "join"
          and mine[0]["props"]["attachments"][0]["actions"][0].get("id") == "join")
    n = len(fake.posts.patches)
    await giveaway.refresh_counters()
    check("без изменений — без перерисовки", len(fake.posts.patches) == n)
    await join("member_late", c, ctx)
    await giveaway.refresh_counters()
    check("новый участник → перерисовка 54", "👥 Участников: 54" in body(fake.posts.posts[a["id"]]))
    giveaway._rendered_counts.clear()
    n = len(fake.posts.patches)
    await giveaway.refresh_counters()
    check("после «перезапуска» — одна перерисовка на каждый активный анонс",
          len(fake.posts.patches) - n == len(await db.active_with_counts()))

    await db.execute("UPDATE contests SET end_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), c))
    r = await join("member_after", c, ctx)
    check("время вышло (итоги ещё не подведены) → JOIN_CLOSED в личку", r == {}
          and last_dm("member_after")["message"] == texts.JOIN_CLOSED.format(title="Участие")
          and not await db.is_participant(c, "member_after"))
    r = await join("member_x", c, ctx)
    check("и после закрытия счётчик не растёт", await db.count_participants(c) == 54)

    r = await dispatch.handle_button({"user_id": BOT, "context": {"action": "join"}})
    check("неподписанное нажатие отклонено", "проверку подлинности" in r["ephemeral_text"])


async def scenario_cancel_active():
    print("Отмена после старта невозможна")
    c = await make_contest(-timedelta(seconds=1), timedelta(hours=1), title="Идёт")
    await scheduler.tick()
    ctx = dispatch.sign({"action": "contest_cancel", "contest_id": str(c), "origin": "reminder"})
    r = await dispatch.handle_button({"user_id": ORG, "channel_id": f"dm-{ORG}", "post_id": "x", "context": ctx})
    check("отмена активного → CANCEL_TOO_LATE", r["update"]["message"] == texts.CANCEL_TOO_LATE
          and await status(c) == "active")
    await db.execute("UPDATE contests SET status = 'finished' WHERE id = ?", (c,))
    r = await dispatch.handle_button({"user_id": ORG, "channel_id": f"dm-{ORG}", "post_id": "x", "context": ctx})
    check("отмена завершённого → «уже завершён»", r["update"]["message"] == "Конкурс уже завершён — отменить нельзя.")


async def scenario_immediate_wizard():
    print("Мастер: «Опубликовать сразу» → анонс в канале")
    uid = "creator_now"
    fake.channels.members[GOOD].add(uid)
    orig = fake.channels.get_channel_member

    def member_admin(channel_id, user_id):
        if user_id == uid:
            return {"user_id": uid, "roles": "channel_user channel_admin"}
        return orig(channel_id, user_id)
    fake.channels.get_channel_member = member_admin
    dm = f"dm-{uid}"
    payload = {"user_id": uid, "user_name": "creator", "channel_id": dm, "post_id": "x"}

    async def say(text):
        await wizard.handle_dm({"message": text, "file_ids": []}, uid, "creator", text, dm)

    def last_ctx(name):
        for p in reversed(fake.posts.in_channel(dm)):
            ctx = button_ctx(p, name)
            if ctx:
                return p["id"], ctx
        raise AssertionError(name)

    async def press(name):
        pid, ctx = last_ctx(name)
        return await dispatch.handle_button({**payload, "post_id": pid, "context": ctx})

    await say("привет")
    await press(texts.BTN_CREATE)
    await say(GOOD)
    await say("Сразу")
    await say("Стикеры")
    await press(texts.BTN_START_NOW)
    await say(timeutil.fmt(now() + timedelta(hours=1)))
    await say("1")
    await press(texts.BTN_SKIP_IMAGE)
    await press(texts.BTN_CONFIRM)
    await asyncio.sleep(0.1)
    c = await db.fetchone("SELECT * FROM contests WHERE creator_id = ?", (uid,))
    check("опубликован сразу, без шага планировщика", c["status"] == "active" and len(announce_posts(c["id"])) == 1)
    msgs = [p["message"] for p in fake.posts.in_channel(dm)]
    check("в ЛС: CREATED_IMMEDIATE, затем ссылка на анонс",
          msgs[-2] == texts.CREATED_IMMEDIATE.format(channel=link("general"))
          and msgs[-1].startswith("📣 Анонс розыгрыша «Сразу» опубликован"))
    await scheduler.tick()
    check("планировщик не дублирует", len(announce_posts(c["id"])) == 1)
    fake.channels.get_channel_member = orig


async def scenario_drafts_cleanup_and_loop():
    print("Уборка черновиков и циклы планировщика")
    old = iso(now() - timedelta(hours=30))
    await db.execute("INSERT INTO drafts (user_id, token, step, data, updated_at) VALUES ('old_user', 't', 'title', "
                     "'{\"dm\": \"dm-old_user\"}', ?)", (old,))
    scheduler._last_cleanup = None
    await scheduler.tick()
    check("просроченный черновик удалён", await db.get_draft("old_user") is None)

    tasks = [asyncio.create_task(scheduler.run()), asyncio.create_task(scheduler.run_counters())]
    await asyncio.sleep(0.1)
    alive = all(not t.done() for t in tasks)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    check("run()/run_counters() крутятся и останавливаются отменой", alive and all(t.cancelled() for t in tasks))


async def amain():
    await db.connect()
    wizard.register_actions()
    giveaway.register_actions()
    contests.register_actions()
    for sc in (scenario_publish, scenario_access, scenario_recovery, scenario_reminders_and_cancel,
               scenario_join_and_counter, scenario_cancel_active, scenario_immediate_wizard,
               scenario_drafts_cleanup_and_loop):
        try:
            await sc()
        except Exception as e:  # noqa: BLE001
            global failed
            failed += 1
            import traceback
            traceback.print_exc()
            print(f"  ✗ сценарий {sc.__name__} упал: {e!r}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
