"""Защита API общим секретом.

Через туннель приложение становится публичным, а торговых эндпоинтов у него
хватает: любой, кто узнает адрес, смог бы ставить ордера чужими ключами.
Поэтому при заданном `WEB_TOKEN` каждый запрос к `/api` должен принести его —
заголовком `X-Arbeast-Token` либо параметром `?token=` (браузеру так проще
получить его один раз из ссылки).

Если токен не задан, API отвечает только запросам с этой же машины. Раньше
пустой токен выключал проверку целиком, а Docker публикует порт наружу — одна
пропущенная строка в `.env` открывала торговлю всем. За nginx в Docker клиент —
это контейнер nginx, а не localhost, так что там без токена API закрыт.
`X-Forwarded-For` не учитывается: его может прислать кто угодно. Открыть API
без токена для всех можно только явно, `ALLOW_NO_AUTH=true`.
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


LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def is_loopback(request: Request) -> bool:
    return request.client is not None and request.client.host in LOOPBACK_HOSTS


async def require_token(request: Request, call_next):
    expected = request.app.state.web_token
    path = request.url.path

    if not path.startswith("/api") or path in PUBLIC_PATHS:
        return await call_next(request)

    if not expected:
        if getattr(request.app.state, "allow_no_auth", False) or is_loopback(request):
            return await call_next(request)
        return JSONResponse(
            status_code=401,
            content={
                "detail": "WEB_TOKEN не задан: без него API открыт только с этой машины. "
                "Задайте WEB_TOKEN в .env (или ALLOW_NO_AUTH=true, если сеть изолирована)"
            },
        )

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
