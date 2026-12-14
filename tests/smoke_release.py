"""Smoke-тест исправлений предвыкатной проверки mattermost-giveaway-bot.
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_release.py"""

import asyncio
import os
import sys
import tempfile
import time
from datetime import timedelta
from io import BytesIO

TMP = tempfile.mkdtemp(prefix="giveaway_release_")
os.environ.update({
    "URL": "mm.example.local", "BOT_TOKEN": "tok", "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087", "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"), "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

from PIL import Image  # noqa: E402

import common  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402
import dispatch  # noqa: E402
import interactive  # noqa: E402
import main  # noqa: E402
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
GOOD = "a" * 26


class FakePosts:
    def __init__(self):
        self.posts, self.order = {}, []
        self.n = 0
        self.fail_next = 0

    def create_post(self, options):
        if self.fail_next:
            self.fail_next -= 1
            raise RuntimeError("MM временно недоступен")
        self.n += 1
        pid = f"p{self.n}"
        self.posts[pid] = {"id": pid, **{k: (dict(v) if isinstance(v, dict) else v) for k, v in options.items()}}
        self.order.append(pid)
        return dict(self.posts[pid])

    def patch_post(self, post_id, options=None):
        if post_id in self.posts:
            self.posts[post_id].update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def in_channel(self, ch):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == ch]


class FakeChannels:
    def get_channel(self, cid):
        return {"id": cid, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0}

    def get_channel_member(self, cid, uid):
        return {"user_id": uid, "roles": "channel_user channel_admin"}


class FakeFiles:
    def __init__(self):
        self.files = {}
        self.fail_upload = False

    def get_file_metadata(self, fid):
        return self.files[fid][0]

    def get_file(self, fid):
        class R:
            content = self.files[fid][1]
        return R()

    def upload_file(self, channel_id, files):
        if self.fail_upload:
            raise RuntimeError("upload failed")
        return {"file_infos": [{"id": "up"}]}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.files = FakePosts(), FakeChannels(), FakeFiles()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)


def jpeg(color) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (60, 40), color).save(buf, "JPEG")
    return buf.getvalue()


fake.files.files["img1"] = ({"extension": "jpg", "mime_type": "image/jpeg", "size": 900}, jpeg((200, 0, 0)))
fake.files.files["img2"] = ({"extension": "jpg", "mime_type": "image/jpeg", "size": 900}, jpeg((0, 200, 0)))


class U:
    def __init__(self, uid):
        self.id, self.ch = uid, f"dm-{uid}"

    async def dm(self, text, files=None):
        await wizard.handle_dm({"message": text, "file_ids": files or []}, self.id, self.id, text, self.ch)

    def posts(self):
        return fake.posts.in_channel(self.ch)

    def last(self):
        return self.posts()[-1]

    def find(self, name):
        for p in reversed(self.posts()):
            for att in (p.get("props") or {}).get("attachments") or []:
                for a in att.get("actions", []):
                    if a["name"] == name:
                        return p["id"], a["integration"]["context"]
        raise AssertionError(name)

    async def click_ctx(self, pid, ctx):
        return await dispatch.handle_button({"user_id": self.id, "user_name": self.id, "channel_id": self.ch,
                                             "post_id": pid, "context": ctx})

    async def press(self, name):
        return await self.click_ctx(*self.find(name))

    async def draft(self):
        return await db.get_draft(self.id)


def img_exists(rel):
    return rel is not None and os.path.exists(os.path.join(config.IMAGES_DIR, rel))


async def to_preview(u, image="img1"):
    await u.dm("привет")
    await u.press(texts.BTN_CREATE)
    await u.dm(GOOD)
    await u.dm("Конкурс")
    await u.dm("Приз")
    s = timeutil.now_utc() + timedelta(days=1)
    await u.dm(timeutil.fmt(s))
    await u.dm(timeutil.fmt(s + timedelta(days=1)))
    await u.dm("2")
    if image:
        await u.dm("", files=[image])
    else:
        await u.press(texts.BTN_SKIP_IMAGE)


