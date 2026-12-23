"""進程內換簽章者的三個落點（plan 2026-12-24 Task 5 第 1、2 點）：
HyperliquidAdapter.rebind_agent_signer（含 ResilientExchange 包裝層）、FakeAdapter、ActionExecutor。

⭐ 最重要的一條：adapter 持有的是 `ResilientExchange` 包裝物件，對它 setattr 不會動到內層 SDK
Exchange 的 wallet——`test_rebind_changes_the_inner_sdk_wallet_not_just_the_wrapper` 釘住這個陷阱。
"""
from decimal import Decimal
from types import SimpleNamespace

import pytest

from spark.copytrade.config import CopySettings
from spark.copytrade.executor import ActionExecutor
from spark.exchange.base import BuilderCode
from spark.exchange.fakes import FakeAdapter
from spark.exchange.hyperliquid import HyperliquidAdapter
from spark.resilience import ResilientExchange

A = SimpleNamespace(address="0x" + "a" * 40)
B = SimpleNamespace(address="0x" + "b" * 40)


class _SDK:
    def __init__(self, wallet):
        self.wallet = wallet
        self.signed_by: list[str] = []

    def order(self, *a, **k):
        self.signed_by.append(self.wallet.address)
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 1}}]}}}


class _Info:
    def meta(self):
        return {"universe": [{"name": "ETH", "szDecimals": 4}]}


def _order():
    from spark.exchange.base import Order
    return Order(coin="ETH", is_buy=True, size=Decimal("1"), limit_px=Decimal("2000"),
                 tif="Gtc", reduce_only=False)


def test_rebind_changes_the_inner_sdk_wallet_not_just_the_wrapper():
    sdk = _SDK(A)
    adapter = HyperliquidAdapter("mainnet", info=_Info(), exchange=sdk)   # 內部會包 ResilientExchange
    assert isinstance(adapter._exchange, ResilientExchange)
    adapter.rebind_agent_signer(B)
    assert sdk.wallet is B                                  # ⭐ 內層真的換了
    assert "wallet" not in vars(adapter._exchange)          # 沒有在包裝物件上長出影子屬性
    adapter.place_order(A, _order(), BuilderCode(b="0x" + "1" * 40, f=10))
    assert sdk.signed_by == [B.address]                     # 簽章者是新的（參數傳的舊 signer 被忽略）


def test_rebind_without_exchange_raises():
    adapter = HyperliquidAdapter("mainnet", info=_Info(), exchange=None)
    with pytest.raises(RuntimeError):
        adapter.rebind_agent_signer(B)


def test_fake_adapter_records_rebound_address():
    f = FakeAdapter()
    f.rebind_agent_signer(B)
    assert f.calls["rebind_agent_signer"] == [{"address": B.address}]


def test_executor_rebind_signer_changes_what_adapter_receives():
    adapter = FakeAdapter()
    ex = ActionExecutor(adapter, A, BuilderCode(b="0x" + "1" * 40, f=10), live=True,
                        my_address="0x" + "9" * 40, settings=CopySettings())
    ex.cancel("ETH", 1)
    ex.rebind_signer(B)
    ex.cancel("ETH", 2)
    # FakeAdapter.cancel_order 記錄收到的 agent_signer
    signers = [c["agent_signer"] for c in adapter.calls["cancel_order"]]
    assert signers == [A, B]
