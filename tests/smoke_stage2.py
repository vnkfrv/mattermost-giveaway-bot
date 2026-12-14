"""Smoke-тест этапа 2 (мастер в ЛС). Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stage2.py"""

import asyncio
import os
import sys
import tempfile
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_smoke2_")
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
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import render  # noqa: E402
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


# ---------------------------------------------------------------------------
# Фейковый Mattermost
# ---------------------------------------------------------------------------

BOT = "bot0000000000000000000000x"
DM = "dm00000000000000000000000x"


def cid(ch):
    return ch * 26


GOOD, ROLEADMIN, NOTADMIN, NOUSER, NOBOT, DMCH, ARCH, MISSING, SYSADM, FLAKY = (
    cid(c) for c in "abcdefghij")


class FakePosts:
    def __init__(self):
        self.posts = {}  # id -> options (живое состояние)
        self.order = []
        self.patches = []
        self.n = 0

    def create_post(self, options):
        self.n += 1
        pid = f"p{self.n}"
        self.posts[pid] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in options.items()}
        self.order.append(pid)
        return {"id": pid, **options}

    def patch_post(self, post_id, options=None):
        self.patches.append((post_id, options))
        post = self.posts.get(post_id)
        if post is not None:
            if "message" in options:
                post["message"] = options["message"]
            if "props" in options:
                post["props"] = options["props"]
        return {"id": post_id}


class FakeChannels:
    def __init__(self):
        self.channels = {
            GOOD: {"id": GOOD, "type": "O", "name": "general", "display_name": "Общий", "team_id": "t1", "delete_at": 0},
            ROLEADMIN: {"id": ROLEADMIN, "type": "P", "name": "secret", "display_name": "Секрет", "team_id": "t1", "delete_at": 0},
            NOTADMIN: {"id": NOTADMIN, "type": "O", "name": "notadmin", "team_id": "t1", "delete_at": 0},
            NOUSER: {"id": NOUSER, "type": "O", "name": "nouser", "team_id": "t1", "delete_at": 0},
            NOBOT: {"id": NOBOT, "type": "O", "name": "nobot", "team_id": "t1", "delete_at": 0},
            DMCH: {"id": DMCH, "type": "D", "name": "x__y", "team_id": "", "delete_at": 0},
            ARCH: {"id": ARCH, "type": "O", "name": "old", "team_id": "t1", "delete_at": 123},
            SYSADM: {"id": SYSADM, "type": "O", "name": "sys", "team_id": "t1", "delete_at": 0},
        }
        # (channel, user) -> member. Пользователь «*» = любой пользователь (кроме бота).
        self.members = {}
        for ch in (GOOD, ROLEADMIN, NOTADMIN, NOUSER, DMCH, ARCH, SYSADM):
            self.members[(ch, BOT)] = {"user_id": BOT, "roles": "channel_user"}
        for ch in (GOOD, DMCH, ARCH):
            self.members[(ch, "*")] = {"roles": "channel_user", "scheme_admin": True}
        self.members[(ROLEADMIN, "*")] = {"roles": "channel_user channel_admin", "scheme_admin": False}
        self.members[(NOTADMIN, "*")] = {"roles": "channel_user", "scheme_admin": False}
        self.members[(SYSADM, "*")] = {"roles": "channel_user system_admin", "scheme_admin": False}
        self.members[(NOBOT, "*")] = {"roles": "channel_user", "scheme_admin": True}

    def get_channel(self, channel_id):
        if channel_id == FLAKY:
            raise RuntimeError("MM недоступен")
        if channel_id not in self.channels:
            raise ResourceNotFound("not found")
        return self.channels[channel_id]

    def get_channel_member(self, channel_id, user_id):
        key = (channel_id, user_id) if user_id == BOT else (channel_id, "*")
        if key not in self.members:
            raise (NotEnoughPermissions if user_id == BOT else ResourceNotFound)("no")
        return self.members[key]


class FakeFile:
    def __init__(self, content):
        self.content = content


class FakeFiles:
    def __init__(self):
        self.files = {}  # file_id -> (meta, content)
        self.uploads = []

    def get_file_metadata(self, file_id):
        return self.files[file_id][0]

    def get_file(self, file_id):
        return FakeFile(self.files[file_id][1])

    def upload_file(self, channel_id, files):
        self.uploads.append(channel_id)
        return {"file_infos": [{"id": f"up{len(self.uploads)}"}]}


class FakeUsers:
    def get_user(self, user_id):
        return {"id": user_id, "username": f"user_{user_id}"}


class FakeDriver:
    def __init__(self):
        self.posts = FakePosts()
        self.channels = FakeChannels()
        self.files = FakeFiles()
        self.users = FakeUsers()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)

published = []


async def fake_publish(contest_id):
    published.append(contest_id)

giveaway.publish = fake_publish


# ---------------------------------------------------------------------------
# Картинки
# ---------------------------------------------------------------------------

def jpeg_rotated() -> bytes:
    img = Image.new("RGB", (3000, 2000), (200, 30, 30))
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: повернуть на 90° — телефонное фото «лёжа»
    buf = BytesIO()
    img.save(buf, "JPEG", exif=exif.tobytes())
    return buf.getvalue()


def png_alpha() -> bytes:
    buf = BytesIO()
    Image.new("RGBA", (500, 400), (0, 0, 255, 120)).save(buf, "PNG")
    return buf.getvalue()


def png_huge() -> bytes:
    buf = BytesIO()
    Image.new("1", (9000, 8000)).save(buf, "PNG")
    return buf.getvalue()


def add_file(file_id, name, mime, content, size=None):
    ext = name.rsplit(".", 1)[-1]
    fake.files.files[file_id] = ({"name": name, "extension": ext, "mime_type": mime,
                                  "size": size if size is not None else len(content)}, content)


