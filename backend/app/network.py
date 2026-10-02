"""Сеть, в которой работает терминал: тестовая или боевая.

Сеть одна на весь процесс, а не своя у каждой биржи. Смешанный режим —
боевой Binance против тестового Aster — не имеет смысла: спред между
настоящим рынком и синтетическим оказался бы дрейфом синтетики, а не
расхождением рынков. Ровно это мы и ловили на тестнете, приняв дрейф Binance
testnet за спред.

Выбор не переживает перезапуск: процесс всегда стартует в сети из настройки
`NETWORK` (по умолчанию тестовой). Проснуться после падения в боевой сети,
не заметив этого, хуже, чем переключиться заново.

Пока сеть переключается, ничего торгового не запускается. Между проверкой
«ничего не работает» и сменой сети есть ожидание — закрываются клиенты бирж, —
и раньше в этот момент другой запрос мог запустить задачу на адаптерах,
которые вот-вот сменятся. Каждая задача и сторож к тому же помнят свою сеть и
в чужой ордер не поставят.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from . import history, journal, state
from .config import get_settings

Network = Literal["testnet", "mainnet"]
NETWORKS: tuple[Network, ...] = ("testnet", "mainnet")

_current: Network | None = None
_switching = False


def current() -> Network:
    global _current
    if _current is None:
        configured = get_settings().network.lower()
        _current = "mainnet" if configured == "mainnet" else "testnet"
    return _current


def is_mainnet() -> bool:
    return current() == "mainnet"


def journal_path(network: Network) -> Path:
    """Журнал у каждой сети свой.

    Круги тестнета и боя складывать нельзя по той же причине, что круги
    следопыта с настоящими: получился бы итог, которого не было.
    """
    base = Path(get_settings().journal_path)
    return base.with_name(f"{base.stem}-{network}{base.suffix}")


def guards_path(network: Network) -> Path:
    """Сохранённые сторожа — тоже свои у каждой сети: позиции там разные."""
    base = Path(get_settings().journal_path)
    return base.with_name(f"guards-{network}.json")


class SwitchRefused(Exception):
    """Переключаться сейчас нельзя — что-то работает в текущей сети."""


def ensure_can_start(what: str) -> None:
    """Отказывает в запуске торговли, пока сеть переключается или некуда писать.

    Без папки данных не сохранятся журнал и сторожа: позиция, открытая сейчас,
    осталась бы без защиты после первого же перезапуска.
    """
    from . import activation, storage

    if _switching:
        raise SwitchRefused(f"идёт переключение сети — {what} сейчас не запустить")
    if not activation.is_active():
        # Запасной экземпляр не торгует: два активных означали бы двух сторожей
        # на одной позиции и два закрытия подряд
        raise SwitchRefused(
            f"экземпляр {activation.role()} в режиме ожидания — {what} запускает тот, кто работает"
        )
    data = storage.status()
    if data is not None and not data.writable:
        raise SwitchRefused(
            f"папка данных {data.path} недоступна для записи ({data.error}) — {what} не запустить: "
            "не сохранятся журнал и сторожа"
        )


def busy_reasons() -> list[str]:
    """Что мешает переключиться.

    Охотник, сторож или задача живут в памяти и ходят к биржам текущей сети.
    После переключения сторож спросил бы позицию уже в другой сети, увидел бы
    пустоту и решил бы, что её закрыли, — а настоящая позиция осталась бы без
    защиты. Поэтому сначала всё останавливается, потом меняется сеть.
    """
    from .executor import list_jobs
    from .hunter import HunterStatus, list_hunters
    from .protection import GuardStatus, list_guards

    reasons = []
    if _switching:
        reasons.append("сеть уже переключается")
    hunting = [h for h in list_hunters() if h.status is HunterStatus.HUNTING]
    if hunting:
        reasons.append(f"идёт охота ({len(hunting)})")
    watching = [
        g for g in list_guards() if g.status in (GuardStatus.WATCHING, GuardStatus.CLOSING)
    ]
    if watching:
        reasons.append(f"стоят сторожа: {', '.join(g.config.symbol for g in watching)}")
    running = [j for j in list_jobs() if j.status.value in ("WAITING", "FILLING")]
    if running:
        reasons.append(f"выполняются задачи: {', '.join(j.config.symbol for j in running)}")
    return reasons


async def switch(target: Network) -> Network:
    """Переключает сеть. Бросает SwitchRefused, если что-то работает."""
    global _current, _switching
    if target not in NETWORKS:
        raise ValueError(f"неизвестная сеть: {target}")
    if target == current():
        return target

    reasons = busy_reasons()
    if reasons:
        raise SwitchRefused("; ".join(reasons))

    from .exchanges import close_all
    from .pnl import _price_cache
    from .protection import configure_store, restore_guards
    from .scanner import _price_cache as scanner_prices
    from .scanner import _symbols_cache
    from .spread import _funding_cache

    # Флаг ставится до первого ожидания: между проверкой выше и ним нет ни
    # одного await, значит никто не успеет вклиниться.
    _switching = True
    try:
        # Клиенты и стримы смотрят в хосты старой сети — закрываем, новые
        # построятся при первом обращении уже с адресами новой. Широкий отбор
        # опрашивает биржи сам — его останавливаем раньше клиентов.
        from .prescreen import stop_all as stop_prescreens

        await stop_prescreens()
        await close_all()
        _current = target
        # История графика, курсы, фандинг и список пар — данные другого рынка.
        # Список пар живёт в кэше десять минут, и без очистки сканер после
        # переключения на бой показывал 17 пар тестнета вместо 396 боевых.
        history.reset()
        _price_cache.clear()
        scanner_prices.clear()
        _symbols_cache.clear()
        _funding_cache.clear()
        journal.configure(journal_path(target))
        configure_store(guards_path(target))
        # Коридоры TP/SL — свои у каждой сети
        from . import brackets

        brackets.load()
        # Состояние охот и задач у каждой сети своё
        state.configure(Path(get_settings().journal_path).parent / f"state-{target}.sqlite")
    finally:
        _switching = False
    # Сторожа этой сети, оставшиеся с прошлого раза, снова берут свои позиции
    restore_guards()
    if get_settings().resume_on_start:
        from .executor import resume_jobs
        from .hunter import resume_hunters

        resume_hunters()
        resume_jobs()
    # История фандинга у каждой сети своя — начать собирать новую сразу
    from .funding_farm import collector

    collector.wake()
    return target