async def test_image_replace():
    print("Замена картинки: при сбое доставки старая не теряется")
    u = U("u1")
    await to_preview(u, "img1")
    old = (await u.draft())["data"]["image_path"]
    await u.press(texts.BTN_EDIT)
    await u.press(texts.BTN_EDIT_FIELDS["image"])
    fake.posts.fail_next = 1           # упадёт отправка нового предпросмотра
    await u.dm("", files=["img2"])
    d = await u.draft()
    check("вопрос не дошёл → в анкете прежняя картинка, файл на месте",
          d["data"]["image_path"] == old and img_exists(old) and d["step"] == "image")
    check("пользователю — «попробуйте ещё раз»", u.last()["message"] == texts.GENERIC_ERROR)
    await u.dm("", files=["img2"])
    d = await u.draft()
    new = d["data"]["image_path"]
    check("повтор → новая картинка под новым именем, старая удалена",
          new != old and img_exists(new) and not img_exists(old) and d["step"] == "preview")
    with Image.open(os.path.join(config.IMAGES_DIR, new)) as im:
        check("в анкете именно новая (зелёная) картинка", im.getpixel((5, 5))[1] > 150)

    await u.press(texts.BTN_EDIT)
    await u.press(texts.BTN_EDIT_FIELDS["image"])
    fake.posts.fail_next = 1
    await u.press(texts.BTN_NO_IMAGE)
    d = await u.draft()
    check("«Без картинки», вопрос не дошёл → картинка в анкете и на диске",
          d["data"]["image_path"] == new and img_exists(new))
    await u.press(texts.BTN_NO_IMAGE)
    d = await u.draft()
    check("повтор → без картинки, файл удалён", d["data"]["image_path"] is None and not img_exists(new))

    orphans = [n for n in os.listdir(config.DRAFT_IMAGES_DIR)]
    for n in orphans:
        p = os.path.join(config.DRAFT_IMAGES_DIR, n)
        os.utime(p, (time.time() - 7200, time.time() - 7200))
    await wizard.cleanup_expired_drafts()
    check("брошенные после сбоя файлы убирает уборка", os.listdir(config.DRAFT_IMAGES_DIR) == [], str(os.listdir(config.DRAFT_IMAGES_DIR)))


async def test_double_clicks():
    print("Двойной клик «Всё верно» / «Отменить» — без лишних сообщений")
    u = U("u2")
    await to_preview(u, None)
    pid, ctx = u.find(texts.BTN_CONFIRM)
    await asyncio.gather(u.click_ctx(pid, ctx), u.click_ctx(pid, ctx))
    msgs = [p["message"] for p in u.posts()]
    check("«Всё верно» ×2 → один конкурс, без «устарело»",
          await db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id='u2'") == 1
          and texts.STALE_ACTION not in msgs and msgs[-1].startswith("✅ Конкурс создан!"))

    u3 = U("u3")
    await to_preview(u3, None)
    pid, ctx = u3.find(texts.BTN_CANCEL)
    await asyncio.gather(u3.click_ctx(pid, ctx), u3.click_ctx(pid, ctx))
    msgs = [p["message"] for p in u3.posts()]
    check("«Отменить» ×2 → одно «Создание отменено», без «устарело»",
          msgs.count(texts.CREATE_CANCELLED) == 1 and texts.STALE_ACTION not in msgs)
    wizard._last_click.pop("u3", None)
    await u3.click_ctx(pid, ctx)
    check("а через время та же старая кнопка → «устарело» + меню",
          u3.last()["message"] == texts.STALE_ACTION)


async def test_preview_image_note():
    print("Предпросмотр: картинку не удалось показать")
    u = U("u4")
    fake.files.fail_upload = True
    try:
        await to_preview(u, "img1")
    finally:
        fake.files.fail_upload = False
    p = u.last()
    check("пометка вместо картинки, кнопки на месте",
          texts.PREVIEW_IMAGE_UNAVAILABLE in p["message"] and not p.get("file_ids")
          and (p.get("props") or {}).get("attachments"))
    check("картинка в анкете сохранена — попадёт в анонс", img_exists((await u.draft())["data"]["image_path"]))


async def test_drain():
    print("Остановка: начатые задачи доводятся до конца, зависшие — отменяются")
    done = []

    async def quick():
        await asyncio.sleep(0.2)
        done.append("quick")

    async def stuck():
        await asyncio.sleep(60)
        done.append("stuck")

    t1, t2 = asyncio.create_task(quick()), asyncio.create_task(stuck())
    t0 = time.monotonic()
    await main._drain({t1, t2}, 0.6)
    dt = time.monotonic() - t0
    check("быстрая задача завершилась", done == ["quick"], str(done))
    check(f"зависшая отменена по таймауту ({dt:.2f} с)", t2.cancelled() and dt < 1.5)
    await main._drain(set(), 1)
    check("пустой набор — без ожидания", True)


async def amain():
    await db.connect()
    wizard.register_actions()
    try:
        for t in (test_image_replace, test_double_clicks, test_preview_image_note, test_drain):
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


if __name__ == "__main__":
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
