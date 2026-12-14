"""Генератор docs/scenarios.html для mattermost-giveaway-bot: прогоняет НАСТОЯЩИЙ код бота по
сценариям на поддельном Mattermost и снимает сообщения, кнопки и эфемерные ответы.

Ничего не трогает: БД и картинки — во временной папке, Mattermost поддельный, адрес и токен
подменены. Лимиты (TITLE_MAX_LEN и др.) берутся из настроек так же, как у бота, в том числе из .env.
Перегенерировать после правки текстов (из папки mattermost-giveaway-bot):
    PYTHONPATH=. .venv/bin/python docs/gen_scenarios.py docs/scenarios.html"""

import asyncio
import base64
import copy
import json
import os
import sys
import tempfile
from datetime import timedelta
from io import BytesIO

OUT = sys.argv[1]
TMP = tempfile.mkdtemp(prefix="giveaway_doc_")
os.environ.update({
    "URL": "tag.example.ru", "BOT_TOKEN": "tok", "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://192.0.2.100:8088", "BUTTON_SECRET": "doc-secret-0123456789abcdef",
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"), "IMAGES_DIR": os.path.join(TMP, "data", "images"),
    "MM_SITE_URL": "https://tag.example.ru",
})

import logging  # noqa: E402

from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from mattermostdriver.exceptions import NotEnoughPermissions, ResourceNotFound  # noqa: E402

import common  # noqa: E402
import contests  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import giveaway  # noqa: E402
import interactive  # noqa: E402
import render  # noqa: E402
import texts  # noqa: E402
import timeutil  # noqa: E402
import wizard  # noqa: E402
from config import WINNERS_PREVIEW_LIMIT  # noqa: E402

logging.getLogger().setLevel(logging.CRITICAL)

# Виртуальные часы: «сейчас» в документе — сегодня 11:30 МСК (круглое время),
# дальше сценарии переводят их на нужный момент (старт, окончание).
_real_now = timeutil.now_utc()
CLOCK = [timeutil.to_local(_real_now).replace(hour=11, minute=30, second=0, microsecond=0)
         .astimezone(timeutil.UTC)]
timeutil.now_utc = lambda: CLOCK[0]


def set_clock(dt):
    CLOCK[0] = dt

BOT = "b7sx2pq9kd4mw1ne8ry5tc3hga"
ORG = "8fk3zq1wybd7m5xrn2tcp6ha4e"          # организатор
MKT = "qk1x7d9yb3fh8gmzr5t2nwe6ac"          # канал «Маркетинг»: бот там, организатор — админ
NOBOT = "zp4c8v2m6n1b9x3l7k5j0h2g4f"        # бот в канал не добавлен
NOADMIN = "ty7u2i9o4p6a1s3d8f5g0h2j4k"      # организатор участник, но не админ
IVAN, OLGA, MARK, OLEG = ("1d9oy4kq8ebn3ufw7zr5mxs2tc", "6hq2wn8cz1pb4yx7kt5rmdjea3", "3mr7tx1kd9wq5pe2nb8gvz6cyo",
                          "9wc4ng2zu7qe1rk6tm3bpx8ady")
USERS = {ORG: "a.smirnova", IVAN: "i.petrov", OLGA: "o.kuznetsova", MARK: "m.sokolov", OLEG: "o.sidorov"}
assert all(len(u) == 26 for u in (BOT, *USERS))


# ---------------------------------------------------------------------------
# Поддельный Mattermost, который запоминает всё, что бот отправил
# ---------------------------------------------------------------------------

class Rec:
    def __init__(self):
        self.created = []          # снимки постов в момент создания
        self.live = {}             # текущее состояние постов
        self.patches = []
        self.uploads = {}          # file_id -> имя файла
        self.csv = {}              # file_id -> текст CSV
        self.n = 0
        self.m_created = 0
        self.m_patches = 0

    def mark(self):
        self.m_created, self.m_patches = len(self.created), len(self.patches)

    def new_posts(self, channel=None):
        return [p for p in self.created[self.m_created:] if channel is None or p["channel_id"] == channel]

    def new_patches(self, post_id):
        return [o for pid, o in self.patches[self.m_patches:] if pid == post_id]


rec = Rec()


class Posts:
    def create_post(self, options):
        if options.get("channel_id") in BOT_REMOVED:
            raise NotEnoughPermissions("You do not have the appropriate permissions.")
        rec.n += 1
        pid = f"p{rec.n}"
        post = {"id": pid, "user_id": BOT, "root_id": options.get("root_id", ""), **copy.deepcopy(options)}
        rec.created.append(copy.deepcopy(post))
        rec.live[pid] = post
        return copy.deepcopy(post)

    def patch_post(self, post_id, options=None):
        if rec.live.get(post_id, {}).get("channel_id") in BOT_REMOVED:
            raise NotEnoughPermissions("You do not have the appropriate permissions.")
        rec.patches.append((post_id, copy.deepcopy(options)))
        if post_id in rec.live:
            rec.live[post_id].update(copy.deepcopy({k: v for k, v in options.items() if k in ("message", "props")}))
        return {"id": post_id}

    def get_posts_for_channel(self, channel_id, params=None):
        ids = [p for p in rec.live if rec.live[p]["channel_id"] == channel_id][::-1]
        return {"order": ids, "posts": {p: rec.live[p] for p in ids}}

    def get_thread(self, post_id):
        ids = [p for p in rec.live if p == post_id or rec.live[p].get("root_id") == post_id]
        return {"order": ids, "posts": {p: rec.live[p] for p in ids}}

    def get_post(self, post_id):
        post = rec.live.get(post_id)
        if post is None or post.get("delete_at"):
            raise ResourceNotFound("nf")
        return copy.deepcopy(post)

    def delete_post(self, post_id):
        if post_id not in rec.live:
            raise ResourceNotFound("nf")
        rec.live[post_id]["delete_at"] = 1
        return {"status": "OK"}


