"""Защита API общим секретом.

Через туннель приложение становится публичным, а торговых эндпоинтов у него
хватает: любой, кто узнает адрес, смог бы ставить ордера чужими ключами.
Поэтому при заданном `WEB_TOKEN` каждый запрос к `/api` должен принести его —
заголовком `X-Arbeast-Token` либо параметром `?token=` (браузеру так проще
получить его один раз из ссылки).

Если токен не задан, проверка выключена: локально она только мешает.
"""

from __future__ import annotations

import hmac

from fastapi import Request
from fastapi.responses import JSONResponse

# Проверку состояния оставляем открытой: по ней удобно убедиться, что сервис
# жив, и ничего чувствительного она не показывает.
PUBLIC_PATHS = frozenset({"/api/health"})

HEADER = "X-Arbeast-Token"
# Имя до переименования продукта. Принимаем оба, чтобы открытые вкладки и
# сохранённые ссылки не отвалились разом.
LEGACY_HEADER = "X-Arbist-Token"


def token_matches(provided: str | None, expected: str) -> bool:
    """Сравнение постоянного времени — чтобы токен нельзя было подобрать по таймингу."""
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


async def require_token(request: Request, call_next):
    expected = request.app.state.web_token
    path = request.url.path

    if not expected or not path.startswith("/api") or path in PUBLIC_PATHS:
        return await call_next(request)

    provided = (
        request.headers.get(HEADER)
        or request.headers.get(LEGACY_HEADER)
        or request.query_params.get("token")
    )
    if not token_matches(provided, expected):
        return JSONResponse(
            status_code=401,
            content={"detail": "нужен токен доступа: заголовок X-Arbeast-Token или ?token="},
        )
    return await call_next(request)
