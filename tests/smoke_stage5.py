"""Smoke-тест этапа 5 («Мои конкурсы»). Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stage5.py"""

import asyncio
import os
import sys
import tempfile
from datetime import timedelta

TMP = tempfile.mkdtemp(prefix="giveaway_smoke5_")
os.environ.update({
    "URL": "mm.example.local",
    "BOT_TOKEN": "tok",
    "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087",
    "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"),
    "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

import common  # noqa: E402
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
    """Текст поста: message или, у карточки (анонс, «Мои конкурсы»), текст вложения."""
    atts = (p.get("props") or {}).get("attachments") or []
    return p.get("message") or (atts[0].get("text", "") if atts else "")


def buttons_of(p):
    return [a for att in (p.get("props") or {}).get("attachments") or [] for a in att.get("actions", [])]


def is_card(p):
    """Карточка: message пустой, текст (и кнопки) — в одном вложении."""
    atts = (p.get("props") or {}).get("attachments") or []
    return p.get("message") == "" and len(atts) == 1 and bool(atts[0].get("text"))


BOT = "bot0000000000000000000000x"
ORG = "org0000000000000000000000x"
OTHER_ORG = "zzz0000000000000000000000x"
GOOD = "a" * 26


class FakePosts:
    def __init__(self):
        self.posts, self.order = {}, []
        self.n = 0

    def create_post(self, options):
        self.n += 1
        pid = f"p{self.n}"
        self.posts[pid] = {"id": pid, "user_id": BOT, **{k: (dict(v) if isinstance(v, dict) else v)
                                                         for k, v in options.items()}}
        self.order.append(pid)
        return dict(self.posts[pid])

    def patch_post(self, post_id, options=None):
        if post_id in self.posts:
            self.posts[post_id].update({k: v for k, v in options.items() if k in ("message", "props")})
        return {"id": post_id}

    def get_posts_for_channel(self, channel_id, params=None):
        return {"order": [], "posts": {}}

    def get_post(self, post_id):
        post = self.posts.get(post_id)
        if post is None or post.get("delete_at"):
            raise common.ResourceNotFound("nf")
        return dict(post)

    fail_delete = False

    def delete_post(self, post_id):
        if self.fail_delete:
            raise RuntimeError("Mattermost не дал удалить")
        if post_id not in self.posts or self.posts[post_id].get("delete_at"):
            raise common.ResourceNotFound("nf")
        self.posts[post_id]["delete_at"] = 1
        return {"status": "OK"}

    def in_channel(self, channel_id):
        return [self.posts[p] for p in self.order if self.posts[p]["channel_id"] == channel_id]


class FakeChannels:
    display = None        # display_name канала в Tag (None — без него)
    down = False          # Tag не отвечает

    def get_channel(self, channel_id):
        if self.down:
            raise RuntimeError("Tag недоступен")
        ch = {"id": channel_id, "type": "O", "name": "general", "team_id": "t1", "delete_at": 0}
        if self.display is not None:
            ch["display_name"] = self.display
        return ch

    def get_channel_member(self, channel_id, user_id):
        return {"user_id": user_id}

    def create_direct_message_channel(self, ids):
        return {"id": "dm-" + [i for i in ids if i != BOT][0]}


class FakeTeams:
    def get_team(self, team_id):
        return {"id": team_id, "name": "team1"}


class FakeFiles:
    def upload_file(self, channel_id, files):
        return {"file_infos": [{"id": "f1"}]}


class FakeDriver:
    def __init__(self):
        self.posts, self.channels, self.teams, self.files = FakePosts(), FakeChannels(), FakeTeams(), FakeFiles()


fake = FakeDriver()
common.driver = fake
interactive.driver = fake
common.set_bot_id(BOT)

now = timeutil.now_utc
iso = timeutil.to_iso
fmt = timeutil.fmt


async def make(title, status, start_delta, end_delta, creator=ORG, winners_count=3, participants=0,
               winners=(), finished_ago=None):
    t = timeutil.now_iso()
    row = {"creator_id": creator, "creator_username": "org", "title": title, "prize": "Приз",
           "channel_id": GOOD, "channel_name": "general", "team_id": "t1", "start_mode": "scheduled",
           "start_at": iso(now() + start_delta), "end_at": iso(now() + end_delta),
           "winners_count": winners_count, "status": status, "created_at": t, "updated_at": t}
    if finished_ago is not None:
        row["finished_at" if status == "finished" else "cancelled_at" if status == "cancelled" else "updated_at"] = \
            iso(now() - finished_ago)
    cid = await db.create_contest(row, "nobody")
    async with db.transaction() as c:
        await c.executemany("INSERT INTO participants VALUES (?, ?, ?, ?)",
                            [(cid, f"user{cid}_{i}", f"user{cid}_{i}", t) for i in range(participants)])
        await c.executemany("INSERT INTO winners VALUES (?, ?, ?, ?)",
                            [(cid, i + 1, w, w) for i, w in enumerate(winners)])
    return cid


def dm(user):
    return fake.posts.in_channel(f"dm-{user}")


def buttons(post):
    return [a["name"] for att in (post.get("props") or {}).get("attachments") or [] for a in att.get("actions", [])]


def ctx_of(post, name):
    for att in (post.get("props") or {}).get("attachments") or []:
        for a in att.get("actions", []):
            if a["name"] == name:
                return a["integration"]["context"]
    raise AssertionError(name)


async def press(user, post, name):
    return await dispatch.handle_button({"user_id": user, "channel_id": f"dm-{user}", "post_id": post["id"],
                                         "context": ctx_of(post, name)})


async def open_list(user):
    before = len(dm(user))
    await dispatch.handle_button({"user_id": user, "channel_id": f"dm-{user}", "post_id": "w",
                                  "context": dispatch.sign({"action": "menu_list"})})
    return dm(user)[before:]


# ---------------------------------------------------------------------------

async def scenario_empty():
    print("Нет конкурсов")
    posts = await open_list("newbie")
    check("«У вас пока нет конкурсов» + «Создать конкурс»", len(posts) == 1 and body(posts[0]) == texts.MY_EMPTY
          and buttons(posts[0]) == [texts.BTN_CREATE] and ctx_of(posts[0], texts.BTN_CREATE)["action"] == "menu_create")
    # Кнопка из главного меню мастера ведёт сюда же.
    menu_ctx = next(a["integration"]["context"] for a in wizard.menu_actions() if a["name"] == texts.BTN_MY_CONTESTS)
    check("кнопка меню «Посмотреть мои конкурсы» → menu_list", menu_ctx["action"] == "menu_list")


async def scenario_list():
    print("Список, порядок и карточки")
    ids = {}
    ids["act_late"] = await make("Идёт-2", "active", -timedelta(hours=1), timedelta(days=2), participants=7)
    ids["act_early"] = await make("Идёт-1", "active", -timedelta(hours=5), timedelta(days=1), participants=1234)
    ids["sch_late"] = await make("План-2", "scheduled", timedelta(days=3), timedelta(days=4))
    ids["sch_early"] = await make("План-1", "scheduled", timedelta(hours=2), timedelta(days=4))
    ids["fin_old"] = await make("Итоги-старые", "finished", -timedelta(days=9), -timedelta(days=8),
                                participants=5, winners=["w1"], finished_ago=timedelta(days=8))
    ids["fin_new"] = await make("Итоги-новые", "finished", -timedelta(days=3), -timedelta(days=1), winners_count=15,
                                participants=40, winners=[f"win{i:02d}" for i in range(13)],
                                finished_ago=timedelta(days=1))
    ids["cancelled"] = await make("Отменённый", "cancelled", timedelta(days=1), timedelta(days=2),
                                  finished_ago=timedelta(days=2))
    ids["failed"] = await make("Не вышло", "failed", -timedelta(days=5), -timedelta(days=4),
                               finished_ago=timedelta(days=4))
    await make("Чужой", "scheduled", timedelta(days=1), timedelta(days=2), creator=OTHER_ORG)

    posts = await open_list(ORG)
    check("заголовок — «Ваши активные и недавние конкурсы:»", posts[0]["message"] == "Ваши активные и недавние конкурсы:")
    check("8 своих конкурсов: заголовок без «последние»", body(posts[0]) == texts.MY_HEADER_ALL
          and len(posts) == 9, str(len(posts)))
    cards = posts[1:]
    check("каждая карточка — одна рамка (текст во вложении), заголовок — обычным текстом",
          all(is_card(c) for c in cards) and posts[0]["message"] == texts.MY_HEADER_ALL)
    check("в карточке — «ID канала: …»; у идущих «Удалить розыгрыш», у запланированных «Отменить конкурс»",
          all(f"\nКанал: «{link('general')}» (ID: {GOOD})\n" in body(c) for c in cards) and "~" not in " ".join(body(c) for c in cards)
          and [buttons(c) for c in cards] == [[texts.BTN_CONTEST_DELETE]] * 2 + [[texts.BTN_CONTEST_CANCEL]] * 2 + [[]] * 4,
          str([buttons(c) for c in cards]))
    titles = [body(c).split("«", 1)[1].split("» — ", 1)[0] for c in cards]
    check("порядок: идущие и запланированные по старту, затем прошедшие от новых",
          titles == ["Идёт-1", "Идёт-2", "План-1", "План-2", "Итоги-новые", "Отменённый", "Не вышло", "Итоги-старые"],
          str(titles))
    check("чужой конкурс не показан", "Чужой" not in " ".join(body(c) for c in cards))

    c = await db.get_contest(ids["act_early"])
    first = body(cards[0])
    expected = texts.MY_CARD.format(icon="🟢", title="Идёт-1", status="идёт приём заявок", channel=link("general"), channel_id=GOOD,
                                    start=fmt(timeutil.from_iso(c["start_at"])), end=fmt(timeutil.from_iso(c["end_at"])),
                                    winners_count="3", count="1 234")
    check("карточка идущего: значок, статус, канал, даты МСК, счётчики", first == expected, first)
    check("у идущего — «🗑 Удалить розыгрыш» (из карточки)", buttons(cards[0]) == [texts.BTN_CONTEST_DELETE]
          and ctx_of(cards[0], texts.BTN_CONTEST_DELETE)["origin"] == "card")
    check("у запланированных — «Отменить конкурс»", buttons(cards[2]) == [texts.BTN_CONTEST_CANCEL]
          and ctx_of(cards[2], texts.BTN_CONTEST_CANCEL)["origin"] == "card")
    fin = body(cards[4])
    check("завершённый: ✅, первые 10 победителей и «… и ещё 3»",
          fin.startswith("✅ «Итоги-новые» — завершён") and "@win09" in fin and "@win10" not in fin
          and fin.endswith("… и ещё 3"), fin)
    check("завершённый с одним победителем — без «и ещё»", body(cards[7]).endswith("Победители: @w1"))
    check("отменённый и несостоявшийся: значки, без кнопок",
          body(cards[5]).startswith("❌ «Отменённый» — отменён") and body(cards[6]).startswith("⚠️ «Не вышло» — не состоялся")
          and not buttons(cards[5]) and not buttons(cards[6]))

    for i in range(4):
        await make(f"Ещё {i}", "cancelled", timedelta(days=1), timedelta(days=2), finished_ago=timedelta(days=20 + i))
    posts = await open_list(ORG)
    check("12 конкурсов → «последние 10» и 10 карточек", body(posts[0]) == texts.MY_HEADER.format(n=10)
          and len(posts) == 11)
    return ids, cards


async def scenario_cancel(ids, cards):
    print("Отмена из карточки")
    card = cards[2]  # «План-1», scheduled
    r = await press(OTHER_ORG, card, texts.BTN_CONTEST_CANCEL)
    check("чужой → NOT_YOURS", r == {"ephemeral_text": texts.NOT_YOURS} and (await db.get_contest(ids["sch_early"]))["status"] == "scheduled")
    r = await press(ORG, card, texts.BTN_CONTEST_CANCEL)
    upd = r["update"]
    check("подтверждение на месте карточки, в той же рамке", is_card(upd) and body(upd) == texts.CANCEL_CONFIRM.format(title="План-1")
          and [a["name"] for a in upd["props"]["attachments"][0]["actions"]] == [texts.BTN_CANCEL_YES, texts.BTN_CANCEL_NO])
    confirm = {"id": card["id"], "props": upd["props"]}
    r = await press(ORG, confirm, texts.BTN_CANCEL_NO)
    check("«Нет» → снова та же карточка с кнопкой", is_card(r["update"]) and body(r["update"]) == body(card)
          and [a["name"] for a in r["update"]["props"]["attachments"][0]["actions"]] == [texts.BTN_CONTEST_CANCEL])
    r = await press(ORG, confirm, texts.BTN_CANCEL_YES)
    check("«Да, отменить» → «Розыгрыш «План-1» отменён.»", body(r["update"]) == texts.CANCEL_DONE.format(title="План-1")
          and is_card(r["update"]) and not buttons_of(r["update"]))
    c = await db.get_contest(ids["sch_early"])
    check("статус cancelled, время отмены", c["status"] == "cancelled" and c["cancelled_at"])
    await db.execute("UPDATE contests SET start_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), ids["sch_early"]))
    await scheduler.tick()
    check("отменённый из карточки не публикуется", (await db.get_contest(ids["sch_early"]))["announce_post_id"] is None)

    # Карточка «План-2» устарела: конкурс успел начаться.
    stale = cards[3]
    await db.execute("UPDATE contests SET status = 'active' WHERE id = ?", (ids["sch_late"],))
    r = await press(ORG, stale, texts.BTN_CONTEST_CANCEL)
    check("старая карточка, конкурс уже идёт → CANCEL_TOO_LATE", body(r["update"]) == texts.CANCEL_TOO_LATE)
    posts = await open_list(ORG)
    check("в новом списке у него уже кнопка удаления, а не отмены",
          buttons(next(p for p in posts if "«План-2» —" in body(p))) == [texts.BTN_CONTEST_DELETE])


async def scenario_delete(ids):
    print("Удаление идущего розыгрыша из карточки")
    cid = await make("Идёт-удалить", "active", -timedelta(hours=1), timedelta(days=1), participants=5)
    ann = fake.posts.create_post({"channel_id": GOOD, "message": "", "props": {"giveaway_id": str(cid)}})
    await db.execute("UPDATE contests SET announce_post_id = ? WHERE id = ?", (ann["id"], cid))
    card = next(p for p in await open_list(ORG) if "«Идёт-удалить»" in body(p))
    r = await press(OTHER_ORG, card, texts.BTN_CONTEST_DELETE)
    check("чужой → NOT_YOURS", r == {"ephemeral_text": texts.NOT_YOURS} and (await db.get_contest(cid))["status"] == "active")
    r = await press(ORG, card, texts.BTN_CONTEST_DELETE)
    upd = r["update"]
    check("подтверждение удаления — в той же рамке, «Да, удалить» / «Нет»",
          is_card(upd) and body(upd) == texts.DELETE_CONFIRM.format(title="Идёт-удалить", channel=link("general"))
          and buttons_of(upd) and [a["name"] for a in buttons_of(upd)] == [texts.BTN_DELETE_YES, texts.BTN_CANCEL_NO])
    confirm = {"id": card["id"], "props": upd["props"]}
    r = await press(ORG, confirm, texts.BTN_CANCEL_NO)
    check("«Нет» → карточка с кнопкой удаления, розыгрыш идёт", is_card(r["update"]) and body(r["update"]) == body(card)
          and buttons(r["update"]) == [texts.BTN_CONTEST_DELETE] and (await db.get_contest(cid))["status"] == "active")
    r = await press(ORG, confirm, texts.BTN_DELETE_YES)
    c = await db.get_contest(cid)
    check("«Да, удалить» → DELETE_DONE рамкой без кнопок", is_card(r["update"]) and not buttons_of(r["update"])
          and body(r["update"]) == texts.DELETE_DONE.format(title="Идёт-удалить", channel=link("general")), str(r))
    check("розыгрыш снят: cancelled / deleted, анонс удалён из канала, его id забыт", c["status"] == "cancelled"
          and c["fail_reason"] == "deleted" and fake.posts.posts[ann["id"]].get("delete_at")
          and c["announce_post_id"] is None)
    r = await dispatch.handle_button({"user_id": "late_clicker", "user_name": "late", "channel_id": GOOD,
                                      "context": dispatch.sign({"action": "join", "contest_id": str(cid)})})
    check("«Я участвую!» на удалённом розыгрыше → в личку «Этот розыгрыш уже недоступен.»",
          r == {} and dm("late_clicker")[-1]["message"] == texts.JOIN_GONE, str(r))
    await db.execute("UPDATE contests SET end_at = ? WHERE id = ?", (iso(now() - timedelta(seconds=1)), cid))
    n_posts = len(fake.posts.order)
    await scheduler.tick()
    check("после окончания срока — никаких итогов", len(fake.posts.order) == n_posts and await db.list_winners(cid) == [])
    r = await press(ORG, confirm, texts.BTN_DELETE_YES)
    check("повторное «Да, удалить» → «статус … — удалён»",
          body(r["update"]) == texts.DELETE_TOO_LATE.format(title="Идёт-удалить", status="удалён")
          and body(r["update"]) == "Удалить нельзя: статус розыгрыша «Идёт-удалить» — удалён.", body(r["update"]))
    card2 = next(p for p in await open_list(ORG) if "«Идёт-удалить»" in body(p))
    check("в списке: «🗑 … — удалён», без кнопок", body(card2).startswith("🗑 «Идёт-удалить» — удалён") and not buttons(card2))

    cid = await make("Не удаляется", "active", -timedelta(hours=1), timedelta(days=1))
    ann = fake.posts.create_post({"channel_id": GOOD, "message": "", "props": {"giveaway_id": str(cid)}})
    await db.execute("UPDATE contests SET announce_post_id = ? WHERE id = ?", (ann["id"], cid))
    card = next(p for p in await open_list(ORG) if "«Не удаляется»" in body(p))
    r = await press(ORG, card, texts.BTN_CONTEST_DELETE)
    fake.posts.fail_delete = True
    try:
        r = await press(ORG, {"id": card["id"], "props": r["update"]["props"]}, texts.BTN_DELETE_YES)
    finally:
        fake.posts.fail_delete = False
    c = await db.get_contest(cid)
    check("пост удалить не дали → розыгрыш всё равно снят, просьба удалить анонс вручную, id анонса помним",
          body(r["update"]) == texts.DELETE_POST_FAILED.format(title="Не удаляется", channel=link("general"))
          and c["status"] == "cancelled" and c["announce_post_id"] == ann["id"])
    fake.posts.fail_delete = True
    await giveaway.retry_deleted_announcements()
    check("уборка: удалить всё ещё нельзя → id остаётся, без исключений",
          (await db.get_contest(cid))["announce_post_id"] == ann["id"] and not fake.posts.posts[ann["id"]].get("delete_at"))
    fake.posts.fail_delete = False
    await giveaway.retry_deleted_announcements()
    check("уборка: права появились (или бот перезапустился посередине) → анонс удалён, id забыт",
          (await db.get_contest(cid))["announce_post_id"] is None and fake.posts.posts[ann["id"]].get("delete_at"))

    cid = await make("Уже закончился", "active", -timedelta(hours=1), timedelta(days=1))
    card = next(p for p in await open_list(ORG) if "«Уже закончился»" in body(p))
    await db.execute("UPDATE contests SET status = 'finished' WHERE id = ?", (cid,))
    r = await press(ORG, card, texts.BTN_CONTEST_DELETE)
    check("карточка устарела (итоги подведены) → «статус … — завершён»",
          body(r["update"]) == texts.DELETE_TOO_LATE.format(title="Уже закончился", status="завершён"))
    cid = await make("Подводится", "active", -timedelta(hours=1), timedelta(days=1))
    card = next(p for p in await open_list(ORG) if "«Подводится»" in body(p))
    await db.execute("UPDATE contests SET status = 'drawing' WHERE id = ?", (cid,))
    r = await press(ORG, card, texts.BTN_CONTEST_DELETE)
    check("в момент подведения итогов → «Удалить нельзя: статус розыгрыша «…» — подводятся итоги.»",
          body(r["update"]) == "Удалить нельзя: статус розыгрыша «Подводится» — подводятся итоги.", body(r["update"]))
    await db.execute("UPDATE contests SET status = 'finished' WHERE id = ?", (cid,))


async def scenario_purge():
    print("Уборка: через неделю после окончания конкурс удаляется из БД")
    import config
    me_ = "purgeorg".ljust(26, "p")
    old_fin = await make("Старый завершённый", "finished", -timedelta(days=10), -timedelta(days=8), participants=3,
                         winners=["w1"], finished_ago=timedelta(days=8), creator=me_)
    old_del = await make("Старый удалённый", "cancelled", -timedelta(days=10), -timedelta(days=8), participants=2,
                         finished_ago=timedelta(days=7, minutes=5), creator=me_)
    old_fail = await make("Старый не вышедший", "failed", -timedelta(days=12), -timedelta(days=9),
                          finished_ago=timedelta(days=9), creator=me_)
    fresh = await make("Свежий завершённый", "finished", -timedelta(days=5), -timedelta(days=6), participants=1,
                       winners=["w2"], finished_ago=timedelta(days=6, hours=23), creator=me_)
    long_active = await make("Долгий идущий", "active", -timedelta(days=30), timedelta(days=1), participants=4, creator=me_)
    planned = await make("Далёкий план", "scheduled", timedelta(days=6), timedelta(days=7), creator=me_)
    img = os.path.join(config.IMAGES_DIR, f"{old_del}.jpg")
    os.makedirs(config.IMAGES_DIR, exist_ok=True)
    with open(img, "wb") as f:
        f.write(b"jpg")
    await db.execute("UPDATE contests SET image_path = ? WHERE id = ?", (f"{old_del}.jpg", old_del))
    card = next(p for p in await open_list(me_) if "«Старый удалённый»" in body(p))
    kept_img = os.path.join(config.IMAGES_DIR, f"{fresh}.jpg")
    with open(kept_img, "wb") as f:
        f.write(b"jpg")
    await db.execute("UPDATE contests SET image_path = ? WHERE id = ?", (f"{fresh}.jpg", fresh))
    orphan_old = os.path.join(config.IMAGES_DIR, "999990.jpg")
    orphan_new = os.path.join(config.IMAGES_DIR, "999991.png")
    for path in (orphan_old, orphan_new):
        with open(path, "wb") as f:
            f.write(b"x")
    import time as _t
    os.utime(orphan_old, (_t.time() - 7200, _t.time() - 7200))

    await giveaway.purge_old_contests()
    gone = [await db.get_contest(i) for i in (old_fin, old_del, old_fail)]
    kept = [await db.get_contest(i) for i in (fresh, long_active, planned)]
    check("закончившиеся больше 7 дней назад — удалены (завершённый, удалённый, не вышедший)", gone == [None] * 3)
    check("свежий, идущий и запланированный — на месте", all(kept))
    leftovers = await db.fetchval("SELECT COUNT(*) FROM participants WHERE contest_id IN (?, ?, ?)",
                                  (old_fin, old_del, old_fail)) + \
        await db.fetchval("SELECT COUNT(*) FROM winners WHERE contest_id IN (?, ?, ?)", (old_fin, old_del, old_fail))
    check("участники и победители удалённых — тоже удалены", leftovers == 0, str(leftovers))
    check("у живых участники на месте", await db.count_participants(long_active) == 4
          and len(await db.list_winners(fresh)) == 1)
    check("картинка удалённого конкурса убрана с диска", not os.path.exists(img))
    check("картинка живого конкурса на месте", os.path.exists(kept_img))
    check("брошенная картинка без конкурса (старше часа) убрана, свежая — нет",
          not os.path.exists(orphan_old) and os.path.exists(orphan_new))
    titles = " ".join(body(p) for p in await open_list(me_))
    check("в «Моих конкурсах» удалённых больше нет", "Старый" not in titles and "«Свежий завершённый»" in titles)
    r = await dispatch.handle_button({"user_id": me_, "channel_id": f"dm-{me_}", "post_id": card["id"],
                                      "context": dispatch.sign({"action": "contest_cancel", "contest_id": str(old_del),
                                                                "origin": "card"})})
    check("кнопка из старой карточки → «действие устарело»", r == interactive.update_response(texts.STALE_ACTION), str(r))
    await giveaway.purge_old_contests()
    check("повторная уборка ничего не трогает", all([await db.get_contest(i) for i in (fresh, long_active, planned)]))


async def scenario_channel_names():
    print("Название канала: нормальное, по ID, ссылкой с командой, без ~ссылки")
    me_ = "chnameorg".ljust(26, "c")
    cid = await make("Название канала", "scheduled", timedelta(days=1), timedelta(days=2), creator=me_)
    await db.execute("UPDATE contests SET channel_display_name = 'Новости' WHERE id = ?", (cid,))
    giveaway._channel_names.clear()
    fake.channels.display = "Новости"
    card = (await open_list(me_))[1]
    check("в карточке — «Канал: «Новости» (ID: …)»", f"Канал: «{link('Новости')}» (ID: {GOOD})" in body(card), body(card))
    fake.channels.display = "Новости и объявления"
    card = (await open_list(me_))[1]
    check("канал переименовали — минуту показываем прежнее (кэш)", f"«{link('Новости')}»" in body(card), body(card))
    giveaway._channel_names.clear()
    card = (await open_list(me_))[1]
    check("…а потом новое: название берётся у Tag по ID", f"«{link('Новости и объявления')}»" in body(card), body(card))
    giveaway._channel_names.clear()
    fake.channels.down = True
    try:
        card = (await open_list(me_))[1]
    finally:
        fake.channels.down = False
    check("Tag не отвечает → сохранённое при создании название", f"«{link('Новости')}»" in body(card), body(card))
    giveaway._channel_names.clear()
    fake.channels.display = "~off-topic *важное* @all"
    card = (await open_list(me_))[1]
    check("~, @ и разметка в названии не превращаются в ссылку, упоминание и жирный",
          "«" + link("~\u200boff-topic \\*важное\\* @\u200ball") + "»" in body(card), body(card))
    fake.channels.display = "Склад [Юг]"
    giveaway._channel_names.clear()
    card = (await open_list(me_))[1]
    check("скобки в названии экранированы — ссылка не ломается", "«" + link("Склад \\[Юг\\]") + "»" in body(card), body(card))
    fake.channels.display = "Новости"
    giveaway._channel_names.clear()
    giveaway._team_names.clear()
    teams, fake.teams = fake.teams, None
    try:
        card = (await open_list(me_))[1]
    finally:
        fake.teams = teams
    check("команду узнать не удалось → обычный текст, не сломанная ссылка", "«Новости»" in body(card) and "](" not in body(card),
          body(card))
    fake.channels.display = None
    giveaway._channel_names.clear()
    await db.execute("UPDATE contests SET status = 'cancelled' WHERE id = ?", (cid,))


async def amain():
    await db.connect()
    wizard.register_actions()
    giveaway.register_actions()
    contests.register_actions()
    try:
        await scenario_empty()
        ids, cards = await scenario_list()
        await scenario_cancel(ids, cards)
        await scenario_delete(ids)
        await scenario_purge()
        await scenario_channel_names()
    except Exception as e:  # noqa: BLE001
        global failed
        failed += 1
        import traceback
        traceback.print_exc()
        print(f"  ✗ сценарий упал: {e!r}")
    await db.close()


if __name__ == "__main__":
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
