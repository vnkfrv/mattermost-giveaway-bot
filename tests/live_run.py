"""Живая проверка бота розыгрышей на одноразовом Mattermost (поднимает tests/live_stand.sh up).
Бот запускается процессом из копии папки на стенде; люди — настоящие пользователи сервера,
нажатия кнопок идут через Mattermost (POST /posts/{id}/actions/{id}), как из браузера.
Запуск: LIVE_DIR=<папка стенда> .venv/bin/python tests/live_run.py"""

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from io import BytesIO

import requests
from PIL import Image

DIR = os.environ["LIVE_DIR"]
CFG = json.load(open(os.path.join(DIR, "live.json")))
API = CFG["url"] + "/api/v4"
BOT_DIR = os.path.join(DIR, "bot")
DB = os.path.join(BOT_DIR, "data", "giveaway.db")
LOG = os.path.join(DIR, "bot.log")
HEALTH = f"http://localhost:{CFG['bot_port']}/health"
sys.path.insert(0, BOT_DIR)

import texts  # noqa: E402  (тексты бота со стенда)

MSK = timezone(timedelta(hours=3))
passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}  {str(detail)[:300]}")


class User:
    def __init__(self, username):
        r = requests.post(API + "/users/login", json={"login_id": username, "password": CFG["password"]})
        r.raise_for_status()
        self.s = requests.Session()
        self.s.headers["Authorization"] = "Bearer " + r.headers["Token"]
        self.id, self.name = r.json()["id"], username

    def get(self, path, **params):
        r = self.s.get(API + path, params=params)
        r.raise_for_status()
        return r.json()

    def post(self, path, body=None):
        r = self.s.post(API + path, json=body)
        r.raise_for_status()
        return r.json() if r.content else {}

    def say(self, channel_id, message, file_ids=None):
        body = {"channel_id": channel_id, "message": message}
        if file_ids:
            body["file_ids"] = file_ids
        return self.post("/posts", body)

    def upload(self, channel_id, name, data, mime):
        r = self.s.post(API + "/files", params={"channel_id": channel_id}, files={"files": (name, data, mime)})
        r.raise_for_status()
        return r.json()["file_infos"][0]["id"]


def text_of(post) -> str:
    atts = (post.get("props") or {}).get("attachments") or []
    return (post.get("message") or "") + "\n" + "\n".join(a.get("text") or "" for a in atts if isinstance(a, dict))


def actions(post) -> list:
    atts = (post.get("props") or {}).get("attachments") or []
    return [a for att in atts if isinstance(att, dict) for a in (att.get("actions") or [])]


def bot_posts(user, channel_id, since):
    resp = user.get(f"/channels/{channel_id}/posts", since=since)
    posts = [p for p in resp["posts"].values() if p["user_id"] == BOT_ID and not p.get("delete_at")]
    return sorted(posts, key=lambda p: p["create_at"])


def recent(user, channel_id, n=100):
    """Последние посты канала, от старых к новым."""
    resp = user.get(f"/channels/{channel_id}/posts", per_page=n)
    return [resp["posts"][i] for i in reversed(resp["order"])]


def snapshot(user, channel_id) -> set:
    """id постов канала «до действия». Новые ответы бота ищем по id, а не по времени: время
    постов ставит сервер в Docker, и его часы расходятся с часами Mac на десятки мс."""
    return {p["id"] for p in recent(user, channel_id)}


