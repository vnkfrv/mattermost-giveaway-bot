"""Smoke-тест комплексного ревью: отказы, логи без трейсбеков, гонки, восстановление.
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_review.py"""

import asyncio
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_review_")
os.environ.update({
    "URL": "mm.example.local",
    "BOT_TOKEN": "tok",
    "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087",
    "BUTTON_SECRET": "s" * 32,
    "BUTTON_PORT": "18099",
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"),
    "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})
PROJECT = os.environ.get("PYTHONPATH", "").split(os.pathsep)[0]

from PIL import Image  # noqa: E402
from mattermostdriver.exceptions import ResourceNotFound  # noqa: E402

import common  # noqa: E402
import config  # noqa: E402
import contests  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import health  # noqa: E402
import http_server  # noqa: E402
import interactive  # noqa: E402
import logutil  # noqa: E402
import main  # noqa: E402
import render  # noqa: E402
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


# Перехватываем вывод корневого обработчика (фильтр logutil на нём уже висит).
LOGBUF = io.StringIO()
_root_handler = logging.getLogger().handlers[0]
_real_stream = _root_handler.setStream(LOGBUF)


def logs_since(mark: int) -> str:
    return LOGBUF.getvalue()[mark:]


def mark() -> int:
    return len(LOGBUF.getvalue())


def say(text):  # печать отчёта мимо перехваченного лога
    _real_stream.write(text + "\n")


BOT = "bot0000000000000000000000x"
GOOD = "a" * 26


class FakePosts:
    def __init__(self):
        self.posts, self.order, self.patches = {}, [], []
        self.n = 0
        self.fail_next = 0

    def create_post(self, options):
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("MM временно недоступен")
        self.n += 1
        pid = f"p{self.n}"
        self.posts[pid] = {"id": pid, "user_id": BOT, **{k: (dict(v) if isinstance(v, dict) else v)
                                                         for k, v in options.items()}}
        self.order.append(pid)
        return dict(self.posts[pid])

    def patch_post(self, post_id, options=None):
        self.patches.append(post_id)
        if post_id in self.posts:
            self.posts[post_id].update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def get_posts_for_channel(self, channel_id, params=None):
        return {"order": [], "posts": {}}

    def get_thread(self, post_id):
        return {"order": [post_id], "posts": {post_id: self.posts.get(post_id, {})}}

    def in_channel(self, channel_id):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == channel_id]


class FakeChannels:
    def get_channel(self, channel_id):
        if channel_id != GOOD:
            raise ResourceNotFound("nf")
        return {"id": GOOD, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0}

    def get_channel_member(self, channel_id, user_id):
        return {"user_id": user_id, "roles": "channel_user channel_admin"}

    def create_direct_message_channel(self, ids):
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class FakeFiles:
    def __init__(self):
        self.files = {}

    def get_file_metadata(self, file_id):
        return self.files[file_id][0]

    def get_file(self, file_id):
        class R:
            content = self.files[file_id][1]
        return R()

    def upload_file(self, channel_id, files):
        return {"file_infos": [{"id": "up1"}]}


class FakeUsers:
    renamed = {}

    def get_user(self, user_id):
        return {"id": user_id, "username": user_id}

    def get_users_by_ids(self, options=None):
        return [{"id": u, "username": self.renamed.get(u, u), "delete_at": 0} for u in options]


class FakeTeams:
    def get_team(self, team_id):
        return {"id": team_id, "name": "team1"}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.files = FakePosts(), FakeChannels(), FakeFiles()
        self.users, self.teams = FakeUsers(), FakeTeams()


REAL_DRIVER_OPTIONS = dict(common.driver.options)
fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)

now = timeutil.now_utc
fmt = timeutil.fmt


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
                        return await dispatch.handle_button({"user_id": self.id, "user_name": self.id,
                                                             "channel_id": self.ch, "post_id": p["id"],
                                                             "context": a["integration"]["context"]})
        raise AssertionError(name)

    async def draft(self):
        return await db.get_draft(self.id)


def jpeg() -> bytes:
    buf = BytesIO()
    Image.new("RGB", (64, 48), (1, 2, 3)).save(buf, "JPEG")
    return buf.getvalue()


fake.files.files["img"] = ({"extension": "jpg", "mime_type": "image/jpeg", "size": 1000}, jpeg())


