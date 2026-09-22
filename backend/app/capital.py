"""Капитал по всем биржам: сколько денег, сколько в позициях, где тесно.

Связка держит две ноги на разных биржах. Прибыль одной ноги и убыток другой
в сумме почти ноль, но деньги от этого не перетекают: убыточная нога ест
маржу своей биржи, а прибыль копится на чужой. 22.09.2026 по BTWUSDT на
Binance было свободно 10 USDT из 69 при целой связке, и дальнейший рост
цены повёл бы Binance-ногу к ликвидации. Поэтому здесь не только суммы, но
и предупреждения по биржам с подсказкой, откуда перевести маржу.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal

from .exchanges import AccountSummary, ExchangeError, get_adapter, list_adapters

ZERO = Decimal(0)
HUNDRED = Decimal(100)
# Свободной маржи меньше этой доли капитала — тесно: новый вход не встанет, а
# рост убытка быстро доедает остаток
LOW_FREE_PCT = Decimal(20)
# После перевода у биржи должно остаться свободным не меньше этой доли
TARGET_FREE_PCT = Decimal(35)
# Поддерживающая маржа съела больше этой доли капитала — близко к ликвидации
HIGH_MAINT_PCT = Decimal(50)


@dataclass
class VenueCapital:
    exchange: str
    account: AccountSummary | None
    notional: Decimal = ZERO        # сумма |qty|·mark по позициям биржи
    positions: int = 0
    error: str | None = None

    @property
    def free_pct(self) -> Decimal | None:
        a = self.account
        if a is None or a.equity <= 0:
            return None
        return a.available / a.equity * HUNDRED

    @property
    def leverage(self) -> Decimal | None:
        a = self.account
        if a is None or a.equity <= 0:
            return None
        return self.notional / a.equity


@dataclass
class Transfer:
    source: str
    target: str
    amount: Decimal
    reason: str


@dataclass
class Capital:
    venues: list[VenueCapital]
    warnings: list[str] = field(default_factory=list)
    transfers: list[Transfer] = field(default_factory=list)

    def _sum(self, attr: str) -> Decimal:
        return sum((getattr(v.account, attr) for v in self.venues if v.account), ZERO)

    @property
    def wallet(self) -> Decimal:
        return self._sum("wallet")

    @property
    def unrealized(self) -> Decimal:
        return self._sum("unrealized")

    @property
    def equity(self) -> Decimal:
        return self._sum("equity")

    @property
    def available(self) -> Decimal:
        return self._sum("available")

    @property
    def used(self) -> Decimal:
        return self._sum("used")

    @property
    def notional(self) -> Decimal:
        """Номинал всех ног: у связки обе ноги, поэтому вдвое больше её размера."""
        return sum((v.notional for v in self.venues), ZERO)

    @property
    def leverage(self) -> Decimal | None:
        return None if self.equity <= 0 else self.notional / self.equity


async def _venue(name: str) -> VenueCapital:
    adapter = get_adapter(name)
    try:
        account, positions = await asyncio.gather(adapter.account_summary(), adapter.positions())
    except ExchangeError as exc:
        return VenueCapital(exchange=name, account=None, error=str(exc))
    held = [p for p in positions if p.qty != 0]
    return VenueCapital(
        exchange=name,
        account=account,
        notional=sum((abs(p.qty) * p.mark_price for p in held), ZERO),
        positions=len(held),
    )


def assess(venues: list[VenueCapital]) -> Capital:
    """Предупреждения и подсказка, откуда перевести маржу."""
    cap = Capital(venues=venues)
    for v in venues:
        if v.error:
            cap.warnings.append(f"{v.exchange}: счёт не получен — {v.error}")
            continue
        a = v.account
        ratio = a.maintenance_ratio if a else None
        if ratio is not None and ratio >= HIGH_MAINT_PCT:
            cap.warnings.append(
                f"{v.exchange}: поддерживающая маржа съела {ratio:.0f}% капитала — близко к ликвидации"
            )
        free = v.free_pct
        if free is not None and free < LOW_FREE_PCT and v.positions:
            cap.warnings.append(
                f"{v.exchange}: свободно {a.available:.2f} USDT — {free:.0f}% капитала. "
                "Убыток ноги ест маржу этой биржи, а прибыль связки лежит на другой"
            )

    # Кому не хватает до целевой доли свободного и кто может отдать, не
    # опускаясь ниже неё сам. Счета не трогаем — ведём остатки отдельно
    def room(v: VenueCapital) -> Decimal:
        a = v.account
        return a.available - a.equity * TARGET_FREE_PCT / HUNDRED

    with_account = [v for v in venues if v.account and v.account.equity > 0]
    spare = {v.exchange: room(v) for v in with_account if room(v) > 0}
    for v in with_account:
        free = v.free_pct
        if free is None or free >= LOW_FREE_PCT or not v.positions:
            continue
        need = -room(v)
        for donor in sorted(spare, key=spare.get, reverse=True):
            if donor == v.exchange or need <= 0:
                continue
            amount = min(need, spare[donor]).quantize(Decimal(1))
            if amount <= 0:
                continue
            cap.transfers.append(Transfer(
                source=donor, target=v.exchange, amount=amount,
                reason=f"поднять свободную маржу {v.exchange} до {TARGET_FREE_PCT:.0f}% капитала",
            ))
            spare[donor] -= amount
            need -= amount
    return cap


async def capital() -> Capital:
    names = [
        n for n in list_adapters()
        if get_adapter(n).has_credentials and not get_adapter(n).read_only
    ]
    venues = list(await asyncio.gather(*(_venue(n) for n in names)))
    return assess(venues)