CHANNELS = {
    MKT: {"id": MKT, "type": "O", "name": "marketing", "display_name": "Маркетинг", "team_id": "t1", "delete_at": 0},
    NOBOT: {"id": NOBOT, "type": "O", "name": "sales", "display_name": "Продажи", "team_id": "t1", "delete_at": 0},
    NOADMIN: {"id": NOADMIN, "type": "O", "name": "town-hall", "display_name": "Общий", "team_id": "t1", "delete_at": 0},
}
NOT_IN_CHANNEL = {OLEG}
BOT_REMOVED = set()
# Названия розыгрышей из сценариев ЛС — их же потом ищут по БД.
MERCH = "Розыгрыш мерча к Новому году!"
HEADPHONES = "Розыгрыш наушников"


class Channels:
    def get_channel(self, cid):
        if cid not in CHANNELS:
            raise ResourceNotFound("nf")
        return CHANNELS[cid]

    def get_channel_member(self, cid, uid):
        if uid == BOT:
            if cid == NOBOT or cid in BOT_REMOVED:
                raise ResourceNotFound("nf")
            return {"user_id": BOT}
        if uid in NOT_IN_CHANNEL:
            raise ResourceNotFound("nf")
        admin = uid == ORG and cid == MKT
        return {"user_id": uid, "roles": "channel_user" + (" channel_admin" if admin else ""), "scheme_admin": admin}

    def create_direct_message_channel(self, ids):
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class Files:
    def __init__(self):
        self.files = {}

    def get_file_metadata(self, fid):
        return self.files[fid][0]

    def get_file(self, fid):
        class R:
            content = self.files[fid][1]
        return R()

    def upload_file(self, channel_id, files):
        name, data = files["files"][0], files["files"][1]
        fid = f"f{len(rec.uploads) + 1}"
        rec.uploads[fid] = os.path.basename(name)
        if isinstance(data, bytes) and name.endswith(".csv"):
            rec.csv[fid] = data.decode("utf-8-sig")
        return {"file_infos": [{"id": fid}]}


class Users:
    def get_user(self, uid):
        return {"id": uid, "username": USERS.get(uid, uid)}

    def get_users_by_ids(self, options=None):
        return [{"id": u, "username": USERS.get(u, u), "delete_at": 0} for u in options]


class Teams:
    def get_team(self, tid):
        return {"id": tid, "name": "magnit"}


class Driver:
    posts, channels, files, users, teams = Posts(), Channels(), Files(), Users(), Teams()


common.driver = Driver()
interactive.driver = common.driver
common.set_bot_id(BOT)


def banner() -> bytes:
    img = Image.new("RGB", (640, 260))
    d = ImageDraw.Draw(img)
    for x in range(640):
        r, g, b = int(110 + 120 * x / 640), int(60 + 40 * x / 640), int(200 - 60 * x / 640)
        d.line([(x, 0), (x, 260)], fill=(r, g, b))
    big = small = None
    for path, idx in (("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0), ("/System/Library/Fonts/Helvetica.ttc", 1),
                      ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0)):
        if os.path.exists(path):
            big, small = ImageFont.truetype(path, 46, index=idx), ImageFont.truetype(path, 22, index=idx)
            break
    if big is None:   # без шрифта с кириллицей — просто градиент
        big = small = None
    if big is not None:
        d.text((40, 82), "Розыгрыш мерча", fill="white", font=big)
        d.text((42, 152), "худи · термокружки · стикеры", fill=(255, 235, 250), font=small)
    buf = BytesIO()
    img.save(buf, "JPEG", quality=82)
    return buf.getvalue()


BANNER = banner()
common.driver.files.files["banner"] = ({"name": "banner.jpg", "extension": "jpg", "mime_type": "image/jpeg",
                                        "size": len(BANNER)}, BANNER)
common.driver.files.files["pdf"] = ({"name": "Положение о конкурсе.pdf", "extension": "pdf",
                                     "mime_type": "application/pdf", "size": 48213}, b"%PDF-1.4")

# ---------------------------------------------------------------------------
# Действия людей и превращение постов в элементы сценария
# ---------------------------------------------------------------------------

DM = f"dm-{ORG}"


def _body(it, p):
    """Текст и кнопки поста. Карточка (текст во вложении) — рамкой, под текстом сообщения, если он есть."""
    atts = (p.get("props") or {}).get("attachments") or []
    acts = [{"n": a["name"], "st": a.get("style")} for att in atts for a in att.get("actions", [])]
    it["text"] = p.get("message", "")
    if atts and atts[0].get("text"):
        it["card"] = atts[0]["text"]
    if acts:
        it["buttons"] = acts
    return it


def _reply_preview(p):
    """Первая строка поста, на который ответили (так Tag показывает цитату над ответом)."""
    atts = (p.get("props") or {}).get("attachments") or []
    text = p.get("message") or (atts[0].get("text", "") if atts else "")
    return text.split("\n", 1)[0].replace("**", "")