async def fill(u, image=False):
    await u.dm("привет")
    await u.press(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Конкурс **жирный**")
    await u.dm("Приз")
    s = now() + timedelta(days=1)
    await u.dm(fmt(s))
    await u.dm(fmt(s + timedelta(days=1)))
    await u.dm("2")
    if image:
        await u.dm("", files=["img"])
    else:
        await u.press(texts.BTN_SKIP_IMAGE)


# ---------------------------------------------------------------------------

async def test_logging():
    say("Логи: ошибки одной строкой, без трейсбеков")
    m = mark()

    async def boom(_payload):
        raise ValueError("сломалось в обработчике")
    dispatch.register("t_boom", boom)
    r = await dispatch.handle_button({"user_id": "x", "context": dispatch.sign({"action": "t_boom"})})
    out = logs_since(m)
    check("ошибка кнопки → одна строка с типом и местом", "ValueError: сломалось в обработчике [smoke_review.py:" in out
          or "ValueError: сломалось в обработчике" in out, out)
    check("…и без Traceback", "Traceback" not in out and r.get("ephemeral_text"))

    m = mark()
    logging.getLogger("aiohttp.server").error("Error handling request from %s", "1.2.3.4",
                                              exc_info=RuntimeError("внутри aiohttp"))
    try:
        raise KeyError("k")
    except KeyError:
        logging.getLogger("giveaway-bot").exception("чей-то log.exception")
    out = logs_since(m)
    check("exc_info чужих логгеров свёрнут в строку",
          "Error handling request from 1.2.3.4 — RuntimeError: внутри aiohttp" in out and "Traceback" not in out, out)
    check("log.exception тоже свёрнут", "чей-то log.exception — KeyError: 'k'" in out, out)

    m = mark()
    logging.getLogger("mattermostdriver.websocket").error("Unable to find the channel member")
    logging.getLogger("mattermostdriver.api").error("шум драйвера")
    check("ERROR драйвера на ожидаемые 404 заглушены", logs_since(m) == "", logs_since(m))

    m = mark()
    logging.getLogger("aiohttp.access").info('127.0.0.1 "GET /health HTTP/1.1" 200')
    logging.getLogger("aiohttp.access").info('10.0.0.5 "POST /button HTTP/1.1" 200')
    out = logs_since(m)
    check("/health не пишется в access-лог, остальные запросы — пишутся", "/health" not in out and "/button" in out, out)

    m = mark()
    loop = asyncio.get_running_loop()
    handler = logutil.asyncio_exception_handler(config.log)
    handler(loop, {"message": "Task exception was never retrieved", "exception": OSError("диск")})
    out = logs_since(m)
    check("необработанная ошибка задачи → одна строка", "asyncio: Task exception was never retrieved — OSError: диск" in out
          and "Traceback" not in out, out)

    m = mark()
    for _ in range(5):
        logutil.warn_throttled(config.log, "k1", "MM недоступен")
    check("повторяющийся сбой: 5 вызовов → 1 строка", logs_since(m).count("MM недоступен") == 1)
    logutil._throttle["k1"][0] -= 1000
    logutil.warn_throttled(config.log, "k1", "MM недоступен")
    check("через 5 мин — строка с числом скрытых повторов", "скрыто: 4" in logs_since(m), logs_since(m))

    code = "import logging, config; logging.getLogger('giveaway-bot').exception('x', exc_info=ValueError('v'))"
    env = dict(os.environ, LOG_TRACEBACKS="true")
    p = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, cwd=TMP)
    check("LOG_TRACEBACKS=true возвращает полные трейсбеки", "ValueError: v" in p.stderr and "x" in p.stderr
          and " — ValueError" not in p.stderr, p.stderr)


async def test_ws_not_cancelled():
    say("Websocket: таймаут драйвера не обрывает обработку, порядок сохраняется")
    done, order = [], []
    orig = wizard.handle_dm

    async def slow_handle(post, user_id, username, message, channel_id):
        async with wizard._lock(user_id):
            await asyncio.sleep(0.15 if message == "m0" else 0.01)
            order.append(message)
            done.append(message)

    wizard.handle_dm = slow_handle

    def event(msg):
        post = {"id": msg, "user_id": "uws", "channel_id": "dm-uws", "message": msg, "type": "", "props": {}}
        return json.dumps({"event": "posted", "data": {"post": json.dumps(post), "sender_name": "@uws",
                                                        "channel_type": "D"}})

    async def reader():  # как Websocket._wait_for_message: читаем события и зовём обработчик
        for i in range(5):
            await main._on_ws_event(event(f"m{i}"))
        await asyncio.sleep(10)

    try:
        try:
            await asyncio.wait_for(reader(), timeout=0.05)  # как _start_loop драйвера
        except asyncio.TimeoutError:
            pass
        while main._dm_tasks:
            await asyncio.gather(*list(main._dm_tasks))
    finally:
        wizard.handle_dm = orig
    check("обработка не отменена таймаутом чтения", len(done) == 5, str(done))
    check("сообщения одного пользователя — по порядку", order == [f"m{i}" for i in range(5)], str(order))