def wait_post(user, channel_id, before: set, pred, timeout=30):
    """Первый новый (не из before) пост бота, для которого pred истинно."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for p in recent(user, channel_id):
            if p["id"] not in before and p["user_id"] == BOT_ID and not p.get("delete_at") and pred(p):
                return p
        time.sleep(0.3)
    raise AssertionError(f"не дождался сообщения бота в {channel_id}")


def click(user, post, label):
    for a in actions(post):
        if a.get("name") == label:
            r = user.s.post(f"{API}/posts/{post['id']}/actions/{a['id']}", json={})
            return r.status_code, (r.json() if r.content else {})
    raise AssertionError(f"нет кнопки «{label}» в {post['id']}: {[a.get('name') for a in actions(post)]}")


def all_channel_posts(user, channel_id):
    out, page = [], 0
    while True:
        resp = user.get(f"/channels/{channel_id}/posts", page=page, per_page=200)
        if not resp["order"]:
            return out
        out += [resp["posts"][i] for i in resp["order"]]
        page += 1


def marked(user, channel_id, key, cid):
    return [p for p in all_channel_posts(user, channel_id)
            if p["user_id"] == BOT_ID and str((p.get("props") or {}).get(key)) == str(cid)]


def db(sql, params=()):
    con = sqlite3.connect(DB, timeout=10)
    try:
        rows = con.execute(sql, params).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")


# ---------------------------------------------------------------------------
# Процесс бота
# ---------------------------------------------------------------------------

_proc = None


def _env(**over):
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", ""), "LANG": "C.UTF-8"}
    env.update(over)
    return env


def start_bot():
    global _proc
    _proc = subprocess.Popen([sys.executable, "main.py"], cwd=BOT_DIR, env=_env(),
                             stdout=open(LOG, "a"), stderr=subprocess.STDOUT)
    deadline = time.time() + 60
    while time.time() < deadline:
        if _proc.poll() is not None:
            raise RuntimeError(f"бот завершился при старте с кодом {_proc.returncode}")
        try:
            r = requests.get(HEALTH, timeout=1)
            if r.status_code == 200 and r.json().get("websocket") == "connected":
                return
        except requests.RequestException:
            pass
        time.sleep(0.5)
    raise RuntimeError("бот не поднялся за 60 с")


def stop_bot() -> int:
    _proc.send_signal(signal.SIGTERM)
    try:
        return _proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        _proc.kill()
        return -9


# ---------------------------------------------------------------------------
# Мастер
# ---------------------------------------------------------------------------

def mpo_photo() -> bytes:
    main_frame = Image.new("RGB", (4032, 3024), (40, 140, 90))
    gain_map = Image.new("RGB", (1008, 756), (100, 100, 100))
    buf = BytesIO()
    main_frame.save(buf, format="MPO", save_all=True, append_images=[gain_map], quality=90)
    return buf.getvalue()


def start_wizard(user, channel_id):
    """«Создать конкурс» → ID канала. Возвращает ответ бота на ID. Кнопку берём из последнего
    сообщения бота с ней (после создания конкурса бот присылает меню), а если такого нет —
    пишем «привет»: приветствие бот шлёт не чаще раза в 10 с."""
    ch = DM[user.name]
    with_menu = [p for p in bot_posts(user, ch, 0) if any(a.get("name") == texts.BTN_CREATE for a in actions(p))]
    if with_menu:
        welcome = with_menu[-1]
    else:
        t = snapshot(user, ch)
        user.say(ch, "привет")
        welcome = wait_post(user, ch, t, lambda p: any(a.get("name") == texts.BTN_CREATE for a in actions(p)))
    t = snapshot(user, ch)
    click(user, welcome, texts.BTN_CREATE)
    wait_post(user, ch, t, lambda p: texts.STEP_CHANNEL in text_of(p))
    t = snapshot(user, ch)
    user.say(ch, channel_id)
    return wait_post(user, ch, t, lambda p: texts.STEP_TITLE in text_of(p) or "❌" in text_of(p))


def create_contest(user, channel_id, title, image: bytes | None):
    ch = DM[user.name]
    reply = start_wizard(user, channel_id)
    assert texts.STEP_TITLE in text_of(reply), text_of(reply)
    t = snapshot(user, ch)
    user.say(ch, title)
    wait_post(user, ch, t, lambda p: texts.STEP_PRIZE in text_of(p))
    t = snapshot(user, ch)
    user.say(ch, "Дарим худи и кружку")
    start_q = wait_post(user, ch, t, lambda p: texts.STEP_START in text_of(p))
    t = snapshot(user, ch)
    click(user, start_q, texts.BTN_START_NOW)
    wait_post(user, ch, t, lambda p: texts.STEP_END.split("{")[0] in text_of(p))
    t = snapshot(user, ch)
    user.say(ch, (datetime.now(MSK) + timedelta(hours=1)).strftime("%d.%m.%Y %H:%M"))
    wait_post(user, ch, t, lambda p: texts.STEP_WINNERS.split("{")[0] in text_of(p))
    t = snapshot(user, ch)
    user.say(ch, "2")
    image_q = wait_post(user, ch, t, lambda p: texts.STEP_IMAGE.split("{")[0] in text_of(p))
    t = snapshot(user, ch)
    if image:
        user.say(ch, "", file_ids=[user.upload(ch, "IMG_0001.jpg", image, "image/jpeg")])
    else:
        click(user, image_q, texts.BTN_SKIP_IMAGE)
    preview = wait_post(user, ch, t, lambda p: texts.PREVIEW_HEADER.split("{")[0] in text_of(p)
                        or texts.IMAGE_BROKEN in text_of(p))
    town_before = snapshot(user, TOWN)
    click(user, preview, texts.BTN_CONFIRM)
    cid = None
    deadline = time.time() + 20
    while cid is None and time.time() < deadline:
        rows = db("SELECT id FROM contests WHERE title = ?", (title,))
        cid = rows[0][0] if rows else None
        time.sleep(0.3)
    announce = wait_post(user, TOWN, town_before, lambda p: str((p.get("props") or {}).get("giveaway_id")) == str(cid))
    return preview, cid, announce


# ---------------------------------------------------------------------------

def test_short_secret():
    print("Запуск с коротким BUTTON_SECRET")
    r = subprocess.run([sys.executable, "main.py"], cwd=BOT_DIR, env=_env(BUTTON_SECRET="short-123"),
                       capture_output=True, text=True, timeout=60)
    out = r.stdout + r.stderr
    check("код 1, причина в логе, без Traceback",
          r.returncode == 1 and "BUTTON_SECRET короче 16" in out and "Traceback" not in out, out[-500:])


def test_channel_name():
    print("Мастер: название приватного канала")
    reply = start_wizard(eve, SECRET)
    check("посторонний (eve): отказ без названия канала, с его ID",
          "HR сокращения" not in text_of(reply) and SECRET in text_of(reply) and "❌" in text_of(reply), text_of(reply))
    reply = start_wizard(carol, SECRET)
    check("участник без прав (carol): отказ с названием канала",
          "HR сокращения" in text_of(reply) and "❌" in text_of(reply), text_of(reply))
    for u in (eve, carol):
        u.say(DM[u.name], "отмена")


def test_create_with_mpo():
    global CID1, ANNOUNCE1
    print("Мастер: фото MPO с телефона → предпросмотр с картинкой → анонс с картинкой")
    preview, CID1, ANNOUNCE1 = create_contest(alice, TOWN, "мерча", mpo_photo())
    check("предпросмотр с картинкой, без «не удалось открыть»",
          bool(preview.get("file_ids")) and texts.IMAGE_BROKEN not in text_of(preview), text_of(preview))
    check("анонс в канале с картинкой и кнопкой «Я участвую!»",
          bool(ANNOUNCE1.get("file_ids")) and [a.get("name") for a in actions(ANNOUNCE1)] == [texts.BTN_JOIN])
    info = alice.get(f"/files/{ANNOUNCE1['file_ids'][0]}/info")
    check("картинка анонса — JPEG, вписанный в 1920×1080",
          info.get("mime_type") == "image/jpeg" and info.get("width") == 1440 and info.get("height") == 1080,
          {k: info.get(k) for k in ("mime_type", "width", "height")})
    published = wait_post(alice, DM["alice"], set(), lambda p: p["message"].startswith("📣")
                          and "/pl/" + ANNOUNCE1["id"] in p["message"])
    check("организатору — «анонс опубликован» со ссылкой", bool(published))


def test_join():
    print("«Я участвую!» через Mattermost")
    for u in (bob, carol):
        t = snapshot(u, DM[u.name])
        code, _ = click(u, ANNOUNCE1, texts.BTN_JOIN)
        reply = wait_post(u, DM[u.name], t, lambda p: p["message"].startswith("✅ Вы участвуете"))
        check(f"{u.name}: нажатие принято, ответ в личку", code == 200 and "мерча" in reply["message"])
    deadline = time.time() + 15
    while time.time() < deadline:
        card = text_of(alice.get(f"/posts/{ANNOUNCE1['id']}"))
        if "👥 Участников: 2" in card:
            break
        time.sleep(0.5)
    check("счётчик в анонсе: 2 участника", "👥 Участников: 2" in card, card)


def chatter(n):
    for i in range(n):
        bob.say(TOWN, f"болтовня {i}")


def test_deep_announcement_after_restart():
    print("Перезапуск посреди публикации, за время простоя в канале 450 сообщений")
    _, cid2, announce2 = create_contest(alice, TOWN, "кружек", None)
    check("второй конкурс опубликован", bool(announce2))
    check("остановка по SIGTERM — код 0", stop_bot() == 0)
    db("UPDATE contests SET status = 'publishing', announce_post_id = NULL, published_at = NULL,"
       " updated_at = ? WHERE id = ?", (iso(datetime.now(timezone.utc) - timedelta(minutes=10)), cid2))
    chatter(450)
    start_bot()
    deadline = time.time() + 30
    while time.time() < deadline:
        status, post_id = db("SELECT status, announce_post_id FROM contests WHERE id = ?", (cid2,))[0]
        if status == "active":
            break
        time.sleep(0.5)
    check("конкурс снова active с прежним анонсом", (status, post_id) == ("active", announce2["id"]), (status, post_id))
    time.sleep(5)  # ещё пару шагов планировщика: второй анонс не должен появиться
    check("анонс в канале один (найден за 450 сообщениями)", len(marked(alice, TOWN, "giveaway_id", cid2)) == 1,
          len(marked(alice, TOWN, "giveaway_id", cid2)))


def test_results_and_restart():
    print("Итоги, затем перезапуск посреди итогов и 450 сообщений в канале")
    db("UPDATE contests SET end_at = ? WHERE id = ?", (iso(datetime.now(timezone.utc) - timedelta(seconds=1)), CID1))
    deadline = time.time() + 40
    while time.time() < deadline and db("SELECT status FROM contests WHERE id = ?", (CID1,))[0][0] != "finished":
        time.sleep(0.5)
    results = marked(alice, TOWN, "giveaway_result_id", CID1)
    check("итоги в канале: один пост, оба победителя упомянуты",
          len(results) == 1 and "@bob" in results[0]["message"] and "@carol" in results[0]["message"],
          [r["message"] for r in results])
    summaries = [p for p in bot_posts(alice, DM["alice"], 0)
                 if str((p.get("props") or {}).get("giveaway_summary_id")) == str(CID1)]
    check("организатору — одна сводка с CSV", len(summaries) == 1 and bool(summaries[0].get("file_ids")))
    card = alice.get(f"/posts/{ANNOUNCE1['id']}")
    check("анонс закрыт: без кнопки, «приём заявок завершён»",
          not actions(card) and texts.ANNOUNCE_FOOTER_CLOSED in text_of(card))

    check("остановка по SIGTERM — код 0", stop_bot() == 0)
    db("UPDATE contests SET status = 'drawing', result_post_id = NULL, finished_at = NULL WHERE id = ?", (CID1,))
    chatter(450)
    start_bot()
    deadline = time.time() + 30
    while time.time() < deadline and db("SELECT status FROM contests WHERE id = ?", (CID1,))[0][0] != "finished":
        time.sleep(0.5)
    status, result_id = db("SELECT status, result_post_id FROM contests WHERE id = ?", (CID1,))[0]
    results = marked(alice, TOWN, "giveaway_result_id", CID1)
    check("после перезапуска: finished, пост итогов прежний и один",
          status == "finished" and len(results) == 1 and result_id == results[0]["id"], (status, len(results)))
    summaries = [p for p in bot_posts(alice, DM["alice"], 0)
                 if str((p.get("props") or {}).get("giveaway_summary_id")) == str(CID1)]
    check("сводка организатору не повторилась", len(summaries) == 1, len(summaries))


def test_logs():
    print("Логи бота")
    check("остановка по SIGTERM — код 0", stop_bot() == 0)
    text = open(LOG, encoding="utf-8").read()
    secret = [ln.split("=", 1)[1].strip() for ln in open(os.path.join(BOT_DIR, ".env")) if ln.startswith("BUTTON_SECRET=")][0]
    check("в логе нет Traceback", "Traceback" not in text)
    check("в логе нет BUTTON_SECRET", secret not in text)
    errors = [ln for ln in text.splitlines() if "[ERROR]" in ln or "[CRITICAL]" in ln]
    check("в логе нет ERROR/CRITICAL", not errors, errors[:5])


def main():
    global BOT_ID, root, alice, bob, carol, eve, TOWN, SECRET, DM
    root, alice, bob, carol, eve = (User(n) for n in ("root", "alice", "bob", "carol", "eve"))
    team = root.get("/teams/name/test")
    BOT_ID = root.get("/users/username/giveawaybot")["id"]
    root.post(f"/teams/{team['id']}/members", {"team_id": team["id"], "user_id": BOT_ID})
    TOWN = alice.post("/channels", {"team_id": team["id"], "name": "town", "display_name": "Город", "type": "O"})["id"]
    for uid in (BOT_ID, bob.id, carol.id):
        alice.post(f"/channels/{TOWN}/members", {"user_id": uid})
    SECRET = bob.post("/channels", {"team_id": team["id"], "name": "secret-hr", "display_name": "HR сокращения",
                                    "type": "P"})["id"]
    for uid in (BOT_ID, carol.id):
        bob.post(f"/channels/{SECRET}/members", {"user_id": uid})
    DM = {u.name: u.post("/channels/direct", [u.id, BOT_ID])["id"] for u in (alice, bob, carol, eve)}

    # LIVE_TESTS=имя,имя — только эти сценарии (например, чтобы прогнать один на старом коде).
    only = set(filter(None, os.environ.get("LIVE_TESTS", "").split(",")))
    scenarios = [t for t in (test_channel_name, test_create_with_mpo, test_join, test_deep_announcement_after_restart,
                             test_results_and_restart) if not only or t.__name__ in only]
    if not only or "test_short_secret" in only:
        test_short_secret()
    start_bot()
    try:
        for t in scenarios:
            try:
                t()
            except Exception as e:  # noqa: BLE001
                global failed
                failed += 1
                print(f"  ✗ {t.__name__} упал: {type(e).__name__}: {e}")
    finally:
        test_logs()
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
