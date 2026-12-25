"""可編程的離線假交易所，記錄所有呼叫供斷言。"""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from spark.agent_authz import AgentApproval
from spark.exchange.base import (
    ExchangeAdapter, Order, BuilderCode, Fill, TxResult, OrderResult,
    OpenOrder, Position, AccountSnapshot, AccountTotal, EquityView, UserFill, LedgerFlow,
)

_DEFAULT_SIZE_DECIMALS = 4


class FakeAdapter(ExchangeAdapter):
    """離線假交易所（Phase 1：單 builder、單帳號）。

    刻意用單一狀態槽，非 per-builder/per-user map —— Phase 1 範圍只有一個 builder
    與一個帳號（多客戶為 non-goal）。多情境測試請各自 new 一個 FakeAdapter。
    需要 builder／user 帳號餘額不同的測試，用 `account_values`（address→Decimal 的
    明確 escape hatch）覆蓋個別地址；未列在 `account_values` 裡的地址回退到單一槽
    `account_value`。
    `approve_builder_fee` 不解析 max_rate，固定把 _max_fee 設為 100（代表 0.1% 上限）；
    max_rate 原值仍記錄在 self.calls 供斷言。

    讀側（open_orders/positions/account/equity/fills/mids/sz_decimals）皆為單一狀態槽
    的注入值，與地址無關 —— Phase 1 單帳號範圍不需要 per-address map。`account`/`equity`
    未注入時回傳全零值（而非 None），讓呼叫端不必額外判空。
    """
    def __init__(self, account_value=Decimal("0"), seeded_fills=None, account_values=None,
                 open_orders=(), positions=(), account=None, equity=None, fills=(),
                 mids=None, sz_decimals=None, daily_abs_pnl=(),
                 cancel_ok=True, modify_ok=True, market_open_ok=True,
                 close_reduce_only_ok=True, update_leverage_ok=True, extra_agents=(),
                 extra_agent_names=None, extra_agent_valid_until_ms=None,
                 user_abstraction="disabled", ledger_flows=None, active_asset_leverage=None,
                 referred_by=None, referred_by_raises=None,
                 set_referrer_result=None, set_referrer_raises=None,
                 account_totals=None, account_states=None):
        self._account_value = Decimal(account_value)
        self._account_values = dict(account_values or {})
        self._max_fee = 0
        self._accrued = Decimal("0")
        # 鏈上 extraAgents 模擬（小寫正規化，同 HyperliquidAdapter.query_agent_addresses）；
        # onboarding 的 drift 測試用此注入「目前有效的 agent 地址」。
        self._extra_agents = [a.lower() for a in extra_agents]
        # 位址（小寫）→ 登記名／到期時刻 ms；未列者 name=""、valid_until_ms=None。
        self._extra_agent_names = {a.lower(): n for a, n in (extra_agent_names or {}).items()}
        self._extra_agent_valid_until_ms = {
            a.lower(): v for a, v in (extra_agent_valid_until_ms or {}).items()}
        # account abstraction 模式。預設 "disabled" ＝ HL 的 standard 模式（我方
        # builder 位址目前的實測值），也就是**合規**的那一邊——預設合規讓既有測試
        # 不必逐一注入；不合規的情境由測試顯式設定，才看得出是刻意的。
        self._user_abstraction = user_abstraction
        self._seeded_fills = list(seeded_fills or [])
        self.calls = defaultdict(list)
        self._open_orders = list(open_orders)
        self._positions = list(positions)
        self._account = account or AccountSnapshot(
            account_value=Decimal("0"), total_margin_used=Decimal("0"),
            withdrawable=Decimal("0"), total_ntl_pos=Decimal("0"))
        # 依位址（小寫比對）覆寫：account_states 有該位址就回它、否則回上面的單一 `_account`；
        # account_totals 查無該位址 → ValueError（與真 adapter 的「查無資料點」同語意）。
        self._account_states = {a.lower(): v for a, v in (account_states or {}).items()}
        self._account_totals = {a.lower(): v for a, v in (account_totals or {}).items()}
        self._equity = equity or EquityView(current=Decimal("0"), recent_peak=Decimal("0"))
        self._fills = list(fills)
        self._mids = dict(mids or {})
        self._sz_decimals = dict(sz_decimals or {})
        self._daily_abs_pnl = list(daily_abs_pnl or [])
        # 申贖流量：預設 ([], [])；否則存 tuple 原樣回傳。
        self._ledger_flows = ledger_flows if ledger_flows is not None else ([], [])
        # 槓桿查詢：dict {coin: (leverage, is_cross)} 或 None（查無 coin → raise）。
        self._active_asset_leverage = dict(active_asset_leverage or {})
        # referral opt-in（2026-09-19）：鏈上目前推薦碼的注入值；預設 None（尚無推薦人）。
        self._referred_by = referred_by
        self._referred_by_raises = referred_by_raises
        # set_referrer 的注入回應；預設成功（同 testnet 實測的 ok 回應形狀）。
        self._set_referrer_result = set_referrer_result or {
            "status": "ok", "response": {"type": "default"}}
        self._set_referrer_raises = set_referrer_raises
        # writes（M1 補齊）：可注入的成功/失敗結果，預設成功。
        self._cancel_ok = cancel_ok
        self._modify_ok = modify_ok
        self._market_open_ok = market_open_ok
        self._close_reduce_only_ok = close_reduce_only_ok
        self._update_leverage_ok = update_leverage_ok

    def get_account_value(self, address: str) -> Decimal:
        return self._account_values.get(address, self._account_value)

    def query_max_builder_fee(self, user: str, builder: str) -> int:
        return self._max_fee

    def query_builder_accrued(self, builder: str) -> Decimal:
        return self._accrued

    def query_agent_addresses(self, user: str) -> list[str]:
        self.calls["query_agent_addresses"].append({"user": user})
        return list(self._extra_agents)

    def query_agents(self, user: str) -> list[AgentApproval]:
        self.calls["query_agents"].append({"user": user})
        return [AgentApproval(address=a, name=self._extra_agent_names.get(a, ""),
                              valid_until_ms=self._extra_agent_valid_until_ms.get(a))
                for a in self._extra_agents]

    def query_user_abstraction(self, user: str) -> str:
        self.calls["query_user_abstraction"].append({"user": user})
        return self._user_abstraction

    def fetch_builder_fills(self, builder: str, day: date) -> list[Fill]:
        return list(self._seeded_fills)

    def approve_builder_fee(self, main_signer, builder, max_rate) -> TxResult:
        self.calls["approve_builder_fee"].append(
            {"main_signer": main_signer, "builder": builder, "max_rate": max_rate})
        self._max_fee = 100  # 固定代表 0.1%；不解析 max_rate（見 class docstring）
        return TxResult(ok=True, raw={"status": "ok"})

    def approve_agent(self, main_signer, agent_name) -> TxResult:
        self.calls["approve_agent"].append(
            {"main_signer": main_signer, "agent_name": agent_name})
        return TxResult(ok=True, raw={"status": "ok"}, agent_key="0x" + "ab" * 32)

    def place_order(self, agent_signer, order: Order, builder: BuilderCode) -> OrderResult:
        self.calls["place_order"].append(
            {"agent_signer": agent_signer, "order": order, "builder": builder})
        if order.trigger_px is not None:
            # 觸發單掛上後未成交：不累計 builder fee。
            return OrderResult(ok=True, filled_size=Decimal("0"), avg_px=Decimal("0"),
                               raw={"status": "waitingForTrigger"})
        notional = order.size * order.limit_px
        self._accrued += notional * Decimal(builder.f) / Decimal(100000)  # f/1000 % = f/100000
        return OrderResult(ok=True, filled_size=order.size, avg_px=order.limit_px,
                           raw={"status": "filled"})

    def cancel_order(self, agent_signer, coin: str, oid: int) -> bool:
        self.calls["cancel_order"].append({"agent_signer": agent_signer, "coin": coin, "oid": oid})
        return self._cancel_ok

    def modify_order(self, agent_signer, oid: int, order: Order) -> bool:
        self.calls["modify_order"].append({"agent_signer": agent_signer, "oid": oid, "order": order})
        return self._modify_ok

    def market_open(self, agent_signer, coin: str, is_buy: bool, size: Decimal,
                    slippage: Decimal, builder: BuilderCode) -> OrderResult:
        self.calls["market_open"].append({
            "agent_signer": agent_signer, "coin": coin, "is_buy": is_buy, "size": size,
            "slippage": slippage, "builder": builder})
        mid = self._mids.get(coin, Decimal("0"))
        ok = self._market_open_ok
        return OrderResult(ok=ok, filled_size=size if ok else Decimal("0"),
                           avg_px=mid, raw={"status": "ok" if ok else "err"})

    def close_reduce_only(self, agent_signer, coin: str, is_buy: bool, size: Decimal,
                          slippage: Decimal, builder: BuilderCode) -> OrderResult:
        self.calls["close_reduce_only"].append({
            "agent_signer": agent_signer, "coin": coin, "is_buy": is_buy, "size": size,
            "slippage": slippage, "builder": builder})
        if coin not in self._mids:
            return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"),
                               raw={"error": f"no mid for {coin}"})
        ok = self._close_reduce_only_ok
        return OrderResult(ok=ok, filled_size=size if ok else Decimal("0"),
                           avg_px=self._mids[coin], raw={"status": "ok" if ok else "err"})

    def update_leverage(self, agent_signer, coin: str, leverage: int, is_cross: bool) -> bool:
        self.calls["update_leverage"].append({
            "agent_signer": agent_signer, "coin": coin, "leverage": leverage, "is_cross": is_cross})
        return self._update_leverage_ok

    # --- reads（copytrade M1）---
    def get_open_orders(self, address: str) -> list[OpenOrder]:
        self.calls["get_open_orders"].append({"address": address})
        return list(self._open_orders)

    def get_positions(self, address: str) -> list[Position]:
        self.calls["get_positions"].append({"address": address})
        return list(self._positions)

    def account_is_flat(self, address: str) -> bool:
        self.calls["account_is_flat"].append({"address": address})
        return not any(p.szi != 0 for p in self._positions) and not self._open_orders

    def get_account_state(self, address: str) -> AccountSnapshot:
        self.calls["get_account_state"].append({"address": address})
        return self._account_states.get(address.lower(), self._account)

    def get_account_total(self, address: str) -> AccountTotal:
        self.calls["get_account_total"].append({"address": address})
        total = self._account_totals.get(address.lower())
        if total is None:
            raise ValueError("FakeAdapter 查無該位址的 account_totals")
        return total

    def get_equity_view(self, address: str) -> EquityView:
        self.calls["get_equity_view"].append({"address": address})
        return self._equity

    def get_user_fills(self, address: str, start: datetime, end: datetime) -> list[UserFill]:
        self.calls["get_user_fills"].append({"address": address, "start": start, "end": end})
        return list(self._fills)

    def get_all_mids(self) -> dict[str, Decimal]:
        self.calls["get_all_mids"].append({})
        return dict(self._mids)

    def get_size_decimals(self, coin: str) -> int:
        self.calls["get_size_decimals"].append({"coin": coin})
        return self._sz_decimals.get(coin, _DEFAULT_SIZE_DECIMALS)

    def get_daily_abs_pnl(self, address: str) -> list[Decimal]:
        self.calls["get_daily_abs_pnl"].append({"address": address})
        return list(self._daily_abs_pnl)

    def get_ledger_flows(self, address: str, start_ms: int, *,
                         basis: str = "perp") -> tuple[list[LedgerFlow], list[str]]:
        # basis 另記一份：既有斷言比對整個 calls["get_ledger_flows"] 的 dict 形狀，不能加鍵。
        # 回傳值固定（不依 basis 過濾）；依 basis 過濾的語意由 ledger_flows 與 Hyperliquid 測試守。
        self.calls["get_ledger_flows"].append({"address": address, "start_ms": start_ms})
        self.calls["get_ledger_flows_basis"].append(basis)
        return self._ledger_flows

    def get_active_asset_leverage(self, address: str, coin: str) -> tuple[int, bool]:
        self.calls["get_active_asset_leverage"].append({"address": address, "coin": coin})
        if coin not in self._active_asset_leverage:
            raise ValueError(f"activeAssetData 回應形狀不符（coin={coin}）: coin not in registry")
        return self._active_asset_leverage[coin]

    def query_referred_by(self, user: str) -> str | None:
        self.calls["query_referred_by"].append({"user": user})
        if self._referred_by_raises is not None:
            raise self._referred_by_raises
        return self._referred_by

    def rebind_agent_signer(self, signer) -> None:
        # 記錄被換上的 signer 位址（只記位址，不留 signer 物件）。
        self.calls["rebind_agent_signer"].append({"address": getattr(signer, "address", None)})

    def set_referrer(self, code: str) -> TxResult:
        self.calls["set_referrer"].append({"code": code})
        if self._set_referrer_raises is not None:
            raise self._set_referrer_raises
        res = self._set_referrer_result
        return TxResult(ok=res.get("status") == "ok", raw=res)