add_file("jpg1", "photo.jpg", "image/jpeg", jpeg_rotated())
add_file("png1", "logo.png", "image/png", png_alpha())
add_file("huge1", "huge.png", "image/png", png_huge())
add_file("txt1", "notes.txt", "text/plain", b"hello")
add_file("broken1", "fake.jpg", "image/jpeg", b"not really a jpeg")
def big_noise_jpeg() -> bytes:
    """Фото «с телефона» на ~20 МБ: шум не сжимается."""
    img = Image.frombytes("RGB", (5000, 3500), os.urandom(5000 * 3500 * 3))
    buf = BytesIO()
    img.save(buf, "JPEG", quality=95)
    return buf.getvalue()


_big = big_noise_jpeg()
add_file("big1", "big.jpg", "image/jpeg", _big, size=len(_big))


# ---------------------------------------------------------------------------
# Пользователь в ЛС
# ---------------------------------------------------------------------------

class User:
    def __init__(self, user_id):
        self.id = user_id
        self.dm_channel = f"{DM}-{user_id}"

    async def dm(self, text, files=None):
        post = {"message": text, "file_ids": files or []}
        await wizard.handle_dm(post, self.id, f"user_{self.id}", text, self.dm_channel)

    def _my_posts(self):
        return [pid for pid in fake.posts.order if fake.posts.posts[pid]["channel_id"] == self.dm_channel]

    def last(self, n=1):
        ids = self._my_posts()
        return [fake.posts.posts[p] for p in ids[-n:]] if n > 1 else fake.posts.posts[ids[-1]]

    def buttons(self, post=None):
        post = post or self.last()
        atts = (post.get("props") or {}).get("attachments") or []
        return [a["name"] for att in atts for a in att.get("actions", [])]

    def active_posts(self):
        return [p for p in self._my_posts() if (fake.posts.posts[p].get("props") or {}).get("attachments")]

    def find_button(self, name):
        for pid in reversed(self._my_posts()):
            for att in (fake.posts.posts[pid].get("props") or {}).get("attachments") or []:
                for a in att.get("actions", []):
                    if a["name"] == name:
                        return pid, a["integration"]["context"]
        raise AssertionError(f"нет активной кнопки {name!r}")

    async def click(self, name, as_user=None):
        pid, ctx = self.find_button(name)
        return await self.click_ctx(pid, ctx, as_user)

    async def click_ctx(self, pid, ctx, as_user=None):
        payload = {"user_id": as_user or self.id, "user_name": f"user_{self.id}",
                   "channel_id": self.dm_channel, "post_id": pid, "context": ctx}
        return await dispatch.handle_button(payload)

    async def draft(self):
        return await db.get_draft(self.id)


def msg(post):
    return post["message"]


now = timeutil.now_utc
fmt = timeutil.fmt


async def fill_to_preview(u, start="sched", image=None):
    """Проводит анкету до предпросмотра."""
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Розыгрыш мерча")
    await u.dm("Наушники")
    if start == "now":
        await u.click(texts.BTN_START_NOW)
        await u.dm(fmt(now() + timedelta(hours=2)))
    else:
        s = now() + timedelta(days=2)
        await u.dm(fmt(s))
        await u.dm(fmt(s + timedelta(days=1)))
    await u.dm("3")
    if image:
        await u.dm("", files=[image])
    else:
        await u.click(texts.BTN_SKIP_IMAGE)


# ---------------------------------------------------------------------------
# Сценарии
# ---------------------------------------------------------------------------

