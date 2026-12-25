"""`HyperliquidAdapter.account_is_flat` 的嚴格解析（plan 2026-12-24 Task 11-fix3，R27；測試 (af)(ag)）。

一律用**真的** `HyperliquidAdapter`＋假的 `_info`（沿 tests/test_hyperliquid_reads.py 作法）：
「確認清空」只能建立在格式完整的帳戶資料上，2xx 但內容不是帳戶資料（SDK 對非 JSON 回
`{"error": ...}`、空 body 回 `{}`／None…）必須 raise，絕不當成「無部位」。
全離線。
"""
import pytest

from spark.exchange.hyperliquid import HyperliquidAdapter

_OK_MARGIN = {"accountValue": "123.4", "totalMarginUsed": "0", "totalNtlPos": "0"}


class _Info:
    def __init__(self, user_state, orders):
        self._user_state, self._orders = user_state, orders

    def user_state(self, address):
        return self._user_state

    def frontend_open_orders(self, address):
        return self._orders


def _flat(user_state, orders=()):
    orders = list(orders) if isinstance(orders, tuple) else orders
    return HyperliquidAdapter(network="testnet", info=_Info(user_state, orders)).account_is_flat("0xme")


def _state(*szis, margin=_OK_MARGIN):
    return {"assetPositions": [{"type": "oneWay", "position": {"coin": f"C{i}", "szi": s}}
                               for i, s in enumerate(szis)],
            "marginSummary": margin}


def _order(oid=1, **kw):
    return {"coin": "ETH", "oid": oid, "side": "B", "limitPx": "1900", "sz": "1", **kw}


_BAD_USER_STATES = [
    pytest.param({"error": "Could not parse JSON: <html>"}, id="sdk_error_dict"),
    pytest.param({}, id="empty_dict"),
    pytest.param(None, id="none"),
    pytest.param([], id="list"),
    pytest.param("<html>maintenance</html>", id="string"),
    pytest.param({"assetPositions": []}, id="no_marginSummary"),
    pytest.param({"assetPositions": [], "marginSummary": None}, id="marginSummary_none"),
    pytest.param({"assetPositions": [], "marginSummary": []}, id="marginSummary_not_dict"),
    pytest.param({"assetPositions": [], "marginSummary": {"totalMarginUsed": "0"}}, id="no_accountValue"),
    pytest.param({"marginSummary": _OK_MARGIN}, id="no_assetPositions_key"),
    pytest.param({"assetPositions": {}, "marginSummary": _OK_MARGIN}, id="assetPositions_dict"),
    pytest.param({"assetPositions": None, "marginSummary": _OK_MARGIN}, id="assetPositions_none"),
    pytest.param({"assetPositions": ["x"], "marginSummary": _OK_MARGIN}, id="item_not_dict"),
    pytest.param({"assetPositions": [{"type": "oneWay"}], "marginSummary": _OK_MARGIN}, id="item_no_position"),
    pytest.param({"assetPositions": [{"position": "x"}], "marginSummary": _OK_MARGIN}, id="position_not_dict"),
    pytest.param(_state("not-a-number"), id="szi_garbage"),
    pytest.param(_state(None), id="szi_none"),
    pytest.param({"assetPositions": [{"position": {"coin": "ETH"}}], "marginSummary": _OK_MARGIN}, id="szi_missing"),
    pytest.param(_state({"x": 1}), id="szi_dict"),
    pytest.param(_state(True), id="szi_bool"),
    pytest.param(_state("NaN"), id="szi_nan"),
]


@pytest.mark.parametrize("user_state", _BAD_USER_STATES)
def test_u8_af_malformed_user_state_raises(user_state):
    with pytest.raises(ValueError):
        _flat(user_state, [])


_BAD_ORDERS = [
    pytest.param({}, id="empty_dict"),
    pytest.param({"error": "Could not parse JSON: <html>"}, id="sdk_error_dict"),
    pytest.param(None, id="none"),
    pytest.param("<html>", id="string"),
    pytest.param(["x"], id="item_not_dict"),
    pytest.param([{"coin": "ETH"}], id="item_no_oid"),
    pytest.param([_order(1), {"coin": "ETH"}], id="second_item_no_oid"),
]


@pytest.mark.parametrize("orders", _BAD_ORDERS)
def test_u8_af_malformed_open_orders_raises(orders):
    with pytest.raises(ValueError):
        _flat(_state(), orders)


