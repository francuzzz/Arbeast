"""Защита API общим секретом."""

from __future__ import annotations

import pytest

from app.auth import PUBLIC_PATHS, token_matches


def test_token_must_match_exactly():
    assert token_matches("secret", "secret") is True
    assert token_matches("secre", "secret") is False
    assert token_matches("secret ", "secret") is False
    assert token_matches("SECRET", "secret") is False


@pytest.mark.parametrize("provided", [None, ""])
def test_missing_token_is_rejected(provided):
    """Пустой токен не должен считаться совпадением ни при каких условиях."""
    assert token_matches(provided, "secret") is False


def test_health_stays_public():
    """По проверке живости удобно убедиться, что сервис поднялся, а секретов в ней нет."""
    assert "/api/health" in PUBLIC_PATHS


async def test_middleware_blocks_api_and_passes_health():
    """Сквозная проверка: торговые ручки закрыты, health открыт."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.auth import require_token

    app = FastAPI()
    app.state.web_token = "s3cret"
    app.middleware("http")(require_token)

    @app.get("/api/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/market/exchanges")
    async def exchanges():
        return ["binance"]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/health")).status_code == 200

        assert (await client.get("/api/market/exchanges")).status_code == 401
        assert (
            await client.get("/api/market/exchanges", headers={"X-Arbist-Token": "wrong"})
        ).status_code == 401

        ok_header = await client.get(
            "/api/market/exchanges", headers={"X-Arbist-Token": "s3cret"}
        )
        assert ok_header.status_code == 200
        ok_query = await client.get("/api/market/exchanges?token=s3cret")
        assert ok_query.status_code == 200


async def test_no_token_configured_means_no_check():
    """Локально проверка только мешает — при пустом секрете она выключена."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.auth import require_token

    app = FastAPI()
    app.state.web_token = ""
    app.middleware("http")(require_token)

    @app.get("/api/market/exchanges")
    async def exchanges():
        return ["binance"]

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/market/exchanges")).status_code == 200


async def test_both_header_names_open_the_door():
    """Переименование продукта не должно выбрасывать открытые вкладки.

    Заголовок назывался по старому имени, и он принимается наравне с новым.
    """
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.auth import HEADER, LEGACY_HEADER, require_token

    app = FastAPI()
    app.state.web_token = "s3cret"
    app.middleware("http")(require_token)

    @app.get("/api/positions")
    async def positions():
        return {"ok": True}

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        for header in (HEADER, LEGACY_HEADER):
            got = await client.get("/api/positions", headers={header: "s3cret"})
            assert got.status_code == 200, header
        assert (await client.get("/api/positions")).status_code == 401