async def scenario_happy_scheduled():
    print("Полный проход: старт по расписанию + картинка")
    u = User("u1")
    await u.dm("привет")
    check("приветствие с меню", msg(u.last()) == texts.WELCOME
          and u.buttons() == [texts.BTN_CREATE, texts.BTN_MY_CONTESTS])
    await u.click(texts.BTN_CREATE)
    intro, step1 = u.last(2)
    check("вступление: «Вот так будет выглядеть анонс», заголовок без «РОЗЫГРЫШ», про правку в конце",
          msg(intro) == texts.WIZARD_INTRO and "Вот так будет выглядеть анонс:\n" in msg(intro)
          and "**🎁 {Название}**" in msg(intro) and "РОЗЫГРЫШ" not in msg(intro)
          and msg(intro).endswith("Теперь заполним данные по порядку. Все шаги можно будет отредактировать "
                                  "на последнем этапе создания розыгрыша."), msg(intro))
    check("шаг 1 — ID канала, без кнопки «Отменить создание»", msg(step1) == texts.STEP_CHANNEL
          and "Шаг 1 из 7" in msg(step1) and u.buttons(step1) == [])
    d = await u.draft()
    check("черновик в БД: шаг channel, username", d["step"] == "channel" and d["data"]["creator_username"] == "user_u1")

    await u.dm(f" {GOOD} ")
    m = msg(u.last())
    check("канал подошёл: CHANNEL_OK + шаг 2 (название) в одном сообщении",
          m.startswith(texts.CHANNEL_OK.format(channel="Общий")) and texts.STEP_TITLE in m and "Шаг 2 из 7" in m
          and u.buttons() == [], m)
    check("в «Канал подходит» — нормальное название канала («Общий»), не ~ссылка",
          m.startswith("Отлично! Канал «Общий» подходит.") and "~" not in m, m)
    await u.dm("Розыгрыш @channel\n  МЕРЧА!")
    check("шаг 3 — описание", msg(u.last()) == texts.STEP_PRIZE and "Шаг 3 из 7" in msg(u.last()))
    d = await u.draft()
    check("название как ввели: регистр, знаки и слово «Розыгрыш» на месте, @channel обезврежен",
          d["data"]["title"] == "Розыгрыш @​channel МЕРЧА!", repr(d["data"]["title"]))

    await u.dm("Наушники\nи рюкзак")
    m = msg(u.last())
    check("шаг 4 после описания", "Шаг 4 из 7" in m)
    check("шаг 4: «Шаг 4 из 7. …?», пустая строка, выбор; кнопки «Опубликовать сразу» и «Указать дату и время»",
          m == texts.STEP_START and m.startswith("**Шаг 4 из 7. Когда опубликовать анонс?**\n\nМожно опубликовать сразу")
          and u.buttons() == [texts.BTN_START_NOW, texts.BTN_START_DATE], f"{m!r} {u.buttons()}")
    check("активна только одна кнопочная карточка", len(u.active_posts()) == 2)  # приветствие + шаг 4
    step4 = u._my_posts()[-1]
    r = await u.click(texts.BTN_START_DATE)
    upd = (r or {}).get("update") or {}
    check("«Указать дату и время» → на месте вопроса формат, пример (завтра 14:00) и «Время — московское»",
          upd.get("message", "").startswith("**Шаг 4 из 7. Когда опубликовать анонс?**\n\nУкажите дату и время в формате")
          and fmt(timeutil.example_start()) in upd.get("message", "") and upd["message"].endswith("Время — московское."),
          str(r)[:200])
    check("…и «Опубликовать сразу» больше нет: выбор уже сделан",
          "attachments" in upd.get("props", {}) and not upd["props"]["attachments"]
          and (await u.draft())["step"] == "start" and (await u.draft())["prompt_post_id"] == step4, str(upd)[:300])
    fake.posts.patch_post(step4, {"message": upd["message"], "props": upd["props"]})  # как сделал бы Tag
    await u.dm("послезавтра")
    m = msg(u.last())
    check("ошибка в дате → ошибка и снова формат даты (а не выбор)",
          m.startswith("❌ Не удалось распознать дату") and "Укажите дату и время в формате" in m
          and u.buttons() == [], f"{m!r} {u.buttons()}")

    start = now() + timedelta(days=2)
    start = start.replace(second=0, microsecond=0)
    await u.dm(fmt(start))
    check("шаг 5 с примером от старта", "Шаг 5 из 7" in msg(u.last())
          and fmt(timeutil.example_end(start)) in msg(u.last()))
    await u.dm(fmt(start + timedelta(days=3)))
    check("шаг 6 с «10 000»", "Шаг 6 из 7" in msg(u.last()) and "10 000" in msg(u.last()))
    await u.dm("10 000")
    check("шаг 7: только «Пропустить»", msg(u.last()) == texts.STEP_IMAGE.format(skip=texts.BTN_SKIP_IMAGE)
          and u.buttons() == [texts.BTN_SKIP_IMAGE])
    await u.dm("", files=["jpg1"])
    p = u.last()
    check("предпросмотр: заголовок, анонс с названием как есть, счётчик 0",
          msg(p).startswith(texts.PREVIEW_HEADER.format(channel="Общий")) and "**🎁 Розыгрыш @​channel МЕРЧА!**" in msg(p)
          and "👥 Участников: 0" in msg(p) and "🏆 Победителей: 10 000" in msg(p)
          and texts.PREVIEW_JOIN_NOTE in msg(p))
    check("предпросмотр: даты в МСК", f"📅 Начало: {fmt(start)}" in msg(p))
    check("предпросмотр: картинка прикреплена", p.get("file_ids") == ["up1"] and fake.files.uploads[-1] == u.dm_channel)
    check("предпросмотр: кнопки", u.buttons(p) == [texts.BTN_CONFIRM, texts.BTN_EDIT, texts.BTN_CANCEL])
    d = await u.draft()
    img_path = os.path.join(config.IMAGES_DIR, d["data"]["image_path"])
    with Image.open(img_path) as im:
        check("картинка: повёрнута по EXIF и вписана в 1080×1920", im.size == (1080, 1620), str(im.size))
        check("картинка: JPEG без EXIF", im.format == "JPEG" and not im.getexif())

    await u.click(texts.BTN_CONFIRM)
    c = await db.fetchone("SELECT * FROM contests WHERE creator_id = 'u1'")
    check("конкурс создан: scheduled", c and c["status"] == "scheduled" and c["start_mode"] == "scheduled")
    check("поля конкурса", c["title"] == "Розыгрыш @​channel МЕРЧА!" and c["prize"] == "Наушники\nи рюкзак"
          and c["channel_id"] == GOOD and c["channel_name"] == "general" and c["team_id"] == "t1"
          and c["winners_count"] == 10000 and c["creator_username"] == "user_u1")
    check("даты в UTC", c["start_at"] == timeutil.to_iso(start)
          and c["end_at"] == timeutil.to_iso(start + timedelta(days=3)))
    check("напоминание обещано", c["reminder_due"] == 1)
    check("картинка перенесена", c["image_path"] == f"{c['id']}.jpg"
          and os.path.exists(os.path.join(config.IMAGES_DIR, c["image_path"])) and not os.path.exists(img_path))
    check("черновик удалён", await u.draft() is None)
    m = msg(u.last())
    check("CREATED с датой, каналом и напоминанием",
          m == texts.CREATED.format(date=timeutil.fmt_date(start), time=timeutil.fmt_time(start),
                                    channel="Общий") + "\n" + texts.CREATED_REMINDER_LINE, m)
    check("после создания — кнопки меню", u.buttons() == [texts.BTN_CREATE, texts.BTN_MY_CONTESTS])
    check("кнопки предпросмотра сняты", not (p.get("props") or {}).get("attachments"))
    check("публикация не запускалась (не «сразу»)", c["id"] not in published)


