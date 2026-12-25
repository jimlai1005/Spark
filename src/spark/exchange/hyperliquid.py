"""hyperliquid-python-sdk 實作。Info/Exchange 可注入以便測試。
方法名以 Task 0 findings 為準。"""
import logging
import urllib.request
import urllib.error
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, Context, ROUND_HALF_EVEN
from spark.agent_authz import AgentApproval, parse_extra_agents
from spark.config import CSV_BASE_URLS
from spark.exchange.base import (
    USER_FILLS_PAGE_LIMIT, ExchangeAdapter, FillsTruncatedError, Order, BuilderCode,
    Fill, TxResult, OrderResult, Signer,
    OpenOrder, Position, AccountSnapshot, AccountTotal, EquityView, UserFill, LedgerFlow,
)
from spark.exchange.csv_fills import parse_builder_fills
from spark.exchange.ledger_flows import signed_flow, flow_anomaly
from spark.resilience import ResilientExchange

logger = logging.getLogger(__name__)


class HyperliquidAdapter(ExchangeAdapter):
    # HL 價格規則有兩條，兩條都要滿足，否則交易所拒單（`Order has invalid price`）：
    #   1. 最多 5 位有效數字（significant figures）。
    #   2. 小數位數 ≤ 6 − szDecimals（perp）／8 − szDecimals（spot）。
    # 對高價幣（如 ETH 數千元）第 2 條通常不會收緊第 1 條算出的結果，但低價幣
    # （szDecimals 小、單價 < 1）常見「5 sf 後小數位仍超標」——2026-09-29 PUMP
    # （szDecimals=0）平倉單事故即此根因：0.004752 × 0.95 = 0.0045144 是 7 位小數，
    # 超過 6 − 0 = 6 位上限。SDK 自己的 `_slippage_price`
    # （.venv 內 hyperliquid/exchange.py:132）就是 `round(float(f"{px:.5g}"), 6 - szDecimals)`，
    # 規則等價；tie 情形末位捨入可能與 SDK 差一檔（Decimal 精確值 vs 二進位 float），
    # 兩者皆合法價。
    _PX_CTX = Context(prec=5, rounding=ROUND_HALF_EVEN)

    def __init__(self, network: str, info=None, exchange=None):
        self._network = network
        self._info = info        # hyperliquid.info.Info
        # 所有交易寫入經 resilience 邊界（src/spark/resilience.py）分類重試；
        # 僅當尚未包裝時才包，避免重複呼叫本建構子造成雙層包裝。
        if exchange is not None and not isinstance(exchange, ResilientExchange):
            exchange = ResilientExchange(exchange)
        self._exchange = exchange  # ResilientExchange 包住 hyperliquid.exchange.Exchange
        # get_size_decimals 的 per-coin 快取：None 代表尚未打過 meta()。快取 miss
        # （含首次與查無的 coin）每次都會重打一次 meta() 更新整包（自癒：新幣上市
        # 免重啟）；代價是「不在 universe 的 coin」每次呼叫都多一次 /info。
        # ⚠️ 2026-09-29：_round_px 也讀此快取——送單價捨入依 szDecimals，見該函式。
        self._sz_decimals_cache: dict[str, int] | None = None

    def _round_px(self, coin: str, px: Decimal) -> float:
        """把送單價捨入到 HL 接受的格式：先 5 位有效數字，再夾到該幣小數位上限
        （perp 6 − szDecimals）。規則依據見類別頂端註解。

        本 adapter 只送 perp 單，`max_dec` 固定用 perp 規則（6 − szDecimals），不判斷
        spot。spot 標的不在 `get_size_decimals` 讀的 perp `meta()` universe 內——若
        coin 是 spot（如 "PURR/USDC"、"@85"），`get_size_decimals` 會查無而 raise
        ValueError（fail-loud，不猜測、不給錯的小數位上限）。上游 `copytrade/orders.py`
        與 `copytrade/positions.py` 已用 `_is_spot_coin` 過濾 spot 標的，正常路徑不會
        有 spot coin 走到這裡；本函式不重複做這層過濾（2026-09-29 reviewer 第一輪
        W1/S2：原本在此 import `spark.copytrade.instrument._is_spot_coin` 是死碼＋
        exchange 層依賴 copytrade 層的分層倒置，已移除）。

        trigger（TP/SL）單同樣受這兩條價格規則約束：`place_order` 的觸發單路徑把
        `trigger_px` 與 `limit_px`（市價型的滑點保護價）都經本函式（2026-11-22 起）。
        """
        d = self._PX_CTX.create_decimal(px)
        max_dec = 6 - self.get_size_decimals(coin)
        d = d.quantize(Decimal(1).scaleb(-max_dec), rounding=ROUND_HALF_EVEN)
        return float(d)

    # --- reads ---
    def get_account_value(self, address: str) -> Decimal:
        state = self._info.user_state(address)
        return Decimal(state["marginSummary"]["accountValue"])

    def query_max_builder_fee(self, user: str, builder: str) -> int:
        # Task 0 findings: SDK 無 wrapper，需 raw post（回傳 int，十分之一 bp）
        return int(self._info.post("/info", {"type": "maxBuilderFee",
                                             "user": user, "builder": builder}))

    def query_builder_accrued(self, builder: str) -> Decimal:
        # Task 0 findings: 累計 builder fee = referral state 的 builderRewards
        state = self._info.query_referral_state(builder)
        return Decimal(str(state["builderRewards"]))

    def query_referred_by(self, user: str) -> str | None:
        # referral opt-in plan（2026-09-19）：唯讀查鏈上目前的推薦碼。
        # `referredBy` 為 null（尚無推薦人）或缺鍵一律回 None，不猜測。
        state = self._info.query_referral_state(user)
        rb = state.get("referredBy")
        return str(rb["code"]) if isinstance(rb, dict) and rb.get("code") else None

    def query_user_abstraction(self, user: str) -> str:
        """`userAbstraction` 的原始模式字串（唯讀）。語意見 ABC docstring。

        SDK 有 wrapper：`hyperliquid/info.py:634` 的 `query_user_abstraction_state`
        → `POST /info {"type": "userAbstraction", "user": ...}`（已對照 .venv 內
        原始碼查證，非憑印象）。

        ⭐ 回應形狀防禦：實測回的是裸字串（如 `"disabled"`），但 SDK 的型別註記是
        `Any`。若哪天變成物件，`str(raw)` 會產出 `"{'mode': ...}"` 這種**永遠不合規**
        的字串——方向是安全的（誤報勝於漏報），但訊息會很難懂，所以顯式挑幾個可能的
        鍵；都不中就 raise，由呼叫端轉成「未知 → 告警」。**絕不**回一個預設值：
        對一個會無聲斷掉營收的條件，「查不到就當它沒事」是最糟的失效方向。
        """
        raw = self._info.query_user_abstraction_state(user)
        if isinstance(raw, str):
            return raw
        if isinstance(raw, dict):
            for k in ("userAbstraction", "abstraction", "mode"):
                v = raw.get(k)
                if isinstance(v, str):
                    return v
        raise ValueError(
            f"userAbstraction 回應形狀無法解讀（{type(raw).__name__}）——"
            "不猜測模式，請人工檢查上游 schema")

    def query_agents(self, user: str) -> list[AgentApproval]:
        # SDK 無 wrapper，需 raw post（同 query_max_builder_fee 的 Task 0 findings）。
        # 解析一律交給 agent_authz.parse_extra_agents：同一條鏈上事實（extraAgents）由
        # 兩個獨立模組查詢（本類與 publicapi/hl.py），解讀方式須單一來源才能同基準比對
        # （工程原則 1）。回應非 list → ValueError，不退成空清單（D5）。
        raw = self._info.post("/info", {"type": "extraAgents", "user": user})
        return parse_extra_agents(raw)

    def query_agent_addresses(self, user: str) -> list[str]:
        return [a.address for a in self.query_agents(user)]

    def fetch_builder_fills(self, builder: str, day: date) -> list[Fill]:
        # stats-data S3 key 為小寫；checksum（mixed-case）地址在 URL 上會 403 → 誤判無 fills。
        url = f"{CSV_BASE_URLS[self._network]}/{builder.lower()}/{day:%Y%m%d}.csv.lz4"
        try:
            raw = urllib.request.urlopen(url, timeout=30).read()
        except urllib.error.HTTPError as e:
            # 該日無成交 → S3 回 403/404（無此 key）。視為「無 fills」回空清單，
            # 讓 reconcile 產出 matched=False 的誠實報告，而非拋例外。
            if e.code in (403, 404):
                return []
            raise
        return parse_builder_fills(raw, compressed=True)

    # --- reads（copytrade M1）---
    @staticmethod
    def _tpsl_from_order_type(order_type_name: str) -> str | None:
        # frontendOpenOrders 回應無字面 "tpsl" 鍵（已與 SDK docstring 及 Hyperliquid 官方文件
        # 交叉確認：欄位只有 orderType 這種人類可讀字串，如 "Limit"/"Stop Market"/
        # "Take Profit Limit"）。tpsl 分類需從 orderType 文字判讀衍生，1:1 忠實移植自
        # hl-copytrader src/monitor.py:187-191 的 _parse_orders（含 startswith("tp") 與
        # "sl" in low 兩個析取項——HL 前端若改字串格式，行為須與線上引擎一致）。
        low = order_type_name.lower()
        if "take profit" in low or low.startswith("tp"):
            return "tp"
        if "stop" in low or "sl" in low:
            return "sl"
        return None

    def get_open_orders(self, address: str) -> list[OpenOrder]:
        raw = self._info.frontend_open_orders(address)
        # 「母單未完成的附帶子單」（plan D-P12）：normalTpsl 子單在母單成交前會同時出現在
        # 最上層（與已生效的觸發單長得一樣）與母單的 `children` 內；唯一區別是其 oid 出現在
        # 某張最上層單的 children 裡。先掃一遍收集，再逐單標記。缺鍵或空 → 集合為空。
        child_oids: set = set()
        for o in raw:
            for c in o.get("children") or []:
                if isinstance(c, dict) and c.get("oid") is not None:
                    child_oids.add(c["oid"])
        orders = []
        for o in raw:
            is_trigger = bool(o.get("isTrigger", False))
            order_type_name = o.get("orderType", "Limit")
            orders.append(OpenOrder(
                oid=o["oid"],
                coin=o["coin"],
                is_buy=o["side"] == "B",
                limit_px=Decimal(str(o["limitPx"])),
                sz=Decimal(str(o["sz"])),
                reduce_only=bool(o.get("reduceOnly", False)),
                is_trigger=is_trigger,
                # 非 trigger 一律映射 None（即便 raw 是 "0.0" 或缺鍵）。
                trigger_px=Decimal(str(o.get("triggerPx", "0"))) if is_trigger else None,
                tpsl=self._tpsl_from_order_type(order_type_name) if is_trigger else None,
                # 1:1 hl monitor.py:184-186——非 trigger 恆 False；trigger 看 orderType 字串。
                is_market=("Market" in order_type_name) if is_trigger else False,
                # 1:1 hl monitor.py:205——API tif 欄位，缺鍵/None → "Gtc"。
                tif=o.get("tif") or "Gtc",
                # 下單原量（sz 是剩餘量）；缺鍵 → None，不假造。
                orig_sz=Decimal(str(o["origSz"])) if o.get("origSz") is not None else None,
                # 倉位止盈止損旗標（欄位名經主網 frontendOpenOrders 實測驗證）；缺鍵 → False。
                is_position_tpsl=bool(o.get("isPositionTpsl", False)),
                is_pending_child=o["oid"] in child_oids,
            ))
        return orders

    def get_positions(self, address: str) -> list[Position]:
        state = self._info.user_state(address)
        positions = []
        for item in state.get("assetPositions", []):
            pos = item["position"]
            szi = Decimal(str(pos["szi"]))
            if szi == 0:
                continue
            # SDK 保證存在的欄位一律直接下標：schema 漂移時大聲 KeyError，
            # 絕不靜默給預設值（工程原則 3：財務資料寧可炸不可給錯值）。
            # entryPx 例外——文件記載可為 None（合法值），顯式映射 Decimal("0")。
            leverage = pos["leverage"]
            entry_px_raw = pos["entryPx"]
            positions.append(Position(
                coin=pos["coin"],
                szi=szi,
                entry_px=Decimal(str(entry_px_raw)) if entry_px_raw is not None else Decimal("0"),
                leverage=int(leverage["value"]),
                is_cross=(leverage["type"] == "cross"),
                unrealized_pnl=Decimal(str(pos["unrealizedPnl"])),
                margin_used=Decimal(str(pos["marginUsed"])),
            ))
        return positions

    def account_is_flat(self, address: str) -> bool:
        """預設永續帳本「無部位且無掛單」的**嚴格**確認（plan 2026-12-24 R27／R28）——**唯讀**。

        與 `get_positions`／`get_open_orders`（交易路徑，寬鬆解析、缺鍵給預設值）刻意分開：
        SDK 對「2xx 但非 JSON」不拋例外而回 `{"error": ...}`，寬鬆解析會把它讀成空清單＝
        假的「已清空」（讀不到 ≠ 沒部位）。這裡必須看到**正面證據**——回應是含 `assetPositions`
        清單與 `marginSummary.accountValue` 的帳戶狀態、掛單是清單——缺任何預期欄位一律
        `ValueError`（訊息只寫哪個欄位不對，不含回應全文）。

        ⭐ 讀取順序（R28）：**先掛單、後部位**。兩次讀取不是同一時間點；若先讀部位、後讀掛單，
        一張殘留掛單在兩次讀取之間成交，會被判成「部位讀取時還沒成交、掛單讀取時已不在」＝
        假的「已清空」。先確認「沒有掛單」之後，既有掛單就不可能再變出部位；後讀的部位看得到
        在那之前成交的一切。兩個回應都必須完整驗證格式後才回傳（掛單非空時仍要讀並驗證帳戶
        狀態；任何一邊格式不對一律 `ValueError`）。

        回 True 若且唯若所有 `szi == 0`（或 `assetPositions` 為空）且掛單清單為空；
        多單、空單、任一部位、任何一張掛單（含觸發單、reduce-only、母單未成交的子單）都是 False。
        範圍：部位＝預設 dex 的永續帳本（與 `get_positions` 同一範圍）；掛單用不帶 dex 的
        `frontendOpenOrders`，**包含客戶自己的現貨掛單**——有現貨掛單時回 False
        （方向是維持大聲，刻意接受）。
        """
        orders = self._info.frontend_open_orders(address)
        if not isinstance(orders, list):
            raise ValueError("frontendOpenOrders 回應不是清單")
        for o in orders:
            if not isinstance(o, dict) or "oid" not in o:
                raise ValueError("frontendOpenOrders 項目缺 oid")
        state = self._info.user_state(address)
        if not isinstance(state, dict):
            raise ValueError("clearinghouseState 回應不是 dict")
        positions = state.get("assetPositions")
        if not isinstance(positions, list):
            raise ValueError("clearinghouseState 缺 assetPositions 清單")
        margin = state.get("marginSummary")
        if not isinstance(margin, dict) or "accountValue" not in margin:
            raise ValueError("clearinghouseState 缺 marginSummary.accountValue")
        has_position = False
        for item in positions:
            if not isinstance(item, dict) or not isinstance(item.get("position"), dict):
                raise ValueError("assetPositions 項目缺 position")
            raw_szi = item["position"].get("szi")
            if isinstance(raw_szi, bool) or not isinstance(raw_szi, (str, int, float)):
                raise ValueError("position.szi 不是數字")
            try:
                szi = Decimal(str(raw_szi))
            except ArithmeticError:           # decimal.InvalidOperation 的基底類別
                raise ValueError("position.szi 不是數字") from None
            if not szi.is_finite():
                raise ValueError("position.szi 不是有限數字")
            if szi != 0:
                has_position = True
        return not has_position and len(orders) == 0

    def get_account_state(self, address: str) -> AccountSnapshot:
        state = self._info.user_state(address)
        ms = state["marginSummary"]
        return AccountSnapshot(
            account_value=Decimal(str(ms["accountValue"])),
            total_margin_used=Decimal(str(ms["totalMarginUsed"])),
            withdrawable=Decimal(str(state["withdrawable"])),
            total_ntl_pos=Decimal(str(ms["totalNtlPos"])),
        )

    def get_equity_view(self, address: str) -> EquityView:
        """回撤判定用 current/recent_peak；同源不變量＝兩者出自單一次 portfolio() 呼叫。

        語意移植自 hl-copytrader src/monitor.py:124-158（get_account_equity），非簡單的
        「單一時間窗序列的 last/max」：portfolio() 回傳 [period, {accountValueHistory:[[ts,val],...]}]
        的清單，涵蓋 day/week/month/allTime 四個時間窗。
        - current = 掃描全部四個時間窗後，時間戳最新那一點的值（不侷限於 day）。
        - recent_peak = 只在 "week" 時間窗序列中取最大值；查無 week 資料則退回 current
          （避免把「沒有 peak 資料」誤判成「peak 低於 current」的假回撤）。
        """
        rows = self._info.portfolio(address)
        total_periods = {"day", "week", "month", "allTime"}
        current = Decimal("0")
        peak = Decimal("0")
        latest_ts = Decimal("-1")
        for row in rows:
            if not (isinstance(row, list) and len(row) == 2
                    and isinstance(row[0], str) and row[0] in total_periods):
                continue
            period, payload = row
            for ts, val in payload.get("accountValueHistory", []):
                v = Decimal(str(val))
                if period == "week":
                    peak = max(peak, v)
                ts_dec = Decimal(str(ts))
                if ts_dec > latest_ts:
                    latest_ts = ts_dec
                    current = v
        if peak <= 0:
            peak = current
        return EquityView(current=current, recent_peak=peak)

    def get_account_total(self, address: str) -> AccountTotal:
        """交易所顯示的帳戶總值：`portfolio` 的 day／week／month／allTime 四個視窗中
        **時間戳最大**的那一點（四個視窗的最後一點是同一個即時值，主網實測）。

        ⚠️ `perpDay`／`perpWeek`／… 視窗是 perp 帳戶淨值（統一帳戶空倉時為 0），**不得納入**
        ——納入就等於把事故根因（perp accountValue 當分母）從後門放回來。

        形狀不對（非 list、四視窗皆無點、點非 [ts, value]、值無法轉有限 Decimal）→
        ValueError，訊息只含問題類別，不夾帶回應內容。絕不回 0 或預設值。
        """
        rows = self._info.portfolio(address)
        if not isinstance(rows, list):
            raise ValueError(f"portfolio 回應形狀無法解讀（{type(rows).__name__}，預期 list）")
        total_periods = {"day", "week", "month", "allTime"}
        best_ts: int | None = None
        best_val: Decimal | None = None
        for row in rows:
            # row[0] 必須是 str 才能做集合比對：不可 hash 的型別（list／dict）直接略過，
            # 否則 `in set` 會丟 TypeError，而呼叫端只接 ValueError。
            if not (isinstance(row, list) and len(row) == 2
                    and isinstance(row[0], str) and row[0] in total_periods):
                continue
            payload = row[1]
            history = payload.get("accountValueHistory") if isinstance(payload, dict) else None
            if history is None:
                continue
            if not isinstance(history, list):
                raise ValueError("portfolio accountValueHistory 形狀無法解讀（非 list）")
            for pt in history:
                if not (isinstance(pt, (list, tuple)) and len(pt) == 2):
                    raise ValueError("portfolio 資料點形狀無法解讀（預期 [ts, value]）")
                try:
                    ts = int(pt[0])
                    v = Decimal(str(pt[1]))
                except (TypeError, ValueError, ArithmeticError):
                    raise ValueError("portfolio 資料點的時間戳或值無法解析") from None
                if not v.is_finite():
                    raise ValueError("portfolio 資料點的值不是有限數")
                if best_ts is None or ts > best_ts:
                    best_ts, best_val = ts, v
        if best_ts is None or best_val is None:
            raise ValueError("portfolio 在 day／week／month／allTime 視窗都查無資料點")
        return AccountTotal(value=best_val, as_of_ms=best_ts)

    _EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

    @staticmethod
    def _to_ms_utc(dt: datetime) -> int:
        # naive datetime 視為 UTC（本 adapter 的呼叫端慣例）；aware datetime 一律先轉 UTC
        # 再取 epoch，避免用本機時區誤解讀。
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # 純整數運算（timedelta // timedelta 精確）：timestamp()*1000 走 float 會有 ±1ms
        # 捨入偏差，違反「無 float 中間值」紅線。
        return (dt - HyperliquidAdapter._EPOCH) // timedelta(milliseconds=1)

    def get_user_fills(self, address: str, start: datetime, end: datetime) -> list[UserFill]:
        """視窗內的成交。**達 API 單次上限即拋 FillsTruncatedError，絕不靜默回傳半份。**

        `userFillsByTime` 單次最多回 `USER_FILLS_PAGE_LIMIT` 筆且不提供「還有更多」
        的旗標，所以「剛好回滿上限」是唯一能觀測到的截斷徵兆——我們把它一律當成
        截斷（回滿上限而恰好沒有第 2001 筆的情形極少，且誤判的代價只是呼叫端說
        「不知道」，遠低於靜默低估的代價）。

        刻意**不做分頁**：分頁需要「回傳依時間升冪」與「以 tid 去重」兩個對 HL API
        的假設，本 repo 全離線測試無法對真實 API 驗證；假設錯的方向是重複計入 ⇒
        換手率分子被**灌大** ⇒ 誤觸成本熔斷 ⇒ 累犯升級 ⇒ 強制平掉客戶部位。
        拿一個未驗證的假設去換「少呼叫幾次」，賠率不對。要拉長窗口請由呼叫端切段。
        """
        raw = self._info.user_fills_by_time(
            address, self._to_ms_utc(start), self._to_ms_utc(end)
        )
        if len(raw) >= USER_FILLS_PAGE_LIMIT:
            # 訊息不含位址／時間戳：見 FillsTruncatedError（避免被誤分類為 transient）。
            raise FillsTruncatedError(
                f"成交查詢回傳筆數達單次上限（{len(raw)} 筆）——視窗內的成交未取全，"
                f"任何以此為分子的計算都會低估；請縮小查詢窗口"
            )
        fills = []
        for f in raw:
            fills.append(UserFill(
                # 純整數 ms→datetime（與 _to_ms_utc 鏡像一致），不走 float 除法。
                time=self._EPOCH + timedelta(milliseconds=f["time"]),
                coin=f["coin"],
                px=Decimal(str(f["px"])),
                sz=Decimal(str(f["sz"])),
                side=f["side"],
                crossed=bool(f["crossed"]),
                oid=f["oid"],
                fee=Decimal(str(f.get("fee", "0"))),
                builder_fee=Decimal(str(f.get("builderFee", "0") or "0")),
                # R-A（2026-08-30 opus 審查 C5）：`or "0"` 護欄擋空字串——
                # `f.get("closedPnl") is not None` 只擋 None，擋不住上游回
                # `""` 的情形（`Decimal("")` → InvalidOperation，直接炸掉
                # costbreaker 取數路徑）。空字串視為「0」而非「沒資料」，
                # 與 `builder_fee` 同一個護欄基準（工程原則 1）。
                closed_pnl=(Decimal(str(f["closedPnl"]) or "0")
                           if f.get("closedPnl") is not None else None),
            ))
        return fills

    def get_daily_abs_pnl(self, address: str) -> list[Decimal]:
        """帳戶每日 |PnL| 數列（時間升冪，最後一筆＝今日）。唯讀對照 hl-copytrader
        weight.py:82-98（`_daily_abs_pnl`）：從 portfolio 回應的 "month" 時間窗
        `pnlHistory`（累積 PnL 序列）推每日 |PnL| = 相鄰累積值之差的絕對值。

        分桶依 ts（毫秒）轉整數天（`_EPOCH` + `timedelta(milliseconds=...)`，與
        `get_user_fills` 同一套「無 float 中間值」慣例）；同日多筆取最後一筆
        （1:1 hl 版 `OrderedDict` 覆寫語意，依賴來源已按 ts 升冪排列）。
        查無 "month" 列或 pnlHistory 為空 → 回空清單（hl weight.py:90-91 同語意）。
        """
        rows = self._info.portfolio(address)
        pnl_hist = None
        for row in rows:
            if isinstance(row, list) and len(row) == 2 and row[0] == "month":
                pnl_hist = row[1].get("pnlHistory", [])
                break
        if not pnl_hist:
            return []
        by_day: dict = {}
        for ts, val in pnl_hist:
            day = (self._EPOCH + timedelta(milliseconds=int(ts))).date()
            by_day[day] = Decimal(str(val))
        cum = list(by_day.values())
        return [abs(cum[i] - cum[i - 1]) for i in range(1, len(cum))]

    def get_all_mids(self) -> dict[str, Decimal]:
        raw = self._info.all_mids()
        # "@" 開頭的 key 是 spot/index 內部標記（非 perp 幣名），M1 只要 perp 幣名。
        return {k: Decimal(str(v)) for k, v in raw.items() if not k.startswith("@")}

    def get_size_decimals(self, coin: str) -> int:
        # 自癒快取：已知 coin 走快取不重打；cache miss（含首次與新上市幣）重打一次
        # meta() 更新整包快取，更新後仍查無才 raise。失敗不入快取——下次同 coin
        # 呼叫會再重試 meta，新幣上市後無需重啟即可查到。
        if self._sz_decimals_cache is None or coin not in self._sz_decimals_cache:
            meta = self._info.meta()
            self._sz_decimals_cache = {
                u["name"]: int(u["szDecimals"]) for u in meta["universe"]
            }
        if coin not in self._sz_decimals_cache:
            raise ValueError(f"get_size_decimals: 未知幣種 {coin!r}（不在 meta() universe 內）")
        return self._sz_decimals_cache[coin]

    def get_ledger_flows(self, address: str, start_ms: int, *,
                         basis: str = "perp") -> tuple[list[LedgerFlow], list[str]]:
        """申贖流量：起始時間（毫秒）起的進出帳記錄。

        回傳 (LedgerFlow 清單, 白名單外 delta type 清單【去重、升冪排序】)。
        `basis`（D9）：`"perp"`（預設，行為不變）／`"total"`（accountClassTransfer 中性，
        值為 0 的流量不放進清單）；非法值 → ValueError（先於任何網路呼叫）。

        流量型別映射的唯一定義點是 ledger_flows 模組；改動時需同時驗證
        vault_preflight 與 follower_flow 的測試。
        """
        if basis not in ("perp", "total"):
            raise ValueError(f"未知的流量基準 basis={basis!r}")
        raw = self._info.post("/info", {"type": "userNonFundingLedgerUpdates",
                                        "user": address, "startTime": start_ms})
        flows = []
        unknown_types = set()

        # unknown_types 只放字串：delta 缺 type（None）進 set 會讓下游
        # sorted/", ".join 混型 TypeError——一筆髒 ledger 資料不得炸掉呼叫端。
        for item in raw:
            delta = item.get("delta", {})
            time_ms = int(item.get("time", 0))

            # 檢查異常（白名單外、或白名單內但缺欄位）——address 只有
            # internalTransfer 分支會用到（方向判定，見 ledger_flows 註解）。
            anomaly = flow_anomaly(delta, address=address, basis=basis)
            if anomaly is not None:
                unknown_types.add(anomaly)
                continue

            # 白名單內且欄位齊全 → 取有號流量
            usdc = signed_flow(delta, address=address, basis=basis)
            if usdc is not None and not (basis == "total" and usdc == 0):
                flows.append(LedgerFlow(time_ms=time_ms, usdc=usdc))

        return flows, sorted(unknown_types)

    def get_active_asset_leverage(self, address: str, coin: str) -> tuple[int, bool]:
        """查詢帳戶對該幣的槓桿設定（空手幣也查得到）。

        走 HL `activeAssetData` endpoint，回傳該幣的現行槓桿設定。
        """
        try:
            raw = self._info.post("/info", {"type": "activeAssetData",
                                             "user": address, "coin": coin})
            lev_obj = raw["leverage"]
            lev_val = int(lev_obj["value"])
            lev_type = lev_obj["type"]
            # O6（2026-08-01 第三批審查）：type 白名單——未知型別不得靜默映成
            # isolated（`== "cross"` 的布林降級）送進 update_leverage。
            if lev_type not in ("cross", "isolated"):
                raise ValueError(f"leverage.type 未知: {lev_type!r}")
            return lev_val, lev_type == "cross"
        except (KeyError, TypeError, ValueError) as e:
            raise ValueError(
                f"activeAssetData 回應形狀不符（coin={coin}）: {e!r}"
            )

    # --- writes ---
    # 以下 main_signer / agent_signer 參數為介面文件性質；實際簽章者 = 建構時綁定
    # self._exchange 的錢包。onboarding 必須注入 main-bound Exchange 呼叫
    # approve_builder_fee/approve_agent（協議層亦會拒絕 agent 代簽 approve）。
    def approve_builder_fee(self, main_signer: Signer, builder: str, max_rate: str) -> TxResult:
        res = self._exchange.approve_builder_fee(builder, max_rate)
        return TxResult(ok=res.get("status") == "ok", raw=res)

    def approve_agent(self, main_signer: Signer, agent_name: str) -> TxResult:
        # SDK 語意：生成一把新 agent key 並以 main 錢包簽名授權（named agent）。
        # 重複呼叫會 rotate key —— 是否呼叫由 onboarding 依「是否已有 key」決定。
        res, agent_key = self._exchange.approve_agent(agent_name)
        return TxResult(ok=res.get("status") == "ok", raw=res, agent_key=agent_key)

    def rebind_agent_signer(self, signer: Signer) -> None:
        """進程內換簽章者（plan 2026-12-24 T5）：SDK `Exchange` 每次簽章都讀 `self.wallet`
        （.venv hyperliquid/exchange.py 各簽章呼叫皆傳 `self.wallet`），所以換它就換了簽章者。

        ⚠️ `self._exchange` 是 `ResilientExchange` 包裝物件：對它 `setattr` 只會在**包裝物件**
        上長出一個 `wallet` 屬性，內層 SDK Exchange 的 `wallet` 紋風不動、簽章者沒換——
        而 `self._exchange.wallet` 讀回來卻是新值（看起來成功）。所以必須設在內層 `_ex`；
        設完以「讀回的 wallet 就是內層那個物件」驗證，不是則 raise（fail loud）。
        """
        if self._exchange is None:
            raise RuntimeError("rebind_agent_signer: 本 adapter 沒有 Exchange（shadow／dry）")
        inner = self._exchange._ex if isinstance(self._exchange, ResilientExchange) \
            else self._exchange
        inner.wallet = signer
        if inner.wallet is not signer or self._exchange.wallet is not signer:
            raise RuntimeError("rebind_agent_signer: 換簽章者後讀回的 wallet 不是新 signer")

    def set_referrer(self, code: str) -> TxResult:
        # referral opt-in plan（2026-09-19）：走 sign_l1_action，agent wallet 可簽
        # （與下單同一種簽法）。經 ResilientExchange 顯式包裝方法（冪等直接重試——
        # 見 resilience.py：送達但回應遺失時重送，最壞只換來語意錯
        # "Referrer already set"，不會重複產生效果）。
        res = self._exchange.set_referrer(code)
        return TxResult(ok=res.get("status") == "ok", raw=res)

    def _parse_order_response(self, res: dict) -> OrderResult:
        """order()/market_open() 共用的回應解析。被拒單（IOC 未成交、保證金不足等）是
        正常結果而非例外，且 HL 有兩種錯誤形態（記載參照 hl-copytrader
        instrument.py:50-65，唯讀參考）：
        - 頂層錯誤（限流、簽名等）：{"status":"err","response":"<字串>"} —— response 是
          str，直接挖 data 會 TypeError，故先檢查 status。
        - 單筆委託錯誤：{"status":"ok",...,"statuses":[{"error":...}]} —— 頂層 ok
          不代表成功，statuses[0] 帶 "error" 鍵才是真相。
        成功終態兩種：filled（IOC 立即成交，有量有價）與 resting（GTC 掛上訂單簿，
        尚無成交 → ok=True 但 filled_size/avg_px 為 0）。Ioc 路徑不會出現 resting。
        第三種成功終態：resilience 邊界的 VERIFIED_OK 哨兵（連線中斷但 verify 確認
        已送達）——原始 SDK 回應已隨斷線遺失，無 statuses 可挖，必須先短路，
        否則會 KeyError（ok=True 但無成交明細；真相由下一輪對帳補齊）。"""
        if res.get("_resilience") == "verified":
            return OrderResult(ok=True, filled_size=Decimal("0"), avg_px=Decimal("0"), raw=res)
        if res.get("status") != "ok":
            return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"), raw=res)
        status = res["response"]["data"]["statuses"][0]
        if isinstance(status, str):
            # 字串形態（plan D-P1，testnet 實測）：倉位止盈止損（grouping="positionTpsl"）
            # 成功回 "waitingForTrigger"（無 oid）。其他字串（含 normalTpsl 子單的
            # "waitingForFill"）與任何不認得的形狀一律 ok=False 並保留 raw——不猜成功，
            # 也不得在 status.get 拋 AttributeError。
            ok = status == "waitingForTrigger"
            return OrderResult(ok=ok, filled_size=Decimal("0"), avg_px=Decimal("0"), raw=res)
        if not isinstance(status, dict):
            return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"), raw=res)
        if "resting" in status:
            return OrderResult(ok=True, filled_size=Decimal("0"), avg_px=Decimal("0"), raw=res)
        # 帶 "error" 鍵或其他未知形態 → filled 為空 dict → ok=False（原始回應留 raw）。
        filled = status.get("filled", {})
        return OrderResult(
            ok=bool(filled),
            filled_size=Decimal(filled.get("totalSz", "0")),
            avg_px=Decimal(filled.get("avgPx", "0")),
            raw=res,
        )

    def place_order(self, agent_signer: Signer, order: Order, builder: BuilderCode) -> OrderResult:
        if order.trigger_px is None:
            # 沒有觸發欄位的單：不得帶著殘留的觸發旗標默默變成普通限價單
            # （倉位型若退化成限價單會用 order.size 開出非預期部位）。
            if order.tpsl is not None or order.position_tpsl:
                raise ValueError(
                    "Order 設了 tpsl／position_tpsl 但 trigger_px 為 None——"
                    "拒絕送出（不猜成限價單）")
        else:
            return self._place_trigger_order(order, builder)
        # reduce_only 取自 Order 欄位（勿寫死 False——跟單鏡射的 leader reduce-only 掛單
        # 必須原樣傳遞，否則會變成可開新倉的普通掛單）。
        res = self._exchange.order(
            order.coin, order.is_buy, float(order.size),
            self._round_px(order.coin, order.limit_px),
            {"limit": {"tif": order.tif}}, reduce_only=order.reduce_only,
            builder={"b": builder.b, "f": builder.f},
        )
        return self._parse_order_response(res)

    def _place_trigger_order(self, order: Order, builder: BuilderCode) -> OrderResult:
        """觸發單（止盈／止損／條件進場）下單。fail-loud：判讀不出的輸入 raise，不猜。

        - tpsl 必須是 "tp"／"sl"（plan D3）；倉位止盈止損必為 reduce-only。
        - 觸發價與限價（市價型為滑點保護價）1:1 照抄並都經 `_round_px`（D8）。
        - 每一條 SDK 呼叫路徑都帶 builder（紅線 4；D-P4／D-P13 實測可併用）。
        - 倉位型走 `bulk_orders(grouping="positionTpsl")` 且數量固定送 0.0（D-P3）：
          同分組送非 0 數量會變成固定數量單（isPositionTpsl:false），故不看 order.size。
        """
        if order.tpsl not in ("tp", "sl"):
            raise ValueError(f"觸發單 tpsl 必須是 'tp' 或 'sl'，收到 {order.tpsl!r}——不猜測型態")
        if order.position_tpsl and not order.reduce_only:
            raise ValueError("倉位止盈止損（position_tpsl）必須是 reduce-only")
        order_type = {"trigger": {
            "triggerPx": self._round_px(order.coin, order.trigger_px),
            "isMarket": order.is_market,
            "tpsl": order.tpsl,
        }}
        limit_px = self._round_px(order.coin, order.limit_px)
        builder_info = {"b": builder.b, "f": builder.f}
        if not order.position_tpsl:
            res = self._exchange.order(
                order.coin, order.is_buy, float(order.size), limit_px,
                order_type, reduce_only=order.reduce_only, builder=builder_info,
            )
        else:
            req = {
                "coin": order.coin, "is_buy": order.is_buy, "sz": 0.0,
                "limit_px": limit_px, "order_type": order_type, "reduce_only": True,
            }
            res = self._exchange.bulk_orders([req], builder_info, grouping="positionTpsl")
        return self._parse_order_response(res)

    def cancel_order(self, agent_signer: Signer, coin: str, oid: int) -> bool:
        """撤單。回傳語意：False = **未確認撤單**——頂層 err 或單筆 error（如 oid 已成交/
        已撤/不存在）皆回 False，此時訂單可能仍掛在簿上；真相由上層 settle 重抓
        get_open_orders 驗證為準，本方法不代做對帳。"""
        res = self._exchange.cancel(coin, oid)
        if res.get("status") != "ok":
            return False
        # 單筆委託錯誤形態（同 _parse_order_response docstring）：頂層 ok 但
        # statuses[0] 是 {"error": ...}；成功時 statuses[0] 是字串 "success"。
        status = res["response"]["data"]["statuses"][0]
        if isinstance(status, dict) and "error" in status:
            logger.warning("cancel_order rejected: %s", status["error"])
            return False
        return True

    def modify_order(self, agent_signer: Signer, oid: int, order: Order) -> bool:
        # 2026-07-19 testnet 實測語意（scripts/testnet_modify_probe.py）：
        #   1. HL modify **會重新配發 oid**（改單前 oid≠成交 oid）；本方法只回 bool、
        #      刻意丟棄新 oid——安全性依賴呼叫端「每輪重讀 get_open_orders」（loop.py:94），
        #      這是結構性依賴，勿改成跨輪次快取 oid。
        #   2. modify **非原子**：被拒時舊單也可能已消失（batchModify 近似 cancel-then-place），
        #      故「回 False ⇒ 舊單仍在」是錯的假設。
        #   3. batchModify 帶 post-only 語意：改後的單只能掛著，無法在改單當下吃單成交。
        # ⭐ SDK 0.24.0 modify_order() 無 builder 參數（結構限制，見 ABC docstring 的
        # 紅線例外說明）——此呼叫刻意不帶 builder kwarg。
        res = self._exchange.modify_order(
            oid, order.coin, order.is_buy, float(order.size),
            self._round_px(order.coin, order.limit_px),
            {"limit": {"tif": order.tif}}, reduce_only=order.reduce_only,
        )
        # HL 拒單雙形態（同 _parse_order_response docstring）：頂層 err，或頂層 ok 但
        # statuses[0] 帶 "error"（如 "Order was never placed, already canceled, or filled."）
        # ——後者絕不能判成功，要大聲記錄後回 False（工程原則 3：失敗不得靜默）。
        # resting（改價後仍掛簿）與 filled（改價後立即成交）皆為合法成功終態 → True。
        # 連線層例外（timeout、connection reset 等）不在此攔截，向上拋交由 resilience boundary 分類。
        if res.get("status") != "ok":
            return False
        status = res["response"]["data"]["statuses"][0]
        if isinstance(status, dict) and "error" in status:
            logger.warning("modify_order rejected: %s", status["error"])
            return False
        return True

    def market_open(self, agent_signer: Signer, coin: str, is_buy: bool, size: Decimal,
                    slippage: Decimal, builder: BuilderCode) -> OrderResult:
        res = self._exchange.market_open(
            coin, is_buy, float(size), None, float(slippage),
            builder={"b": builder.b, "f": builder.f},
        )
        return self._parse_order_response(res)

    def close_reduce_only(self, agent_signer: Signer, coin: str, is_buy: bool, size: Decimal,
                          slippage: Decimal, builder: BuilderCode) -> OrderResult:
        # 語意見 ABC docstring：is_buy 是平倉下單方向，呼叫端已算好 not position_is_long，
        # 這裡不做任何反轉。mid 來源固定 get_all_mids()（主 perp DEX）。
        mids = self.get_all_mids()
        if coin not in mids:
            return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"),
                               raw={"error": f"no mid for {coin}"})
        mid = mids[coin]
        px = mid * (1 + slippage) if is_buy else mid * (1 - slippage)
        res = self._exchange.order(
            coin, is_buy, float(size), self._round_px(coin, px),
            {"limit": {"tif": "Ioc"}}, reduce_only=True,
            builder={"b": builder.b, "f": builder.f},
        )
        return self._parse_order_response(res)

    def update_leverage(self, agent_signer: Signer, coin: str, leverage: int,
                        is_cross: bool) -> bool:
        res = self._exchange.update_leverage(leverage, coin, is_cross)
        return res.get("status") == "ok"