async def test_prompt_not_delivered():
    say("Вопрос не доставлен → шаг не меняется")
    u = U("upnd")
    await u.dm("привет")
    await u.press(texts.BTN_CREATE)
    prompt = u.last()
    fake.posts.fail_next = 1  # упадёт отправка вопроса шага 2; GENERIC_ERROR уже дойдёт
    await u.dm(GOOD)
    d = await u.draft()
    check("анкета осталась на шаге 1, канал не сохранён", d["step"] == "channel" and "channel_id" not in d["data"])
    check("пользователю — «попробуйте ещё раз»", u.last()["message"] == texts.GENERIC_ERROR)
    check("вопрос шага 1 на месте", prompt["message"] == texts.STEP_CHANNEL)
    await u.dm(GOOD)
    check("повтор → шаг 2", (await u.draft())["step"] == "title" and texts.STEP_TITLE in u.last()["message"])

    await u.dm("Название")
    await u.dm("Описание")
    fake.posts.fail_next = 1
    r = await u.press(texts.BTN_START_NOW)
    check("кнопка при сбое отправки ответа: обработка не падает", r == {} or "ephemeral_text" in r)


async def test_image_rollback_and_orphans():
    say("Картинка: откат транзакции и брошенные файлы")
    u = U("uimg")
    await fill(u, image=True)
    d = await u.draft()
    draft_img = os.path.join(config.IMAGES_DIR, d["data"]["image_path"])
    orig = db.create_contest

    async def failing_create(row, draft_user_id, place_image=None):
        if place_image:
            place_image(999)  # копия создана внутри «транзакции»…
        raise RuntimeError("БД: database is locked")  # …а транзакция откатилась
    db.create_contest = failing_create
    try:
        await u.press(texts.BTN_CONFIRM)
    finally:
        db.create_contest = orig
    check("сбой создания → «попробуйте ещё раз», анкета цела",
          u.last()["message"] == texts.GENERIC_ERROR and (await u.draft()) is not None)
    check("картинка черновика не потеряна", os.path.exists(draft_img))
    await u.press(texts.BTN_CONFIRM)
    c = await db.fetchone("SELECT * FROM contests WHERE creator_id = 'uimg'")
    check("повтор → конкурс создан с картинкой, черновик-картинка убрана",
          c and c["image_path"] and os.path.exists(os.path.join(config.IMAGES_DIR, c["image_path"]))
          and not os.path.exists(draft_img))
    a = render.announce_heading(c)
    check("звёздочки в названии экранированы в жирном заголовке", "**🎁 Конкурс \\*\\*жирный\\*\\***" in a, a)

    old = os.path.join(config.DRAFT_IMAGES_DIR, "ghost_old.jpg")
    fresh = os.path.join(config.DRAFT_IMAGES_DIR, "ghost_new.jpg")
    for p in (old, fresh):
        with open(p, "wb") as f:
            f.write(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    u2 = U("ukeep")
    await u2.dm("привет")
    await u2.press(texts.BTN_CREATE)
    await u2.dm(GOOD)
    await u2.dm("Т")
    await u2.dm("П")
    s = now() + timedelta(days=1)
    await u2.dm(fmt(s))
    await u2.dm(fmt(s + timedelta(days=1)))
    await u2.dm("1")
    await u2.dm("", files=["img"])
    kept = os.path.join(config.IMAGES_DIR, (await u2.draft())["data"]["image_path"])
    os.utime(kept, (time.time() - 7200, time.time() - 7200))
    await wizard.cleanup_expired_drafts()
    check("брошенная старая картинка удалена", not os.path.exists(old))
    check("свежая брошенная и картинка живой анкеты оставлены", os.path.exists(fresh) and os.path.exists(kept))


async def test_double_create_and_dates():
    say("Двойной клик «Создать конкурс» и мягкий разбор дат")
    u = U("udbl")
    await u.dm("привет")
    await asyncio.gather(u.press(texts.BTN_CREATE), u.press(texts.BTN_CREATE))
    intros = [p for p in u.posts() if p["message"] == texts.WIZARD_INTRO]
    check("двойной клик → одна анкета, одно вступление, без «у вас есть анкета»",
          len(intros) == 1 and not any(p["message"].startswith("У вас есть незаполненная") for p in u.posts()))
    base = (now() + timedelta(days=2)).astimezone(config.DISPLAY_TZ)
    d = base.strftime("%d.%m.%Y")
    ok = [f"{d}, 14:00", f"{d} в 14:00", f"{d} 14.00", f"  {d}   14:00 "]
    check("«ДД.ММ.ГГГГ, ЧЧ:ММ», «… в ЧЧ:ММ», «ЧЧ.ММ» принимаются",
          all(timeutil.parse_local(x) is not None for x in ok), str([x for x in ok if timeutil.parse_local(x) is None]))
    check("слитно и без времени — нет", timeutil.parse_local(f"{d}14:00") is None and timeutil.parse_local(d) is None)


async def test_winner_usernames():
    say("Победители упоминаются по актуальному username")
    t = timeutil.now_iso()
    cid = await db.create_contest({"creator_id": "org", "creator_username": "org", "title": "T", "prize": "P",
                                   "channel_id": GOOD, "channel_name": "general", "team_id": "t1",
                                   "start_at": t, "end_at": t, "winners_count": 1, "status": "drawing",
                                   "created_at": t, "updated_at": t}, "nobody")
    await db.execute("INSERT INTO participants VALUES (?, 'u-old', 'old_nick', ?)", (cid, t))
    fake.users.renamed = {"u-old": "new_nick"}
    await giveaway.finish(cid)
    w = await db.list_winners(cid)
    res = [p for p in fake.posts.posts.values() if (p.get("props") or {}).get("giveaway_result_id") == str(cid)]
    check("в итогах — новый ник", w[0]["username"] == "new_nick" and "@new_nick" in res[0]["message"], str(w))


async def test_health():
    say("/health: 200 пока жив, 503 если встал планировщик или websocket")
    import aiohttp
    runner = await http_server.start_http_server()
    url = f"http://127.0.0.1:{config.BUTTON_PORT}/health"
    try:
        async with aiohttp.ClientSession() as s:
            health.set_ws_connected(True)
            health.mark_tick()
            async with s.get(url) as r:
                body = await r.json()
            check("всё работает → 200 ok", r.status == 200 and body["status"] == "ok"
                  and body["websocket"] == "connected", str(body))
            health._state["last_tick"] = time.monotonic() - 3600
            async with s.get(url) as r:
                body = await r.json()
            check("планировщик час без шага → 503 degraded", r.status == 503 and "scheduler" in body["problems"],
                  str(body))
            health.mark_tick()
            health.set_ws_connected(False)
            health._state["ws_changed"] = time.monotonic() - 600
            async with s.get(url) as r:
                body = await r.json()
            check("websocket 10 мин без связи → 503", r.status == 503 and "websocket" in body["problems"], str(body))
            health.set_ws_connected(True)

            orig = dispatch.handle_button

            async def explode(payload):
                raise RuntimeError("внутри dispatch")
            dispatch.handle_button = explode
            m = mark()
            try:
                async with s.post(f"http://127.0.0.1:{config.BUTTON_PORT}/button", json={"context": {}}) as r:
                    body = await r.json()
            finally:
                dispatch.handle_button = orig
            check("падение внутри /button → 200 с вежливым ответом, без трейсбека",
                  r.status == 200 and "ephemeral_text" in body and "Traceback" not in logs_since(m))
            async with s.post(f"http://127.0.0.1:{config.BUTTON_PORT}/button", json=[1, 2]) as r:
                check("JSON не-объект → 400", r.status == 400)

        # Mattermost с https:// в BOT_PUBLIC_URL, а перед ботом нет TLS-прокси (как на стенде 26.10).
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        logutil.reset_throttle("access:not_http")
        m = mark()
        for _ in range(3):
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", config.BUTTON_PORT, ssl=ctx), 5)
                w.close()
            except (ssl.SSLError, OSError, asyncio.TimeoutError):
                pass
        await asyncio.sleep(0.3)
        out = logs_since(m)
        check("HTTPS на HTTP-порт: в логе \"UNKNOWN / HTTP/1.0\" 400 и подсказка про http://",
              '"UNKNOWN / HTTP/1.0" 400' in out and "BOT_PUBLIC_URL должен начинаться с http://" in out, out)
        check("подсказка — одна на 3 таких запроса", out.count("BOT_PUBLIC_URL должен") == 1, out)
    finally:
        await runner.cleanup()


async def test_ws_reconnect_logging():
    say("Websocket: потеря связи пишется редко, восстановление — отдельной строкой")
    attempts = {"n": 0}

    class FakeWS:
        options = {"url": "mm", "port": 443, "basepath": "/api/v4"}
        _alive = True

        async def _authenticate_websocket(self, websocket, handler):
            return True

        async def _start_loop(self, websocket, handler):
            self._alive = False  # «поработали» и остановились

    class Conn:
        async def __aenter__(self):
            attempts["n"] += 1
            if attempts["n"] <= 13:
                raise OSError("Connection refused")
            return object()

        async def __aexit__(self, *a):
            return False

    orig_connect, orig_retry = ssl_patch.websockets.connect, ssl_patch._RETRY_SEC
    ssl_patch.websockets.connect = lambda *a, **k: Conn()
    ssl_patch._RETRY_SEC = 0
    m = mark()
    try:
        await ssl_patch.patched_connect(FakeWS(), None)
    finally:
        ssl_patch.websockets.connect, ssl_patch._RETRY_SEC = orig_connect, orig_retry
    out = logs_since(m)
    check("13 неудачных попыток → 2 предупреждения (1-я и 12-я)", out.count("Websocket: нет связи") == 2, out)
    check("восстановление залогировано с числом попыток", "связь восстановлена (неудачных попыток: 13)" in out, out)
    check("никаких print и трейсбеков", "Traceback" not in out and "Переподключение через" not in out)


def test_main_startup():
    say("Реальный старт main.py без MM: одна понятная строка, код 1")
    env = dict(os.environ, URL="127.0.0.1", MM_SCHEME="http", MM_PORT="9", MM_REQUEST_TIMEOUT_SEC="5",
               DB_PATH=os.path.join(TMP, "m", "g.db"), IMAGES_DIR=os.path.join(TMP, "m", "img"))
    env.pop("HTTP_PROXY", None), env.pop("http_proxy", None), env.pop("HTTPS_PROXY", None), env.pop("https_proxy", None)
    env["NO_PROXY"] = "*"
    t0 = time.monotonic()
    p = subprocess.run([sys.executable, os.path.join(PROJECT, "main.py")], env=env, capture_output=True,
                       text=True, cwd=TMP, timeout=60)
    dt = time.monotonic() - t0
    err = p.stderr
    check("код выхода 1", p.returncode == 1, str(p.returncode))
    check("причина одной строкой (соединение/URL)", "Не удалось соединиться с Mattermost (127.0.0.1:9)" in err, err[-600:])
    check("без трейсбека", "Traceback" not in err, err[-600:])
    check(f"таймаут REST работает (вышли за {dt:.1f} с)", dt < 30)

    env2 = dict(env, BUTTON_SECRET="")
    p = subprocess.run([sys.executable, os.path.join(PROJECT, "main.py")], env=env2, capture_output=True,
                       text=True, cwd=TMP, timeout=60)
    check("плохой .env → «Запуск прерван», код 1, без трейсбека",
          p.returncode == 1 and "Запуск прерван" in p.stderr and "Traceback" not in p.stderr)


async def amain():
    await db.connect()
    wizard.register_actions()
    giveaway.register_actions()
    contests.register_actions()
    try:
        check("у REST-запросов к MM есть таймаут", REAL_DRIVER_OPTIONS.get("request_timeout") == 30,
              str(REAL_DRIVER_OPTIONS.get("request_timeout")))
        for t in (test_logging, test_ws_not_cancelled, test_prompt_not_delivered, test_image_rollback_and_orphans,
                  test_double_create_and_dates, test_winner_usernames, test_health, test_ws_reconnect_logging):
            try:
                await t()
            except Exception as e:  # noqa: BLE001
                global failed
                failed += 1
                say(f"  ✗ {t.__name__} упал: {logutil.brief(e)}")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(amain())
    test_main_startup()
    tb_in_logs = "Traceback" in LOGBUF.getvalue()
    check("во всём перехваченном логе нет ни одного Traceback", not tb_in_logs)
    say(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