async def scenario_immediate():
    print("«Опубликовать сразу»")
    u = User("u2")
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Быстрый")
    await u.dm("Кружка")
    r = await u.click(texts.BTN_START_NOW)
    check("нажатое сообщение → «опубликуем сразу» без кнопок",
          r == interactive.update_response(texts.START_IMMEDIATE_CHOSEN), str(r))
    check("сразу шаг 5", "Шаг 5 из 7" in msg(u.last()))
    d = await u.draft()
    check("режим immediate, start_at пуст", d["data"]["start_mode"] == "immediate" and d["data"]["start_at"] is None)
    await u.dm(fmt(now() + timedelta(minutes=3)))
    check("окончание < сейчас + 5 мин → END_TOO_SOON",
          msg(u.last()).startswith(texts.END_TOO_SOON.format(min=5)))
    await u.dm(fmt(now() + timedelta(days=91)))
    check("окончание > сейчас + 90 дней → END_TOO_FAR", msg(u.last()).startswith("❌ Конкурс может длиться"))
    await u.dm(fmt(now() + timedelta(hours=1)))
    await u.dm("1")
    await u.dm("пропустить")
    p = u.last()
    check("«пропустить» текстом → предпросмотр без картинки", texts.PREVIEW_HEADER[:10] in msg(p) and not p.get("file_ids"))
    check("предпросмотр: «сразу после создания»", f"📅 Начало: {texts.ANNOUNCE_START_IMMEDIATE}" in msg(p))
    before = now()
    await u.click(texts.BTN_CONFIRM)
    await asyncio.sleep(0.05)
    c = await db.fetchone("SELECT * FROM contests WHERE creator_id = 'u2'")
    st = timeutil.from_iso(c["start_at"])
    check("конкурс immediate, старт = момент подтверждения",
          c["start_mode"] == "immediate" and abs((st - before).total_seconds()) < 5)
    check("без напоминания", c["reminder_due"] == 0 and c["image_path"] is None)
    check("CREATED_IMMEDIATE", msg(u.last()) == texts.CREATED_IMMEDIATE.format(channel="Общий"), msg(u.last()))
    check("публикация запущена сразу", published == [c["id"]])


async def scenario_confirm_rechecks():
    print("Проверки при подтверждении (время ушло, права)")
    u = User("u3")
    await fill_to_preview(u)
    d = await u.draft()
    d["data"]["start_at"] = timeutil.to_iso(now() - timedelta(minutes=1))
    await db.save_draft(d)
    await u.click(texts.BTN_CONFIRM)
    m = msg(u.last())
    check("старт прошёл → START_PASSED + вопрос начала", m.startswith("⚠️ Время старта") and "Шаг 4 из 7" in m)
    check("в правке: сразу / указать дату / назад (без отмены)",
          u.buttons() == [texts.BTN_START_NOW, texts.BTN_START_DATE, texts.BTN_BACK_TO_PREVIEW])
    check("конкурс не создан", await db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id='u3'") == 0)
    await u.dm(fmt(now() + timedelta(hours=3)))
    check("новое начало, окончание подходит → предпросмотр", texts.PREVIEW_HEADER[:10] in msg(u.last()))

    # Переключаемся на «сразу», а окончание через 2 мин → спросит окончание.
    d = await u.draft()
    d["data"]["end_at"] = timeutil.to_iso(now() + timedelta(minutes=2))
    await db.save_draft(d)
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["start"])
    await u.click(texts.BTN_START_NOW)
    check("«сразу» в правке, окончание слишком близко → вопрос окончания",
          msg(u.last()).startswith(texts.END_TOO_SOON.format(min=5)) and "Шаг 5 из 7" in msg(u.last()))
    await u.dm(fmt(now() + timedelta(hours=1)))
    check("окончание исправлено → предпросмотр", texts.PREVIEW_HEADER[:10] in msg(u.last()))

    d = await u.draft()
    d["data"]["end_at"] = timeutil.to_iso(now() + timedelta(minutes=1))
    await db.save_draft(d)
    await u.click(texts.BTN_CONFIRM)
    check("окончание «прогорело» → END_PASSED + вопрос окончания",
          msg(u.last()).startswith("⚠️ Время окончания") and "Шаг 5 из 7" in msg(u.last()))
    await u.dm(fmt(now() + timedelta(hours=2)))

    saved = fake.channels.members[(GOOD, "*")]
    fake.channels.members[(GOOD, "*")] = {"roles": "channel_user", "scheme_admin": False}
    await u.click(texts.BTN_CONFIRM)
    check("права потеряны → NOT_ADMIN + вопрос канала",
          msg(u.last()).startswith("❌ Ошибка: вы не являетесь администратором") and "Шаг 1 из 7" in msg(u.last()))
    fake.channels.members[(GOOD, "*")] = saved
    await u.dm(ROLEADMIN)
    m = msg(u.last())
    check("другой канал (роль channel_admin) → предпросмотр с CHANNEL_OK, без ссылки ~канал",
          m.startswith(texts.CHANNEL_OK.format(channel="Секрет")) and "~" not in m, m)
    await u.click(texts.BTN_CONFIRM)
    c = await db.fetchone("SELECT * FROM contests WHERE creator_id = 'u3'")
    check("создан после исправлений", c and c["channel_id"] == ROLEADMIN and c["start_mode"] == "immediate")


