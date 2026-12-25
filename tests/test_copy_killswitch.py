"""killswitch 純函式 + trip 流程 + panic 腳本測試（Task 13 / spec T3.1 + 雙審修正）。

門檻語意對照線上引擎 hl-copytrader/main.py:176：drawdown > max 才觸發（嚴格大於）。
trip 紅線：lock-first ARM 先落地；cancel 全部先於任何 close；單點失敗不擋其他動作；
ARM_FILE 部分失敗也要寫；冪等呼叫走 resilience 邊界（sleep_fn 注入，測試不真睡）。
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from spark.copytrade.config import CopySettings
from spark.copytrade.killswitch import (
    ALERTS_LOG_RELPATH,
    ARM_FILE_RELPATH,
    EXPIRY_FLAT_MARK_RELPATH,
    OWNER_CLOSE_ARCHIVE_RELPATH,
    CloseAction,
    DrawdownStatus,
    agent_expiry_lock,
    announce_owner_close_history,
    archive_owner_close,
    auto_rearm_if_cooled_down,
    check_drawdown,
    manual_rearm,
    mark_expiry_lock_flat,
    evaluate,
    EXPIRY_FLAT_GRACE_S,
    halt_status,
    expiry_flat_check_pending,
    expiry_flat_pending_tripped_at,
    expiry_lock_quiet,
    is_tripped,
    last_owner_close_s,
    owner_close_history,
    owner_close_terminal,
    plan_close_actions,
    rearm_allowed_for,
    trip,
)
from spark.copytrade.notifier import RecordingNotifier
from spark.exchange.base import EquityView, OpenOrder, OrderResult, Position


def _settings(**kw) -> CopySettings:
    """本檔的 CopySettings 工廠（冷靜期測試用；其餘測試沿用各自的建構方式）。"""
    return CopySettings(**kw)

REPO_ROOT = Path(__file__).resolve().parents[1]


# ── 測試替身 ─────────────────────────────────────────────────────────

class FakeExecutor:
    """記錄呼叫序列的 ExecutorPort 替身（trip 所需方法＋T12 相容的 get_size_decimals）。

    records 是全域時序清單：("cancel", coin, oid) / ("close", coin, is_buy, size)，
    供「cancel 全部先於任何 close」的順序斷言。
    open_orders_exc：get_open_orders 拋出的例外（驗 resilience 重試與 critical 升級）。
    on_close：每次 close 呼叫開頭回呼（驗 lock-first ARM 在平倉期間已落地）。
    """

    def __init__(self, open_orders=(), cancel_fail_oids=frozenset(),
                 cancel_raise_oids=frozenset(), close_fail_coins=frozenset(),
                 close_raise_coins=frozenset(), open_orders_exc=None, on_close=None):
        self.records: list[tuple] = []
        self._open_orders = list(open_orders)
        self._cancel_fail_oids = frozenset(cancel_fail_oids)
        self._cancel_raise_oids = frozenset(cancel_raise_oids)
        self._close_fail_coins = frozenset(close_fail_coins)
        self._close_raise_coins = frozenset(close_raise_coins)
        self._open_orders_exc = open_orders_exc
        self._on_close = on_close

    def get_open_orders(self) -> list[OpenOrder]:
        self.records.append(("get_open_orders",))
        if self._open_orders_exc is not None:
            raise self._open_orders_exc
        return list(self._open_orders)

    def cancel(self, coin: str, oid: int) -> bool:
        self.records.append(("cancel", coin, oid))
        if oid in self._cancel_raise_oids:
            raise RuntimeError(f"boom cancelling oid={oid}")
        return oid not in self._cancel_fail_oids

    def close_reduce_only(self, coin: str, is_buy: bool, size: Decimal,
                          *, emergency: bool = False) -> OrderResult:
        self.records.append(("close", coin, is_buy, size))
        if self._on_close is not None:
            self._on_close(coin)
        if coin in self._close_raise_coins:
            raise RuntimeError(f"connection reset while closing {coin}")
        if coin in self._close_fail_coins:
            return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"),
                               raw={"error": "rejected"})
        return OrderResult(ok=True, filled_size=size, avg_px=Decimal("100"), raw={})

    def get_size_decimals(self, coin: str) -> int:
        return 4  # T12 ExecutorPort 新增方法的相容實作


def _open_order(coin="ETH", oid=1) -> OpenOrder:
    return OpenOrder(oid=oid, coin=coin, is_buy=True, limit_px=Decimal("2000"),
                     sz=Decimal("1"), reduce_only=False, is_trigger=False,
                     trigger_px=None, tpsl=None)


def _position(coin="ETH", szi="2") -> Position:
    return Position(coin=coin, szi=Decimal(szi), entry_px=Decimal("1900"), leverage=5,
                    is_cross=True, unrealized_pnl=Decimal("0"), margin_used=Decimal("100"))


def _status(current="840", peak="1000", dd="0.16", breached=True) -> DrawdownStatus:
    return DrawdownStatus(current=Decimal(current), peak=Decimal(peak),
                          drawdown_pct=Decimal(dd), breached=breached)


def _no_sleep(_delay):
    """resilience 退避的測試替身：不真睡。"""


# ── 1. check_drawdown 手算案例 ───────────────────────────────────────

def test_check_drawdown_below_threshold_not_breached():
    ev = EquityView(current=Decimal("900"), recent_peak=Decimal("1000"))
    st = check_drawdown(ev, Decimal("0.15"))
    assert st.drawdown_pct == Decimal("0.1")
    assert st.breached is False
    assert st.current == Decimal("900")
    assert st.peak == Decimal("1000")


def test_check_drawdown_above_threshold_breached():
    ev = EquityView(current=Decimal("840"), recent_peak=Decimal("1000"))
    st = check_drawdown(ev, Decimal("0.15"))
    assert st.drawdown_pct == Decimal("0.16")
    assert st.breached is True


def test_check_drawdown_exactly_at_threshold_not_breached():
    """嚴格大於（hl main.py:176 語意）：dd == max → 不觸發。"""
    ev = EquityView(current=Decimal("850"), recent_peak=Decimal("1000"))
    st = check_drawdown(ev, Decimal("0.15"))
    assert st.drawdown_pct == Decimal("0.15")
    assert st.breached is False


def test_check_drawdown_zero_peak_never_breaches():
    ev = EquityView(current=Decimal("0"), recent_peak=Decimal("0"))
    st = check_drawdown(ev, Decimal("0.15"))
    assert st.breached is False
    assert st.drawdown_pct == Decimal("0")


# ── 1b. evaluate：degenerate equity 的結構性告警出口 ─────────────────

def test_evaluate_degenerate_peak_warns_with_dedup_key():
    notifier = RecordingNotifier()
    st = evaluate(EquityView(current=Decimal("0"), recent_peak=Decimal("0")),
                  CopySettings(), notifier)
    assert st.breached is False
    warns = [r for r in notifier.records if r[0] == "warn"]
    assert len(warns) == 1
    assert warns[0][3] == "equity_degenerate"  # dedup_key


def test_evaluate_healthy_equity_no_warn_and_breach_passthrough():
    notifier = RecordingNotifier()
    st = evaluate(EquityView(current=Decimal("700"), recent_peak=Decimal("1000")),
                  CopySettings(), notifier)  # dd=0.3 > 預設 max 0.20
    assert st.breached is True
    assert notifier.records == []


# ── 2. trip 順序與方向 ───────────────────────────────────────────────

def test_trip_cancels_all_before_any_close(tmp_path):
    ex = FakeExecutor(
        open_orders=[_open_order("ETH", 1), _open_order("BTC", 2)],
    )
    positions = {"ETH": _position("ETH", "2"), "BTC": _position("BTC", "-0.5")}
    report = trip(ex, positions, RecordingNotifier(), tmp_path, _status())

    cancels = [i for i, r in enumerate(ex.records) if r[0] == "cancel"]
    closes = [i for i, r in enumerate(ex.records) if r[0] == "close"]
    assert len(cancels) == 2 and len(closes) == 2
    assert max(cancels) < min(closes), "全部 cancel 必須先於任何 close"
    assert report.cancelled == 2
    assert report.orders_not_cancelled is False


def test_trip_close_direction_and_full_size(tmp_path):
    """多倉 is_buy=False（賣出平多）、空倉 is_buy=True（買回平空），全量 |szi|。"""
    ex = FakeExecutor()
    positions = {"ETH": _position("ETH", "2"), "BTC": _position("BTC", "-0.5")}
    report = trip(ex, positions, RecordingNotifier(), tmp_path, _status())

    closes = {r[1]: r for r in ex.records if r[0] == "close"}
    assert closes["ETH"] == ("close", "ETH", False, Decimal("2"))
    assert closes["BTC"] == ("close", "BTC", True, Decimal("0.5"))
    assert set(report.closed) == {"ETH", "BTC"}
    assert report.failures == ()


def test_trip_skips_zero_size_position(tmp_path):
    ex = FakeExecutor()
    positions = {"ETH": _position("ETH", "0"), "BTC": _position("BTC", "1")}
    report = trip(ex, positions, RecordingNotifier(), tmp_path, _status())
    assert [r[1] for r in ex.records if r[0] == "close"] == ["BTC"]
    assert report.closed == ("BTC",)


def test_trip_all_success_sends_exactly_one_critical_summary(tmp_path):
    notifier = RecordingNotifier()
    trip(FakeExecutor(), {"ETH": _position()}, notifier, tmp_path, _status())
    criticals = [r for r in notifier.records if r[0] == "critical"]
    assert len(criticals) == 1  # 只有總結，沒有逐 coin 失敗告警


# ── 2b. plan_close_actions 共用規劃（trip 實際動作 = panic 預覽，交叉比對）──

def test_plan_close_actions_pure_mapping():
    positions = [_position("ETH", "2"), _position("BTC", "-0.5"), _position("DOGE", "0")]
    assert plan_close_actions(positions) == (
        CloseAction(coin="ETH", is_buy=False, size=Decimal("2")),
        CloseAction(coin="BTC", is_buy=True, size=Decimal("0.5")),
    )


def test_trip_actions_match_plan_close_actions_same_input(tmp_path):
    """同輸入交叉比對：trip 實際送出的 close 序列 == plan_close_actions 的規劃
    ==（經 panic._plan_actions）dry-run 預覽——預覽與實際不得雙實作。"""
    from scripts.panic import _plan_actions

    positions = [_position("ETH", "2"), _position("BTC", "-0.5"), _position("DOGE", "0")]
    actions = plan_close_actions(positions)

    ex = FakeExecutor()
    trip(ex, {p.coin: p for p in positions}, RecordingNotifier(), tmp_path, _status())
    trip_closes = [(r[1], r[2], r[3]) for r in ex.records if r[0] == "close"]
    assert trip_closes == [(a.coin, a.is_buy, a.size) for a in actions]

    preview = "\n".join(_plan_actions([], positions))
    for a in actions:
        side = "buy" if a.is_buy else "sell"
        assert f"close {a.coin} {side} size={a.size}" in preview
    assert "DOGE" not in preview


# ── 3. close 失敗路徑 ────────────────────────────────────────────────

def test_trip_close_failure_isolated_and_armed(tmp_path):
    """中間一個 coin close ok=False（語意拒單，不重試）→ failures 記錄、逐 coin critical
    + 總結 critical、其餘部位照平、ARM_FILE 仍寫入且內容含 failures。"""
    notifier = RecordingNotifier()
    ex = FakeExecutor(close_fail_coins={"SOL"})
    positions = {"ETH": _position("ETH", "2"), "SOL": _position("SOL", "10"),
                 "BTC": _position("BTC", "-0.5")}
    report = trip(ex, positions, notifier, tmp_path, _status())

    assert report.failures == ("SOL",)
    assert set(report.closed) == {"ETH", "BTC"}  # 一個失敗不擋其他部位
    closes = [r[1] for r in ex.records if r[0] == "close"]
    assert closes == ["ETH", "SOL", "BTC"]  # 語意失敗單次嘗試、SOL 失敗後 BTC 照平

    criticals = [r for r in notifier.records if r[0] == "critical"]
    assert len(criticals) >= 2  # 逐 coin + 總結
    assert any("SOL" in r[2] for r in criticals)

    arm = tmp_path / ARM_FILE_RELPATH
    assert arm.exists(), "部分失敗也必須寫 ARM_FILE（鎖死交易優先於完美平倉）"
    payload = json.loads(arm.read_text())
    assert payload["failures"] == ["SOL"]


def test_trip_close_transient_exception_retried_then_failure(tmp_path):
    """close 拋 transient 例外 → 經 resilience 邊界重試 3 次（退避 0.6/1.2，不真睡）
    → 耗盡即終態 failure；其餘部位照平；preliminary ARM 在平倉期間已落地（lock-first）。"""
    notifier = RecordingNotifier()
    sleeps: list[float] = []
    arm_seen: list[bool] = []

    def on_close(_coin):
        arm = tmp_path / ARM_FILE_RELPATH
        arm_seen.append(arm.exists() and "flatten_in_progress" in arm.read_text())

    ex = FakeExecutor(close_raise_coins={"ETH"}, on_close=on_close)
    positions = {"ETH": _position("ETH", "2"), "BTC": _position("BTC", "-0.5")}
    report = trip(ex, positions, notifier, tmp_path, _status(), sleep_fn=sleeps.append)

    eth_attempts = [r for r in ex.records if r[0] == "close" and r[1] == "ETH"]
    assert len(eth_attempts) == 3, "transient 例外應由 resilience 邊界重試 3 次"
    assert sleeps == [0.6, 1.2]
    assert report.failures == ("ETH",)
    assert report.closed == ("BTC",)
    assert all(arm_seen), "lock-first：任何 close 期間 preliminary ARM 必須已存在"
    assert any(r[0] == "critical" and "ETH" in r[2] for r in notifier.records)


# ── 4. cancel / get_open_orders 失敗路徑 ─────────────────────────────

def test_trip_cancel_failure_criticals_continues_and_closes_proceed(tmp_path):
    notifier = RecordingNotifier()
    ex = FakeExecutor(
        open_orders=[_open_order("ETH", 1), _open_order("BTC", 2)],
        cancel_fail_oids={1},
    )
    report = trip(ex, {"ETH": _position()}, notifier, tmp_path, _status())

    cancel_records = [r for r in ex.records if r[0] == "cancel"]
    assert len(cancel_records) == 2, "單張撤單失敗不得中斷後續撤單"
    assert report.cancelled == 1  # 只計成功的
    assert any(r[0] == "critical" and "撤單失敗" in r[2] for r in notifier.records)
    assert any(r[0] == "close" for r in ex.records), "撤單失敗不得擋平倉"


def test_trip_cancel_exception_criticals_and_continues(tmp_path):
    notifier = RecordingNotifier()
    ex = FakeExecutor(
        open_orders=[_open_order("ETH", 1), _open_order("BTC", 2)],
        cancel_raise_oids={1},
    )
    report = trip(ex, {"ETH": _position()}, notifier, tmp_path, _status())

    assert len([r for r in ex.records if r[0] == "cancel"]) == 2
    assert report.cancelled == 1
    assert any(r[0] == "critical" and "撤單例外" in r[2] for r in notifier.records)
    assert report.closed == ("ETH",)


def test_trip_get_open_orders_transient_failure_criticals_and_still_flattens(tmp_path):
    """get_open_orders 拋 transient → resilience 重試 3 次耗盡 → critical（非 warn）
    ＋orders_not_cancelled=True（含 ARM payload）＋照樣續平倉。"""
    notifier = RecordingNotifier()
    sleeps: list[float] = []
    ex = FakeExecutor(open_orders_exc=RuntimeError("connection reset by peer"))
    report = trip(ex, {"ETH": _position()}, notifier, tmp_path, _status(),
                  sleep_fn=sleeps.append)

    assert len([r for r in ex.records if r[0] == "get_open_orders"]) == 3
    assert sleeps == [0.6, 1.2]
    assert report.orders_not_cancelled is True
    assert report.cancelled == 0
    assert report.closed == ("ETH",), "取掛單失敗不得擋平倉"
    assert any(r[0] == "critical" and "取得掛單失敗" in r[2] for r in notifier.records)
    payload = json.loads((tmp_path / ARM_FILE_RELPATH).read_text())
    assert payload["orders_not_cancelled"] is True


# ── 5. ARM_FILE / alerts.log / is_tripped ────────────────────────────

def test_arm_file_contains_timestamp_and_status_numbers(tmp_path):
    status = _status(current="840", peak="1000", dd="0.16")
    report = trip(FakeExecutor(), {}, RecordingNotifier(), tmp_path, status)

    arm = tmp_path / ARM_FILE_RELPATH
    assert report.arm_file == str(arm)
    payload = json.loads(arm.read_text())
    assert payload["tripped_at"]  # ISO 時間戳非空
    assert "T" in payload["tripped_at"]
    assert payload["current"] == "840"
    assert payload["peak"] == "1000"
    assert payload["drawdown_pct"] == "0.16"
    assert payload["failures"] == []
    assert payload["phase"] == "complete"
    assert payload["orders_not_cancelled"] is False


def test_arm_write_failure_criticals_raises_and_no_trade_actions(tmp_path):
    """ARM 寫入 OSError（root 是檔案 → mkdir 失敗）→ critical＋上拋；lock-first 語意：
    鎖不住就不動手——一筆撤單/平倉都不得送出。"""
    notifier = RecordingNotifier()
    bad_root = tmp_path / "rootfile"
    bad_root.write_text("")  # 佔住路徑，mkdir parents 必失敗
    ex = FakeExecutor(open_orders=[_open_order("ETH", 1)])

    with pytest.raises(OSError):
        trip(ex, {"ETH": _position()}, notifier, bad_root, _status())

    assert any(r[0] == "critical" and "ARM_FILE" in r[2] for r in notifier.records)
    assert ex.records == [], "鎖不住（ARM 落不了地）就不得執行任何交易動作"


def test_criticals_are_persisted_to_alerts_log(tmp_path):
    """持久證據層：trip 的每則 critical 同步落 alerts.log（時間戳＋訊息）。"""
    ex = FakeExecutor(close_fail_coins={"ETH"})
    trip(ex, {"ETH": _position()}, RecordingNotifier(), tmp_path, _status())

    log = (tmp_path / ALERTS_LOG_RELPATH).read_text()
    lines = [ln for ln in log.splitlines() if ln]
    assert len(lines) == 2  # 逐 coin 失敗 + 總結
    assert all("T" in ln[:30] for ln in lines)  # 每行開頭是 ISO 時間戳
    assert "平倉失敗 ETH" in log
    assert "KILL SWITCH TRIPPED" in log


def test_is_tripped_both_states(tmp_path):
    assert is_tripped(tmp_path) is False
    trip(FakeExecutor(), {}, RecordingNotifier(), tmp_path, _status())
    assert is_tripped(tmp_path) is True


# ── 6. panic 腳本 ────────────────────────────────────────────────────

def test_panic_without_env_prints_usage_and_exits_2():
    """實跑（subprocess，import 階段不得打網路——若打了會因無 mock 而炸出非用法錯誤）。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("SPARK_ACCOUNT_ID", "SPARK_USER_ADDR", "SPARK_BUILDER_ADDR")}
    proc = subprocess.run(
        [sys.executable, "-m", "scripts.panic"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 2
    assert "用法" in proc.stdout or "用法" in proc.stderr


def test_panic_plan_actions_is_pure_and_lists_all_actions():
    """dry 模式驗證做法：純函式 _plan_actions（內部共用 plan_close_actions，零寫入呼叫），
    直接以輸入輸出驗證 dry 輸出內容——撤單張數、每個部位的平倉方向與全量。"""
    from scripts.panic import _plan_actions

    orders = [_open_order("ETH", 11), _open_order("BTC", 22)]
    positions = [_position("ETH", "2"), _position("BTC", "-0.5"),
                 _position("DOGE", "0")]  # szi=0 不產生平倉動作
    lines = _plan_actions(orders, positions)
    text = "\n".join(lines)

    assert "2" in lines[0] and "撤" in lines[0]        # 撤單張數
    assert "oid=11" in text and "oid=22" in text
    assert any("ETH" in ln and "sell" in ln and "2" in ln for ln in lines)   # 平多 → 賣
    assert any("BTC" in ln and "buy" in ln and "0.5" in ln for ln in lines)  # 平空 → 買
    assert "DOGE" not in text


def test_panic_resolve_state_dir_env_override_direct(monkeypatch, tmp_path):
    """M2 Task 10（T8 sonnet minor）：panic.resolve_state_dir() 讀 FILET_STATE_DIR
    env 覆寫路徑的直接測試——既有測試（panic_env fixture）都是 monkeypatch
    panic._REPO_ROOT 繞過 env 分支，這裡直測 env 分支本身。絕對路徑經 .resolve()
    正規化（冪等），故對已存在的 tmp_path 斷言 == tmp_path.resolve()。"""
    import scripts.panic as panic

    monkeypatch.setenv("FILET_STATE_DIR", str(tmp_path))
    assert panic.resolve_state_dir() == tmp_path.resolve()


def test_panic_resolve_state_dir_relative_env_becomes_absolute(monkeypatch, tmp_path):
    """Task 10 fast-follow（T4 reviewer Important）：panic.py 的孿生
    resolve_state_dir() 也須把相對路徑 FILET_STATE_DIR .resolve() 成絕對——否則
    同一相對路徑在不同 CWD 下靜默指向不同狀態根，緊急平倉 ARM 檔可能因此失聯。"""
    import scripts.panic as panic

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FILET_STATE_DIR", "relative/sub")
    result = panic.resolve_state_dir()
    assert result.is_absolute()
    assert result == (tmp_path / "relative" / "sub").resolve()


def test_panic_resolve_state_dir_defaults_to_repo_root(monkeypatch):
    import scripts.panic as panic

    monkeypatch.delenv("FILET_STATE_DIR", raising=False)
    assert panic.resolve_state_dir() == panic._REPO_ROOT


# ── 6b. panic main()：monkeypatch 注入 fake，dry / --yes 兩分支 ──────

class _FakePanicAdapter:
    """panic main() 用的 HyperliquidAdapter 替身：一個 ETH 多倉 + 一張掛單。"""

    def __init__(self, equity: EquityView, close_ok: bool):
        self.writes: list[tuple] = []
        self.network = None
        self.exchange = None
        self._equity = equity
        self._close_ok = close_ok

    def get_open_orders(self, address):
        return [_open_order("ETH", 11)]

    def get_positions(self, address):
        return [_position("ETH", "2")]

    def get_account_value(self, address):
        return self._equity.current

    def get_equity_view(self, address):
        return self._equity

    def cancel_order(self, signer, coin, oid):
        self.writes.append(("cancel", coin, oid))
        return True

    def close_reduce_only(self, signer, coin, is_buy, size, slippage, builder):
        self.writes.append(("close", coin, is_buy, size))
        if self._close_ok:
            return OrderResult(ok=True, filled_size=size, avg_px=Decimal("100"), raw={})
        return OrderResult(ok=False, filled_size=Decimal("0"), avg_px=Decimal("0"),
                           raw={"error": "rejected"})

    # A：emergency 參數由 ActionExecutor 內部轉換成 slippage，adapter 不感知
    # def close_reduce_only_emergency(self, ...): 此層無需變化


@pytest.fixture
def panic_env(monkeypatch, tmp_path):
    """把 panic main() 的外部依賴全部換成離線替身，ARM/alerts 落 tmp_path。"""
    import scripts.panic as panic

    cfg = {"equity": EquityView(current=Decimal("900"), recent_peak=Decimal("1000")),
           "close_ok": True}
    adapters: list[_FakePanicAdapter] = []

    class _FakeKeychain:
        def get_agent_signer(self, account_id):
            return object()

    def adapter_factory(network, info=None, exchange=None):
        a = _FakePanicAdapter(equity=cfg["equity"], close_ok=cfg["close_ok"])
        a.network = network
        a.exchange = exchange
        adapters.append(a)
        return a

    monkeypatch.setenv("SPARK_ACCOUNT_ID", "acct")
    monkeypatch.setenv("SPARK_USER_ADDR", "0x" + "1" * 40)
    monkeypatch.setenv("SPARK_BUILDER_ADDR", "0x" + "2" * 40)
    monkeypatch.setenv("SPARK_NETWORK", "testnet")
    monkeypatch.setattr("hyperliquid.info.Info", lambda *a, **k: object())
    monkeypatch.setattr("hyperliquid.exchange.Exchange", lambda *a, **k: object())
    monkeypatch.setattr("spark.keystore.keychain.MacKeychainBackend", _FakeKeychain)
    monkeypatch.setattr("spark.exchange.hyperliquid.HyperliquidAdapter", adapter_factory)
    monkeypatch.setattr(panic, "_REPO_ROOT", tmp_path)
    return SimpleNamespace(panic=panic, adapters=adapters, root=tmp_path, cfg=cfg)


def test_panic_main_dry_lists_plan_with_zero_writes(panic_env, capsys):
    panic_env.panic.main([])  # 無 --yes → dry，正常 return（不 SystemExit）
    out = capsys.readouterr().out
    assert "[DRY-RUN]" in out
    assert "cancel ETH oid=11" in out
    assert "close ETH sell size=2" in out
    assert all(a.writes == [] for a in panic_env.adapters), "dry 模式零寫入呼叫"
    assert panic_env.adapters[0].exchange is None, "dry 用唯讀 adapter（exchange=None）"
    assert not (panic_env.root / ARM_FILE_RELPATH).exists()


def test_panic_main_yes_runs_trip_and_exits_0(panic_env, capsys):
    with pytest.raises(SystemExit) as ei:
        panic_env.panic.main(["--yes"])
    assert ei.value.code == 0
    a = panic_env.adapters[0]
    assert ("cancel", "ETH", 11) in a.writes
    assert ("close", "ETH", False, Decimal("2")) in a.writes
    assert (panic_env.root / ARM_FILE_RELPATH).exists()
    assert "KILL SWITCH TRIPPED" in capsys.readouterr().out


def test_panic_main_yes_close_failure_exits_1_still_armed(panic_env):
    panic_env.cfg["close_ok"] = False
    with pytest.raises(SystemExit) as ei:
        panic_env.panic.main(["--yes"])
    assert ei.value.code == 1
    assert (panic_env.root / ARM_FILE_RELPATH).exists(), "失敗也要鎖死"


def test_panic_exit_code_reflects_orders_not_cancelled():
    """orders_not_cancelled=True（掛單清單未知、一張未撤）即使 failures 為空也是
    未乾淨收場——殘留掛單可能繼續成交，退出碼必須 1 讓外層腳本/人看到。"""
    from spark.copytrade.killswitch import FlattenReport

    from scripts.panic import _exit_code

    assert _exit_code(FlattenReport(cancelled=0, closed=("ETH",), failures=(),
                                    arm_file="x", orders_not_cancelled=True)) == 1
    assert _exit_code(FlattenReport(cancelled=1, closed=("ETH",), failures=("BTC",),
                                    arm_file="x", orders_not_cancelled=False)) == 1
    assert _exit_code(FlattenReport(cancelled=1, closed=("ETH",), failures=(),
                                    arm_file="x", orders_not_cancelled=False)) == 0


def test_panic_main_already_tripped_prints_notice(panic_env, capsys):
    arm = panic_env.root / ARM_FILE_RELPATH
    arm.parent.mkdir(parents=True)
    arm.write_text("{}")
    panic_env.panic.main([])
    assert "已 tripped" in capsys.readouterr().out


def test_panic_main_yes_degenerate_equity_warns(panic_env, capsys):
    panic_env.cfg["equity"] = EquityView(current=Decimal("0"), recent_peak=Decimal("0"))
    with pytest.raises(SystemExit):
        panic_env.panic.main(["--yes"])
    out = capsys.readouterr().out
    assert "[WARN]" in out and "degenerate" in out


def test_evaluate_alerts_when_coverage_insufficient():
    """C1：覆蓋不足必須發 critical（無資料不得偽裝成無回撤）。"""
    from spark.copytrade.equity import SampleCoverage

    notifier = RecordingNotifier()
    ev = EquityView(current=Decimal("500"), recent_peak=Decimal("500"))
    cov = SampleCoverage(count=0, oldest_age_s=0.0, read_error=False)
    evaluate(ev, CopySettings(), notifier, coverage=cov)
    messages = [r[2] for r in notifier.records if r[0] == "critical"]
    assert any("回撤保護尚未生效" in m for m in messages)


def test_evaluate_slow_gate_trips_on_lifetime_drawdown():
    """C2：7 天窗內無回撤，但自開始以來跌超過絕對底線 → 必須 breached。"""
    notifier = RecordingNotifier()
    # 窗內 peak==current（慢跌後窗已滾動）→ 快速閘算出 dd=0
    ev = EquityView(current=Decimal("400"), recent_peak=Decimal("400"))
    st = evaluate(ev, CopySettings(), notifier, lifetime_peak=Decimal("1000"))
    assert st.breached is True, "自 1000 跌到 400（60%）應觸發 40% 絕對底線"
    assert st.drawdown_pct == Decimal("0.6")


def test_trip_uses_emergency_slippage(tmp_path):
    """A：kill switch 平倉必須用 flatten_slippage（寬頻寬），否則跳空時掛不上。"""
    seen = {}

    class _Ex:
        my_address = "0x"
        live = True

        def get_open_orders(self):
            return []

        def cancel(self, coin, oid):
            return True

        def close_reduce_only(self, coin, is_buy, size, *, emergency=False):
            seen["emergency"] = emergency
            return OrderResult(ok=True, filled_size=size, avg_px=Decimal("1"), raw={})

    pos = {"ETH": Position(coin="ETH", szi=Decimal("1"), entry_px=Decimal("2000"),
                           leverage=5, is_cross=True, unrealized_pnl=Decimal("0"),
                           margin_used=Decimal("0"))}
    trip(_Ex(), pos, RecordingNotifier(), tmp_path,
         DrawdownStatus(current=Decimal("800"), peak=Decimal("1000"),
                        drawdown_pct=Decimal("0.2"), breached=True),
         sleep_fn=lambda s: None)
    assert seen.get("emergency") is True, "trip 必須以 emergency=True 平倉"


# ── 冷靜期自動恢復（2026-07-30 使用者裁決：保護要提供，但不該把客戶鎖在門外）──
def _arm(root, *, tripped_at: str, reason: str | None = "drawdown"):
    """⚠️ 預設 reason="drawdown"：自 2026-07-30 審查 F1 起，**沒有 reason 的 ARM 檔
    一律不可恢復**（那是 panic.py 等營運端緊急停機的形狀）。"""
    p = root / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"tripped_at": tripped_at, "current": "700", "peak": "1000",
               "drawdown_pct": "0.3", "breached": True}
    if reason is not None:
        payload["reason"] = reason
    p.write_text(json.dumps(payload))
    return p


def _hours_ago(h: float) -> tuple[str, float]:
    """回 (ISO 時間戳, 現在的 epoch)——把「現在」顯式傳進被測函式，不依賴真實時鐘。"""
    now = 1_800_000_000.0
    return (datetime.fromtimestamp(now - h * 3600, timezone.utc).isoformat(), now)


def test_cooldown_expired_auto_rearms(tmp_path):
    at, now = _hours_ago(13)
    arm = _arm(tmp_path, tripped_at=at)
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is True
    assert not arm.exists(), "冷靜期滿必須解除鎖定"
    assert any(r[0] == "critical" and "已自動恢復跟單" in r[2] for r in n.records)


def test_within_cooldown_stays_locked_and_quiet(tmp_path):
    at, now = _hours_ago(3)
    arm = _arm(tmp_path, tripped_at=at)
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert arm.exists()
    assert n.records == [], "冷靜期內不該每輪吵——tripped 的提醒由呼叫端負責"


def test_cooldown_below_floor_behaves_as_two_hours(tmp_path):
    """⭐ 2026-09-29 使用者裁決：冷靜期不再有 0（「只有簽章才恢復」的語意作廢）。
    引擎端地板 2 小時：env／舊記錄寫 0 或 1 都當 2 算，這是結構性保證，不靠 spec 擋。
    觸發情境：舊 env `COPY_RISK_COOLDOWN_HOURS=0` 的引擎熔斷後 3 小時。"""
    at, now = _hours_ago(3)
    arm = _arm(tmp_path, tripped_at=at)
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("0")),
                                     RecordingNotifier(), now_s=now) is True
    assert not arm.exists()


