"""Подпись Aster V3: домен EIP-712 своей сети."""

from __future__ import annotations

import eth_account.messages as messages
from eth_account import Account

from app.exchanges import aster

KEY = "0x" + "11" * 32


async def test_each_network_signs_with_its_own_chain_id(monkeypatch):
    """С chainId тестнета боевой Aster отвечает «Signature check failed»."""
    seen: list[int] = []
    original = messages.encode_typed_data

    def spy(full_message):
        seen.append(full_message["domain"]["chainId"])
        return original(full_message=full_message)

    monkeypatch.setattr(messages, "encode_typed_data", spy)
    signer = Account.from_key(KEY).address

    for testnet in (True, False):
        adapter = aster.AsterFutures(signer=signer, private_key=KEY, testnet=testnet)
        assert "&signature=0x" in adapter._sign({"symbol": "BTCUSDT"})
        await adapter.close()

    assert seen == [aster.CHAIN_ID_TESTNET, aster.CHAIN_ID_MAINNET] == [714, 1666]
    assert aster.EIP712_TYPED_DATA["domain"]["chainId"] == 714, "общий шаблон домена не должен меняться"