async def scenario_validation():
    print("Валидация шагов")
    u = User("u4")
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm("", files=["png1"])
    check("файл вместо ID канала → TEXT_EXPECTED", msg(u.last()).startswith(texts.TEXT_EXPECTED))

    cases = [
        ("abc", texts.CHANNEL_BAD_FORMAT, "формат"),
        (MISSING, texts.CHANNEL_NOT_FOUND, "нет канала"),
        (NOBOT, texts.CHANNEL_BOT_NOT_MEMBER.format(channel="nobot"), "бот не в канале"),
        (DMCH, texts.CHANNEL_WRONG_TYPE, "тип D"),
        (ARCH, texts.CHANNEL_ARCHIVED.format(channel="old"), "архив"),
        (NOUSER, texts.CHANNEL_NOT_ADMIN.format(channel="nouser"), "пользователь не участник"),
        (NOTADMIN, texts.CHANNEL_NOT_ADMIN.format(channel="notadmin"), "участник без прав"),
        (SYSADM, texts.CHANNEL_NOT_ADMIN.format(channel="sys"), "system_admin без роли канала"),
        (FLAKY, texts.CHANNEL_CHECK_FAILED, "сбой API"),
    ]
    for value, expected, label in cases:
        await u.dm(value)
        check(f"канал: {label}", msg(u.last()) == expected, msg(u.last()))
        check(f"канал: {label} — ID в ответе нет", value == "abc" or value not in msg(u.last()), msg(u.last()))
    check("кнопки ошибки канала: только «Ввести другой ID»", u.buttons() == [texts.BTN_RETRY_CHANNEL])
    fake.channels.channels[NOTADMIN]["display_name"] = "Новости **отдела**"
    await u.dm(NOTADMIN)
    del fake.channels.channels[NOTADMIN]["display_name"]
    check("в ошибке — название из свойств канала в кавычках, разметка экранирована",
          msg(u.last()) == texts.CHANNEL_NOT_ADMIN.format(channel="Новости \\*\\*отдела\\*\\*"), msg(u.last()))
    await u.click(texts.BTN_RETRY_CHANNEL)
    check("«Ввести другой ID» → вопрос шага 1", msg(u.last()) == texts.STEP_CHANNEL)
    await u.dm(f"`{GOOD.upper()}`")
    check("ID в кавычках и верхнем регистре принят → шаг 2", "Шаг 2 из 7" in msg(u.last()))
    await u.dm("x" * 101)
    check("101 символ → TITLE_INVALID", msg(u.last()).startswith(texts.TITLE_INVALID.format(max=100)))
    await u.dm("x" * 100)
    check("100 символов → ок", "Шаг 3 из 7" in msg(u.last()))
    await u.dm("y" * 1001)
    check("приз 1001 → PRIZE_INVALID", msg(u.last()).startswith(texts.PRIZE_INVALID.format(max=1000)))
    await u.dm("y" * 1000)
    check("приз 1000 → шаг 4", "Шаг 4 из 7" in msg(u.last()))

    await u.dm("завтра")
    check("дата текстом → DATE_FORMAT", msg(u.last()).startswith("❌ Не удалось распознать дату"))
    await u.dm(fmt(now() - timedelta(hours=1)))
    check("прошлое → DATE_PAST", msg(u.last()).startswith(texts.DATE_PAST))
    await u.dm(fmt(now() + timedelta(days=8)))
    check("+8 дней → DATE_TOO_FAR", msg(u.last()).startswith("❌ Старт можно запланировать не дальше чем на 7"))
    start = (now() + timedelta(days=7) - timedelta(minutes=2)).replace(second=0, microsecond=0)
    await u.dm(fmt(start))
    check("почти +7 дней → ок", "Шаг 5 из 7" in msg(u.last()))
    await u.dm(fmt(start + timedelta(minutes=4)))
    check("старт + 4 мин → END_BEFORE_START",
          msg(u.last()).startswith(texts.END_BEFORE_START.format(min=5, start=fmt(start))))
    await u.dm(fmt(start + timedelta(days=90, minutes=1)))
    check("старт + 90 дн 1 мин → END_TOO_FAR", msg(u.last()).startswith("❌ Конкурс может длиться не больше 90"))
    await u.dm(fmt(start + timedelta(minutes=5)))
    check("ровно +5 мин → ок", "Шаг 6 из 7" in msg(u.last()))

    for bad in ("0", "10001", "abc", "1.5", "-3", "١٢"):
        await u.dm(bad)
        check(f"победителей {bad!r} → WINNERS_INVALID", msg(u.last()).startswith("❌ Укажите целое число"))
    await u.dm("10 000")
    check("«10 000» с неразрывным пробелом → ок", msg(u.last()) == texts.STEP_IMAGE.format(skip=texts.BTN_SKIP_IMAGE))

    await u.dm("вот картинка")
    check("текст на шаге 7 → IMAGE_EXPECTED", msg(u.last()).startswith(texts.IMAGE_EXPECTED.format(skip=texts.BTN_SKIP_IMAGE)))
    await u.dm("", files=["txt1"])
    check("txt → IMAGE_EXPECTED", msg(u.last()).startswith(texts.IMAGE_EXPECTED.format(skip=texts.BTN_SKIP_IMAGE)))
    await u.dm("", files=["broken1"])
    check("не картинка с .jpg → IMAGE_BROKEN", msg(u.last()).startswith(texts.IMAGE_BROKEN))
    await u.dm("", files=["huge1"])
    check("72 Мп → IMAGE_BROKEN", msg(u.last()).startswith(texts.IMAGE_BROKEN))
    await u.dm("", files=["txt1", "png1"])
    p = u.last()
    check("несколько файлов → первое изображение + пометка", msg(p).startswith(texts.IMAGE_FIRST_TAKEN)
          and p.get("file_ids"))
    d = await u.draft()
    check("PNG с прозрачностью остаётся PNG", d["data"]["image_path"].endswith(".png"))
    await u.dm("а что дальше?")
    check("текст на предпросмотре → подсказка с кнопками предпросмотра",
          msg(u.last()) == texts.PREVIEW_USE_BUTTONS
          and u.buttons() == [texts.BTN_CONFIRM, texts.BTN_EDIT, texts.BTN_CANCEL])
    check("у самого предпросмотра кнопки сняты", not (p.get("props") or {}).get("attachments"))

    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["image"])
    await u.dm("", files=["big1"])
    d = await u.draft()
    path = os.path.join(config.IMAGES_DIR, d["data"]["image_path"])
    with Image.open(path) as im:
        size, fmt_ = im.size, im.format
    check(f"фото {len(_big) // 2**20} МБ: ограничения нет, ужато в 1920×1080 и ≤ 3 МБ ({size}, {os.path.getsize(path) // 1024} КБ)",
          texts.PREVIEW_HEADER[:10] in msg(u.last()) and size[0] <= 1920 and size[1] <= 1080
          and os.path.getsize(path) <= 3 * 1024 * 1024 and fmt_ == "JPEG", msg(u.last())[:80])


