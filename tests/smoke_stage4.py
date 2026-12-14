"""Smoke-тест этапа 4 (розыгрыш, итоги, CSV, восстановление drawing).
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stage4.py"""

import asyncio
import csv
import io
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import timedelta

TMP = tempfile.mkdtemp(prefix="giveaway_smoke4_")
os.environ.update({
    "URL": "mm.example.local",
    "BOT_TOKEN": "tok",
    "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087",
    "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"),
    "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

from mattermostdriver.exceptions import InvalidOrMissingParameters, ResourceNotFound, NotEnoughPermissions  # noqa: E402

import common  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import interactive  # noqa: E402
import render  # noqa: E402
import scheduler  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402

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
GOOD = "a" * 26
NOBOT = "b" * 26


class FakePosts:
    def __init__(self):
        self.posts, self.order, self.patches = {}, [], []
        self.n = 0
        self.fail = None  # callable(options) -> None | "before" | "after"

    def create_post(self, options):
        mode = self.fail(options) if self.fail else None
        if mode == "before":
            raise RuntimeError("сбой до создания")
        if isinstance(mode, type):
            raise mode("in_reply_to")  # сервер отклонил пост (400/403/404)
        self.n += 1
        pid = f"p{self.n}"
        post = {"id": pid, "user_id": BOT, "root_id": options.get("root_id", ""),
                **{k: (dict(v) if isinstance(v, dict) else v) for k, v in options.items()}}
        self.posts[pid] = post
        self.order.append(pid)
        if mode == "after":
            raise RuntimeError("ответ потерян")
        return dict(post)

    def patch_post(self, post_id, options=None):
        self.patches.append((post_id, options))
        if post_id in self.posts:
            self.posts[post_id].update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def get_post(self, post_id):
        post = self.posts.get(post_id)
        if post and post["channel_id"] in fake.channels.no_bot:
            raise NotEnoughPermissions("no")
        if post is None or post.get("delete_at"):
            raise ResourceNotFound("nf")
        return dict(post)

    def delete_post(self, post_id):
        if post_id not in self.posts:
            raise ResourceNotFound("nf")
        self.posts[post_id]["delete_at"] = 1
        return {"status": "OK"}

    def get_posts_for_channel(self, channel_id, params=None):
        if channel_id in fake.channels.no_bot:
            raise NotEnoughPermissions("no")
        ids = [p for p in reversed(self.order) if self.posts[p]["channel_id"] == channel_id][:200]
        return {"order": ids, "posts": {p: self.posts[p] for p in ids}}

    def get_thread(self, post_id):
        ids = [p for p in self.order if p == post_id or self.posts[p].get("root_id") == post_id]
        return {"order": ids, "posts": {p: self.posts[p] for p in ids}}

    def in_channel(self, channel_id, root=None):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == channel_id
                and (root is None or self.posts[p].get("root_id") == root)]


class FakeChannels:
    def __init__(self):
        self.channels = {GOOD: {"id": GOOD, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0},
                         NOBOT: {"id": NOBOT, "type": "O", "name": "lost", "team_id": "t1", "delete_at": 0}}
        self.no_bot = set()

    def get_channel(self, channel_id):
        if channel_id not in self.channels:
            raise ResourceNotFound("nf")
        return self.channels[channel_id]

    def get_channel_member(self, channel_id, user_id):
        if user_id == BOT and channel_id in self.no_bot:
            raise ResourceNotFound("nf")
        return {"user_id": user_id}

    def create_direct_message_channel(self, ids):
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class FakeFiles:
    def __init__(self):
        self.uploads = []  # (channel, filename, data)
        self.fail_channels = set()

    def upload_file(self, channel_id, files):
        if channel_id in self.fail_channels:
            raise RuntimeError("загрузка файлов недоступна")
        name, data = files["files"]
        self.uploads.append((channel_id, name, data if isinstance(data, bytes) else b""))
        return {"file_infos": [{"id": f"f{len(self.uploads)}"}]}


class FakeUsers:
    def __init__(self):
        self.deactivated = set()
        self.calls = 0
        self.fail = False

    def get_user(self, user_id):
        return {"id": user_id, "username": user_id}

    def get_users_by_ids(self, options=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("users/ids недоступен")
        return [{"id": u, "username": u, "delete_at": 123 if u in self.deactivated else 0} for u in options]


class FakeTeams:
    def get_team(self, team_id):
        return {"id": team_id, "name": "team1"}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.files = FakePosts(), FakeChannels(), FakeFiles()
        self.users, self.teams = FakeUsers(), FakeTeams()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)