def test_cooldown_below_floor_still_waits_the_floor(tmp_path):
    """對照：地板 2 小時內仍鎖著（設 0 不等於立刻恢復）。"""
    at, now = _hours_ago(1)
    arm = _arm(tmp_path, tripped_at=at)
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("0")),
                                     RecordingNotifier(), now_s=now) is False
    assert arm.exists()


def test_leader_revoked_never_auto_rearms(tmp_path):
    """⭐ leader 被撤銷是**治理動作**，不是等 12 小時就作廢的風險事件——
    自動恢復等於讓引擎回去跟一個已撤銷的 leader。"""
    at, now = _hours_ago(999)
    arm = _arm(tmp_path, tripped_at=at, reason="leader_revoked")
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert arm.exists()
    assert any("不屬於可自動恢復" in r[2] for r in n.records)


def test_cost_breach_does_auto_rearm(tmp_path):
    """成本熔斷屬於風險事件，適用冷靜期。"""
    at, now = _hours_ago(20)
    arm = _arm(tmp_path, tripped_at=at, reason="cost_breach")
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     RecordingNotifier(), now_s=now) is True
    assert not arm.exists()


def test_unparseable_timestamp_stays_locked(tmp_path):
    """⭐ 讀不到觸發時間 ≠ 冷靜期已過。無法證明就不解鎖（fail-closed）。"""
    arm = tmp_path / ARM_FILE_RELPATH
    arm.parent.mkdir(parents=True, exist_ok=True)
    arm.write_text("{ 這不是合法 JSON")
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=1_800_000_000.0) is False
    assert arm.exists()
    assert any("無法解析" in r[2] for r in n.records)