async def scenario_edit():
    print("Правка из предпросмотра")
    u = User("u5")
    await fill_to_preview(u, image="jpg1")
    await u.click(texts.BTN_EDIT)
    check("меню правки: 7 полей + назад",
          msg(u.last()) == texts.EDIT_MENU
          and u.buttons() == list(texts.BTN_EDIT_FIELDS.values()) + [texts.BTN_BACK_TO_PREVIEW])
    await u.dm("что-то")
    check("текст в меню правки → меню ещё раз", msg(u.last()) == texts.EDIT_MENU)
    await u.click(texts.BTN_EDIT_FIELDS["title"])
    check("вопрос названия только с «Назад»", msg(u.last()) == texts.STEP_TITLE
          and u.buttons() == [texts.BTN_BACK_TO_PREVIEW])
    await u.dm("Новое название")
    check("после правки — сразу предпросмотр", "**🎁 Новое название**" in msg(u.last()))

    d = await u.draft()
    end_at = timeutil.from_iso(d["data"]["end_at"])
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["start"])
    new_start = (end_at + timedelta(hours=1))
    if new_start > now() + timedelta(days=7):
        new_start = end_at - timedelta(minutes=2)
    await u.dm(fmt(new_start))
    check("начало после/впритык к окончанию → END_BEFORE_START + вопрос окончания",
          msg(u.last()).startswith("❌ Приём заявок должен закрыться") and "Шаг 5 из 7" in msg(u.last()))
    await u.dm(fmt(new_start + timedelta(days=1)))
    check("окончание исправлено → предпросмотр", f"⏰ Окончание: {fmt(new_start + timedelta(days=1))}" in msg(u.last()))

    d = await u.draft()
    img = os.path.join(config.IMAGES_DIR, d["data"]["image_path"])
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["image"])
    check("правка картинки: «Без картинки» / назад",
          u.buttons() == [texts.BTN_NO_IMAGE, texts.BTN_BACK_TO_PREVIEW])
    await u.click(texts.BTN_NO_IMAGE)
    check("без картинки: файл удалён, предпросмотр без файла",
          not os.path.exists(img) and not u.last().get("file_ids"))
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_BACK_TO_PREVIEW)
    check("«Назад к предпросмотру» из меню", texts.PREVIEW_HEADER[:10] in msg(u.last()))
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["winners"])
    await u.click(texts.BTN_BACK_TO_PREVIEW)
    d = await u.draft()
    check("«Назад» из вопроса — без изменений", d["step"] == "preview" and d["data"]["winners_count"] == 3)


