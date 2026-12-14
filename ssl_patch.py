"""
Патч WebSocket-подключения mattermostdriver под корпоративный Mattermost.

Схема берётся из окружения MM_SCHEME:
  https -> wss + SSL-контекст без проверки сертификата (self-signed корп-сервер);
  http  -> ws без шифрования (локальный Mattermost).
По умолчанию https, чтобы прод работал без изменений.

Соединение держится вечно: при обрыве — повтор каждые 5 с. В лог пишется первая
потеря связи, затем раз в минуту (а не каждые 5 с), и восстановление. Состояние
отдаётся в health для /health.

Важно: обработчик событий драйвер вызывает внутри asyncio.wait_for(…, timeout),
который каждые timeout секунд отменяет цикл чтения. Поэтому обработчик (main.
_on_ws_event) должен быстро возвращать управление и выносить работу в отдельные
задачи — иначе её отменит этот таймаут.
"""

import asyncio
import logging
import os
import ssl

import websockets
import mattermostdriver.websocket as mm_websocket

import health

log = logging.getLogger("giveaway-bot")

_RETRY_SEC = 5
# Сколько ждём «hello» после authentication_challenge. Сервер с отозванным токеном не
# рвёт соединение, а просто молчит — без таймаута бот висел бы «подключённым» без событий.
_AUTH_TIMEOUT_SEC = 30
# Раз во сколько неудачных попыток подряд повторять предупреждение (12 × 5 с = 1 мин).
_LOG_EVERY = 12


async def patched_connect(self, event_handler):
    scheme = os.getenv("MM_SCHEME", "https")

    if scheme == "https":
        context = ssl.create_default_context(purpose=ssl.Purpose.SERVER_AUTH)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        ws_scheme = "wss"
        connect_kwargs = {"ssl": context}
    else:
        ws_scheme = "ws"
        connect_kwargs = {}

    url = (
        f"{ws_scheme}://{self.options['url']}:{self.options['port']}"
        f"{self.options['basepath']}/websocket"
    )
    log.info("Websocket: подключаюсь к %s", url)

    self._alive = True
    failures = 0
    while self._alive:
        try:
            async with websockets.connect(url, **connect_kwargs) as websocket:
                try:
                    await asyncio.wait_for(self._authenticate_websocket(websocket, event_handler),
                                           timeout=_AUTH_TIMEOUT_SEC)
                except asyncio.TimeoutError:
                    raise ConnectionError(f"нет ответа на авторизацию за {_AUTH_TIMEOUT_SEC} с "
                                          "(BOT_TOKEN отозван?)") from None
                health.set_ws_connected(True)
                if failures:
                    log.info("Websocket: связь восстановлена (неудачных попыток: %d)", failures)
                else:
                    log.info("Websocket: подключён")
                failures = 0
                await self._start_loop(websocket, event_handler)
        except Exception as e:  # CancelledError сюда не попадает — остановка работает
            health.set_ws_connected(False)
            failures += 1
            if failures == 1 or failures % _LOG_EVERY == 0:
                log.warning("Websocket: нет связи (%s: %s) — переподключаюсь каждые %d с (попытка %d)",
                            type(e).__name__, " ".join(str(e).split())[:200], _RETRY_SEC, failures)
            await asyncio.sleep(_RETRY_SEC)
    health.set_ws_connected(False)


def sslapply():
    mm_websocket.Websocket.connect = patched_connect