def item_from_post(p):
    it = _body({"kind": "bot"}, p)
    reply_to = ((p.get("props") or {}).get("in_reply_to") or {}).get("id")
    if reply_to in rec.live:
        it["reply"] = _reply_preview(rec.live[reply_to])
    names = [rec.uploads.get(f, "файл") for f in p.get("file_ids") or []]
    if any(n.lower().endswith((".jpg", ".jpeg", ".png")) for n in names):
        it["image"] = True
    other = [{"name": rec.uploads.get(f, "файл"), "csv": rec.csv.get(f)} for f in p.get("file_ids") or []
             if not rec.uploads.get(f, "").lower().endswith((".jpg", ".jpeg", ".png"))]
    if other:
        it["files"] = other
    return it


def bot_items(channel=DM):
    """Новые посты бота в канале с отметки: корневые — подряд, ответы в треде — блоком."""
    out = []
    for p in rec.new_posts(channel):
        it = item_from_post(p)
        if p.get("root_id"):
            if out and out[-1].get("kind") == "thread":
                out[-1]["items"].append(it)
            else:
                out.append({"kind": "thread", "items": [it]})
        else:
            out.append(it)
    return out


def me(text, who=None):
    d = {"kind": "me", "text": text}
    if who:
        d["who"] = who
    return d


def note(text):
    return {"kind": "note", "text": text}


def upd_from_response(resp, cap="сообщение с кнопкой изменилось"):
    u = (resp or {}).get("update")
    if not u:
        return []
    return [_body({"kind": "upd", "cap": cap}, u)]


def upd_from_patch(opts, cap):
    return _body({"kind": "upd", "cap": cap, "image": True}, opts)


def find_button(name, channel=DM):
    for p in reversed(rec.created):
        if p["channel_id"] != channel:
            continue
        for att in (p.get("props") or {}).get("attachments") or []:
            for a in att.get("actions", []):
                if a["name"] == name:
                    return p, a["integration"]["context"]
    raise AssertionError(f"нет кнопки {name!r}")


async def press(name, user=ORG, channel=DM, post=None):
    if post is None:
        post, ctx = find_button(name, channel)
    else:
        ctx = next(a["integration"]["context"] for att in post["props"]["attachments"] for a in att["actions"]
                   if a["name"] == name)
    wizard._last_click.pop(user, None)   # в документе каждое нажатие — «не двойной клик»
    return await dispatch.handle_button({"user_id": user, "user_name": USERS.get(user, user),
                                         "channel_id": channel, "post_id": post["id"], "context": ctx})


async def say(text, files=None, user=ORG):
    await wizard.handle_dm({"message": text, "file_ids": files or []}, user, USERS[user], text, f"dm-{user}")


async def settle():
    for _ in range(3):
        await asyncio.sleep(0.05)
        if wizard._background:
            await asyncio.gather(*list(wizard._background), return_exceptions=True)


def fmt(dt):
    return timeutil.fmt(dt)


NOW = timeutil.now_utc()