async def scenario_cancel_and_drafts():
    print("Отмена, незавершённая анкета, устаревшие кнопки")
    u = User("u6")
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Название")
    check("на шагах анкеты нет кнопки «Отменить создание конкурса»",
          not any("Отменить создание" in b for p in u._my_posts() for b in u.buttons(fake.posts.posts[p])))
    await u.dm("Отмена")
    check("«Отмена» текстом → CREATE_CANCELLED + меню", msg(u.last()) == texts.CREATE_CANCELLED
          and u.buttons() == [texts.BTN_CREATE, texts.BTN_MY_CONTESTS] and await u.draft() is None)

    await fill_to_preview(u, image="png1")
    d = await u.draft()
    img = os.path.join(config.IMAGES_DIR, d["data"]["image_path"])
    await u.click(texts.BTN_CANCEL)
    check("отмена на предпросмотре удаляет картинку", not os.path.exists(img) and await u.draft() is None)

    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Название")
    old_token = (await u.draft())["token"]
    await u.click(texts.BTN_CREATE)
    check("повторное «Создать» → DRAFT_EXISTS шаг 3/7",
          msg(u.last()) == texts.DRAFT_EXISTS.format(n=3)
          and u.buttons() == [texts.BTN_DRAFT_CONTINUE, texts.BTN_DRAFT_RESTART])
    await u.click(texts.BTN_DRAFT_CONTINUE)
    check("«Продолжить» → снова вопрос шага 3", msg(u.last()) == texts.STEP_PRIZE)
    await u.dm("Описание")
    old_pid, old_ctx = u.find_button(texts.BTN_START_NOW)
    await u.click(texts.BTN_CREATE)
    await u.click(texts.BTN_DRAFT_RESTART)
    d = await u.draft()
    check("«Начать заново» → новый токен, шаг 1 (канал)", d["token"] != old_token and d["step"] == "channel"
          and msg(u.last()) == texts.STEP_CHANNEL)
    n_posts = len(u._my_posts())
    await u.click_ctx(old_pid, old_ctx)
    check("старая кнопка сразу после изменения анкеты (двойной клик) → молча пропущена",
          len(u._my_posts()) == n_posts and await u.draft() is not None)

    async def age_draft():
        await db.execute("UPDATE drafts SET updated_at = ? WHERE user_id = ?",
                         (timeutil.to_iso(now() - timedelta(minutes=1)), u.id))
        wizard._last_click.pop(u.id, None)   # «прошло время» и с последнего нажатия

    await age_draft()
    await u.click_ctx(old_pid, old_ctx)
    check("кнопка старой анкеты → «устарело» + текущий вопрос (шаг 1, без кнопок)",
          msg(u.last()) == texts.STALE_RESUME + "\n\n" + texts.STEP_CHANNEL
          and u.buttons() == [] and await u.draft() is not None)

    stranger = User("u7")
    await stranger.click_ctx("post-of-stranger", old_ctx)  # чужая кнопка с подделанным user_id
    check("чужой user_id на кнопке → ему «устарело» + меню, анкета владельца цела",
          msg(stranger.last()) == texts.STALE_ACTION
          and stranger.buttons() == [texts.BTN_CREATE, texts.BTN_MY_CONTESTS]
          and await u.draft() is not None and (await u.draft())["step"] == "channel")

    pid = old_pid
    await age_draft()
    skip_ctx = dispatch.sign({"action": "wiz_skip_image", "t": (await u.draft())["token"]})
    await u.click_ctx(pid, skip_ctx)
    check("«Пропустить» не на шаге 7 → «устарело» + вопрос шага 1",
          msg(u.last()).startswith(texts.STALE_RESUME) and texts.STEP_CHANNEL in msg(u.last())
          and (await u.draft())["step"] == "channel")
    await age_draft()
    back_ctx = dispatch.sign({"action": "wiz_back_preview", "t": (await u.draft())["token"]})
    await u.click_ctx(pid, back_ctx)
    check("«Назад к предпросмотру» вне правки → «устарело» + вопрос шага 1",
          msg(u.last()).startswith(texts.STALE_RESUME) and (await u.draft())["step"] == "channel")
    check("после возврата нет активных кнопок анкеты (у шага 1 их нет)",
          not any(b in (texts.BTN_START_NOW, texts.BTN_SKIP_IMAGE, texts.BTN_RETRY_CHANNEL)
                  for p in u.active_posts() for b in u.buttons(fake.posts.posts[p])))

    d = await u.draft()
    d["updated_at"] = timeutil.to_iso(now() - timedelta(hours=25))
    await db.execute("UPDATE drafts SET updated_at = ? WHERE user_id = ?", (d["updated_at"], u.id))
    wizard._last_welcome.clear()
    await u.dm("привет")
    check("просроченная анкета → приветствие, черновик удалён", msg(u.last()) == texts.WELCOME
          and await u.draft() is None)


async def scenario_start_choice():
    print("Шаг 4: выбор один раз, дальше только дата")
    u = User("u_choice")
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Название")
    await u.dm("Описание")
    both = [texts.BTN_START_NOW, texts.BTN_START_DATE]
    await u.dm("послезавтра")
    m = msg(u.last())
    check("текст вместо кнопок на выборе → ошибка и снова выбор, обе кнопки",
          m.startswith("❌ Не удалось распознать дату") and texts.STEP_START in m and u.buttons() == both,
          f"{m!r} {u.buttons()}")
    step = u._my_posts()[-1]
    r = await u.click(texts.BTN_START_DATE)
    fake.posts.patch_post(step, {"message": r["update"]["message"], "props": r["update"]["props"]})
    check("«Указать дату и время» → кнопок нет", u.buttons() == [], str(u.buttons()))

    d = await u.draft()
    check("выбор сохранён в анкете (переживает перезапуск)", d["data"].get("start_date_chosen") is True, str(d["data"]))
    await u.dm("вчера вечером")
    check("ошибка в дате → кнопок нет", u.buttons() == [] and "Укажите дату и время в формате" in msg(u.last()),
          f"{msg(u.last())!r} {u.buttons()}")
    await wizard._reask(await u.draft())
    check("повтор вопроса («Продолжить») → снова дата, без выбора",
          u.buttons() == [] and "Укажите дату и время в формате" in msg(u.last()), f"{msg(u.last())!r} {u.buttons()}")
    s = now() + timedelta(days=2)
    await u.dm(fmt(s))
    check("дата принята → шаг 5", "Шаг 5 из 7" in msg(u.last()), msg(u.last()))
    await u.dm(fmt(s + timedelta(days=1)))
    await u.dm("3")
    await u.click(texts.BTN_SKIP_IMAGE)
    check("на предпросмотре признак выбора снят", "start_date_chosen" not in (await u.draft())["data"])

    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["start"])
    check("правка начала → снова выбор", u.buttons() == both + [texts.BTN_BACK_TO_PREVIEW], str(u.buttons()))
    step = u._my_posts()[-1]
    r = await u.click(texts.BTN_START_DATE)
    fake.posts.patch_post(step, {"message": r["update"]["message"], "props": r["update"]["props"]})
    check("в правке «Указать дату» → остаётся только «Назад к предпросмотру»",
          u.buttons() == [texts.BTN_BACK_TO_PREVIEW], str(u.buttons()))
    await u.click(texts.BTN_BACK_TO_PREVIEW)
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["image"])
    check("правка картинки: текст и кнопка говорят об одном — «Без картинки»",
          msg(u.last()) == texts.STEP_IMAGE.format(skip=texts.BTN_NO_IMAGE)
          and u.buttons() == [texts.BTN_NO_IMAGE, texts.BTN_BACK_TO_PREVIEW], f"{msg(u.last())!r} {u.buttons()}")
    await u.dm("не картинка")
    check("ошибка на правке картинки тоже про «Без картинки»",
          msg(u.last()).startswith(texts.IMAGE_EXPECTED.format(skip=texts.BTN_NO_IMAGE)), msg(u.last()))
    await u.dm("без картинки")
    check("«без картинки» текстом работает как кнопка", texts.PREVIEW_HEADER[:10] in msg(u.last()), msg(u.last()))
    await u.click(texts.BTN_EDIT)
    await u.click(texts.BTN_EDIT_FIELDS["start"])
    check("вернулись и снова правим начало → опять выбор", u.buttons() == both + [texts.BTN_BACK_TO_PREVIEW],
          str(u.buttons()))
    await u.click(texts.BTN_START_NOW)
    check("передумал: «Опубликовать сразу» из правки работает",
          (await u.draft())["data"]["start_mode"] == "immediate", str((await u.draft())["data"]))


