"""
HTTP-сервер бота (aiohttp): health-check (/health) и приём нажатий кнопок
Mattermost (/button) с маршрутизацией через dispatch.

/health отвечает 200, пока бот исправен, и 503, если остановился планировщик или
websocket долго без связи (см. health.py) — Docker покажет контейнер unhealthy.
Обработчики не выпускают исключения наружу: иначе aiohttp напечатал бы трейсбек
«Error handling request», а Mattermost показал бы пользователю ошибку интеграции.
"""

from aiohttp import web

import dispatch
import health
import logutil
from config import BUTTON_PORT, SCHEDULER_TICK_SEC, log


async def _health(_request):
    try:
        ok, info = health.snapshot(SCHEDULER_TICK_SEC)
    except Exception as e:  # noqa: BLE001
        log.error("Ошибка /health: %s", logutil.brief(e))
        return web.json_response({"status": "error"}, status=500)
    return web.json_response(info, status=200 if ok else 503)


async def _button(request):
    try:
        payload = await request.json()
    except Exception:
        return web.json_response({"ephemeral_text": "Некорректный запрос."}, status=400)
    if not isinstance(payload, dict):
        return web.json_response({"ephemeral_text": "Некорректный запрос."}, status=400)
    try:
        response = await dispatch.handle_button(payload)
    except Exception as e:  # noqa: BLE001 — последний рубеж: dispatch и так ловит ошибки обработчиков
        log.error("Ошибка обработки /button: %s", logutil.brief(e))
        response = {"ephemeral_text": "Произошла ошибка. Попробуйте ещё раз."}
    return web.json_response(response or {})


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/health", _health)
    app.router.add_post("/button", _button)
    return app


async def start_http_server() -> web.AppRunner:
    app = build_app()
    # При остановке ждём начатые нажатия не дольше 8 с (Docker даёт контейнеру 20 с).
    runner = web.AppRunner(app, shutdown_timeout=8)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", BUTTON_PORT)
    try:
        await site.start()
    except OSError as e:
        log.critical("Не удалось запустить HTTP-сервер на порту %s (занят другим процессом?): %s",
                     BUTTON_PORT, e)
        await runner.cleanup()
        raise
    log.info("HTTP-сервер запущен на 0.0.0.0:%s (/health, /button)", BUTTON_PORT)
    return runner