def test_no_arm_file_is_a_noop(tmp_path):
    assert auto_rearm_if_cooled_down(tmp_path, _settings(), RecordingNotifier()) is False


# ── 獨立審查（2026-07-30）F1／F2 的回歸釘 ────────────────────────────────
def test_operator_panic_halt_never_auto_resumes(tmp_path):
    """⭐⭐ F1：`scripts/panic.py` 的營運端緊急停機**不傳 reason** → ARM payload 的
    reason 是空字串。空字串一律不可恢復——否則營運端的緊急鎖 12 小時後自己解開，
    客戶還能在一分鐘內按掉它。觸發情境：panic.py 鎖死某 follower 後放著不管。"""
    at, now = _hours_ago(999)
    arm = _arm(tmp_path, tripped_at=at, reason="")
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert arm.exists()
    # 客戶自助解除同樣不行（manual 清單也不含空字串）
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is False
    assert arm.exists()


def test_halt_with_unflattened_positions_auto_resumes_and_discloses(tmp_path):
    """⭐⭐ 2026-09-29 使用者裁決（推翻 2026-07-30 F1-B）：殘留暴險**不擋**自動恢復。
    理由與 2026-07-31 自助解除同一條：恢復本身就是收拾殘局的手段，下一輪 sync_positions
    會把殘留部位往 leader 目標收斂；鎖著只會讓它無人管理。但告警必須揭露殘留。
    觸發情境：回撤熔斷 → ETH 平倉失敗 → 放著滿 12 小時，沒人進來按任何東西。"""
    at, now = _hours_ago(20)
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"tripped_at": at, "reason": "drawdown",
                             "failures": ["ETH"], "breached": True}))
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is True
    assert not p.exists()
    assert any(r[0] == "critical" and "已自動恢復跟單" in r[2] and "殘留暴險" in r[2]
               for r in n.records)