async def scenario_channel_link():
    print("Название канала — ссылка с командой")
    site = config.MM_SITE_URL
    check("в адресе команда и URL-имя", render.channel_link("Новости", "team1", "news") == f"[Новости]({site}/team1/channels/news)")
    check("спецсимволы в адресе закодированы", render.channel_link("Н", "a b", "c/d") == f"[Н]({site}/a%20b/channels/c%2Fd)")
    check("нет команды или URL-имени → обычный текст",
          render.channel_link("Н", None, "x") == "Н" and render.channel_link("Н", "t", None) == "Н")

    class Teams:
        calls = 0

        def get_team(self, team_id):
            Teams.calls += 1
            return {"id": team_id, "name": "team1"}
    fake.teams = Teams()
    giveaway._team_names.clear()
    try:
        u = User("u_link")
        await u.dm("привет")
        await u.click(texts.BTN_CREATE)
        await u.dm(NOTADMIN)
        check("ошибка канала — название ссылкой",
              msg(u.last()) == texts.CHANNEL_NOT_ADMIN.format(channel=f"[notadmin]({site}/team1/channels/notadmin)"),
              msg(u.last()))
        good = f"[Общий]({site}/team1/channels/general)"
        await u.dm(GOOD)
        check("канал подошёл — название ссылкой", msg(u.last()).startswith(texts.CHANNEL_OK.format(channel=good)), msg(u.last()))
        check("имя команды запрошено один раз (кэш)", Teams.calls == 1, str(Teams.calls))
        await u.dm("Название")
        await u.dm("Описание")
        await u.click(texts.BTN_START_NOW)
        await u.dm(fmt(now() + timedelta(hours=2)))
        await u.dm("3")
        await u.click(texts.BTN_SKIP_IMAGE)
        check("предпросмотр — название ссылкой", texts.PREVIEW_HEADER.format(channel=good) in msg(u.last()), msg(u.last()))
        await u.click(texts.BTN_CONFIRM)
        check("создан — название ссылкой", any(good in msg(p) for p in u.last(2)), msg(u.last()))
    finally:
        del fake.teams
        giveaway._team_names.clear()


async def scenario_double_confirm():
    print("Двойной клик «Всё верно»")
    u = User("u8")
    await fill_to_preview(u)
    pid, ctx = u.find_button(texts.BTN_CONFIRM)
    await asyncio.gather(u.click_ctx(pid, ctx), u.click_ctx(pid, ctx))
    n = await db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id = 'u8'")
    check("создан ровно один конкурс", n == 1, str(n))
    check("второй клик (двойной клик) → молча, последнее сообщение — «Конкурс создан»",
          msg(u.last()).startswith("✅ Конкурс создан!") and not any(
              msg(p) == texts.STALE_ACTION for p in u.last(3)))


async def scenario_errors():
    print("Сбой внутри мастера")
    u = User("u9")
    await u.dm("привет")
    await u.click(texts.BTN_CREATE)
    await u.dm(GOOD)
    orig = validators.title

    def boom(_):
        raise RuntimeError("сломалось")
    validators.title = boom
    try:
        await u.dm("Название")
    finally:
        validators.title = orig
    check("исключение → GENERIC_ERROR, анкета на месте", msg(u.last()) == texts.GENERIC_ERROR
          and (await u.draft())["step"] == "title")


async def scenario_old_order_draft():
    print("Анкета, начатая до обновления (раньше канал был 3-м шагом)")
    u = User("u10")
    await u.dm("привет")
    await db.save_draft({"user_id": u.id, "token": "oldtok", "step": "prize", "edit_mode": 0,
                         "data": {"dm": u.dm_channel, "creator_username": "user_u10", "title": "Старый порядок"},
                         "prompt_post_id": None})
    await u.dm("Описание старой анкеты")
    d = await u.draft()
    check("после описания бот спрашивает канал (шаг 1), а не проскакивает его",
          d["step"] == "channel" and msg(u.last()) == texts.STEP_CHANNEL, f"{d['step']} {msg(u.last())[:40]}")
    await u.dm(GOOD)
    d = await u.draft()
    check("после канала — сразу шаг 4 (название и описание уже есть)",
          d["step"] == "start" and "Шаг 4 из 7" in msg(u.last()), d["step"])
    await db.save_draft({"user_id": u.id, "token": "oldtok2", "step": "channel", "edit_mode": 0,
                         "data": {"dm": u.dm_channel, "creator_username": "user_u10", "title": "Т", "prize": "П"},
                         "prompt_post_id": None})
    await u.dm(GOOD)
    check("старая анкета на шаге «канал» → дальше шаг 4", (await u.draft())["step"] == "start")
    await u.dm("отмена")


async def amain():
    await db.connect()
    wizard.register_actions()
    for sc in (scenario_happy_scheduled, scenario_immediate, scenario_confirm_rechecks, scenario_validation,
               scenario_edit, scenario_cancel_and_drafts, scenario_start_choice, scenario_channel_link,
               scenario_double_confirm,
               scenario_errors,
               scenario_old_order_draft):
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
