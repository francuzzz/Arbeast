import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import activation, state, storage, tradelog
from . import fills as fills_journal
from .auth import require_token
from .config import get_settings
from .exchanges import close_all, get_adapter, list_adapters
from .network import current as current_network, guards_path, is_mainnet, journal_path
from .journal import configure as configure_journal
from .executor import resume_jobs, stop_all
from .alerts import stop_all as stop_alerts
from .hunter import reconcile_rounds, resume_hunters, stop_all as stop_hunters
from .protection import configure_store as configure_guard_store, restore_guards, stop_all as stop_guards
from .basis import collector as basis_collector
from .basis_history import collector as history_collector
from .funding_farm import collector as funding_collector
from .routers import (
    admin,
    basis,
    account,
    funding,
    executor,
    market,
    pnl,
    portfolio,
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
    # Запасной экземпляр только отвечает на чтение: сторожей, охоту и сборщики
    # запускает тот, кто принимает работу (см. activation)
    if activation.should_start_active():
        await take_over()
    else:
        activation.mark_standby()
        logger.warning("экземпляр %s поднялся в режиме ожидания", activation.role())
    yield
    await stand_down()
    await close_all()


async def take_over() -> None:
    """Принять работу: защита позиций, прерванные задачи, сборщики."""
    # Пометка «работаю» — до всего остального: восстановление охоты проверяет
    # её и отказало бы самому себе («экземпляр в режиме ожидания»).
    activation.mark_active()
    # Защита открытых позиций — первым делом, до того как кто-то сможет
    # запустить новый вход в ту же пару.
    restored = restore_guards()
    if restored:
        logger.warning("восстановлено сторожей: %s", restored)
    # Коридоры TP/SL стоят на биржах сами; сторож висящей ноги — здесь
    from . import brackets

    brackets.load()
    brackets.watcher.start()
    # Охоты и задачи, прерванные остановкой процесса. После сторожей: позиции
    # должны быть под защитой раньше, чем охотник снова начнёт в них заходить.
    if get_settings().resume_on_start:
        resumed = resume_hunters() + resume_jobs()
        if resumed:
            logger.warning("восстановлено охот и задач: %s", resumed)
    try:
        # Круги, оставшиеся открытыми после прошлой остановки, иначе висели бы
        # в истории вечно. Сверка не критична — биржа может быть недоступна.
        closed = await reconcile_rounds()
        if closed:
            logger.info("история охоты: досчитано кругов — %s", closed)
    except Exception as exc:
        logger.warning("сверка истории охоты не выполнена: %s", exc)
    # История фандинга догружается в фоне: первый проход — минуты, дальше
    # по запросу на пару раз в выплату.
    funding_collector.start()
    # История спредов между всеми биржами — для анализатора всплесков
    basis_collector.start()
    # Свечи за 30 дней — чтобы статистика пар была сразу, а не через месяц
    history_collector.start()
    # Снимки счетов всех бирж — для графика капитала
    from .capital_history import collector as capital_collector

    capital_collector.start()
    logger.warning("экземпляр %s принял работу", activation.role())


async def stand_down() -> None:
    """Отдать работу: остановить всё, что торгует и пишет на диск."""
    activation.mark_standby()
    from .capital_history import collector as capital_collector

    await capital_collector.stop()
    await history_collector.stop()
    await basis_collector.stop()
    await funding_collector.stop()
    from .prescreen import stop_all as stop_prescreens

    await stop_prescreens()
    await stop_hunters()
    await stop_alerts()
    await stop_guards()
    from . import brackets

    await brackets.watcher.stop()
    await stop_all()


app = FastAPI(title="Arbeast", version="0.1.0", lifespan=lifespan)
# Папку данных проверяем раньше всего остального: без неё не сохранятся ни
# журнал, ни сторожа, и торговля не запустится (см. storage).
data_dir = storage.check(Path(get_settings().journal_path).parent)
if not data_dir.writable:
    logger.error(
        "папка данных %s недоступна для записи (%s) — торговля не запустится",
        data_dir.path, data_dir.error,
    )
elif data_dir.fresh:
    logger.warning("папка данных %s новая: истории нет. Если она была — том не подключился", data_dir.path)
configure_journal(journal_path(current_network()))
if data_dir.writable:
    # Все записи охотника, задач и сторожей — в файл, общий для сетей: сеть
    # стоит в каждой строке
    tradelog.configure(Path(data_dir.path) / "trade.log")
    # Порции с ценами каждой ноги — тоже общий файл, сеть в каждой строке
    fills_journal.configure(Path(data_dir.path) / "fills.jsonl")
configure_guard_store(guards_path(current_network()))
activation.configure(get_settings().role, data_dir.path if data_dir.writable else None)
if data_dir.writable:
    state.configure(Path(data_dir.path) / f"state-{current_network()}.sqlite")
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
app.include_router(portfolio.router)
app.include_router(network.router)
app.include_router(universe.router)
app.include_router(funding.router)
app.include_router(basis.router)
app.include_router(admin.router)


@app.get("/api/health")
async def health() -> dict:
    testnet = not is_mainnet()
    data = storage.status()
    return {
        "status": "ok" if data is None or data.writable else "degraded",
        # Путь и ошибку не прячем: health открыт без токена, но путь внутри
        # контейнера ничего чувствительного не раскрывает, а без него не понять,
        # что сломалось
        "data": (
            {"path": data.path, "writable": data.writable, "fresh": data.fresh, "error": data.error}
            if data is not None
            else None
        ),
        "network": current_network(),
        **{
            name: {"testnet": testnet, "keys": get_adapter(name).has_credentials}
            for name in list_adapters()
        },
    }
