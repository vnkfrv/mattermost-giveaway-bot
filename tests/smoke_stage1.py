"""Smoke-тест этапа 1 (каркас) бота розыгрышей. Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stage1.py"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

TMP = tempfile.mkdtemp(prefix="giveaway_smoke_")
ENV = {
    "URL": "mm.example.local",
    "BOT_TOKEN": "tok",
    "BOT_USERNAME": "GiveawayBot",
    "MM_SCHEME": "https",
    "MM_PORT": "443",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087",
    "BUTTON_SECRET": "s" * 32,
    "BUTTON_PORT": "18087",
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"),
    "IMAGES_DIR": os.path.join(TMP, "data", "images"),
}
os.environ.update(ENV)

PROJECT = os.environ.get("PYTHONPATH", "").split(os.pathsep)[0]

import config  # noqa: E402
import common  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import interactive  # noqa: E402
import main  # noqa: E402
import preflight  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402
import wizard  # noqa: E402

UTC = timezone.utc
passed = 0
failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name} {detail}")


# ---------------------------------------------------------------------------
# Фейковый Mattermost
# ---------------------------------------------------------------------------

class FakePosts:
    def __init__(self):
        self.created = []
        self.n = 0

    def create_post(self, options):
        self.n += 1
        self.created.append(options)
        return {"id": f"post{self.n}", **options}


class FakeChannels:
    def get_channel(self, channel_id):
        return {"id": channel_id, "type": "D"}


class FakeDriver:
    def __init__(self):
        self.posts = FakePosts()
        self.channels = FakeChannels()


def install_fake():
    fake = FakeDriver()
    common.driver = fake
    interactive.driver = fake
    return fake


def run_subprocess(code, env_over):
    env = dict(os.environ)
    env.update(env_over)
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                          cwd=TMP)


# ---------------------------------------------------------------------------

def test_config_preflight():
    print("config / preflight")
    check("BOT_USERNAME приводится к нижнему регистру", config.BOT_USERNAME == "giveawaybot")
    check("MM_SITE_URL по умолчанию без :443", config.MM_SITE_URL == "https://mm.example.local")
    check("лимиты по решениям заказчика",
          (config.MAX_WINNERS, config.MIN_DURATION_MIN, config.MAX_DURATION_DAYS,
           config.MAX_START_AHEAD_DAYS) == (10000, 5, 90, 7))
    check("валидный конфиг → 0 критичных", preflight.log_report() == 0)

    r = run_subprocess("import preflight; print('NCRIT', preflight.log_report())", {"BUTTON_SECRET": ""})
    check("пустой BUTTON_SECRET → критично", "NCRIT 1" in r.stdout, r.stdout + r.stderr)

    r = run_subprocess("import preflight; print('NCRIT', preflight.log_report())",
                       {"BOT_PUBLIC_URL": "10.0.0.1:8087", "WINNERS_PREVIEW_LIMIT": "500"})
    check("BOT_PUBLIC_URL без схемы + WINNERS_PREVIEW_LIMIT > 100 → 2 критичных",
          "NCRIT 2" in r.stdout, r.stdout + r.stderr)

    r = run_subprocess("import config", {"URL": ""})
    check("нет URL → выход с кодом 1", r.returncode == 1, str(r.returncode))

    r = run_subprocess("import config; print('TZ', config.DISPLAY_TZ_ERROR is not None)",
                       {"DISPLAY_TZ": "Mars/Olympus"})
    check("неизвестный DISPLAY_TZ → ошибка для preflight", "TZ True" in r.stdout, r.stdout + r.stderr)


def test_timeutil():
    print("timeutil")
    p = timeutil.parse_local("1.2.2027 9:05")
    check("Д.М.ГГГГ Ч:ММ по Москве → UTC", p == datetime(2027, 2, 1, 6, 5, tzinfo=UTC), str(p))
    check("пробелы по краям и между", timeutil.parse_local("  25.06.2027    14:00 ") is not None)
    check("31.02 → None", timeutil.parse_local("31.02.2027 10:00") is None)
    check("25:00 → None", timeutil.parse_local("25.06.2027 25:00") is None)
    check("год из 2 цифр → None", timeutil.parse_local("25.06.27 14:00") is None)
    check("текст → None", timeutil.parse_local("завтра") is None)
    d = datetime(2027, 6, 25, 11, 0, tzinfo=UTC)
    check("fmt в МСК", timeutil.fmt(d) == "25.06.2027 14:00", timeutil.fmt(d))
    check("fmt_date / fmt_time", (timeutil.fmt_date(d), timeutil.fmt_time(d)) == ("25.06.2027", "14:00"))
    iso = timeutil.to_iso(d)
    check("to_iso формат", iso == "2027-06-25T11:00:00+00:00", iso)
    check("from_iso обратно", timeutil.from_iso(iso) == d)
    now = datetime(2026, 10, 16, 21, 30, tzinfo=UTC)  # 17.10 00:30 МСК
    ex = timeutil.example_start(now)
    check("пример старта: завтра по МСК в 14:00", timeutil.fmt(ex) == "18.10.2026 14:00", timeutil.fmt(ex))
    check("пример окончания: +7 дней 18:00", timeutil.fmt(timeutil.example_end(ex)) == "25.10.2026 18:00")


async def test_dispatch_and_actions():
    print("dispatch / interactive")
    ctx = dispatch.sign({"action": "join", "contest_id": "12"})
    check("подпись проходит проверку", dispatch.verify(ctx))
    check("секрет не попадает в контекст", config.BUTTON_SECRET not in json.dumps(ctx))
    bad = dict(ctx, contest_id="13")
    check("подмена id → отказ", not dispatch.verify(bad))
    check("без подписи → отказ", not dispatch.verify({"action": "join", "contest_id": "12"}))

    act = interactive.make_action("Кнопка", {"action": "join", "contest_id": 12}, style="good")
    ictx = act["integration"]["context"]
    check("make_action: значения — строки", ictx["contest_id"] == "12")
    check("make_action: подпись верна", dispatch.verify(ictx))
    check("make_action: url кнопок", act["integration"]["url"] == "http://10.0.0.1:8087/button")

    calls = []

    async def h(payload):
        calls.append(payload)
        return {"update": {"message": "ok"}}

    async def boom(payload):
        raise RuntimeError("x")

    dispatch.register("t_ok", h)
    dispatch.register("t_boom", boom)
    r = await dispatch.handle_button({"context": dispatch.sign({"action": "t_ok"}), "user_id": "u1"})
    check("обработчик вызван", r == {"update": {"message": "ok"}} and len(calls) == 1)
    r = await dispatch.handle_button({"context": {"action": "t_ok"}})
    check("неподписанный /button отклонён", "ephemeral_text" in r and len(calls) == 1)
    r = await dispatch.handle_button({"context": dispatch.sign({"action": "nope"})})
    check("неизвестное действие", "ephemeral_text" in r)
    r = await dispatch.handle_button({"context": dispatch.sign({"action": "t_boom"})})
    check("исключение в обработчике → ошибка, не падение", "ephemeral_text" in r)
    r = await dispatch.handle_button({"context": "мусор"})
    check("context не dict → отказ", "ephemeral_text" in r)

    u = interactive.update_response("текст")
    check("update_response без кнопок", u == {"update": {"message": "текст", "props": {"attachments": []}}})


async def test_db():
    print("db")
    await db.connect()
    tables = {r["name"] for r in await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")}
    check("таблицы созданы", {"contests", "participants", "winners", "drafts"} <= tables, str(tables))
    check("user_version = 1", await db.fetchval("PRAGMA user_version") == 1)
    check("WAL", (await db.fetchval("PRAGMA journal_mode")).lower() == "wal")
    check("foreign_keys ON", await db.fetchval("PRAGMA foreign_keys") == 1)

    now = timeutil.now_iso()
    cid = await db.create_contest({"creator_id": "u1", "creator_username": "ivan", "title": "T", "prize": "P",
                                   "channel_id": "c1", "channel_name": "general", "start_at": now,
                                   "end_at": now, "winners_count": 1, "status": "scheduled",
                                   "created_at": now, "updated_at": now}, "nobody")
    check("вставка конкурса", cid == 1)
    n = await db.execute("UPDATE contests SET status='publishing' WHERE id=? AND status='scheduled'", (cid,))
    n2 = await db.execute("UPDATE contests SET status='publishing' WHERE id=? AND status='scheduled'", (cid,))
    check("атомарный переход срабатывает один раз", (n, n2) == (1, 0))

    try:
        async with db.transaction() as c:
            await c.execute("INSERT INTO participants VALUES (?, 'u2', 'petr', ?)", (cid, now))
            raise RuntimeError("откат")
    except RuntimeError:
        pass
    check("transaction откатывается", await db.fetchval("SELECT COUNT(*) FROM participants") == 0)
    async with db.transaction() as c:
        await c.execute("INSERT INTO participants VALUES (?, 'u2', 'petr', ?)", (cid, now))
    check("transaction коммитится", await db.fetchval("SELECT COUNT(*) FROM participants") == 1)

    bad = await _raises(db.execute("INSERT INTO participants VALUES (999, 'u3', 'x', ?)", (now,)))
    check("FK: участник несуществующего конкурса отклонён", bad)
    bad = await _raises(db.execute("UPDATE contests SET status='weird' WHERE id=?", (cid,)))
    check("CHECK: неизвестный статус отклонён", bad)
    check("contests_summary", await db.contests_summary() == {"publishing": 1})

    await db.close()
    await db.connect()
    check("повторное открытие: данные на месте", await db.fetchval("SELECT COUNT(*) FROM contests") == 1)
    await db.execute("PRAGMA user_version = 99")
    await db.close()
    check("схема новее кода → ошибка", await _raises(db.connect()))
    await db.close()
    os.remove(config.DB_PATH)
    await db.connect()


async def _raises(coro) -> bool:
    try:
        await coro
        return False
    except Exception:
        return True


def _ws_event(message, user_id="u1", sender="@ivan", channel_type="D", post_type="", props=None, files=None):
    post = {"id": "x", "user_id": user_id, "channel_id": "dm1", "message": message, "type": post_type,
            "props": props or {}}
    if files:
        post["file_ids"] = files
    return json.dumps({"event": "posted",
                       "data": {"post": json.dumps(post), "sender_name": sender, "channel_type": channel_type}})


async def drain():
    """Дождаться задач обработки ЛС (обработчик websocket выносит работу в задачи)."""
    while main._dm_tasks:
        await asyncio.gather(*list(main._dm_tasks), return_exceptions=True)


async def test_ws_routing():
    print("websocket → приветствие")
    fake = install_fake()
    common.set_bot_id("bot1")

    await main._on_ws_event(_ws_event("привет"))

    await drain()
    check("ЛС → одно приветствие", len(fake.posts.created) == 1)
    opt = fake.posts.created[0]
    check("текст WELCOME", opt["message"] == texts.WELCOME)
    acts = opt["props"]["attachments"][0]["actions"]
    check("две кнопки меню", [a["integration"]["context"]["action"] for a in acts] == ["menu_create", "menu_list"])
    check("подписи кнопок", [a["name"] for a in acts] == [texts.BTN_CREATE, texts.BTN_MY_CONTESTS])

    await main._on_ws_event(_ws_event("эхо", user_id="bot1", sender="@giveawaybot"))

    await drain()
    await main._on_ws_event(_ws_event("в канале", channel_type="O"))
    await main._on_ws_event(_ws_event("системный", post_type="system_join_channel"))
    await drain()
    await main._on_ws_event(_ws_event("от бота", props={"from_bot": "true"}))
    await main._on_ws_event(_ws_event("   "))
    await drain()
    await main._on_ws_event(json.dumps({"event": "typing", "data": {}}))
    await main._on_ws_event("не json")
    await drain()
    check("свои/канальные/системные/от ботов/пустые игнорируются", len(fake.posts.created) == 1)

    await main._on_ws_event(_ws_event("ещё одно сообщение сразу"))
    await drain()
    check("второе сообщение в первые 10 с → приветствие не повторяется (антиспам)",
          len(fake.posts.created) == 1)
    wizard._last_welcome.clear()  # «прошло 10 с»
    await main._on_ws_event(_ws_event("", files=["f1"]))

    await drain()
    check("только файл без текста → тоже приветствие", len(fake.posts.created) == 2)


async def test_http():
    print("http /health /button")
    import aiohttp
    from http_server import start_http_server

    import contests
    fake = install_fake()
    wizard.register_actions()
    contests.register_actions()
    runner = await start_http_server()
    base = f"http://127.0.0.1:{config.BUTTON_PORT}"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/health") as r:
                check("/health ok", r.status == 200 and (await r.json())["status"] == "ok")
            payload = {"user_id": "u1", "channel_id": "dm1",
                       "context": dispatch.sign({"action": "menu_list"})}
            async with s.post(f"{base}/button", json=payload) as r:
                body = await r.json()
            check("menu_list по HTTP → «У вас пока нет конкурсов»",
                  body == {} and fake.posts.created[-1]["message"] == texts.MY_EMPTY, str(body))
            payload["context"] = {"action": "menu_create", "_sig": "0" * 64}
            async with s.post(f"{base}/button", json=payload) as r:
                body = await r.json()
            check("поддельная подпись → отказ", "ephemeral_text" in body)
            async with s.post(f"{base}/button", data="не json") as r:
                check("битый JSON → 400", r.status == 400)
    finally:
        await runner.cleanup()


async def amain():
    try:
        await test_dispatch_and_actions()
        await test_db()
        await test_ws_routing()
        await test_http()
    finally:
        await db.close()


if __name__ == "__main__":
    test_config_preflight()
    test_timeutil()
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
