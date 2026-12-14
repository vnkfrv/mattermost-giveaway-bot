"""Smoke-тест исправлений ревью 2026-12-15: транзакции при сбое COMMIT и отмене, фото MPO,
поиск своего поста глубже одной страницы, название закрытого канала, проверки ввода,
длина BUTTON_SECRET, «Я участвую!» во время публикации.
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_review2.py"""

import asyncio
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_rev2_")
ENV = {
    "URL": "mm.example.local", "BOT_TOKEN": "tok", "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087", "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"), "IMAGES_DIR": os.path.join(TMP, "data", "images"),
}
os.environ.update(ENV)

from PIL import Image  # noqa: E402
from mattermostdriver.exceptions import ResourceNotFound  # noqa: E402

import common  # noqa: E402
import db  # noqa: E402
import giveaway  # noqa: E402
import image_utils  # noqa: E402
import interactive  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402
import validators  # noqa: E402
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
CHAN = "c" * 26
SECRET_CHAN = "h" * 26


def _now_ms() -> int:
    return int(time.time() * 1000)


class FakePosts:
    """Лента канала с постраничной выдачей, как у GET /channels/{id}/posts."""

    def __init__(self):
        self.posts, self.n, self.page_calls = {}, 0, 0

    def add(self, channel_id, user_id, create_at, props=None, message="", root_id=""):
        self.n += 1
        pid = f"p{self.n:06d}"
        self.posts[pid] = {"id": pid, "channel_id": channel_id, "user_id": user_id, "create_at": create_at,
                           "delete_at": 0, "message": message, "props": props or {}, "root_id": root_id}
        return pid

    def create_post(self, options):
        pid = self.add(options["channel_id"], BOT, _now_ms(), options.get("props"), options.get("message", ""),
                       options.get("root_id", ""))
        self.posts[pid]["file_ids"] = options.get("file_ids")
        return dict(self.posts[pid])

    def patch_post(self, post_id, options=None):
        if post_id not in self.posts:
            raise ResourceNotFound("нет поста")
        self.posts[post_id].update({k: v for k, v in (options or {}).items() if k in ("message", "props")})
        return {"id": post_id}

    def get_post(self, post_id):
        if post_id not in self.posts:
            raise ResourceNotFound("нет поста")
        return dict(self.posts[post_id])

    def get_posts_for_channel(self, channel_id, params=None):
        params = params or {}
        self.page_calls += 1
        ids = sorted((p for p in self.posts.values() if p["channel_id"] == channel_id),
                     key=lambda p: (p["create_at"], p["id"]), reverse=True)
        ids = [p["id"] for p in ids]
        if params.get("since") is not None:
            ids = [i for i in ids if self.posts[i]["create_at"] >= params["since"]]
        else:
            per_page = int(params.get("per_page", 60))
            page = int(params.get("page", 0))
            ids = ids[page * per_page:(page + 1) * per_page]
        return {"order": ids, "posts": {i: self.posts[i] for i in ids}}

    def marked(self, key, cid):
        return [p for p in self.posts.values() if str(p["props"].get(key)) == str(cid)]


class FakeChannels:
    def __init__(self):
        # user_id -> запись участника в SECRET_CHAN (нет — не участник)
        self.secret_members = {BOT: {"roles": "channel_user"}}

    def get_channel(self, cid):
        if cid == SECRET_CHAN:
            return {"id": cid, "type": "P", "name": "hr-sokrashcheniya", "display_name": "HR сокращения",
                    "team_id": "t1", "delete_at": 0}
        return {"id": cid, "type": "O", "name": "general", "display_name": "Общий", "team_id": "t1", "delete_at": 0}

    def get_channel_member(self, cid, uid):
        if cid == SECRET_CHAN:
            if uid not in self.secret_members:
                raise ResourceNotFound("не участник")
            return {"user_id": uid, **self.secret_members[uid]}
        return {"user_id": uid, "roles": "channel_user channel_admin"}

    def create_direct_message_channel(self, ids):
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class FakeUsers:
    def get_user(self, uid):
        return {"id": BOT if uid == "me" else uid, "username": "bot" if uid == "me" else uid}

    def get_users_by_ids(self, options=None):
        return [{"id": u, "username": u, "delete_at": 0} for u in options]


