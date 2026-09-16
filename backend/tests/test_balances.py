"""Баланс: реальные активы кошелька, а не маржа, пересчитанная в каждую монету."""

from __future__ import annotations

from decimal import Decimal

from app.exchanges.base import parse_balances

D = Decimal


def row(asset: str, wallet: str, available: str) -> dict:
    return {
        "accountAlias": "x", "asset": asset, "balance": wallet, "crossWalletBalance": wallet,
        "crossUnPnl": "0", "availableBalance": available, "maxWithdrawAmount": wallet, "marginAvailable": True,
    }


def test_only_assets_actually_in_the_wallet_are_shown():
    """Ответ субаккаунта Aster со 100 USDT в режиме нескольких активов."""
    data = [
        row("CDL", "0.00000000", "15084.52587827"),
        row("ASTER", "0.00000000", "121.82302612"),
        row("BTC", "0.00000000", "0.00125600"),
        row("USDT", "100.00000000", "99.98000280"),
    ]
    assert parse_balances(data) == {"USDT": D("99.98000280")}


def test_usdt_margin_is_kept_even_when_the_wallet_holds_another_asset():
    """Маржа из USDC — а бюджет охотника смотрит на доступное в USDT."""
    data = [row("USDC", "50", "49.9"), row("USDT", "0", "49.8")]
    assert parse_balances(data) == {"USDC": D("49.9"), "USDT": D("49.8")}


def test_garbage_is_ignored():
    assert parse_balances({"code": -1000}) == {}
    assert parse_balances([{"balance": "1"}]) == {}
