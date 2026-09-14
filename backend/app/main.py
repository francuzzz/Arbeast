import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .auth import require_token
from .config import get_settings
from .exchanges import close_all, get_adapter
from .network import current as current_network, guards_path, is_mainnet, journal_path
from .journal import configure as configure_journal
from .executor import stop_all
from .alerts import stop_all as stop_alerts
from .hunter import reconcile_rounds, stop_all as stop_hunters
from .protection import configure_store as configure_guard_store, restore_guards, stop_all as stop_guards
from .routers import (
    account,
    executor,
    market,
    pnl,
    position,
    protection,
    scanner,
    hunter,
    network,
    universe,
    spread,
)


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Защита открытых позиций — первым делом, до того как API начнёт принимать
    # запросы и кто-то сможет запустить новый вход в ту же пару.
    restored = restore_guards()
    if restored:
        logger.warning("восстановлено сторожей после перезапуска: %s", restored)
    try:
        # Круги, оставшиеся открытыми после прошлой остановки, иначе висели бы
        # в истории вечно. Сверка не критична — биржа может быть недоступна.
        closed = await reconcile_rounds()
        if closed:
            logger.info("история охоты: досчитано кругов после перезапуска — %s", closed)
    except Exception as exc:
        logger.warning("сверка истории охоты не выполнена: %s", exc)
    yield
    await stop_hunters()
    await stop_alerts()
    await stop_guards()
    await stop_all()
    await close_all()


app = FastAPI(title="Arbeast", version="0.1.0", lifespan=lifespan)
configure_journal(journal_path(current_network()))
configure_guard_store(guards_path(current_network()))
app.state.web_token = get_settings().web_token
app.state.allow_no_auth = get_settings().allow_no_auth
if not app.state.web_token and not app.state.allow_no_auth:
    logger.warning("WEB_TOKEN не задан: API отвечает только запросам с этой машины")
app.middleware("http")(require_token)
app.add_middleware(
    CORSMiddleware,
    # Через туннель страница открывается с чужого домена, а защищает нас токен,
    # а не origin: браузерная политика тут ничего не добавляет.
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(market.router)
app.include_router(account.router)
app.include_router(spread.router)
app.include_router(executor.router)
app.include_router(position.router)
app.include_router(protection.router)
app.include_router(scanner.router)
app.include_router(pnl.router)
app.include_router(hunter.router)
app.include_router(network.router)
app.include_router(universe.router)


@app.get("/api/health")
async def health() -> dict:
    testnet = not is_mainnet()
    return {
        "status": "ok",
        "network": current_network(),
        "binance": {"testnet": testnet, "keys": get_adapter("binance").has_credentials},
        "aster": {"testnet": testnet, "keys": get_adapter("aster").has_credentials},
    }
