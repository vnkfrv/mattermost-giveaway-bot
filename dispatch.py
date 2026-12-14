"""
Реестр обработчиков нажатий кнопок Mattermost и подпись их контекста.

Модули регистрируют обработчики по имени действия (context.action); http_server
вызывает handle_button для входящего POST /button. Ответ — dict в формате
интерактивных сообщений MM (update / ephemeral_text).

Подпись. Кнопка несёт context (действие + id), и любой, кто видит кнопку, видит и
её context. Поэтому в context кладётся не сам секрет (как в прошлых ботах), а
подпись _sig = HMAC-SHA256(BUTTON_SECRET, канонический JSON контекста без _sig).
Без секрета нельзя ни подделать чужую кнопку («Отменить конкурс X»), ни поменять
id в своей.

Значения контекста — строки: MM гоняет context через Go map[string]interface{},
строки возвращаются байт-в-байт, а числа могли бы поменять представление.
"""

import hashlib
import hmac
import json

import logutil
from config import BUTTON_SECRET, log

ACTION_HANDLERS = {}

_SIG_KEY = "_sig"


def register(action: str, handler):
    ACTION_HANDLERS[action] = handler


def _canonical(context: dict) -> bytes:
    data = {k: v for k, v in context.items() if k != _SIG_KEY}
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _signature(context: dict) -> str:
    return hmac.new(BUTTON_SECRET.encode("utf-8"), _canonical(context), hashlib.sha256).hexdigest()


def sign(context: dict) -> dict:
    """Копия context с подписью _sig."""
    ctx = {k: v for k, v in context.items() if k != _SIG_KEY}
    ctx[_SIG_KEY] = _signature(ctx)
    return ctx


def verify(context: dict) -> bool:
    """True, если подпись context верна. Без BUTTON_SECRET — всегда False
    (preflight не даёт стартовать без секрета)."""
    sig = context.get(_SIG_KEY)
    if not BUTTON_SECRET or not isinstance(sig, str):
        return False
    return hmac.compare_digest(sig, _signature(context))


async def handle_button(payload: dict) -> dict:
    context = payload.get("context") or {}
    if not isinstance(context, dict) or not verify(context):
        # Перебор/сканирование порта не должно заливать лог: строка раз в 5 мин.
        logutil.warn_throttled(log, "button:bad_signature",
                               "Отклонён /button с неверной подписью (action=%r, user_id=%r)",
                               str(context.get("action"))[:50] if isinstance(context, dict) else None,
                               str(payload.get("user_id"))[:50])
        return {"ephemeral_text": "Запрос не прошёл проверку подлинности."}

    action = context.get("action")
    handler = ACTION_HANDLERS.get(action)
    if handler is None:
        log.warning("Нажата кнопка с неизвестным действием: %r", action)
        return {"ephemeral_text": "Неизвестное или устаревшее действие."}
    try:
        return await handler(payload) or {}
    except Exception as e:
        log.error("Ошибка обработки кнопки %r (%s): %s", action, payload.get("user_id"), logutil.brief(e),
                  exc_info=logutil.tracebacks_enabled())
        return {"ephemeral_text": "Произошла ошибка. Попробуйте ещё раз."}