# Ревью 2026-10-26: повтор публикации/итогов — не раньше чем через минуту, проверка
# «создан ли пост при ошибке» — через 1,5 с. В старых сценариях — сразу.
giveaway._LOST_POST_GRACE_SEC = 0
interactive.LOST_RESPONSE_CHECK_SEC = 0

now = timeutil.now_utc
iso = timeutil.to_iso
_n = 0


async def make_active(n_participants, winners_count=2, channel=GOOD, title=None, names=None):
    """Публикует конкурс, добавляет участников и «закрывает» приём (end_at в прошлом)."""
    global _n
    _n += 1
    t = timeutil.now_iso()
    row = {"creator_id": ORG, "creator_username": "org", "title": title or f"Конкурс {_n}", "prize": "Наушники",
           "channel_id": channel, "channel_name": fake.channels.channels[channel]["name"], "team_id": "t1",
           "start_mode": "scheduled", "start_at": iso(now() - timedelta(seconds=1)),
           "end_at": iso(now() + timedelta(hours=1)), "winners_count": winners_count, "status": "scheduled",
           "created_at": t, "updated_at": t}
    cid = await db.create_contest(row, "nobody")
    await giveaway.publish(cid)
    names = names or [f"u{_n}_{i:05d}" for i in range(n_participants)]
    rows = [(cid, u, u, iso(now() - timedelta(minutes=len(names) - i))) for i, u in enumerate(names)]
    async with db.transaction() as c:
        await c.executemany("INSERT INTO participants (contest_id, user_id, username, joined_at) VALUES (?,?,?,?)", rows)
    return cid, names


async def close(cid):
    await db.execute("UPDATE contests SET end_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), cid))


async def status(cid):
    return (await db.get_contest(cid))["status"]


def results_posts(cid):
    return [p for p in fake.posts.posts.values()
            if str((p.get("props") or {}).get("giveaway_result_id")) == str(cid)]


def last_dm():
    posts = fake.posts.in_channel(f"dm-{ORG}")
    return posts[-1]


def csv_rows(data: bytes):
    check("CSV: UTF-8 с BOM", data.startswith(b"\xef\xbb\xbf"))
    return list(csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))


# ---------------------------------------------------------------------------

def test_render():
    print("render: перечисления и текст итогов")
    check("join_ru: 1", render.join_ru(["@a"]) == "@a")
    check("join_ru: 2", render.join_ru(["@a", "@b"]) == "@a и @b")
    check("join_ru: 4", render.join_ru(["@a", "@b", "@c", "@d"]) == "@a, @b, @c и @d")
    c = {"title": "Мерч к Новому году", "prize": "P"}
    header = "**🏆 Итоги: Мерч к Новому году**"
    t = render.results_text(c, ["a"], 3, 10)
    check("один победитель", t == header + "\n🎉 Участников: 3, победитель: @a\nПоздравляем! 🎊", t)
    t = render.results_text(c, ["a", "b", "c", "d"], 3234, 10)
    check("четверо — «победители: @a, @b, @c и @d», число с разделителем",
          t == header + "\n🎉 Участников: 3\u00a0234, победители: @a, @b, @c и @d\nПоздравляем! 🎊", t)
    t = render.results_text(c, [], 0, 10)
    check("никого — RESULTS_EMPTY", t == header + "\n" + texts.RESULTS_EMPTY, t)
    ten = [f"u{i}" for i in range(10)]
    t = render.results_text(c, ten, 50, 10)
    check("ровно 10 — все упоминания в посте", all(f"@u{i}" in t for i in range(10)) and "файл" not in t, t)
    eleven = [f"u{i}" for i in range(11)]
    t = render.results_text(c, eleven, 3234, 10)
    check("11 — без упоминаний, «победителей: 11. Полный список — в приложенном файле»",
          t == header + "\n🎉 Участников: 3\u00a0234, победителей: 11. Полный список — в приложенном файле."
          "\nПоздравляем! 🎊", t)
    t = render.results_text(c, eleven, 3234, 10, file_attached=False)
    check("файл не приложился — RESULTS_FILE_FAILED", "@" not in t
          and texts.RESULTS_FILE_FAILED.format(count="3\u00a0234", k="11") in t, t)
    check("заголовок: регистр как ввели, звёздочки экранированы",
          render.heading_title({"title": "Ёлок **2**"}) == "Ёлок \\*\\*2\\*\\*")
    d = {"title": "Мерч к Новому году!", "prize": "Дарим худи!\nЖмите кнопку.", "start_at": None,
         "end_at": timeutil.now_iso(), "winners_count": 3}
    a = render.announce_text(d, 0, "F")
    check("анонс: заголовок «🎁 Мерч к Новому году!» как ввели, отдельно от текста",
          render.announce_heading(d) == "**🎁 Мерч к Новому году!**", render.announce_heading(d))
    check("анонс: в рамке сразу описание как есть", a.startswith("Дарим худи!\nЖмите кнопку.\n📅 Начало: "), a)
    s = render.creator_summary({"title": "Мерч к Новому году"}, [f"w{i}" for i in range(13)], 100, 10)
    check("сводка организатору: «Розыгрыш «Мерч к Новому году»», первые 10 и «… и ещё 3»",
          s.startswith("🏁 Розыгрыш «Мерч к Новому году» завершён.") and "@w9" in s and "@w10" not in s and "… и ещё 3" in s
          and texts.FINISHED_CSV_NOTE in s, s)