def test_owner_can_self_resume_even_with_unflattened_positions(tmp_path):
    """⭐⭐ 2026-07-31 使用者裁決：殘留部位**不擋**自助解除。

    理由（使用者的，比我原本的擋法更好）：客戶明確要求恢復時，恢復本身就是收拾
    殘局的手段——引擎下一輪會把殘留部位往 leader 的目標收斂，而維持鎖定只會讓那個
    部位無人管理地留在市場上。觸發情境：平倉失敗後客戶在頁面上按「立即恢復跟單」。
    """
    at, _ = _hours_ago(2)
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"tripped_at": at, "reason": "drawdown",
                             "failures": ["ETH"], "orders_not_cancelled": True}))
    n = RecordingNotifier()
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is True
    assert not p.exists()


def test_halt_status_discloses_residual_exposure_without_blocking(tmp_path):
    """殘留暴險不擋 `resumable`，但必須單獨揭露——客戶按那顆按鈕之前有權知道。"""
    from spark.copytrade.killswitch import halt_status
    at, _ = _hours_ago(2)
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"tripped_at": at, "reason": "drawdown",
                             "failures": ["ETH"]}))
    st = halt_status(tmp_path)
    assert st["resumable"] is True and st["residual_exposure"] is True


def test_orders_not_cancelled_also_auto_resumes(tmp_path):
    """掛單清單沒讀到（orders_not_cancelled）同理：不擋自動恢復，告警揭露。"""
    at, now = _hours_ago(20)
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"tripped_at": at, "reason": "cost_breach",
                             "orders_not_cancelled": True}))
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is True
    assert not p.exists()
    assert any("殘留暴險" in r[2] for r in n.records)


def test_total_drawdown_auto_resumes_after_cooldown_and_rebases(tmp_path):
    """⭐⭐ 2026-09-29 使用者裁決（推翻 2026-07-30 F2）：絕對底線也比照冷靜期自動恢復；
    解鎖同時清掉全期高水位＝以恢復當下的權益為新基準（不清會下一輪立刻再 trip）。
    觸發情境：客戶累虧達 40% 上限熔斷，12 小時後沒人進來按任何東西。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH, update_lifetime_peak
    at, now = _hours_ago(13)
    arm = _arm(tmp_path, tripped_at=at, reason="total_drawdown")
    update_lifetime_peak(tmp_path, Decimal("10000"))
    n = RecordingNotifier()

    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is True
    assert not arm.exists()
    assert not (tmp_path / LIFETIME_PEAK_RELPATH).exists(), "自動解鎖＝以目前權益為新基準"
    assert any(r[0] == "critical" and "已自動恢復跟單" in r[2] and "新的高水位基準" in r[2]
               for r in n.records)


def test_total_drawdown_within_cooldown_keeps_lock_and_peak(tmp_path):
    """冷靜期未滿：鎖與全期高水位都留著（清高水位只能發生在真的解鎖那一刻）。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH, update_lifetime_peak
    at, now = _hours_ago(3)
    arm = _arm(tmp_path, tripped_at=at, reason="total_drawdown")
    update_lifetime_peak(tmp_path, Decimal("10000"))
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     RecordingNotifier(), now_s=now) is False
    assert arm.exists()
    assert (tmp_path / LIFETIME_PEAK_RELPATH).exists()


def test_total_drawdown_manual_rearm_still_works_and_rebases(tmp_path):
    """對照組：客戶簽章的快速通道保留、行為不變（解鎖＋清全期高水位）。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH, update_lifetime_peak
    at, _ = _hours_ago(1)
    arm = _arm(tmp_path, tripped_at=at, reason="total_drawdown")
    update_lifetime_peak(tmp_path, Decimal("10000"))
    n = RecordingNotifier()
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is True
    assert not arm.exists()
    assert not (tmp_path / LIFETIME_PEAK_RELPATH).exists()
    assert any("新的高水位基準" in r[2] for r in n.records)


def test_rolling_drawdown_resume_keeps_the_lifetime_peak(tmp_path):
    """對照組：7 天滾動窗的熔斷被解除時**不得**清掉全期高水位——否則絕對底線
    會變成每次熔斷就重新起算的棘輪（實測四輪累虧 61% 而底線從未觸發）。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH, update_lifetime_peak
    at, now = _hours_ago(20)
    _arm(tmp_path, tripped_at=at, reason="drawdown")
    update_lifetime_peak(tmp_path, Decimal("10000"))
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     RecordingNotifier(), now_s=now) is True
    assert (tmp_path / LIFETIME_PEAK_RELPATH).exists(), "全期高水位必須留著"


# ── owner_close 終態判定與歸檔（2026-09-07，裁決 D1/D3）───────────────────
def _owner_close_arm(root, *, tripped_at: str, phase: str = "complete",
                     failures=None, orders_not_cancelled: bool = False,
                     cancelled: int = 3, closed=None) -> Path:
    p = root / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "tripped_at": tripped_at,
        "current": "700",
        "peak": "1000",
        "drawdown_pct": "0.3",
        "breached": True,
        "reason": "owner_close",
        "phase": phase,
        "cancelled": cancelled,
        "orders_not_cancelled": orders_not_cancelled,
        "closed": closed or [],
        "failures": failures or [],
    }
    p.write_text(json.dumps(payload))
    return p