@pytest.mark.parametrize("orders", _BAD_ORDERS)
def test_u8_af_malformed_open_orders_raises_even_when_a_position_exists(orders):
    """已經看到部位也要把掛單回應驗完：格式不對的回應一律是「讀不到」，不挑結果。"""
    with pytest.raises(ValueError):
        _flat(_state("1"), orders)


def test_u8_af_error_message_does_not_echo_response_body():
    secret = "SECRET-BODY-<html>"
    with pytest.raises(ValueError) as ei:
        _flat({"error": secret}, [])
    assert secret not in str(ei.value)


def test_u8_ag_empty_account_is_flat():
    assert _flat(_state(), []) is True


def test_u8_ag_zero_szi_only_is_flat():
    assert _flat(_state("0.0", "0"), []) is True


@pytest.mark.parametrize("szis", [("2",), ("-3.5",), ("0", "1"), ("0.0", "-0.001"), ("0", "0", "5")],
                         ids=["long", "short", "second_nonzero", "second_short", "third_nonzero"])
def test_u8_ag_any_nonzero_position_is_not_flat(szis):
    assert _flat(_state(*szis), []) is False


@pytest.mark.parametrize("order", [
    _order(1),
    _order(2, isTrigger=True, orderType="Stop Market", triggerPx="1800"),
    _order(3, reduceOnly=True),
    _order(4, children=[_order(5)]),
], ids=["plain_limit", "trigger", "reduce_only", "parent_with_children"])
def test_u8_ag_any_single_open_order_is_not_flat(order):
    assert _flat(_state(), [order]) is False


def test_u8_ag_position_and_order_both_present_is_not_flat():
    assert _flat(_state("1"), [_order()]) is False


def test_u8_ag_numeric_szi_types_are_accepted():
    assert _flat(_state(0, 0.0), []) is True
    assert _flat(_state(1), []) is False


# ── (ak) R28：先掛單、後部位；兩次讀取之間成交不得被判成清空 ─────────────────────

class _RaceInfo:
    """記錄呼叫順序；`fill_after` 指定「第 N 個被呼叫的讀取回應之後」唯一一張掛單成交變成部位。"""

    def __init__(self, *, fill_after: int):
        self.calls: list[str] = []
        self._fill_after = fill_after
        self._filled = False

    def _tick(self, name: str) -> None:
        self.calls.append(name)

    def _maybe_fill_after(self) -> None:
        if len(self.calls) == self._fill_after:
            self._filled = True

    def frontend_open_orders(self, address):
        self._tick("frontend_open_orders")
        out = [] if self._filled else [_order(7)]
        self._maybe_fill_after()
        return out

    def user_state(self, address):
        self._tick("user_state")
        out = _state("1.5") if self._filled else _state()
        self._maybe_fill_after()
        return out


def test_u8_ak_reads_open_orders_before_user_state():
    info = _RaceInfo(fill_after=99)           # 不觸發成交
    HyperliquidAdapter(network="testnet", info=info).account_is_flat("0xme")
    assert info.calls == ["frontend_open_orders", "user_state"]


def test_u8_ak_order_fills_between_the_two_reads_is_not_flat():
    """第四輪 C1 情境：殘留掛單在兩次讀取之間成交。先讀掛單（還在）→ 成交 → 後讀部位（看到部位）。"""
    info = _RaceInfo(fill_after=1)            # 第一個被呼叫的讀取之後成交
    adapter = HyperliquidAdapter(network="testnet", info=info)
    assert adapter.account_is_flat("0xme") is False
    assert info.calls == ["frontend_open_orders", "user_state"]


@pytest.mark.parametrize("bad_state", [{"error": "x"}, {}, None, {"assetPositions": []}],
                         ids=["sdk_error", "empty", "none", "no_marginSummary"])
def test_u8_ak_nonempty_orders_with_malformed_state_raises(bad_state):
    with pytest.raises(ValueError):
        _flat(bad_state, [_order()])


@pytest.mark.parametrize("bad_orders", [{}, None, "x", ["x"], [{"coin": "ETH"}]],
                         ids=["dict", "none", "str", "item_not_dict", "item_no_oid"])
def test_u8_ak_position_with_malformed_orders_raises(bad_orders):
    with pytest.raises(ValueError):
        _flat(_state("1"), bad_orders)