async def scenario_basic():
    print("Розыгрыш: два победителя из пяти")
    cid, names = await make_active(5, winners_count=2, title="мерча")
    announce_id = (await db.get_contest(cid))["announce_post_id"]
    await scheduler.tick()
    check("до окончания — active", await status(cid) == "active")
    await close(cid)
    await scheduler.tick()
    c = await db.get_contest(cid)
    check("после окончания — finished", c["status"] == "finished" and c["finished_at"])
    winners = await db.list_winners(cid)
    check("два разных победителя из участников", len(winners) == 2 and len({w["user_id"] for w in winners}) == 2
          and all(w["user_id"] in names for w in winners))
    main = results_posts(cid)
    check("итоги одним новым постом в канале", len(main) == 1 and main[0]["channel_id"] == GOOD
          and not main[0]["root_id"] and c["result_post_id"] == main[0]["id"])
    check("итоги — ответ на анонс в общей ленте (props.in_reply_to), не в треде",
          main[0]["props"].get("in_reply_to") == {"id": announce_id} and not main[0]["root_id"], str(main[0]["props"]))
    m = main[0]["message"]
    w = [f"@{x['username']}" for x in winners]
    check("текст итогов: заголовок заглавными, участники и победители одной строкой",
          m == f"**🏆 Итоги: мерча**\n🎉 Участников: 5, победители: {w[0]} и {w[1]}\nПоздравляем! 🎊", m)
    check("2 победителя — к посту итогов файл не приложен", not main[0].get("file_ids")
          and not [u for u in fake.files.uploads if u[0] == GOOD and u[1].endswith(".csv")])
    a = fake.posts.posts[announce_id]
    check("анонс закрыт: без кнопки, «приём завершён», 5 участников",
          not buttons_of(a) and body(a).endswith(texts.ANNOUNCE_FOOTER_CLOSED)
          and "👥 Участников: 5" in body(a) and a["props"].get("giveaway_id") == str(cid))
    check("закрытый анонс — та же рамка, только без кнопки; заголовок на месте",
          is_card(a) and a["message"] == "**🎁 мерча**", str(a))
    dm = last_dm()
    check("организатору сводка с победителями", dm["message"].startswith("🏁 Розыгрыш «мерча» завершён. Участников: 5, победителей: 2.")
          and w[0] in dm["message"] and texts.FINISHED_CSV_NOTE in dm["message"])
    ch, name, data = fake.files.uploads[-1]
    check("CSV загружен в ЛС организатора", dm.get("file_ids") and ch == f"dm-{ORG}" and name == f"winners_{cid}_full.csv")
    rows = csv_rows(data)
    check("CSV: заголовок и 2 строки по местам", rows[0] == ["место", "username", "user_id", "время участия (МСК)"]
          and [r[0] for r in rows[1:]] == ["1", "2"] and rows[1][1] == winners[0]["username"])
    check("CSV: время участия в МСК", timeutil.parse_local(rows[1][3]) is not None)
    n_posts = len(fake.posts.order)
    await scheduler.tick()
    await giveaway.finish(cid)
    check("повторные вызовы — ничего не делают", len(fake.posts.order) == n_posts)
    r = await dispatch.handle_button({"user_id": "late", "channel_id": GOOD, "context": dispatch.sign(
        {"action": "join", "contest_id": str(cid)})})
    late = fake.posts.in_channel("dm-late")
    check("после итогов «Я участвую!» → в канале ничего, JOIN_CLOSED в личку", r == {} and late
          and late[-1]["message"] == texts.JOIN_CLOSED.format(title="мерча"), str(r))