def test_owner_close_terminal_no_arm_file_is_none(tmp_path):
    assert owner_close_terminal(tmp_path) is None


def test_owner_close_terminal_wrong_reason_is_none(tmp_path):
    _arm(tmp_path, tripped_at=_hours_ago(1)[0], reason="drawdown")
    assert owner_close_terminal(tmp_path) is None


def test_owner_close_terminal_phase_not_complete_is_none(tmp_path):
    _owner_close_arm(tmp_path, tripped_at=_hours_ago(1)[0], phase="flatten_in_progress")
    assert owner_close_terminal(tmp_path) is None


def test_owner_close_terminal_complete_with_failures_marks_residual_true(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at, failures=["BTC"])
    terminal = owner_close_terminal(tmp_path)
    assert terminal is not None
    assert terminal["residual"] is True
    assert terminal["tripped_at"] == at


def test_owner_close_terminal_complete_no_residual(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    terminal = owner_close_terminal(tmp_path)
    assert terminal is not None
    assert terminal["residual"] is False


def test_archive_owner_close_moves_three_files_and_clears_original(tmp_path):
    at, _ = _hours_ago(1)
    arm = _owner_close_arm(tmp_path, tripped_at=at)
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH, SAMPLES_RELPATH
    peak_path = tmp_path / LIFETIME_PEAK_RELPATH
    samples_path = tmp_path / SAMPLES_RELPATH
    peak_path.parent.mkdir(parents=True, exist_ok=True)
    peak_path.write_text('{"peak": "10000"}')
    samples_path.write_text('[[1.0, "700"]]')

    dest = archive_owner_close(tmp_path)

    assert not arm.exists()
    assert not peak_path.exists()
    assert not samples_path.exists()
    assert (dest / ARM_FILE_RELPATH.name).exists()
    assert (dest / LIFETIME_PEAK_RELPATH.name).exists()
    assert (dest / SAMPLES_RELPATH.name).exists()
    assert dest == tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH / at.replace(":", "")


def test_archive_owner_close_missing_peak_and_samples_is_not_an_error(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    dest = archive_owner_close(tmp_path)
    assert (dest / ARM_FILE_RELPATH.name).exists()


def test_archive_owner_close_raises_on_non_terminal(tmp_path):
    _arm(tmp_path, tripped_at=_hours_ago(1)[0], reason="drawdown")
    with pytest.raises(ValueError):
        archive_owner_close(tmp_path)


def test_archive_owner_close_no_arm_raises(tmp_path):
    with pytest.raises(ValueError):
        archive_owner_close(tmp_path)


def test_archive_owner_close_dirname_conflict_gets_suffix(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    dest1 = archive_owner_close(tmp_path)
    _owner_close_arm(tmp_path, tripped_at=at)
    dest2 = archive_owner_close(tmp_path)
    assert dest1 != dest2
    assert dest2.name == dest1.name + "-2"


def test_owner_close_history_returns_one_entry_with_tripped_at(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    archive_owner_close(tmp_path)
    hist = owner_close_history(tmp_path)
    assert len(hist) == 1
    assert hist[0]["tripped_at"] == at


def test_owner_close_history_no_archive_dir_is_empty(tmp_path):
    assert owner_close_history(tmp_path) == []


def test_owner_close_history_skips_unreadable_entries(tmp_path):
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH / "broken-entry"
    base.mkdir(parents=True)
    (base / ARM_FILE_RELPATH.name).write_text("{ 不是合法 JSON")
    assert owner_close_history(tmp_path) == []


def test_owner_close_history_sorts_by_payload_tripped_at_not_dirname(tmp_path):
    """⭐ S2：目錄名與 payload 的 `tripped_at` 刻意錯位（dirname 字母序與時間序
    相反），驗證排序基準是 payload 內容而非目錄名；缺 `tripped_at` 的條目排最前。
    """
    early, _ = _hours_ago(2)
    late, _ = _hours_ago(1)
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH
    (base / "aaa-later").mkdir(parents=True)
    (base / "aaa-later" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": late, "reason": "owner_close"}))
    (base / "zzz-earlier").mkdir(parents=True)
    (base / "zzz-earlier" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": early, "reason": "owner_close"}))
    (base / "missing-field").mkdir(parents=True)
    (base / "missing-field" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"reason": "owner_close"}))

    hist = owner_close_history(tmp_path)

    assert [h.get("tripped_at") for h in hist] == [None, early, late]


# ── announce_owner_close_history（Task 3 helper）─────────────────────────
def test_announce_owner_close_history_no_archive_is_silent(tmp_path):
    n = RecordingNotifier()
    announce_owner_close_history(tmp_path, n)
    assert n.records == []


def test_announce_owner_close_history_with_archive_warns_with_count_and_last_ts(tmp_path):
    at, _ = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    archive_owner_close(tmp_path)
    n = RecordingNotifier()
    announce_owner_close_history(tmp_path, n)
    assert len(n.records) == 1
    level, category, text, dedup_key = n.records[0]
    assert level == "warn"
    assert category == "killswitch"
    assert "1 次" in text
    assert at in text
    assert dedup_key == "owner_close_history"


# ── Task 11（第二輪審查修正 2026-09-08）──────────────────────────────────

def test_owner_close_terminal_includes_tripped_s(tmp_path):
    """C1：`tripped_s` 是 `tripped_at`（tz-aware）換算的 epoch 秒。"""
    at, now = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    terminal = owner_close_terminal(tmp_path)
    assert terminal is not None
    assert terminal["tripped_s"] == pytest.approx(now - 3600)


def test_owner_close_terminal_naive_tripped_at_yields_none_tripped_s(tmp_path):
    """C1：naive（無時區）`tripped_at` 不得被憑空當成 UTC 換算——terminal 判定
    仍成立（reason/phase 符合），但 `tripped_s` 必須是 None，fail-closed 交由
    呼叫端（CloseAllApplier／watcher）保守處理。"""
    _owner_close_arm(tmp_path, tripped_at="2026-09-01T00:00:00")
    terminal = owner_close_terminal(tmp_path)
    assert terminal is not None
    assert terminal["tripped_s"] is None


def test_last_owner_close_s_returns_epoch_of_last_archived(tmp_path):
    at, now = _hours_ago(1)
    _owner_close_arm(tmp_path, tripped_at=at)
    archive_owner_close(tmp_path)
    assert last_owner_close_s(tmp_path) == pytest.approx(now - 3600)


def test_last_owner_close_s_no_archive_is_none(tmp_path):
    assert last_owner_close_s(tmp_path) is None


def test_last_owner_close_s_rejects_naive_tripped_at(tmp_path):
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH / "x"
    base.mkdir(parents=True)
    (base / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": "2026-09-01T00:00:00", "reason": "owner_close"}))
    assert last_owner_close_s(tmp_path) is None


def test_archive_owner_close_arm_stays_when_samples_rename_fails(tmp_path, monkeypatch):
    """W3：peak／samples 先搬、ARM 最後搬——中途失敗時 ARM 仍在原位，
    `owner_close_terminal` 仍判定為終態，下一輪可以安全重試整個歸檔。"""
    at, _ = _hours_ago(1)
    arm = _owner_close_arm(tmp_path, tripped_at=at)
    from spark.copytrade.equity import SAMPLES_RELPATH
    samples_path = tmp_path / SAMPLES_RELPATH
    samples_path.parent.mkdir(parents=True, exist_ok=True)
    samples_path.write_text('[[1.0, "700"]]')

    real_rename = Path.rename

    def _boom_rename(self, target):
        if self == samples_path:
            raise OSError("disk full")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", _boom_rename)

    with pytest.raises(OSError):
        archive_owner_close(tmp_path)

    assert arm.exists()
    assert owner_close_terminal(tmp_path) is not None


# ── Task 12（第三輪審查修正 2026-09-08）──────────────────────────────────

def test_last_owner_close_s_falls_back_to_previous_when_last_entry_is_naive(tmp_path):
    """⭐ W2/W3：`last_owner_close_s` 改取所有可解析（aware）條目的最大 epoch，
    不是只看最後一筆——最後一筆 `tripped_at` 是 naive（無時區），前一筆合法，
    仍要回前一筆的 epoch，不能整個判 None。"""
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH
    early, now = _hours_ago(2)
    (base / "a-valid").mkdir(parents=True)
    (base / "a-valid" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": early, "reason": "owner_close"}))
    (base / "b-naive").mkdir(parents=True)
    (base / "b-naive" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": "2026-09-01T00:00:00", "reason": "owner_close"}))

    assert last_owner_close_s(tmp_path) == pytest.approx(now - 2 * 3600)


def test_owner_close_history_unreadable_archive_dir_returns_empty(tmp_path, monkeypatch):
    """⭐ W2/W3：歸檔子目錄不可讀（`iterdir()` 拋 `OSError`）→ 略過不 raise，
    回 `[]`（fail-safe：本函式是顯示/判斷輔助，不是安全閘門）。"""
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH
    base.mkdir(parents=True)
    (base / "x").mkdir()

    def _boom_iterdir(self):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "iterdir", _boom_iterdir)

    assert owner_close_history(tmp_path) == []


def test_owner_close_history_skips_entry_when_read_text_raises_oserror(tmp_path, monkeypatch):
    """⭐ W2/W3：單一歸檔子目錄的 `read_text()` 拋 `OSError`（不是 JSON 壞掉）
    → 只略過那一筆，不擋其餘筆數、不 raise。"""
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH
    at, _ = _hours_ago(1)
    (base / "broken").mkdir(parents=True)
    broken_arm = base / "broken" / ARM_FILE_RELPATH.name
    broken_arm.write_text(json.dumps({"tripped_at": at, "reason": "owner_close"}))
    (base / "ok").mkdir(parents=True)
    (base / "ok" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": at, "reason": "owner_close"}))

    real_read_text = Path.read_text

    def _maybe_boom(self, *a, **kw):
        if self == broken_arm:
            raise OSError("io error")
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", _maybe_boom)

    hist = owner_close_history(tmp_path)
    assert len(hist) == 1


def test_owner_close_history_sort_handles_non_string_tripped_at(tmp_path):
    """W4：`tripped_at` 若被手改成非字串型別（例如數字），排序 key 不得因為
    「跨型別比較」raise TypeError——非字串一律視同缺欄位、排最前；正常的字串
    `tripped_at` 排在它們之後。"""
    base = tmp_path / OWNER_CLOSE_ARCHIVE_RELPATH
    (base / "a").mkdir(parents=True)
    (base / "a" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": 12345, "reason": "owner_close"}))
    (base / "b").mkdir(parents=True)
    (base / "b" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"reason": "owner_close"}))
    at, _ = _hours_ago(1)
    (base / "c").mkdir(parents=True)
    (base / "c" / ARM_FILE_RELPATH.name).write_text(
        json.dumps({"tripped_at": at, "reason": "owner_close"}))

    hist = owner_close_history(tmp_path)  # 不 raise

    assert hist[-1]["tripped_at"] == at


# ── 2026-09-29 審查修正回歸釘（W1／W5）──────────────────────────────────
def test_owner_close_never_auto_rearms(tmp_path):
    """W5：owner 主動退出的鎖不得因冷靜期自動解開——step 0 排在 owner_close_terminal 之前，
    一旦放行就會對已收尾的帳戶重新建倉。"""
    at, now = _hours_ago(999)
    arm = _arm(tmp_path, tripped_at=at, reason="owner_close")
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert arm.exists()
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is False
    assert arm.exists()


def test_rearm_allowed_for_membership_is_pinned():
    """W5：兩張清單的成員釘死——改動任何一邊都必須有人來改這個測試。"""
    for manual in (False, True):
        assert rearm_allowed_for("drawdown", manual=manual)
        assert rearm_allowed_for("cost_breach", manual=manual)
        assert rearm_allowed_for("total_drawdown", manual=manual)
        assert not rearm_allowed_for("leader_revoked", manual=manual)
        assert not rearm_allowed_for("owner_close", manual=manual)
        assert not rearm_allowed_for("", manual=manual)
        assert not rearm_allowed_for(None, manual=manual)
        assert not rearm_allowed_for(123, manual=manual)


def test_total_drawdown_auto_rearm_stays_locked_when_peak_cannot_be_cleared(tmp_path):
    """W1：高水位清不掉（這裡用「該路徑是目錄」讓 unlink 拋 OSError）→ 不得刪 ARM、
    不得宣稱已 rebase；否則下一輪拿舊高水位立刻再 trip，變成每個冷靜期平倉一次。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH
    at, now = _hours_ago(13)
    arm = _arm(tmp_path, tripped_at=at, reason="total_drawdown")
    (tmp_path / LIFETIME_PEAK_RELPATH).mkdir(parents=True)
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert arm.exists(), "高水位清不掉就不能解鎖"
    assert any(r[0] == "critical" and "高水位" in r[2] for r in n.records)
    assert not any("已自動恢復跟單" in r[2] for r in n.records)


def test_total_drawdown_manual_rearm_stays_locked_when_peak_cannot_be_cleared(tmp_path):
    """W1 同型：簽章路徑也先清高水位再刪 ARM。"""
    from spark.copytrade.equity import LIFETIME_PEAK_RELPATH
    at, _ = _hours_ago(1)
    arm = _arm(tmp_path, tripped_at=at, reason="total_drawdown")
    (tmp_path / LIFETIME_PEAK_RELPATH).mkdir(parents=True)
    n = RecordingNotifier()
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is False
    assert arm.exists()


# ══ plan 2026-12-24 Task 11（U8／R22）：到期鎖定期間的訊息不再叫人「人工處理」══════════════

def _expiry_arm(root, *, tripped_at: str, phase: str | None = "complete",
                flat: bool = True, **extra):
    """`agent_expiry` 鎖（R24：靜音只認 `phase == "complete"`）；`phase=None` ＝ 缺這個鍵。
    `flat=True`（預設）＝同時寫出與該鎖 `tripped_at` 相符的「已確認清空」標記檔（R25：
    靜音只建立在引擎向交易所讀到的事實上）；`flat=False` ＝ 只有鎖、沒有標記。"""
    p = _arm(root, tripped_at=tripped_at, reason="agent_expiry")
    payload = json.loads(p.read_text())
    if phase is not None:
        payload["phase"] = phase
    payload.update(extra)
    p.write_text(json.dumps(payload))
    if flat:
        _write_flat_mark(root, tripped_at)
    return p


def _write_flat_mark(root, tripped_at: str) -> None:
    m = root / EXPIRY_FLAT_MARK_RELPATH
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(json.dumps({"tripped_at": tripped_at,
                             "confirmed_at": datetime.now(timezone.utc).isoformat()}))


def test_u8_a_agent_expiry_lock_auto_rearm_is_silent_even_after_cooldown(tmp_path):
    """(a) agent_expiry 鎖下 auto_rearm 回 False、notifier 零筆（含冷靜期早已過的時間點）。"""
    at, now = _hours_ago(999)
    arm = _expiry_arm(tmp_path, tripped_at=at)
    before = arm.read_bytes()
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert n.records == []
    assert arm.exists() and arm.read_bytes() == before
    # 冷靜期內也一樣安靜
    at2, now2 = _hours_ago(0.1)
    _expiry_arm(tmp_path, tripped_at=at2)
    assert auto_rearm_if_cooled_down(tmp_path, _settings(), n, now_s=now2) is False
    assert n.records == []


def test_u8_b_leader_revoked_still_warns_with_original_text(tmp_path):
    """(b) 其他不可自動恢復的 reason 仍發原本那則 warn（文字與 dedup_key 逐字不變）。"""
    at, now = _hours_ago(999)
    _arm(tmp_path, tripped_at=at, reason="leader_revoked")
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(), n, now_s=now) is False
    assert len(n.records) == 1
    level, cat, text, key = n.records[0]
    assert (level, cat, key) == ("warn", "killswitch", "rearm_blocked:leader_revoked")
    assert text == ("維持鎖定：觸發原因為 `leader_revoked`，不屬於可自動恢復的風險事件"
                    "（leader 撤銷、營運端緊急停機等只能人工處理）")


def test_u8_c_manual_rearm_agent_expiry_text_points_to_reauthorization(tmp_path):
    """(c) manual_rearm 在 agent_expiry 鎖下：文字指向重新授權、不含「只能人工處理」，鎖仍在。"""
    at, _ = _hours_ago(5)
    arm = _arm(tmp_path, tripped_at=at, reason="agent_expiry")
    n = RecordingNotifier()
    assert manual_rearm(tmp_path, n, requested_at_iso=_hours_ago(0)[0]) is False
    assert arm.exists()
    assert len(n.records) == 1
    level, cat, text, key = n.records[0]
    assert (level, cat, key) == ("warn", "killswitch", "manual_rearm_blocked:agent_expiry")
    assert "重新授權後會自動解除" in text and "不需人工處理" in text
    assert "只能人工處理" not in text
    # 對照組：其他 reason 的拒絕訊息逐字不變
    n2 = RecordingNotifier()
    _arm(tmp_path, tripped_at=at, reason="leader_revoked")
    assert manual_rearm(tmp_path, n2, requested_at_iso=_hours_ago(0)[0]) is False
    assert n2.records == [(
        "warn", "killswitch",
        "維持鎖定：觸發原因為 `leader_revoked`，不屬於客戶可自助解除的風險事件"
        "（leader 撤銷、營運端緊急停機等只能人工處理）",
        "manual_rearm_blocked:leader_revoked")]


def test_u8_d_trip_summary_text_depends_on_reason(tmp_path):
    """(d) agent_expiry 的 trip 總結指向重新授權；其他 reason 仍是「re-arm＝人工刪此檔」。"""
    n = RecordingNotifier()
    trip(FakeExecutor(), {"ETH": _position()}, n, tmp_path, _status(), reason="agent_expiry")
    crits = [r for r in n.records if r[0] == "critical"]
    assert len(crits) == 1
    assert "重新授權後自動解除" in crits[0][2] and "請勿手動刪檔" in crits[0][2]
    assert "人工刪此檔" not in crits[0][2]
    for reason in ("", "drawdown", "cost_breach", "leader_revoked", "owner_close"):
        root = tmp_path / f"r_{reason or 'blank'}"
        n2 = RecordingNotifier()
        trip(FakeExecutor(), {"ETH": _position()}, n2, root, _status(), reason=reason)
        crit = [r for r in n2.records if r[0] == "critical"]
        assert len(crit) == 1
        assert crit[0][2].endswith("（re-arm＝人工刪此檔）")
        assert "重新授權後自動解除" not in crit[0][2]


def test_u8_d_trip_agent_expiry_action_order_unchanged(tmp_path):
    """trip 的動作順序（寫鎖→撤單→平倉→覆寫鎖）不因 reason 改變。"""
    seen: list[str] = []

    def _on_close():
        seen.append("close:" + json.loads((tmp_path / ARM_FILE_RELPATH).read_text())["phase"])

    ex = FakeExecutor(open_orders=[_open_order("ETH", 1)], on_close=lambda *a, **k: _on_close())
    trip(ex, {"ETH": _position()}, RecordingNotifier(), tmp_path, _status(),
         reason="agent_expiry")
    assert [r[0] for r in ex.records] == ["get_open_orders", "cancel", "close"]
    assert seen == ["close:flatten_in_progress"]          # 平倉當下鎖已在、且還是 preliminary
    assert json.loads((tmp_path / ARM_FILE_RELPATH).read_text())["phase"] == "complete"


def test_u8_e_agent_expiry_lock_helper(tmp_path):
    """(e) 無鎖／別種鎖／payload 壞掉 → None；agent_expiry 鎖 → dict 且帶 residual_exposure。"""
    assert agent_expiry_lock(tmp_path) is None
    at, _ = _hours_ago(1)
    _arm(tmp_path, tripped_at=at, reason="drawdown")
    assert agent_expiry_lock(tmp_path) is None
    arm = _arm(tmp_path, tripped_at=at, reason="")
    assert agent_expiry_lock(tmp_path) is None
    arm.write_text("{not json")
    assert agent_expiry_lock(tmp_path) is None
    arm.write_text(json.dumps({"reason": "agent_expiry"}))      # 缺 tripped_at＝讀不出來
    assert agent_expiry_lock(tmp_path) is None
    arm = _expiry_arm(tmp_path, tripped_at=at)
    lock = agent_expiry_lock(tmp_path)
    assert lock is not None and lock["reason"] == "agent_expiry"
    assert lock["residual_exposure"] is False
    payload = json.loads(arm.read_text())
    payload["failures"] = ["ETH"]
    arm.write_text(json.dumps(payload))
    lock = agent_expiry_lock(tmp_path)
    assert lock is not None and lock["residual_exposure"] is True


# ══ plan 2026-12-24 Task 11-fix1（R24）：靜音只適用於「確定已平倉完成」的到期鎖 ══════════════

_ORIGINAL_BLOCKED_TEXT = ("維持鎖定：觸發原因為 `{reason}`，不屬於可自動恢復的風險事件"
                          "（leader 撤銷、營運端緊急停機等只能人工處理）")


@pytest.mark.parametrize("phase", ["flatten_in_progress", None, "", "Complete", 1])
def test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced(tmp_path, phase):
    """(q) `agent_expiry` 鎖但 phase 不是 complete（trip 中途被終止／缺鍵）：
    `agent_expiry_lock` 回 None；auto_rearm 發改動前那則 warn；鎖不被刪。"""
    at, now = _hours_ago(999)
    arm = _expiry_arm(tmp_path, tripped_at=at, phase=phase)
    assert agent_expiry_lock(tmp_path) is None
    before = arm.read_bytes()
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert n.records == [("warn", "killswitch",
                          _ORIGINAL_BLOCKED_TEXT.format(reason="agent_expiry"),
                          "rearm_blocked:agent_expiry")]
    assert arm.exists() and arm.read_bytes() == before


def test_u8_q_trip_interrupted_mid_flatten_leaves_lock_that_is_not_silenced(tmp_path):
    """(q) 真實造法：`trip` 在平倉時中途被終止（例外往外傳）→ 鎖停在 flatten_in_progress →
    `agent_expiry_lock` 回 None、auto_rearm 發原 warn。"""
    def _die(*a, **k):
        raise KeyboardInterrupt("simulated SIGTERM mid-flatten")

    ex = FakeExecutor(on_close=_die)
    with pytest.raises(KeyboardInterrupt):
        trip(ex, {"ETH": _position()}, RecordingNotifier(), tmp_path, _status(),
             reason="agent_expiry")
    assert json.loads((tmp_path / ARM_FILE_RELPATH).read_text())["phase"] == "flatten_in_progress"
    assert agent_expiry_lock(tmp_path) is None
    n = RecordingNotifier()
    now = datetime.now(timezone.utc).timestamp() + 999 * 3600
    assert auto_rearm_if_cooled_down(tmp_path, _settings(), n, now_s=now) is False
    assert [r[3] for r in n.records] == ["rearm_blocked:agent_expiry"]


def test_u8_r_residual_exposure_lock_without_flat_mark_is_not_silenced_in_auto_rearm(tmp_path):
    """(r，R25 改寫) phase=complete 且 failures 非空、沒有「已確認清空」標記：`agent_expiry_lock`
    回 None，auto_rearm 發改動前那則 warn（有東西沒清掉＝維持大聲）。"""
    at, now = _hours_ago(999)
    _expiry_arm(tmp_path, tripped_at=at, flat=False, failures=["ETH"])
    assert agent_expiry_lock(tmp_path) is None
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert n.records == [("warn", "killswitch",
                          _ORIGINAL_BLOCKED_TEXT.format(reason="agent_expiry"),
                          "rearm_blocked:agent_expiry")]


def _set_phase_complete(p) -> None:
    payload = json.loads(p.read_text())
    payload["phase"] = "complete"
    p.write_text(json.dumps(payload))


def _write_lock_variant(root, variant: str):
    """(s) 的鎖檔變體；回 (預期 auto_rearm 在冷靜期內的通知清單)。"""
    at, _ = _hours_ago(1)                       # 冷靜期（預設 ≥2h、此處 12h）內
    if variant == "corrupt":
        p = root / ARM_FILE_RELPATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not json")
        return [("warn", "killswitch",
                 f"維持鎖定：ARM 檔的觸發時間無法解析（{p}），不能證明冷靜期已過——"
                 f"自動恢復不執行，需人工刪檔", "rearm_unparseable")]
    if variant == "owner_close_incomplete":
        p = _arm(root, tripped_at=at, reason="owner_close")
        payload = json.loads(p.read_text())
        payload["phase"] = "flatten_in_progress"
        p.write_text(json.dumps(payload))
        reason: object = "owner_close"
    elif variant == "non_str_reason":
        p = _arm(root, tripped_at=at, reason=123)  # type: ignore[arg-type]
        _set_phase_complete(p)
        reason = 123
    else:
        # phase=complete：只靠 reason 比對就能被放寬的變異，不能被「缺 phase」意外擋下
        p = _arm(root, tripped_at=at, reason=variant)
        _set_phase_complete(p)
        reason = variant
        if variant in ("drawdown", "cost_breach", "total_drawdown"):
            return []                           # 可恢復的原因：冷靜期內安靜等待
    return [("warn", "killswitch", _ORIGINAL_BLOCKED_TEXT.format(reason=reason or "未標示"),
             f"rearm_blocked:{reason}")]


_S_VARIANTS = ["leader_revoked", "cost_breach", "total_drawdown", "drawdown", "",
               "owner_close_incomplete", "non_str_reason", "corrupt"]


@pytest.mark.parametrize("variant", _S_VARIANTS)
def test_u8_s_other_locks_are_never_silenced(tmp_path, variant):
    """(s)＝W1／W3：別種鎖（含空字串 reason、未完成的 owner_close、reason 非字串、壞檔）——
    `agent_expiry_lock` 回 None；auto_rearm 的通知與改動前逐字相同。"""
    expected = _write_lock_variant(tmp_path, variant)
    assert agent_expiry_lock(tmp_path) is None
    n = RecordingNotifier()
    _, now = _hours_ago(1)
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert n.records == expected


# ══ plan 2026-12-24 Task 11-fix2（R25）：靜音只建立在「引擎向交易所讀到清空」的標記上 ══════════════

def _read_mark(root) -> dict:
    return json.loads((root / EXPIRY_FLAT_MARK_RELPATH).read_text())


def test_u8_aa_expiry_lock_without_mark_is_not_silenced_and_check_is_pending(tmp_path):
    """鎖 complete、沒有標記：`agent_expiry_lock` 回 None、pending 為真、auto_rearm 發原 warn。"""
    at, now = _hours_ago(999)
    _expiry_arm(tmp_path, tripped_at=at, flat=False)
    assert agent_expiry_lock(tmp_path) is None
    assert expiry_flat_check_pending(tmp_path) is True
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert [r[3] for r in n.records] == ["rearm_blocked:agent_expiry"]


def test_u8_aa_mark_expiry_lock_flat_writes_mark_bound_to_tripped_at_then_silences(tmp_path):
    at, now = _hours_ago(999)
    arm = _expiry_arm(tmp_path, tripped_at=at, flat=False)
    arm_before = arm.read_bytes()
    assert mark_expiry_lock_flat(tmp_path) is True
    mark = _read_mark(tmp_path)
    assert mark["tripped_at"] == at and datetime.fromisoformat(mark["confirmed_at"])
    assert arm.read_bytes() == arm_before                      # 不改寫鎖檔本身
    assert not list((tmp_path / EXPIRY_FLAT_MARK_RELPATH).parent.glob("*.tmp"))
    assert expiry_flat_check_pending(tmp_path) is False        # 已確認 → 不再 pending
    first = (tmp_path / EXPIRY_FLAT_MARK_RELPATH).read_bytes()
    assert mark_expiry_lock_flat(tmp_path) is False            # 已確認 → 非 pending → 不再寫
    assert (tmp_path / EXPIRY_FLAT_MARK_RELPATH).read_bytes() == first
    lock = agent_expiry_lock(tmp_path)
    assert lock is not None and lock["reason"] == "agent_expiry"
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                                     n, now_s=now) is False
    assert n.records == []


def test_u8_aa_stale_mark_from_previous_lock_does_not_silence_until_reconfirmed(tmp_path):
    """上一把鎖留下的舊標記（tripped_at 不同）：lock 回 None、pending 為真；重新確認後才靜音。"""
    old_at, _ = _hours_ago(500)
    new_at, _ = _hours_ago(2)
    _write_flat_mark(tmp_path, old_at)
    _expiry_arm(tmp_path, tripped_at=new_at, flat=False)
    assert agent_expiry_lock(tmp_path) is None
    assert expiry_flat_check_pending(tmp_path) is True
    assert mark_expiry_lock_flat(tmp_path) is True
    assert _read_mark(tmp_path)["tripped_at"] == new_at
    assert agent_expiry_lock(tmp_path) is not None


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", "null", "123", "{}",
                                     '{"tripped_at": 5}', ""])
def test_u8_aa_corrupt_or_non_dict_mark_is_not_silenced(tmp_path, content):
    at, _ = _hours_ago(2)
    _expiry_arm(tmp_path, tripped_at=at, flat=False)
    m = tmp_path / EXPIRY_FLAT_MARK_RELPATH
    m.parent.mkdir(parents=True, exist_ok=True)
    m.write_text(content)
    assert agent_expiry_lock(tmp_path) is None
    assert expiry_flat_check_pending(tmp_path) is True


def test_u8_ab_mark_write_failure_returns_false_and_stays_loud(tmp_path, caplog):
    """標記寫入失敗（OSError）：回 False、不 raise、維持大聲（lock 為 None）。"""
    at, now = _hours_ago(999)
    _expiry_arm(tmp_path, tripped_at=at, flat=False)
    m = tmp_path / EXPIRY_FLAT_MARK_RELPATH
    m.mkdir(parents=True)                       # 標記路徑被目錄佔住 → os.replace 失敗（OSError）
    assert mark_expiry_lock_flat(tmp_path) is False
    assert agent_expiry_lock(tmp_path) is None
    assert expiry_flat_check_pending(tmp_path) is True
    n = RecordingNotifier()
    auto_rearm_if_cooled_down(tmp_path, _settings(risk_cooldown_hours=Decimal("12")),
                              n, now_s=now)
    assert [r[3] for r in n.records] == ["rearm_blocked:agent_expiry"]
    assert any("標記寫入失敗" in r.message for r in caplog.records)
    assert not list(m.parent.glob("*.tmp"))                    # 失敗路徑不留殘檔


def test_u8_ab_mark_write_oserror_from_tmp_write_returns_false_and_leaves_no_tmp(
        tmp_path, monkeypatch):
    """寫 tmp 檔時 OSError（磁碟滿／權限）：回 False、不 raise、不留殘檔、維持大聲。"""
    at, _ = _hours_ago(2)
    _expiry_arm(tmp_path, tripped_at=at, flat=False)
    real_write_text = Path.write_text

    def _boom(self, *a, **k):
        if self.name.startswith("agent_expiry_flat"):
            raise OSError(28, "No space left on device")
        return real_write_text(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", _boom)
    assert mark_expiry_lock_flat(tmp_path) is False
    assert not (tmp_path / EXPIRY_FLAT_MARK_RELPATH).exists()
    assert agent_expiry_lock(tmp_path) is None


@pytest.mark.parametrize("variant", ["no_lock", "drawdown", "leader_revoked", "unfinished",
                                     "phaseless", "corrupt"])
def test_u8_ac_pending_false_and_mark_refused_for_non_expiry_or_unfinished_locks(tmp_path, variant):
    """(ac 的 killswitch 半) 沒鎖／別種鎖／未完成的 agent_expiry／壞鎖檔：pending 為假、不寫標記。"""
    at, _ = _hours_ago(2)
    if variant == "drawdown":
        _arm(tmp_path, tripped_at=at, reason="drawdown")
    elif variant == "leader_revoked":
        p = _arm(tmp_path, tripped_at=at, reason="leader_revoked")
        _set_phase_complete(p)
    elif variant == "unfinished":
        _expiry_arm(tmp_path, tripped_at=at, phase="flatten_in_progress", flat=False)
    elif variant == "phaseless":
        _expiry_arm(tmp_path, tripped_at=at, phase=None, flat=False)
    elif variant == "corrupt":
        p = tmp_path / ARM_FILE_RELPATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("{not json")
    assert expiry_flat_check_pending(tmp_path) is False
    assert mark_expiry_lock_flat(tmp_path) is False
    assert not (tmp_path / EXPIRY_FLAT_MARK_RELPATH).exists()
    assert agent_expiry_lock(tmp_path) is None


def test_u8_aa_mark_survives_alongside_trip_written_lock(tmp_path):
    """真實 trip 寫出的鎖（reason=agent_expiry、phase=complete）→ 標記可寫、之後靜音。"""
    trip(FakeExecutor(), {"ETH": _position()}, RecordingNotifier(), tmp_path, _status(),
         reason="agent_expiry")
    assert agent_expiry_lock(tmp_path) is None                 # trip 之後、確認之前：大聲
    assert expiry_flat_check_pending(tmp_path) is True
    assert mark_expiry_lock_flat(tmp_path) is True
    assert agent_expiry_lock(tmp_path) is not None


def test_u8_ai_mark_success_emits_one_warning_log_failure_and_non_pending_do_not(tmp_path, caplog):
    """(ai) `mark_expiry_lock_flat` 成功時留一行 warning（含 tripped_at 與「已連續 3 輪向交易所確認
    無永續部位、無掛單」，R28）；寫入失敗與非 pending 時沒有這一行。"""
    import logging
    caplog.set_level(logging.WARNING)
    msg = "已連續 3 輪向交易所確認無永續部位、無掛單"

    # 非 pending（沒有鎖）→ 不寫、沒有確認 log
    assert mark_expiry_lock_flat(tmp_path / "nolock") is False
    assert not [r for r in caplog.records if msg in r.getMessage()]

    # 寫入失敗 → 沒有確認 log
    at, _ = _hours_ago(999)
    fail_root = tmp_path / "fail"
    _expiry_arm(fail_root, tripped_at=at, flat=False)
    (fail_root / EXPIRY_FLAT_MARK_RELPATH).mkdir(parents=True)
    assert mark_expiry_lock_flat(fail_root) is False
    assert not [r for r in caplog.records if msg in r.getMessage()]

    # 成功 → 恰好一行 warning，含 tripped_at
    ok_root = tmp_path / "ok"
    _expiry_arm(ok_root, tripped_at=at, flat=False)
    caplog.clear()
    assert mark_expiry_lock_flat(ok_root) is True
    hits = [r for r in caplog.records if msg in r.getMessage()]
    assert len(hits) == 1 and hits[0].levelno == logging.WARNING
    assert at in hits[0].getMessage()

    # 已確認 → 再呼叫是非 pending → 不再留 log
    caplog.clear()
    assert mark_expiry_lock_flat(ok_root) is False
    assert not [r for r in caplog.records if msg in r.getMessage()]


# ══ plan 2026-12-24 Task 11-fix4（R28）：確認清空前的安靜期、pending 的 tripped_at ═══════════════════

_T0 = 1_800_000_000.0


def _quiet_arm(root, *, age_s: float, flat: bool = False, **kw):
    """`agent_expiry` 鎖，`tripped_at` ＝ `_T0 - age_s`（年齡 age_s 秒，以 `now_s=_T0` 檢查）。"""
    at = datetime.fromtimestamp(_T0 - age_s, timezone.utc).isoformat()
    _expiry_arm(root, tripped_at=at, flat=flat, **kw)
    return at


@pytest.mark.parametrize("age,expected", [
    (0, True), (1, True), (EXPIRY_FLAT_GRACE_S, True),
    (EXPIRY_FLAT_GRACE_S + 1, False), (10 * 86400, False),
    (-1, False), (-3600, False),
], ids=["age0", "age1", "age300", "age301", "age10d", "future_1s", "future_1h"])
def test_u8_an_quiet_window_bounds(tmp_path, age, expected):
    """(an) 無標記、鎖 complete 且 residual 為 False：年齡 0／300 → True、301／負值（鎖在未來）→ False。"""
    _quiet_arm(tmp_path, age_s=age)
    assert agent_expiry_lock(tmp_path) is None
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is expected


@pytest.mark.parametrize("extra", [{"failures": ["ETH"]}, {"orders_not_cancelled": True}],
                         ids=["failures", "orders_not_cancelled"])
def test_u8_an_residual_true_is_never_quiet_without_mark(tmp_path, extra):
    _quiet_arm(tmp_path, age_s=10, **extra)
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


def test_u8_an_residual_none_is_never_quiet(tmp_path):
    """halt_status 的 residual_exposure 為 None（讀不到 ARM payload 的 tripped_at）→ 不算安靜。"""
    _expiry_arm(tmp_path, tripped_at="not-a-timestamp", flat=False)
    assert halt_status(tmp_path)["residual_exposure"] is None
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


@pytest.mark.parametrize("phase", ["flatten_in_progress", "", None])
def test_u8_an_unfinished_lock_is_never_quiet(tmp_path, phase):
    _quiet_arm(tmp_path, age_s=10, phase=phase)
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


@pytest.mark.parametrize("reason", ["drawdown", "leader_revoked", "owner_close", "total_drawdown", ""])
def test_u8_an_other_reason_is_never_quiet(tmp_path, reason):
    at = datetime.fromtimestamp(_T0 - 10, timezone.utc).isoformat()
    p = _arm(tmp_path, tripped_at=at, reason=reason)
    payload = json.loads(p.read_text())
    payload["phase"] = "complete"
    p.write_text(json.dumps(payload))
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


def test_u8_an_no_lock_and_corrupt_lock_are_not_quiet(tmp_path):
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("[1, 2]")
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False
    p.write_text("{not json")
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


def test_u8_an_naive_tripped_at_is_not_quiet(tmp_path):
    """tripped_at 沒有時區 → 不能證明年齡 → 不算安靜。"""
    _expiry_arm(tmp_path, tripped_at="2027-01-15T08:00:00", flat=False)
    now = datetime(2027, 1, 15, 8, 0, 5).timestamp()
    assert expiry_lock_quiet(tmp_path, now_s=now) is False


@pytest.mark.parametrize("age", [0, 10 * 86400, -3600], ids=["fresh", "old", "future"])
def test_u8_an_matching_mark_is_quiet_regardless_of_age(tmp_path, age):
    _quiet_arm(tmp_path, age_s=age, flat=True)
    assert agent_expiry_lock(tmp_path) is not None
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is True


def test_u8_an_stale_mark_does_not_make_an_old_lock_quiet(tmp_path):
    _quiet_arm(tmp_path, age_s=10 * 86400, flat=False)
    _write_flat_mark(tmp_path, "2020-01-01T00:00:00+00:00")
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


def test_u8_an_internal_exception_is_loud(tmp_path, monkeypatch):
    import spark.copytrade.killswitch as ks
    _quiet_arm(tmp_path, age_s=10)
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is True

    def _boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(ks, "halt_status", _boom)
    assert expiry_lock_quiet(tmp_path, now_s=_T0) is False


def test_u8_an_default_clock_is_the_wall_clock(tmp_path):
    import time as _time
    now = _time.time()
    p = _expiry_arm(tmp_path, tripped_at=datetime.fromtimestamp(now - 5, timezone.utc).isoformat(),
                    flat=False)
    assert expiry_lock_quiet(tmp_path) is True
    p.unlink()
    _expiry_arm(tmp_path, tripped_at=datetime.fromtimestamp(now - 3600, timezone.utc).isoformat(),
                flat=False)
    assert expiry_lock_quiet(tmp_path) is False


def test_u8_an_auto_rearm_is_silent_inside_grace_and_warns_after(tmp_path):
    """auto_rearm_if_cooled_down 用自己的 now_s 傳給安靜期判斷：300 秒內零通知、之後 rearm_blocked warn。"""
    _quiet_arm(tmp_path, age_s=EXPIRY_FLAT_GRACE_S)
    n = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, CopySettings(), n, now_s=_T0) is False
    assert n.records == []
    n2 = RecordingNotifier()
    assert auto_rearm_if_cooled_down(tmp_path, CopySettings(), n2, now_s=_T0 + 1) is False
    assert [r[3] for r in n2.records] == ["rearm_blocked:agent_expiry"]


def test_u8_an_pending_tripped_at_returns_the_lock_string_only_when_pending(tmp_path):
    assert expiry_flat_pending_tripped_at(tmp_path) is None                 # 沒鎖
    at = _quiet_arm(tmp_path, age_s=10)
    assert expiry_flat_pending_tripped_at(tmp_path) == at                   # pending → 字串
    assert expiry_flat_check_pending(tmp_path) is True
    _write_flat_mark(tmp_path, at)
    assert expiry_flat_pending_tripped_at(tmp_path) is None                 # 已確認
    assert expiry_flat_check_pending(tmp_path) is False