class FakeTeams:
    def get_team(self, tid):
        return {"id": tid, "name": "team1"}


class FakeFiles:
    def upload_file(self, channel_id, files):
        return {"file_infos": [{"id": "f1"}]}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.users = FakePosts(), FakeChannels(), FakeUsers()
        self.teams, self.files = FakeTeams(), FakeFiles()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)


async def _no_sleep(_):
    return None
giveaway._sleep = _no_sleep
interactive.LOST_RESPONSE_CHECK_SEC = 0


async def make_contest(status, start_ago=timedelta(minutes=30), end_in=timedelta(hours=1), updated_ago=None,
                       announce_post_id=None):
    now = timeutil.now_utc()
    upd = timeutil.to_iso(now - (updated_ago or timedelta(0)))
    row = {"creator_id": ORG, "creator_username": "org", "title": "мерча", "prize": "Описание",
           "channel_id": CHAN, "channel_name": "general", "team_id": "t1", "start_mode": "scheduled",
           "start_at": timeutil.to_iso(now - start_ago), "end_at": timeutil.to_iso(now + end_in),
           "winners_count": 2, "status": status, "created_at": upd, "updated_at": upd,
           "announce_post_id": announce_post_id}
    return await db.create_contest(row, "nobody")


async def status(cid):
    return (await db.get_contest(cid))["status"]


# ---------------------------------------------------------------------------
# Транзакции
# ---------------------------------------------------------------------------

async def _probe_write_ok() -> bool:
    try:
        async with db.transaction() as c:
            await c.execute("INSERT INTO t_rev2 VALUES (2)")
        return await db.fetchval("SELECT COUNT(*) FROM t_rev2 WHERE x = 2") == 1
    except Exception as e:  # noqa: BLE001
        print("    запись после сбоя:", type(e).__name__, e)
        return False


async def test_transaction_commit_failure():
    print("БД: COMMIT не прошёл — соединение не остаётся внутри транзакции")
    await db.execute("CREATE TABLE IF NOT EXISTS t_rev2 (x INTEGER)")
    await db.execute("DELETE FROM t_rev2")
    conn = db.conn()
    real = conn.execute

    async def failing(sql, *a, **k):
        if sql == "COMMIT":
            raise sqlite3.OperationalError("database or disk is full")
        return await real(sql, *a, **k)

    conn.execute = failing
    raised = False
    try:
        async with db.transaction() as c:
            await c.execute("INSERT INTO t_rev2 VALUES (1)")
    except sqlite3.OperationalError:
        raised = True
    finally:
        conn.execute = real
    check("сбой COMMIT доходит до вызывающего", raised)
    check("незакоммиченная запись откатилась", await db.fetchval("SELECT COUNT(*) FROM t_rev2 WHERE x = 1") == 0)
    check("следующая транзакция работает (нет «transaction within a transaction»)", await _probe_write_ok())


async def test_transaction_cancel_on_begin():
    print("БД: отмена задачи на BEGIN — транзакция откатывается")
    await db.execute("DELETE FROM t_rev2")
    conn = db.conn()
    real = conn.execute

    async def cancelled_after_begin(sql, *a, **k):
        result = await real(sql, *a, **k)
        if sql == "BEGIN IMMEDIATE":
            raise asyncio.CancelledError()  # отмена пришла, когда BEGIN уже выполнился в потоке
        return result

    conn.execute = cancelled_after_begin
    cancelled = False
    try:
        async with db.transaction() as c:
            await c.execute("INSERT INTO t_rev2 VALUES (1)")
    except asyncio.CancelledError:
        cancelled = True
    finally:
        conn.execute = real
    check("отмена доходит до вызывающего", cancelled)
    check("после отмены на BEGIN запись снова работает", await _probe_write_ok())


# ---------------------------------------------------------------------------
# Фото MPO
# ---------------------------------------------------------------------------