async def scenario_variants():
    print("Варианты: один, четверо, никого, меньше чем призов")
    cid, _ = await make_active(3, winners_count=1, title="Один")
    await close(cid)
    await scheduler.tick()
    w = await db.list_winners(cid)
    check("один победитель → «победитель: @x»", f", победитель: @{w[0]['username']}\n" in results_posts(cid)[0]["message"])

    cid, _ = await make_active(10, winners_count=4, title="Четверо")
    await close(cid)
    await scheduler.tick()
    w = [f"@{x['username']}" for x in await db.list_winners(cid)]
    check("четверо → «@a, @b, @c и @d»", f", победители: {w[0]}, {w[1]}, {w[2]} и {w[3]}\n" in results_posts(cid)[0]["message"])

    uploads = len(fake.files.uploads)
    cid, _ = await make_active(0, winners_count=3, title="Пусто")
    await close(cid)
    await scheduler.tick()
    m = results_posts(cid)[0]["message"]
    check("нет участников → RESULTS_EMPTY", m.endswith(texts.RESULTS_EMPTY) and await status(cid) == "finished")
    check("организатору «Участников не было», без CSV", last_dm()["message"].endswith(texts.FINISHED_NO_PARTICIPANTS)
          and len(fake.files.uploads) == uploads and not last_dm().get("file_ids"))

    cid, names = await make_active(3, winners_count=10, title="Мало")
    await close(cid)
    await scheduler.tick()
    w = await db.list_winners(cid)
    check("участников меньше призов → побеждают все", sorted(x["user_id"] for x in w) == sorted(names))


async def scenario_deactivated():
    print("Деактивированные победители")
    cid, names = await make_active(6, winners_count=2, title="Деакт")
    fake.users.deactivated = set(names[2:])
    await close(cid)
    await scheduler.tick()
    w = sorted(x["user_id"] for x in await db.list_winners(cid))
    check("деактивированные заменены активными", w == sorted(names[:2]), str(w))
    fake.users.deactivated = set()

    cid, names = await make_active(6, winners_count=3, title="Проверка упала")
    fake.users.fail = True
    await close(cid)
    await scheduler.tick()
    fake.users.fail = False
    check("проверка не удалась → никого не исключаем", len(await db.list_winners(cid)) == 3)

    cid, names = await make_active(4, winners_count=2, title="Все ушли")
    fake.users.deactivated = set(names)
    await close(cid)
    await scheduler.tick()
    fake.users.deactivated = set()
    check("все деактивированы → без победителей, текст «не было участников»",
          await db.list_winners(cid) == [] and results_posts(cid)[0]["message"].endswith(texts.RESULTS_EMPTY))


async def scenario_fairness():
    print("Честность выборки (300 розыгрышей 1 из 3)")
    wins = Counter()
    for _ in range(300):
        cid, names = await make_active(3, winners_count=1, names=["alice", "bob", "carol"])
        await db.set_status(cid, "active", "drawing")
        w = await giveaway._ensure_winners(await db.get_contest(cid))
        wins[w[0]["user_id"]] += 1
        await db.set_status(cid, "drawing", "finished")
    check("каждый выигрывает 60–140 раз из 300 (ожидание 100)", all(60 <= wins[n] <= 140 for n in ("alice", "bob", "carol")),
          str(dict(wins)))


