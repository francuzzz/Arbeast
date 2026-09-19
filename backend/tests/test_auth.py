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
    """С этой же машины без токена можно: локально проверка только мешает."""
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


async def test_without_a_token_only_this_machine_gets_in():
    """Пустой WEB_TOKEN раньше выключал проверку целиком, а порт Docker смотрел
    наружу: одна пропущенная строка в .env открывала торговлю всем."""
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.auth import require_token

    app = FastAPI()
    app.state.web_token = ""
    app.middleware("http")(require_token)

    @app.get("/api/market/exchanges")
    async def exchanges():
        return ["binance"]

    outside = ASGITransport(app=app, client=("172.21.0.3", 51234))
    async with AsyncClient(transport=outside, base_url="http://test") as client:
        assert (await client.get("/api/market/exchanges")).status_code == 401
        # X-Forwarded-For прислать может кто угодно — ему не верим
        spoofed = await client.get("/api/market/exchanges", headers={"X-Forwarded-For": "127.0.0.1"})
        assert spoofed.status_code == 401

    app.state.allow_no_auth = True
    async with AsyncClient(transport=outside, base_url="http://test") as client:
        assert (await client.get("/api/market/exchanges")).status_code == 200


def test_standby_instance_refuses_to_trade(monkeypatch):
    """Работает всегда один экземпляр: запасной не запускает ни охоту, ни задачи.

    Два активных означали бы двух сторожей на одной позиции и два закрытия.
    """
    import pytest

    from app import activation
    from app.network import SwitchRefused, ensure_can_start

    activation.mark_standby()
    try:
        with pytest.raises(SwitchRefused, match="в режиме ожидания"):
            ensure_can_start("охотника")
    finally:
        activation.mark_active()
    ensure_can_start("охотника")


async def test_standby_takes_over_and_resumes_the_hunt(tmp_path, monkeypatch):
    """Приняв работу, экземпляр поднимает охоту, а не отказывает сам себе.

    19.09.2026 выкладка встала ровно на этом: пометка «работаю» ставилась
    последней, и восстановление охоты натыкалось на «экземпляр в режиме
    ожидания». Работу не принял никто, позиция осталась без сторожа.
    """
    from app import activation, hunter as hunter_mod, main, state
    from app.hunter import HunterConfig
    from decimal import Decimal as D
    from fake_exchange import FakeExchange
    from app.exchanges import register_adapter

    register_adapter("binance", FakeExchange("binance", price=D("100")))
    register_adapter("aster", FakeExchange("aster", price=D("100")))
    state.configure(tmp_path / "state.sqlite")
    activation.mark_standby()
    try:
        hunter_mod.start_hunter.__wrapped__ if False else None
        state.save("hunter", "resumed1", "HUNTING", HunterConfig(take_profit_pct=D("1"), symbols=["BTCUSDT"]))
        monkeypatch.setattr(main, "reconcile_rounds", lambda: _zero())
        await main.take_over()

        assert activation.is_active()
        assert hunter_mod.get_hunter("resumed1") is not None
    finally:
        await main.stand_down()
        hunter_mod._hunters.clear()
        hunter_mod._loops.clear()
        state.configure(None)
        activation.mark_active()


async def _zero() -> int:
    return 0
