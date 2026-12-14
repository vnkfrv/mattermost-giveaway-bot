"""Сквозной тест процесса (для запуска ВНУТРИ Docker-образа): поддельный Mattermost
(REST users/me, posts, websocket с auth → hello) + настоящий `python main.py`.
Проверяет: старт, /health, ответ на ЛС, отказ поддельной кнопке, остановку по SIGTERM.

Запуск из корня проекта (`tests/` в образ не копируется, поэтому монтируем):
docker run --rm -v "$PWD/tests":/tests:ro mm-giveaway-nikiforov:latest python /tests/e2e_process.py"""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request

from aiohttp import web, WSMsgType

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}", flush=True)
    else:
        failed += 1
        print(f"  ✗ {name}  {detail}", flush=True)


posts = []
ws_clients = []
auth_ok = asyncio.Event()


def mm_json(data, status=200):
    # Как настоящий MM: ровно «application/json» (драйвер сравнивает заголовок строго).
    resp = web.Response(body=json.dumps(data).encode(), status=status)
    resp.headers["Content-Type"] = "application/json"
    return resp


async def users_me(request):
    if request.headers.get("Authorization") != "Bearer tok":
        return mm_json({"message": "Invalid or expired session"}, status=401)
    return mm_json({"id": "bot0000000000000000000000x", "username": "giveawaybot"})


async def create_post(request):
    body = await request.json()
    posts.append(body)
    return mm_json({"id": f"p{len(posts)}", **body}, status=201)


async def websocket(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    async for msg in ws:
        if msg.type != WSMsgType.TEXT:
            continue
        data = json.loads(msg.data)
        if data.get("action") == "authentication_challenge":
            await ws.send_str(json.dumps({"status": "OK", "seq_reply": 1}))
            await ws.send_str(json.dumps({"event": "hello", "seq": 0, "data": {}}))
            ws_clients.append(ws)
            auth_ok.set()
    return ws


async def send_dm(text):
    post = {"id": "u-post", "user_id": "user000000000000000000000x", "channel_id": "dm-channel",
            "message": text, "type": "", "props": {}}
    event = {"event": "posted", "seq": 1,
             "data": {"post": json.dumps(post), "sender_name": "@ivan", "channel_type": "D"}}
    for ws in ws_clients:
        await ws.send_str(json.dumps(event))


def http_get(url):
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")
    except Exception as e:  # noqa: BLE001
        return None, str(e)


def http_post(url, payload):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read())


async def wait_for(cond, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.1)
    return cond()


async def main():
    app = web.Application()
    app.router.add_get("/api/v4/users/me", users_me)
    app.router.add_post("/api/v4/posts", create_post)
    app.router.add_get("/api/v4/websocket", websocket)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 18065).start()

    tmp = tempfile.mkdtemp()
    env = dict(os.environ, URL="127.0.0.1", MM_SCHEME="http", MM_PORT="18065", BOT_TOKEN="tok",
               BOT_USERNAME="giveawaybot", BOT_PUBLIC_URL="http://127.0.0.1:18081", BUTTON_PORT="18081",
               BUTTON_SECRET="e2e-secret-0123456789abcdef", DB_PATH=f"{tmp}/data/giveaway.db",
               IMAGES_DIR=f"{tmp}/data/images", SCHEDULER_TICK_SEC="1")
    log_path = f"{tmp}/bot.log"
    log_file = open(log_path, "w")
    proc = subprocess.Popen([sys.executable, "/app/main.py"], env=env, stdout=log_file, stderr=subprocess.STDOUT,
                            cwd="/app")

    def logs():
        log_file.flush()
        return open(log_path, encoding="utf-8").read()

    print("Старт процесса бота против поддельного Mattermost", flush=True)
    started = await wait_for(lambda: "Бот розыгрышей запущен" in logs(), 20)
    check("процесс стартовал (preflight ✓, login, БД, HTTP)", started, logs()[-800:])
    if not started:
        proc.kill()
        await runner.cleanup()
        return
    try:
        await asyncio.wait_for(auth_ok.wait(), 15)
    except asyncio.TimeoutError:
        pass
    check("websocket аутентифицирован", auth_ok.is_set())
    await asyncio.sleep(1.5)
    status, body = await asyncio.to_thread(http_get, "http://127.0.0.1:18081/health")
    check("/health → 200, websocket connected, планировщик тикает",
          status == 200 and body.get("websocket") == "connected" and body.get("scheduler_last_tick_sec_ago") is not None,
          f"{status} {body}")

    await send_dm("привет")
    got = await wait_for(lambda: any("Привет! Я бот для создания" in p.get("message", "") for p in posts), 10)
    check("на ЛС пришло приветствие с кнопками меню", got and any(
        len((p.get("props") or {}).get("attachments", [{}])[0].get("actions", [])) == 2 for p in posts), str(posts[-1:]))

    st, body = await asyncio.to_thread(http_post, "http://127.0.0.1:18081/button",
                                       {"user_id": "x", "context": {"action": "menu_create", "_sig": "0" * 64}})
    check("поддельная кнопка отклонена", st == 200 and "проверку подлинности" in body.get("ephemeral_text", ""))

    proc.send_signal(signal.SIGTERM)
    try:
        code = await asyncio.to_thread(proc.wait, 25)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = "timeout"
    out = logs()
    check("SIGTERM → штатная остановка с кодом 0", code == 0, f"code={code}\n{out[-600:]}")
    check("в логе «Бот розыгрышей остановлен»", "Бот розыгрышей остановлен" in out)
    check("во всём логе процесса нет Traceback и ERROR", "Traceback" not in out and "[ERROR]" not in out
          and "[CRITICAL]" not in out, out[-800:])
    print("--- лог процесса (без строк preflight) ---", flush=True)
    for line in out.splitlines():
        if "✓" not in line and "═" not in line:
            print("   ", line[20:] if len(line) > 20 else line, flush=True)
    await runner.cleanup()


asyncio.run(main())
print(f"\nИтого: {passed} ✓, {failed} ✗")
sys.exit(1 if failed else 0)