async def scenario_recovery():
    print("Сбои и восстановление drawing")
    cid, _ = await make_active(5, winners_count=2, title="Сбой итогов")
    fake.posts.fail = lambda o: "before" if (o.get("props") or {}).get("giveaway_result_id") else None
    await close(cid)
    await scheduler.tick()
    first = [w["user_id"] for w in await db.list_winners(cid)]
    check("итоги не опубликованы → drawing, победители уже сохранены", await status(cid) == "drawing" and len(first) == 2)
    fake.posts.fail = None
    await scheduler.tick()
    check("следующий шаг: те же победители, итоги один раз",
          [w["user_id"] for w in await db.list_winners(cid)] == first and len(results_posts(cid)) == 1
          and await status(cid) == "finished")

    cid, _ = await make_active(5, winners_count=2, title="Ответ потерян")
    fake.posts.fail = lambda o: "after" if (o.get("props") or {}).get("giveaway_result_id") else None
    await close(cid)
    await scheduler.tick()
    fake.posts.fail = None
    check("пост итогов создан, ответ потерян → drawing", await status(cid) == "drawing" and len(results_posts(cid)) == 1)
    await scheduler.tick()
    check("найден по метке → без дубля", await status(cid) == "finished" and len(results_posts(cid)) == 1
          and (await db.get_contest(cid))["result_post_id"] == results_posts(cid)[0]["id"])

    cid, _ = await make_active(3, winners_count=1, channel=NOBOT, title="Бот удалён")
    fake.channels.no_bot.add(NOBOT)
    fake.posts.fail = lambda o: "before" if o.get("channel_id") == NOBOT else None
    await close(cid)
    await scheduler.tick()
    dm = last_dm()
    check("бота удалили из канала → сразу finished + предупреждение и CSV организатору",
          await status(cid) == "finished" and dm["message"].startswith(
              texts.RESULTS_NOT_POSTED.format(channel=link("lost", "lost"))) and dm.get("file_ids"))

    cid, _ = await make_active(3, winners_count=1, title="MM лежит")
    fake.posts.fail = lambda o: "before" if (o.get("props") or {}).get("giveaway_result_id") else None
    await close(cid)
    await scheduler.tick()
    s1 = await status(cid)
    await scheduler.tick()
    s2 = await status(cid)
    await scheduler.tick()
    s3 = await status(cid)
    fake.posts.fail = None
    check("временный сбой: 2 шага ждём, на 3-м сдаёмся", (s1, s2, s3) == ("drawing", "drawing", "finished"))
    check("организатору — предупреждение", last_dm()["message"].startswith("⚠️ Не удалось опубликовать итоги"))


async def scenario_counter_race():
    print("Счётчик не возвращает кнопку на закрытый анонс")
    cid, _ = await make_active(4, winners_count=1, title="Гонка")
    await giveaway.refresh_counters()
    stale = await db.active_with_counts()
    await close(cid)
    await giveaway.finish(cid)
    announce_id = (await db.get_contest(cid))["announce_post_id"]
    orig = db.active_with_counts

    async def stale_rows():
        return stale
    db.active_with_counts = stale_rows
    giveaway._rendered_counts.clear()
    n = len(fake.posts.patches)
    try:
        await giveaway.refresh_counters()
    finally:
        db.active_with_counts = orig
    touched = [pid for pid, _ in fake.posts.patches[n:] if pid == announce_id]
    check("устаревший список «active» → анонс не тронут", not touched
          and not buttons_of(fake.posts.posts[announce_id]))


