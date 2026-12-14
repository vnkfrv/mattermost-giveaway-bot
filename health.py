"""
Состояние бота для /health: жив ли планировщик (время последнего шага) и
подключён ли websocket. Модуль без зависимостей — его пишут scheduler и ssl_patch,
читает http_server.

Бот считается неисправным (HTTP 503), если планировщик не делал шаг дольше
max(60 с, 6 шагов) или websocket не подключён дольше WS_DOWN_LIMIT_SEC. Docker
показывает это как unhealthy в `docker compose ps`.
"""

import time

WS_DOWN_LIMIT_SEC = 300

_state = {
    "ws_connected": False,
    "ws_changed": time.monotonic(),
    "last_tick": None,
}


def set_ws_connected(connected: bool):
    if _state["ws_connected"] != connected:
        _state["ws_connected"] = connected
        _state["ws_changed"] = time.monotonic()


def mark_tick():
    _state["last_tick"] = time.monotonic()


def snapshot(tick_sec: int) -> tuple[bool, dict]:
    now = time.monotonic()
    problems = []
    last_tick = _state["last_tick"]
    tick_age = None if last_tick is None else int(now - last_tick)
    if tick_age is not None and tick_age > max(60, 6 * tick_sec):
        problems.append("scheduler")
    ws_for = int(now - _state["ws_changed"])
    if not _state["ws_connected"] and ws_for > WS_DOWN_LIMIT_SEC:
        problems.append("websocket")
    info = {
        "status": "degraded" if problems else "ok",
        "websocket": "connected" if _state["ws_connected"] else "reconnecting",
        "websocket_state_for_sec": ws_for,
        "scheduler_last_tick_sec_ago": tick_age,
    }
    if problems:
        info["problems"] = problems
    return not problems, info