def test_mpo_photo():
    print("Картинка: MPO (HDR-снимок телефона) принимается как JPEG")
    main_frame = Image.new("RGB", (4000, 3000), (30, 120, 200))
    gain_map = Image.new("RGB", (1000, 750), (90, 90, 90))
    buf = BytesIO()
    main_frame.save(buf, format="MPO", save_all=True, append_images=[gain_map])
    data = buf.getvalue()
    check("Pillow видит файл как MPO", Image.open(BytesIO(data)).format == "MPO")
    result = image_utils.normalize(data)
    check("normalize принимает MPO", result is not None)
    if result:
        out = Image.open(BytesIO(result[0]))
        check("на выходе JPEG основного кадра, вписанный в 1920×1080",
              result[1] == "jpg" and out.format == "JPEG" and out.size == (1440, 1080), f"{result[1]} {out.size}")


# ---------------------------------------------------------------------------
# Проверки ввода
# ---------------------------------------------------------------------------

def test_input_edges():
    print("Ввод: крайние значения дают подсказку, а не «Произошла ошибка»")
    try:
        parsed = timeutil.parse_local("01.01.0001 00:00")
        ok = parsed is None
    except Exception as e:  # noqa: BLE001
        ok, parsed = False, f"{type(e).__name__}: {e}"
    check("дата 01.01.0001 00:00 → «не дата», без исключения", ok, str(parsed))
    try:
        value, err = validators.start("01.01.0001 00:00", timeutil.now_utc())
        ok = value is None and err and err.startswith(texts.DATE_FORMAT.split("{")[0][:20])
    except Exception as e:  # noqa: BLE001
        ok, err = False, f"{type(e).__name__}: {e}"
    check("шаг «Начало»: год 0001 → подсказка формата", ok, str(err))
    try:
        value, err = validators.winners("9" * 5000)
        ok = value is None and err == texts.WINNERS_INVALID.format(max=validators.fmt_int(validators.MAX_WINNERS))
    except Exception as e:  # noqa: BLE001
        ok, err = False, f"{type(e).__name__}: {str(e)[:60]}"
    check("число победителей из 5000 цифр → подсказка, без исключения", ok, str(err))
    check("0005 победителей по-прежнему = 5", validators.winners("0005") == (5, None))
    check("10 000 с пробелом по-прежнему принимается", validators.winners("10 000") == (10000, None))


def test_preflight_secret_length():
    print("Preflight: BUTTON_SECRET короче 16 символов — бот не стартует")
    code = "import preflight; print('NCRIT', preflight.log_report())"
    project = os.path.dirname(os.path.abspath(db.__file__))

    def run(secret):
        env = dict(os.environ, BUTTON_SECRET=secret, PYTHONPATH=project)
        r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=TMP, timeout=60)
        return r.stdout + r.stderr

    out = run("short-123")
    check("9 символов → 1 критичная, с подсказкой", "NCRIT 1" in out and "BUTTON_SECRET короче 16" in out, out[-400:])
    out = run("x" * 16)
    check("16 символов → 0 критичных", "NCRIT 0" in out, out[-400:])


# ---------------------------------------------------------------------------
# Название закрытого канала
# ---------------------------------------------------------------------------

async def test_channel_name_hidden():
    print("Мастер: название закрытого канала видит только его участник")
    info, err = await wizard._check_channel("stranger00000000000000000x", SECRET_CHAN)
    check("посторонний: отказ без названия канала, с присланным ID",
          info is None and "HR сокращения" not in err and SECRET_CHAN in err, err)
    fake.channels.secret_members["member0000000000000000000x"] = {"roles": "channel_user"}
    info, err = await wizard._check_channel("member0000000000000000000x", SECRET_CHAN)
    check("участник не админ: отказ с названием канала", info is None and "HR сокращения" in err, err)
    fake.channels.secret_members["admin00000000000000000000x"] = {"roles": "channel_user channel_admin"}
    info, err = await wizard._check_channel("admin00000000000000000000x", SECRET_CHAN)
    check("админ канала: канал подходит", err is None and info["channel_display_name"] == "HR сокращения", str(err))


# ---------------------------------------------------------------------------
# «Я участвую!» во время публикации
# ---------------------------------------------------------------------------

async def test_join_while_publishing():
    print("«Я участвую!»: анонс уже в канале, публикация ещё не записана")
    cid = await make_contest("publishing")
    text = await giveaway._join({"user_id": "joiner000000000000000000x", "context": {"contest_id": str(cid)}})
    check("ответ — «нажмите ещё раз», а не «приём завершён»",
          text == texts.JOIN_RETRY.format(title="мерча"), str(text))
    cid = await make_contest("publishing", end_in=timedelta(seconds=-5))
    text = await giveaway._join({"user_id": "joiner000000000000000000x", "context": {"contest_id": str(cid)}})
    check("время приёма вышло — «приём завершён», как раньше", text == texts.JOIN_CLOSED.format(title="мерча"), str(text))