async def scenario_file():
    print("Больше 10 победителей — список файлом к посту итогов")
    orig_sleep = giveaway._sleep

    async def no_sleep(_):
        return None
    giveaway._sleep = no_sleep
    try:
        cid, names = await make_active(40, winners_count=11, title="наушников")
        await close(cid)
        await scheduler.tick()
        winners = await db.list_winners(cid)
        main = results_posts(cid)
        m = main[0]["message"]
        check("пост без упоминаний: «победителей: 11. Полный список — в приложенном файле»",
              "@" not in m and texts.RESULTS_FILE.format(count="40", k="11") in m, m)
        up = [u for u in fake.files.uploads if u[0] == GOOD and u[1] == f"winners_{cid}.csv"]
        check("к посту итогов приложен CSV", len(up) == 1 and main[0].get("file_ids"))
        rows = csv_rows(up[0][2])
        check("CSV в канале: только место и ник, 11 строк по местам", rows[0] == ["место", "username"]
              and [r[1] for r in rows[1:]] == [w["username"] for w in winners]
              and [r[0] for r in rows[1:]] == [str(i) for i in range(1, 12)])
        dm = last_dm()
        ch, name, data = fake.files.uploads[-1]
        check("организатору — сводка и полный CSV", not dm["message"].startswith("⚠️") and dm.get("file_ids")
              and ch == f"dm-{ORG}" and name == f"winners_{cid}_full.csv" and len(csv_rows(data)[0]) == 4)

        cid, _ = await make_active(20, winners_count=12, title="без файла")
        fake.files.fail_channels = {GOOD}
        n_up = len(fake.files.uploads)
        await close(cid)
        await scheduler.tick()
        fake.files.fail_channels = set()
        post = results_posts(cid)[0]
        check("файл в канал не загрузился → итоги всё равно вышли, текст RESULTS_FILE_FAILED",
              await status(cid) == "finished" and not post.get("file_ids")
              and texts.RESULTS_FILE_FAILED.format(count="20", k="12") in post["message"], post["message"])
        dm = last_dm()
        check("организатору — RESULTS_FILE_NOT_ATTACHED и полный CSV",
              dm["message"].startswith(texts.RESULTS_FILE_NOT_ATTACHED.format(channel=link("general")))
              and dm.get("file_ids") and len(fake.files.uploads) == n_up + 1)

        cid, _ = await make_active(30, winners_count=15, title="ответ потерян")
        fake.posts.fail = lambda o: "after" if (o.get("props") or {}).get("giveaway_result_id") else None
        await close(cid)
        await scheduler.tick()
        fake.posts.fail = None
        await scheduler.tick()
        up = [u for u in fake.files.uploads if u[0] == GOOD and u[1] == f"winners_{cid}.csv"]
        check("ответ на пост с файлом потерян → найден по метке: один пост, файл загружен один раз",
              await status(cid) == "finished" and len(results_posts(cid)) == 1 and len(up) == 1)
    finally:
        giveaway._sleep = orig_sleep


async def scenario_announce_deleted():
    print("Анонс удалили из канала вручную — итогов нет, в канале тишина, организатору строка")
    cid, _ = await make_active(4, winners_count=2, title="Удалённый")
    ann = (await db.get_contest(cid))["announce_post_id"]
    fake.posts.delete_post(ann)                       # кто-то удалил анонс руками
    await close(cid)
    n_chan = len(fake.posts.in_channel(GOOD))
    await giveaway.finish(cid)
    c = await db.get_contest(cid)
    check("розыгрыш снят: cancelled / announce_deleted", c["status"] == "cancelled"
          and c["fail_reason"] == "announce_deleted" and c["cancelled_at"], str((c["status"], c["fail_reason"])))
    check("в канал ничего: ни итогов, ни правки", not results_posts(cid) and len(fake.posts.in_channel(GOOD)) == n_chan)
    check("победители не разыграны", await db.list_winners(cid) == [])
    check("организатору ANNOUNCE_GONE", last_dm()["message"] == texts.ANNOUNCE_GONE.format(title="Удалённый", channel=link("general")))
    n_dm = len(fake.posts.in_channel(f"dm-{ORG}"))
    await giveaway.finish(cid)
    await scheduler.tick()
    check("повторный шаг ничего не дублирует", len(fake.posts.in_channel(f"dm-{ORG}")) == n_dm)
    check("в «Моих конкурсах» — «🗑 удалён»", render.status_label(c) == texts.STATUS_LABELS["deleted"])

    cid, _ = await make_active(3, winners_count=1, title="Итоги уже вышли")
    await close(cid)
    ann = (await db.get_contest(cid))["announce_post_id"]
    await db.execute("UPDATE contests SET status = 'drawing' WHERE id = ?", (cid,))
    fake.posts.create_post({"channel_id": GOOD, "message": "итоги до перезапуска",
                            "props": {"giveaway_result_id": str(cid)}})   # result_post_id не успел записаться
    fake.posts.delete_post(ann)
    n_dm = len(fake.posts.in_channel(f"dm-{ORG}"))
    await giveaway.finish(cid)
    check("итоги вышли до перезапуска, потом анонс удалили → обычное завершение, а не «анонс удалён»",
          await status(cid) == "finished" and len(results_posts(cid)) == 1
          and not any(p["message"].startswith("🗑") for p in fake.posts.in_channel(f"dm-{ORG}")[n_dm:]))

    cid, _ = await make_active(3, winners_count=1, title="Проверка не удалась")
    await close(cid)
    orig = fake.posts.get_post

    def flaky(post_id):
        raise RuntimeError("Mattermost моргнул")
    fake.posts.get_post = flaky
    try:
        await giveaway.finish(cid)
    finally:
        fake.posts.get_post = orig
    check("проверить анонс не удалось → итоги подводятся как обычно",
          await status(cid) == "finished" and len(results_posts(cid)) == 1)