def local_at(days, hour):
    loc = timeutil.to_local(NOW + timedelta(days=days)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return loc.astimezone(timeutil.UTC)


START = local_at(2, 14)
END = local_at(7, 18)


GROUP = [""]


def group(name):
    GROUP[0] = name


def scene(title, when, items):
    return {"group": GROUP[0], "title": title, "when": when, "items": items}


async def make_contest(title, prize, status, start, end, winners=3, channel=MKT, reminder_due=0, image=None):
    t = timeutil.now_iso()
    row = {"creator_id": ORG, "creator_username": USERS[ORG], "title": title, "prize": prize, "channel_id": channel,
           "channel_name": CHANNELS[channel]["name"], "channel_display_name": CHANNELS[channel]["display_name"],
           "team_id": "t1", "start_mode": "scheduled", "start_at": timeutil.to_iso(start), "end_at": timeutil.to_iso(end),
           "winners_count": winners, "status": status, "reminder_due": reminder_due, "created_at": t, "updated_at": t}
    cid = await db.create_contest(row, "nobody")
    if image:
        path = os.path.join(os.environ["IMAGES_DIR"], f"{cid}.jpg")
        with open(path, "wb") as f:
            f.write(BANNER)
        await db.execute("UPDATE contests SET image_path = ? WHERE id = ?", (f"{cid}.jpg", cid))
    return cid


async def add_participants(cid, users):
    t = timeutil.now_iso()
    for u in users:
        USERS.setdefault(u, u)
        await db.execute("INSERT OR IGNORE INTO participants VALUES (?, ?, ?, ?)", (cid, u, USERS[u], t))


async def wait_draft_older():
    await db.execute("UPDATE drafts SET updated_at = ? WHERE user_id = ?",
                     (timeutil.to_iso(timeutil.now_utc() - timedelta(minutes=1)), ORG))
    wizard._last_click.pop(ORG, None)


# ---------------------------------------------------------------------------
# Сценарии: личные сообщения
# ---------------------------------------------------------------------------

async def dm_scenes():
    S = []
    group("Создание конкурса")

    rec.mark()
    await say("Привет!")
    S.append(scene("Первое сообщение боту",
                   "Человек пишет боту в личку что угодно, анкеты в работе нет. Бот отвечает приветствием на любое сообщение.",
                   [me("пишет «Привет!»")] + bot_items()))

    rec.mark()
    items = [me("нажимает «Создать конкурс»")]
    await press(texts.BTN_CREATE)
    items += bot_items()
    for text, label in (("marketing", "пишет «marketing» (название вместо ID)"),
                        (NOBOT, "присылает ID канала, куда бот не добавлен"),
                        (NOADMIN, "присылает ID канала, где он не админ")):
        rec.mark()
        await say(text)
        items += [me(label)] + bot_items()
    rec.mark()
    await press(texts.BTN_RETRY_CHANNEL)
    items += [me("нажимает «Ввести другой ID»")] + bot_items()
    rec.mark()
    await say(MKT)
    items += [me("присылает ID канала «Маркетинг»")] + bot_items()
    S.append(scene("Создание конкурса и шаг 1: ID канала",
                   "Нажатие «Создать конкурс». Канал спрашивается первым: бот сразу проверяет, что ID похож на ID канала, "
                   "бот состоит в канале, канал публичный или приватный и не в архиве, человек — администратор этого "
                   "канала (роль системного админа не засчитывается). Кнопки отмены на шагах нет: отменить можно словом "
                   "«отмена» или на предпросмотре. Анкета хранится в БД и переживает перезапуск бота.", items))

    items = []
    rec.mark()
    await say(MERCH)
    items += [me(f"пишет «{MERCH}»")] + bot_items()
    rec.mark()
    await say("Дарим трём коллегам фирменное худи и термокружку с логотипом!")
    items += [me("пишет описание: «Дарим трём коллегам фирменное худи и термокружку с логотипом!»")] + bot_items()
    S.append(scene("Шаги 2–3: название и описание",
                   "Название — заголовок анонса как есть: регистр букв и знаки препинания сохраняются. Описание — главный "
                   "текст анонса в свободной форме.", items))

    items = []
    rec.mark()
    resp = await press(texts.BTN_START_DATE)
    items += [note("После описания бот спрашивает, когда публиковать: сразу или в своё время."),
              me("нажимает «Указать дату и время»")] + upd_from_response(resp)
    for text, label in ("25.06.2026 14:00", "пишет прошедшую дату"), (fmt(local_at(10, 14)), "пишет дату через 10 дней"):
        rec.mark()
        await say(text)
        items += [me(label)] + bot_items()
    rec.mark()
    await say(fmt(START))
    items += [me(f"пишет «{fmt(START)}»")] + bot_items()
    S.append(scene("Шаг 4: когда опубликовать анонс",
                   "Две кнопки: «Опубликовать сразу» (сценарий 8) и «Указать дату и время» — тогда бот показывает "
                   "формат и пример, и кнопок больше нет: выбор сделан, передумать можно на предпросмотре. "
                   "Дату можно и сразу написать текстом. Время — московское; старт — в будущем и не "
                   "дальше чем через 7 дней. Принимаются и вольности: «25.06.2026, 14:00», «… в 14:00», «14.00».",
                   items))

    items = []
    rec.mark()
    await say(fmt(START + timedelta(minutes=3)))
    items += [me("пишет окончание через 3 минуты после старта")] + bot_items()
    rec.mark()
    await say(fmt(END))
    items += [me(f"пишет «{fmt(END)}»")] + bot_items()
    rec.mark()
    await say("10 001")
    items += [me("пишет «10 001»")] + bot_items()
    rec.mark()
    await say("3")
    items += [me("пишет «3»")] + bot_items()
    S.append(scene("Шаги 5–6: окончание и число победителей",
                   "Приём заявок длится от 5 минут до 90 дней. Победителей — от 1 до 10 000; пробелы в числе допустимы.",
                   items))

    rec.mark()
    await say("", files=["pdf"])
    items = [me("отправляет файл «Положение о конкурсе.pdf»")] + bot_items()
    rec.mark()
    await say("", files=["banner"])
    items += [me("отправляет картинку banner.jpg")] + bot_items()
    S.append(scene("Шаг 7: картинка и предпросмотр",
                   "Картинка — JPG, PNG или WEBP любого размера (или «Пропустить»). Бот поворачивает фото по EXIF, "
                   "ужимает до 1920×1080 и не больше 3 МБ и убирает метаданные. Затем присылает предпросмотр — ровно так анонс будет выглядеть в канале.", items))

    items = []
    rec.mark()
    await press(texts.BTN_EDIT)
    items += [me("нажимает «✏️ Редактировать»")] + bot_items()
    rec.mark()
    await press(texts.BTN_EDIT_FIELDS["prize"])
    items += [me("нажимает «Описание»")] + bot_items()
    rec.mark()
    await say("Дарим трём коллегам фирменное худи, термокружку и набор стикеров! Победителей выберем случайно.")
    items += [me("пишет новое описание")] + bot_items()
    S.append(scene("Правка из предпросмотра",
                   "Можно исправить любое поле; после ответа бот сразу показывает новый предпросмотр. "
                   "«← Назад к предпросмотру» — без изменений.", items))

    rec.mark()
    await press(texts.BTN_CONFIRM)
    S.append(scene("«✅ Всё верно, создать»",
                   "Перед созданием бот ещё раз проверяет: не прошло ли время старта и окончания и не изменились ли права "
                   "на канал. Строка о напоминании — только если до старта больше часа.",
                   [me("нажимает «✅ Всё верно, создать»")] + bot_items()))

    # --- «Опубликовать сразу» ---
    await press(texts.BTN_CREATE)
    for t in (MKT, HEADPHONES, "Один счастливчик получит беспроводные наушники. Жмите кнопку!"):
        await say(t)
    items = [note("Шаги 1–3 — как выше.")]
    rec.mark()
    resp = await press(texts.BTN_START_NOW)
    items += [me("нажимает «Опубликовать сразу»")] + upd_from_response(resp) + bot_items()
    rec.mark()
    await say(fmt(local_at(3, 18)))
    await say("1")
    await press(texts.BTN_SKIP_IMAGE)
    items += [me(f"пишет окончание, 1 победителя, нажимает «Пропустить»")] + bot_items()[-1:]
    rec.mark()
    await press(texts.BTN_CONFIRM)
    await settle()
    items += [me("нажимает «✅ Всё верно, создать»")] + bot_items()
    S.append(scene("«Опубликовать сразу»",
                   "Анонс выходит в канал в момент подтверждения, напоминания нет. Окончание считается от текущего момента.",
                   items))

    # --- время ушло ---
    await press(texts.BTN_CREATE)
    for t in (MKT, "Книги о маркетинге", "Три бестселлера о маркетинге — победителям из нашей команды.",
              fmt(local_at(1, 9)), fmt(local_at(4, 18)), "3"):
        await say(t)
    await press(texts.BTN_SKIP_IMAGE)
    d = await db.get_draft(ORG)
    d["data"]["start_at"] = timeutil.to_iso(timeutil.now_utc() - timedelta(minutes=5))
    await db.save_draft(d)
    rec.mark()
    await press(texts.BTN_CONFIRM)
    S.append(scene("Время ушло, пока заполнялась анкета",
                   "Организатор задержался на предпросмотре, и время старта прошло. Конкурс не создаётся, бот просит новое "
                   "время. Так же бот спросит окончание, если до него осталось меньше 5 минут, и канал — если пропали права.",
                   [note("Анкета заполнена, но предпросмотр провисел дольше, чем до старта."),
                    me("нажимает «✅ Всё верно, создать»")] + bot_items()))

    # --- незаполненная анкета, «Продолжить», отмена ---
    await wait_draft_older()
    items = []
    rec.mark()
    first_menu = next(p for p in rec.created if p["channel_id"] == DM and p["message"] == texts.WELCOME)
    await press(texts.BTN_CREATE, post=first_menu)
    items += [me("через какое-то время снова нажимает «Создать конкурс»")] + bot_items()
    rec.mark()
    await press(texts.BTN_DRAFT_CONTINUE)
    items += [me("нажимает «Продолжить»")] + bot_items()
    rec.mark()
    await say("отмена")
    items += [me("пишет «отмена»")] + bot_items()
    S.append(scene("Незаполненная анкета и отмена",
                   "Анкета одна на человека. Повторное «Создать конкурс» предлагает продолжить или начать заново. "
                   "Слова «отмена», «стоп», «cancel» на любом шаге отменяют анкету (на предпросмотре есть и кнопка "
                   "«❌ Отменить»). "
                   "Анкета без активности дольше суток удаляется сама.", items))

    # --- устаревшая кнопка ---
    await press(texts.BTN_CREATE)
    await say(MKT)
    await wait_draft_older()
    old_preview = next(p for p in reversed(rec.created) if p["channel_id"] == DM
                       and any(a["name"] == texts.BTN_CONFIRM for att in (p.get("props") or {}).get("attachments") or []
                               for a in att.get("actions", [])))
    rec.mark()
    await press(texts.BTN_CONFIRM, post=old_preview)
    S.append(scene("Нажата старая кнопка",
                   "Кнопка из уже неактуального сообщения (например, предпросмотр прошлой анкеты). Бот не теряет человека: "
                   "повторяет текущий вопрос. Двойной клик в первые 3 секунды он молча пропускает.",
                   [note("Человек начал новую анкету, а потом нажал кнопку в старом предпросмотре."),
                    me("нажимает «✅ Всё верно, создать» в старом сообщении")] + bot_items()))
    await say("отмена")

    # --- Мои конкурсы ---
    group("Мои конкурсы")
    active = await make_contest("Подписка на музыку на год", "Три подписки на музыкальный сервис на год.", "active",
                                local_at(-1, 10), local_at(3, 18), winners=2)
    await add_participants(active, [IVAN, OLGA, MARK])
    await make_contest("Абонемент в бассейн", "Абонемент в бассейн на 3 месяца.", "scheduled",
                       local_at(1, 12), local_at(4, 12), winners=1)
    fin = await make_contest("Сертификаты за летние фото", "Два сертификата по 3 000 ₽ за лучшие летние фото.", "finished",
                             local_at(-12, 12), local_at(-5, 18), winners=2)
    await add_participants(fin, [IVAN, OLGA, MARK])
    await db.save_winners(fin, [{"user_id": OLGA, "username": USERS[OLGA]}, {"user_id": MARK, "username": USERS[MARK]}])
    await db.execute("UPDATE contests SET finished_at = ? WHERE id = ?", (timeutil.to_iso(local_at(-5, 18)), fin))
    canc = await make_contest("Пауэрбанки за квиз", "Пауэрбанк каждому, кто прошёл квиз по безопасности.", "cancelled", local_at(-3, 12), local_at(-1, 12),
                              winners=1)
    await db.execute("UPDATE contests SET cancelled_at = ? WHERE id = ?", (timeutil.to_iso(local_at(-4, 9)), canc))
    rec.mark()
    await press(texts.BTN_MY_CONTESTS, post=first_menu)
    S.append(scene("«Посмотреть мои конкурсы»",
                   "Конкурсы организатора: сначала идущие и запланированные, потом прошедшие (до 10 штук). Каждый — "
                   "отдельной карточкой, текст и кнопка в одной рамке, вместо названия канала — его ID. Запланированный "
                   "можно отменить, идущий — удалить вместе с анонсом. Через неделю после окончания конкурс удаляется "
                   "из базы и из списка.",
                   [me("нажимает «Посмотреть мои конкурсы»")] + bot_items()))

    card = next(p for p in rec.new_posts(DM)
                if "Абонемент в бассейн" in str(((p.get("props") or {}).get("attachments") or [{}])[0].get("text")))
    items = []
    resp = await press(texts.BTN_CONTEST_CANCEL, post=card)
    items += [me("нажимает «❌ Отменить конкурс» в карточке «Абонемент в бассейн»")] + \
        upd_from_response(resp, "карточка изменилась")
    resp = await press(texts.BTN_CANCEL_YES, post={"id": card["id"], "props": resp["update"]["props"]})
    items += [me("нажимает «Да, отменить»")] + upd_from_response(resp, "карточка изменилась")
    items.append(note("«Нет» возвращает карточку (или напоминание) как было. Если анонс уже вышел, ответ будет «" +
                      texts.CANCEL_TOO_LATE + "» — отменить можно только до начала."))
    S.append(scene("Отмена конкурса до начала", "Подтверждение и ответ приходят на месте той же карточки.", items))

    card = next(p for p in rec.new_posts(DM)
                if "Подписка на музыку на год" in str(((p.get("props") or {}).get("attachments") or [{}])[0].get("text")))
    items = []
    resp = await press(texts.BTN_CONTEST_DELETE, post=card)
    items += [me("нажимает «🗑 Удалить розыгрыш» в карточке «Подписка на музыку на год»")] + \
        upd_from_response(resp, "карточка изменилась")
    resp = await press(texts.BTN_DELETE_YES, post={"id": card["id"], "props": resp["update"]["props"]})
    items += [me("нажимает «Да, удалить»")] + upd_from_response(resp, "карточка изменилась")
    items.append(note("Анонс исчезает из канала, итоги не подводятся, в «Моих конкурсах» розыгрыш помечен «🗑 удалён». "
                      "«Нет» возвращает карточку как было."))
    S.append(scene("Удаление идущего розыгрыша",
                   "Кнопка есть у розыгрышей, которые уже опубликованы, но итоги ещё не подведены.", items))

    # --- лимит незавершённых конкурсов (для примера — равен текущему числу) ---
    orig_limit = wizard.MAX_OPEN_CONTESTS
    wizard.MAX_OPEN_CONTESTS = await db.count_open_contests(ORG)
    rec.mark()
    try:
        await press(texts.BTN_CREATE, post=first_menu)
    finally:
        wizard.MAX_OPEN_CONTESTS = orig_limit
    S.append(scene("Слишком много незавершённых конкурсов",
                   f"У одного организатора может быть не больше {orig_limit} запланированных и идущих конкурсов "
                   "(MAX_OPEN_CONTESTS). На «Создать конкурс» бот сразу отказывает, анкета не начинается; на "
                   "«Всё верно» лимит проверяется ещё раз. (Здесь лимит уменьшен для примера.)",
                   [me("нажимает «Создать конкурс»")] + bot_items()))
    return S


# ---------------------------------------------------------------------------
# Дальше — по времени: напоминание, анонс, участие, итоги. Часы переводятся вперёд.
# ---------------------------------------------------------------------------

async def contest_id(title):
    return await db.fetchval("SELECT id FROM contests WHERE title = ? ORDER BY id DESC LIMIT 1", (title,))


async def later_scenes():
    C, N = {}, {}
    group("Анонс и участие")
    C["added"] = scene("Бота добавили в канал",
                       "Администратор канала приглашает бота: /invite @giveawaybot.",
                       [note("Бот ничего не пишет в канал. Доступ к каналу он проверяет при создании конкурса и перед "
                             "публикацией анонса.")])

    merch = await contest_id(MERCH)
    group("Уведомления организатору")
    set_clock(START - timedelta(hours=1))
    rec.mark()
    await contests.send_reminder(await db.get_contest(merch), timeutil.now_utc())
    reminder = bot_items()

    # 18.10 14:00 — анонс
    set_clock(START)
    rec.mark()
    await giveaway.publish(merch)
    ann = rec.new_posts(MKT)[0]
    group("Анонс и участие")
    C["announce"] = scene("Анонс розыгрыша",
                          "Ровно во время старта (или сразу после подтверждения в режиме «Опубликовать сразу»). "
                          "Картинка — вложение к посту.", bot_items(MKT))
    group("Уведомления организатору")
    N["published"] = scene("Анонс опубликован", "Сразу после публикации анонса. Ссылка ведёт на пост анонса.",
                           bot_items(DM))

    ctx = ann["props"]["attachments"][0]["actions"][0]["integration"]["context"]

    async def click(user, minutes):
        """Нажатие «Я участвую!»: в канале ничего, ответ — в личку нажавшему."""
        set_clock(START + timedelta(minutes=minutes))
        rec.mark()
        await dispatch.handle_button({"user_id": user, "user_name": USERS[user], "channel_id": MKT,
                                      "post_id": ann["id"], "context": ctx})
        return bot_items(f"dm-{user}") or [note("Бот молчит: ответ уже пришёл в личку минуту назад.")]

    items = [me("нажимает «Я участвую!»", who=USERS[IVAN]), note("В канале ничего не появляется, в личку:")] + \
        await click(IVAN, 3) + [me("тут же нажимает ещё раз", who=USERS[IVAN])] + await click(IVAN, 4)
    giveaway._last_join_reply.clear()  # прошло больше минуты
    items += [me("нажимает ещё раз через пару минут", who=USERS[IVAN])] + await click(IVAN, 7)
    items += [me("нажимает, не состоя в канале (открыл публичный канал по ссылке)", who=USERS[OLEG])] + \
        await click(OLEG, 8)
    group("Анонс и участие")
    C["join"] = scene("Нажатие «Я участвую!»",
                      "В канале ничего не появляется: подтверждение приходит нажавшему в личку обычным сообщением. "
                      "Участвовать можно один раз и только участнику канала. На частые повторные нажатия бот не отвечает, "
                      "чтобы не засыпать личку.", items)
    await click(OLGA, 20)
    await click(MARK, 70)
    rec.mark()
    await giveaway.refresh_counters()
    C["counter"] = scene("Счётчик участников",
                         "Бот перерисовывает анонс каждые несколько секунд, если число участников изменилось.",
                         [note("Нажали ещё двое — всего 3 участника."),
                          upd_from_patch(rec.new_patches(ann["id"])[-1], "анонс обновился")])

    # 19.10 — напоминание и попытка публикации без доступа к каналу
    group("Уведомления организатору")
    lost = await make_contest("кофемашины", "Кофемашина для отдела продаж.", "scheduled", local_at(3, 12),
                              local_at(5, 18), winners=1, channel=NOBOT, reminder_due=1)
    set_clock(local_at(3, 11))
    rec.mark()
    await contests.send_reminder(await db.get_contest(lost), timeutil.now_utc())
    reminder += [note("Если бота к этому моменту убрали из канала, в напоминание добавляется предупреждение:")] + \
        bot_items()
    N["reminder"] = scene("Напоминание за час до старта",
                          "Приходит, если при создании до старта было больше часа. В нём же можно отменить конкурс.",
                          reminder)
    set_clock(local_at(3, 12))
    rec.mark()
    await giveaway.publish(lost)
    blocked = bot_items()

    # 19.10 18:00 — итоги «Розыгрыша наушников» (опубликован сразу, в сценарии ЛС)
    slogan = await contest_id(HEADPHONES)
    await add_participants(slogan, [IVAN, OLGA])
    set_clock(local_at(3, 18))
    rec.mark()
    await giveaway.finish(slogan)
    one_items = bot_items(MKT)

    # 21.10 18:00 — доступ так и не появился
    set_clock(local_at(5, 18))
    rec.mark()
    await giveaway.publish(lost)
    N["blocked"] = scene("Нет доступа к каналу и «конкурс не состоялся»",
                         "Время старта пришло, а бота убрали из канала. Бот ждёт доступа до окончания и проверяет каждые "
                         "10 секунд; вернули — публикует сразу. Не дождался — конкурс не состоялся.",
                         blocked + [note("Доступ так и не появился до окончания:")] + bot_items())

    # 23.10 18:00 — итоги «Розыгрыша мерча»
    set_clock(END)
    rec.mark()
    await giveaway.finish(merch)
    group("Итоги")
    C["results"] = scene("Итоги розыгрыша",
                         "В момент окончания: приём закрывается, бот случайно выбирает победителей (криптостойкий "
                         "генератор) и публикует итоги ответом на анонс — в общей ленте канала, не в треде. "
                         "До 10 победителей упомянуты в посте — каждому "
                         "придёт уведомление.",
                         bot_items(MKT) + [upd_from_patch(rec.new_patches(ann["id"])[-1],
                                                          "анонс изменился: кнопки больше нет")])
    group("Уведомления организатору")
    N["results"] = scene("Итоги — организатору",
                         "После публикации итогов. В приложенном CSV — все победители: место, ник, id, время участия.",
                         bot_items(DM))

    set_clock(END + timedelta(minutes=1))
    giveaway._last_join_reply.clear()
    rec.mark()
    await dispatch.handle_button({"user_id": OLGA, "user_name": USERS[OLGA], "channel_id": MKT,
                                  "post_id": ann["id"], "context": ctx})
    group("Итоги")
    C["late"] = scene("Нажатие после окончания", "Кнопки на анонсе уже нет, но у человека могла остаться старая версия.",
                      [me("успевает нажать «Я участвую!» в старой версии анонса", who=USERS[OLGA]),
                       note("Ответ — в личку:")] + bot_items(f"dm-{OLGA}"))

    empty = await make_contest("Набор посуды за рецепт", "Набор посуды за лучший рецепт.", "scheduled", local_at(5, 10),
                               END, winners=3)
    set_clock(local_at(5, 10))
    await giveaway.publish(empty)
    set_clock(END)
    rec.mark()
    await giveaway.finish(empty)
    C["one"] = scene("Итоги: один победитель и «никто не участвовал»",
                     "Розыгрыш наушников (1 победитель) и розыгрыш без участников.",
                     one_items + [note("А если участников не было:")] + bot_items(MKT))

    many = await make_contest("Новогодние подарки", "25 новогодних подарочных наборов.", "scheduled", local_at(5, 10),
                              END, winners=25)
    set_clock(local_at(5, 10))
    await giveaway.publish(many)
    users = [f"e{i:04d}k7q2m9wd4pb1zr8nc5ty"[:26].ljust(26, "x") for i in range(3234)]
    for i, u in enumerate(users):
        USERS[u] = f"employee{i + 1:04d}"
    set_clock(local_at(6, 9))
    async with db.transaction() as conn:
        await conn.executemany("INSERT INTO participants VALUES (?, ?, ?, ?)",
                               [(many, u, USERS[u], timeutil.now_iso()) for u in users])
    set_clock(END)
    rec.mark()
    await giveaway.finish(many)
    C["many"] = scene("Больше 10 победителей",
                      f"Если победителей больше {WINNERS_PREVIEW_LIMIT}, бот не перечисляет и не упоминает их в посте, "
                      "а прикладывает к нему файл со списком (место и ник; открывается в Excel). Уведомлений победители "
                      "в этом случае не получают — только те, кого упомянули.",
                      bot_items(MKT) + [note("Если файл загрузить не удалось, пост всё равно выйдет: «"
                                             + texts.RESULTS_FILE_FAILED.format(count="3\u00a0234", k="25")
                                             + "» — а организатор получит предупреждение и полный список в ЛС.")])

    gone = await make_contest("Рюкзак для стажёров", "Рюкзак с логотипом для стажёров.", "active", local_at(5, 10), END,
                              winners=1)
    set_clock(local_at(6, 12) + timedelta(minutes=17))
    await add_participants(gone, [IVAN])
    set_clock(END)
    BOT_REMOVED.add(MKT)
    rec.mark()
    try:
        await giveaway.finish(gone)
    finally:
        BOT_REMOVED.discard(MKT)
    group("Уведомления организатору")
    N["not_posted"] = scene("Итоги не удалось опубликовать",
                            "Бота убрали из канала до окончания. Розыгрыш всё равно проводится, а итоги с CSV приходят "
                            "организатору — он может объявить их сам.", bot_items(DM))

    deleted = await make_contest("Термокружки", "Термокружки для новичков.", "scheduled", local_at(5, 10), END,
                                 winners=1)
    set_clock(local_at(5, 10))
    await giveaway.publish(deleted)
    await add_participants(deleted, [IVAN])
    Posts().delete_post((await db.get_contest(deleted))["announce_post_id"])  # анонс удалили руками
    set_clock(END)
    rec.mark()
    await giveaway.finish(deleted)
    N["gone"] = scene("Анонс удалили из канала вручную",
                      "Кто-то удалил пост анонса в канале не через бота. В момент окончания бот проверяет, на месте ли "
                      "анонс: если нет — итоги не подводит и в канал ничего не пишет, а организатору присылает одну строку.",
                      [note("В канале — тишина. В личку организатору:")] + bot_items(DM))

    channel = [C[k] for k in ("added", "announce", "join", "counter", "results", "late", "one", "many")]
    notify = [N[k] for k in ("reminder", "published", "blocked", "results", "not_posted", "gone")]
    return channel, notify


async def main():
    await db.connect()
    wizard.register_actions()
    giveaway.register_actions()
    contests.register_actions()
    try:
        dm = await dm_scenes()
        channel, notify = await later_scenes()
    finally:
        await db.close()
    import config
    data = {"dm": dm + notify, "channel": channel,
            "status": {k: list(v) for k, v in texts.STATUS_LABELS.items()},
            "rules": [
                ["Канал (шаг 1)", "бот добавлен в канал, создатель — его администратор; публичный или приватный, не архив"],
                ["Название", f"заголовок анонса как есть — регистр и знаки препинания сохраняются; до "
                             f"{config.TITLE_MAX_LEN} символов"],
                ["Описание", f"главный текст анонса в свободной форме, до {config.PRIZE_MAX_LEN} символов"],
                ["Старт", f"в будущем, не дальше чем через {config.MAX_START_AHEAD_DAYS} дней, или «Опубликовать сразу»"],
                ["Приём заявок", f"от {config.MIN_DURATION_MIN} минут до {config.MAX_DURATION_DAYS} дней"],
                ["Победителей", f"от 1 до {render.fmt_int(config.MAX_WINNERS)}; если участников меньше — побеждают все"],
                ["Картинка", "JPG, PNG или WEBP любого размера, необязательна; бот ужимает до 1920×1080 и 3 МБ"],
                ["Время", "вводится и показывается по Москве"],
                ["Анкета", f"одна на человека, без активности удаляется через {config.DRAFT_TTL_HOURS} ч"],
                ["Напоминание", f"за {config.REMINDER_BEFORE_MIN} мин до старта, если при создании до старта было больше"],
                ["Отмена", "только до публикации анонса"],
                ["Лимит", f"не больше {config.MAX_OPEN_CONTESTS} незавершённых конкурсов у одного организатора"],
                ["Участие", "один раз, только участникам канала, до момента окончания"],
                ["Счётчик", f"обновляется не чаще раза в {config.COUNTER_REFRESH_SEC} с"],
                ["Итоги", f"ответом на анонс в общей ленте (не в треде); до {config.WINNERS_PREVIEW_LIMIT} победителей — "
                          "упоминаниями в посте, больше — файлом к посту (без упоминаний)"],
            ]}
    tpl = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "scenarios_template.html"), encoding="utf-8").read()
    html = tpl.replace("__DATA__", json.dumps(data, ensure_ascii=False).replace("</", "<\\/")) \
              .replace("__BANNER__", "data:image/jpeg;base64," + base64.b64encode(BANNER).decode()) \
              .replace("__DATE__", timeutil.fmt(NOW).split(" ")[0]) \
              .replace("__NOW__", timeutil.fmt(NOW))
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"готово: {OUT} — ЛС: {len(data['dm'])} сценариев, канал: {len(data['channel'])}")


asyncio.run(main())
