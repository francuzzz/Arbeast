"""Дымовой тест: публичные эндпоинты обеих тестовых сетей + проверка подписи Aster.

Запуск:  .venv/bin/python backend/smoke_test.py
Ключи не нужны — приватные вызовы здесь не дёргаются.
"""

import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from app.exchanges.aster import EIP712_TYPED_DATA, AsterFutures  # noqa: E402
from app.exchanges.binance import BinanceFutures  # noqa: E402


async def check(adapter, symbol: str) -> None:
    name = adapter.name
    markets = await adapter.load_markets()
    print(f"\n=== {name} ===")
    print(f"  инструментов: {len(markets)}")
    if symbol not in markets:
        print(f"  !! {symbol} не найден")
        return
    m = markets[symbol]
    t = await adapter.ticker(symbol)
    book = await adapter.order_book(symbol, 5)
    print(f"  {symbol}: tick={m.tick_size} step={m.step_size} minNotional={m.min_notional}")
    print(f"  цена={t.price}  bid={book.best_bid}  ask={book.best_ask}")

    # округление под фильтры биржи
    raw_price = t.price * Decimal("0.995")
    price = m.round_price(raw_price)
    qty = m.round_qty(m.min_notional * Decimal("2") / price)
    err = m.validate(price, qty)
    print(f"  пробный ордер: price={price} qty={qty} -> {err or 'проходит фильтры'}")


def check_aster_signature() -> None:
    """Подпись считается локально по тестовому ключу из документации Aster."""
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    key = "0x4fd0a42218f3eae43a6ce26d22544e986139a01e5b34a62db53757ffca81bae1"
    expected_signer = "0x21cF8Ae13Bb72632562c6Fff438652Ba1a151bb0"
    typed = {**EIP712_TYPED_DATA, "message": {"msg": "symbol=BTCUSDT&side=BUY"}}
    signed = Account.sign_message(encode_typed_data(full_message=typed), private_key=key)
    recovered = Account.recover_message(encode_typed_data(full_message=typed), signature=signed.signature)
    print("\n=== aster EIP-712 ===")
    print(f"  адрес ключа из доков: {Account.from_key(key).address}")
    print(f"  ожидаемый signer:     {expected_signer}")
    print(f"  recover(signature):   {recovered}")
    ok = recovered.lower() == expected_signer.lower()
    print(f"  подпись восстанавливается в signer: {'OK' if ok else 'FAIL'}")


async def main() -> None:
    binance = BinanceFutures(testnet=True)
    aster = AsterFutures(testnet=True)
    try:
        await check(binance, "BTCUSDT")
        await check(aster, "BTCUSDT")
    finally:
        await binance.close()
        await aster.close()
    check_aster_signature()


if __name__ == "__main__":
    asyncio.run(main())