async def scenario_reply_rejected():
    print("Сервер не принял итоги ответом на анонс (400)")
    for error, code in ((InvalidOrMissingParameters, 400), (NotEnoughPermissions, 403), (ResourceNotFound, 404)):
        cid, _ = await make_active(3, winners_count=1, title=f"Без ответа {code}")
        await close(cid)
        fake.posts.fail = lambda o, e=error: e if (o.get("props") or {}).get("in_reply_to") else None
        try:
            await giveaway.finish(cid)
        finally:
            fake.posts.fail = None
        main = results_posts(cid)
        check(f"отказ {code}, анонс на месте → итоги обычным постом, один, без in_reply_to",
              await status(cid) == "finished" and len(main) == 1 and "in_reply_to" not in main[0]["props"]
              and main[0]["message"].startswith(f"**🏆 Итоги: Без ответа {code}**"), str([p.get("props") for p in main]))

    cid, _ = await make_active(3, winners_count=1, title="Удалили в тот же миг")
    await close(cid)
    ann = (await db.get_contest(cid))["announce_post_id"]

    def reject_and_delete(o):
        if (o.get("props") or {}).get("in_reply_to"):
            fake.posts.delete_post(ann)          # анонс удалили, пока бот публиковал итоги
            return InvalidOrMissingParameters
        return None
    fake.posts.fail = reject_and_delete
    n_chan = len(fake.posts.in_channel(GOOD))
    try:
        await giveaway.finish(cid)
        check("первый шаг: итогов нет, конкурс ждёт следующего шага",
              await status(cid) == "drawing" and not results_posts(cid))
        await giveaway.finish(cid)
    finally:
        fake.posts.fail = None
    c = await db.get_contest(cid)
    check("следующий шаг: снят молча (cancelled / announce_deleted), в канале ничего",
          c["status"] == "cancelled" and c["fail_reason"] == "announce_deleted" and not results_posts(cid)
          and len(fake.posts.in_channel(GOOD)) == n_chan, str((c["status"], c["fail_reason"])))
    check("организатору ANNOUNCE_GONE",
          last_dm()["message"] == texts.ANNOUNCE_GONE.format(title="Удалили в тот же миг", channel=link("general")))


async def scenario_big():
    print("10 000 победителей")
    cid, names = await make_active(12000, winners_count=10000, title="Большой")
    calls = fake.users.calls
    await close(cid)
    t0 = time.monotonic()
    await scheduler.tick()
    dt = time.monotonic() - t0
    c = await db.get_contest(cid)
    winners = await db.list_winners(cid)
    check("finished, 10 000 разных победителей", c["status"] == "finished" and len(winners) == 10000
          and len({w["user_id"] for w in winners}) == 10000)
    check("проверка деактивации пачками по 200", fake.users.calls - calls == 50, str(fake.users.calls - calls))
    main = results_posts(cid)
    m = main[0]["message"]
    check("один короткий пост без упоминаний и с файлом", len(main) == 1 and "@" not in m and len(m) < 300
          and main[0].get("file_ids") and "Участников: 12\u00a0000, победителей: 10\u00a0000." in m, m)
    channel_csv = [u for u in fake.files.uploads if u[0] == GOOD and u[1] == f"winners_{cid}.csv"]
    check("CSV в канале на 10 000 строк", len(channel_csv) == 1 and len(csv_rows(channel_csv[0][2])) == 10001)
    rows = csv_rows(fake.files.uploads[-1][2])
    check("полный CSV организатору на 10 000 строк", len(rows) == 10001 and len(rows[0]) == 4)
    check(f"уложились по времени ({dt:.1f} с)", dt < 30)


async def amain():
    await db.connect()
    giveaway.register_actions()
    test_render()
    for sc in (scenario_basic, scenario_variants, scenario_deactivated, scenario_fairness, scenario_recovery,
               scenario_counter_race, scenario_file, scenario_announce_deleted, scenario_reply_rejected,
               scenario_big):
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