# ---------------------------------------------------------------------------
# Поиск своего поста глубже одной страницы
# ---------------------------------------------------------------------------

def _chatter(n, start_ms):
    for i in range(n):
        fake.posts.add(CHAN, "chatty00000000000000000x", start_ms + 1000 + i, message=f"сообщение {i}")


async def test_deep_announcement_search():
    print("Публикация: анонс найден после 450 чужих сообщений — второй не выходит")
    cid = await make_contest("publishing", updated_ago=timedelta(minutes=10))
    attempt_ms = _now_ms() - 10 * 60 * 1000
    fake.posts.add(CHAN, BOT, attempt_ms + 500, props={"giveaway_id": str(cid)}, message="")
    _chatter(450, attempt_ms + 600)
    await giveaway.publish(cid)
    c = await db.get_contest(cid)
    announces = fake.posts.marked("giveaway_id", cid)
    check("анонс в канале один", len(announces) == 1, str(len(announces)))
    check("конкурс active со ссылкой на найденный анонс",
          c["status"] == "active" and c["announce_post_id"] == announces[0]["id"], f"{c['status']} {c['announce_post_id']}")


async def test_deep_results_search():
    print("Итоги: пост итогов найден после 450 чужих сообщений — второй не выходит")
    announce = fake.posts.add(CHAN, BOT, _now_ms() - 3600 * 1000, props={"giveaway_id": "x"})
    cid = await make_contest("drawing", start_ago=timedelta(hours=2), end_in=timedelta(minutes=-20),
                             announce_post_id=announce)
    async with db.transaction() as c:
        await c.executemany("INSERT INTO participants VALUES (?, ?, ?, ?)",
                            [(cid, f"r{i}", f"r{i}", timeutil.now_iso()) for i in range(3)])
    await db.save_winners(cid, [{"user_id": "r0", "username": "r0"}, {"user_id": "r1", "username": "r1"}])
    end_ms = _now_ms() - 20 * 60 * 1000
    fake.posts.add(CHAN, BOT, end_ms + 3000, props={"giveaway_result_id": str(cid)}, message="итоги")
    _chatter(450, end_ms + 4000)
    await giveaway.finish(cid)
    results = fake.posts.marked("giveaway_result_id", cid)
    check("пост итогов один", len(results) == 1, str(len(results)))
    check("конкурс завершён, id итогов записан",
          await status(cid) == "finished" and (await db.get_contest(cid))["result_post_id"] == results[0]["id"])


async def test_search_stops_at_attempt():
    print("Поиск: листает только до момента попытки (с запасом), а не весь канал")
    channel = "s" * 26
    old_ms = _now_ms() - 3 * 3600 * 1000
    for i in range(3000):
        fake.posts.add(channel, "chatty00000000000000000x", old_ms + i)
    fake.posts.page_calls = 0
    found = await interactive.find_own_post(channel, _now_ms() - 60 * 1000, lambda p: True)
    check("старых постов 3000 — одна страница и «не найден»", found is None and fake.posts.page_calls == 1,
          f"{found} {fake.posts.page_calls}")
    busy = "b" * 26
    for i in range(6000):
        fake.posts.add(busy, "chatty00000000000000000x", _now_ms() + i)
    fake.posts.page_calls = 0
    found = await interactive.find_own_post(busy, _now_ms() - 60 * 1000, lambda p: True)
    check("свежих постов 6000 — предел 25 страниц", found is None and fake.posts.page_calls == 25,
          str(fake.posts.page_calls))


async def amain():
    await db.connect()
    try:
        for t in (test_transaction_commit_failure, test_transaction_cancel_on_begin, test_channel_name_hidden,
                  test_join_while_publishing, test_deep_announcement_search, test_deep_results_search,
                  test_search_stops_at_attempt):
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
    test_mpo_photo()
    test_input_edges()
    test_preflight_secret_length()


if __name__ == "__main__":
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
