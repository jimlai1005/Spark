"""`ExpiryFlatConfirmer`（plan 2026-12-24 Task 11-fix4，R28，測試 (al)）。

永久靜音不能建立在一次觀察上：連續 `EXPIRY_FLAT_CONFIRM_READS` 輪讀到「無部位、無掛單」（每次計入的
讀取相隔 ≥ `EXPIRY_FLAT_CONFIRM_MIN_GAP_S` 秒）才寫標記。單元測試：假 adapter（可腳本化回應）＋可控單調時鐘，
鎖檔直接寫進 tmp_path；全離線、不碰任何交易所。
"""
import json
from datetime import datetime, timezone

import pytest

import scripts.run_copytrade as rc
from spark.copytrade.killswitch import (ARM_FILE_RELPATH, EXPIRY_FLAT_CONFIRM_MIN_GAP_S,
                                        EXPIRY_FLAT_CONFIRM_READS, EXPIRY_FLAT_GRACE_S,
                                        EXPIRY_FLAT_MARK_RELPATH, agent_expiry_lock)

GAP = EXPIRY_FLAT_CONFIRM_MIN_GAP_S


class _Ex:
    my_address = "0xme"


class _Adapter:
    """`script` 依序給每次 `account_is_flat` 的回應（值或例外）；用完就一直回最後一個。"""

    def __init__(self, *script):
        self.script = list(script)
        self.n = 0

    def account_is_flat(self, address):
        assert address == "0xme"
        item = self.script[min(self.n, len(self.script) - 1)]
        self.n += 1
        if isinstance(item, Exception):
            raise item
        return item

    def get_positions(self, address):
        raise AssertionError("確認器不得呼叫 get_positions")


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


def _write_lock(root, *, reason="agent_expiry", phase="complete", tripped_at=None):
    tripped_at = tripped_at or datetime.now(timezone.utc).isoformat()
    p = root / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"tripped_at": tripped_at, "reason": reason, "current": "0", "peak": "0",
               "drawdown_pct": "0"}
    if phase is not None:
        payload["phase"] = phase
    p.write_text(json.dumps(payload))
    return tripped_at


def _mark(root) -> dict | None:
    p = root / EXPIRY_FLAT_MARK_RELPATH
    return json.loads(p.read_text()) if p.exists() else None


def _make(tmp_path, *script):
    clock = _Clock()
    adapter = _Adapter(*script)
    return rc.ExpiryFlatConfirmer(adapter, _Ex(), tmp_path, monotonic_fn=clock), adapter, clock


def _step(confirm, clock, gap=GAP):
    """跑一輪，之後把時鐘推進 gap（下一輪剛好滿最小間隔）。"""
    confirm()
    clock.advance(gap)


def test_constants_are_the_plan_values():
    assert (EXPIRY_FLAT_CONFIRM_READS, EXPIRY_FLAT_CONFIRM_MIN_GAP_S) == (3, 30)
    # 第五輪審核 S1：安靜期長度要被字面值釘住——邊界測試都用常數本身參數化，常數放大十倍也不會轉紅。
    assert EXPIRY_FLAT_GRACE_S == 300


def test_one_and_two_flat_reads_do_not_mark_third_does(tmp_path):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    _step(confirm, clock)
    assert _mark(tmp_path) is None and confirm.streak == 1
    _step(confirm, clock)
    assert _mark(tmp_path) is None and confirm.streak == 2
    _step(confirm, clock)
    assert adapter.n == 3
    assert _mark(tmp_path) is not None and agent_expiry_lock(tmp_path) is not None


def test_flat_flat_notflat_flat_flat_does_not_mark_one_more_does(tmp_path):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True, True, False, True, True, True)
    for _ in range(5):
        _step(confirm, clock)
    assert _mark(tmp_path) is None and confirm.streak == 2
    _step(confirm, clock)
    assert _mark(tmp_path) is not None


@pytest.mark.parametrize("bad", [ValueError("assetPositions"), ConnectionResetError("x"),
                                 False, None, "yes", 1],
                         ids=["valueerror", "connreset", "false", "none", "truthy_str", "truthy_int"])
def test_any_non_true_result_resets_the_streak(tmp_path, bad):
    """例外、False、非 bool 的怪值（`is not True`）都歸零；之後要再連續三次。"""
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True, True, bad, True, True)
    for _ in range(3):
        _step(confirm, clock)
    assert confirm.streak == 0 and _mark(tmp_path) is None
    _step(confirm, clock)
    _step(confirm, clock)
    assert confirm.streak == 2 and _mark(tmp_path) is None
    _step(confirm, clock)                      # 腳本用完後一直回最後一個（True）→ 第 3 次
    assert _mark(tmp_path) is not None


def test_tripped_at_change_resets_the_streak(tmp_path):
    _write_lock(tmp_path, tripped_at="2026-12-26T00:00:00+00:00")
    confirm, adapter, clock = _make(tmp_path, True)
    _step(confirm, clock)
    _step(confirm, clock)
    assert confirm.streak == 2
    _write_lock(tmp_path, tripped_at="2026-12-27T00:00:00+00:00")     # 新的一把鎖
    _step(confirm, clock)
    assert confirm.streak == 1 and _mark(tmp_path) is None
    _step(confirm, clock)
    _step(confirm, clock)
    assert _mark(tmp_path)["tripped_at"] == "2026-12-27T00:00:00+00:00"


def test_second_call_inside_min_gap_neither_reads_nor_changes_streak(tmp_path):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True, False)
    confirm()
    assert adapter.n == 1 and confirm.streak == 1
    clock.advance(GAP - 1)
    confirm()                                  # 距上次計入 29 秒：不讀、不加、不歸零
    assert adapter.n == 1 and confirm.streak == 1
    clock.advance(1)                           # 剛好 30 秒：讀（腳本第 2 個＝False → 歸零）
    confirm()
    assert adapter.n == 2 and confirm.streak == 0


def test_min_gap_applies_between_every_pair_of_counted_reads(tmp_path):
    """第五輪審核 S2：最小間隔是「距上一次計入」，不是「距第一次」——第 2、3 次之間同樣要滿 30 秒。"""
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    confirm()                                  # t0：第 1 次計入
    clock.advance(GAP)
    confirm()                                  # t0+30：第 2 次計入
    assert adapter.n == 2 and confirm.streak == 2
    clock.advance(5)
    confirm()                                  # t0+35：距第 2 次只有 5 秒 → 不讀、不加
    assert adapter.n == 2 and confirm.streak == 2
    assert _mark(tmp_path) is None
    clock.advance(GAP - 6)
    confirm()                                  # t0+59：距第 2 次 29 秒 → 仍不讀
    assert adapter.n == 2 and _mark(tmp_path) is None
    clock.advance(1)
    confirm()                                  # t0+60：滿 30 秒 → 第 3 次計入、寫標記
    assert adapter.n == 3 and _mark(tmp_path) is not None


def test_three_calls_squeezed_into_one_instant_never_mark(tmp_path):
    """輪距被設得很短時，三次讀取不得擠在同一瞬間湊數。"""
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    for _ in range(10):
        confirm()
        clock.advance(1)
    assert _mark(tmp_path) is None
    assert adapter.n == 1 and confirm.streak == 1            # 10 秒內只有第一次計入


def test_not_pending_makes_zero_reads_and_zeroes_the_streak(tmp_path):
    ta = _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    _step(confirm, clock)
    _step(confirm, clock)
    assert confirm.streak == 2
    _write_lock(tmp_path, reason="drawdown")                    # 不再是 agent_expiry
    n = adapter.n
    _step(confirm, clock)
    assert adapter.n == n and confirm.streak == 0
    _write_lock(tmp_path, tripped_at=ta)                         # 同一把 tripped_at 回來也要從 0 重數
    _step(confirm, clock)
    assert confirm.streak == 1


@pytest.mark.parametrize("variant", ["no_lock", "other_reason", "unfinished", "no_phase"])
def test_never_reads_the_exchange_unless_pending(tmp_path, variant):
    if variant == "other_reason":
        _write_lock(tmp_path, reason="drawdown")
    elif variant == "unfinished":
        _write_lock(tmp_path, phase="flatten_in_progress")
    elif variant == "no_phase":
        _write_lock(tmp_path, phase=None)
    confirm, adapter, clock = _make(tmp_path, True)
    for _ in range(5):
        _step(confirm, clock)
    assert adapter.n == 0 and _mark(tmp_path) is None


def test_after_the_mark_is_written_there_are_zero_further_reads(tmp_path):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    for _ in range(3):
        _step(confirm, clock)
    assert _mark(tmp_path) is not None
    n = adapter.n
    for _ in range(5):
        _step(confirm, clock)
    assert adapter.n == n and confirm.streak == 0


def test_mark_write_failure_keeps_streak_and_retries_next_round_with_a_fresh_read(tmp_path, monkeypatch):
    import spark.copytrade.killswitch as ks
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    real_replace = ks.os.replace

    def _fail(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ks.os, "replace", _fail)
    for _ in range(3):
        _step(confirm, clock)
    assert _mark(tmp_path) is None and confirm.streak == 3
    n = adapter.n
    monkeypatch.setattr(ks.os, "replace", real_replace)
    _step(confirm, clock)
    assert adapter.n == n + 1                                   # 重試前先再讀一次
    assert _mark(tmp_path) is not None


def test_failed_retry_read_resets_instead_of_marking(tmp_path, monkeypatch):
    """寫檔失敗後下一輪的讀取若不是清空，不得憑上一輪的記錄寫標記。"""
    import spark.copytrade.killswitch as ks
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True, True, True, False)
    monkeypatch.setattr(ks.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "full")))
    for _ in range(3):
        _step(confirm, clock)
    monkeypatch.undo()
    _step(confirm, clock)
    assert confirm.streak == 0 and _mark(tmp_path) is None


def test_never_raises_even_when_internals_blow_up(tmp_path, monkeypatch):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)

    def _boom(root):
        raise RuntimeError("boom")

    monkeypatch.setattr(rc, "expiry_flat_pending_tripped_at", _boom)
    confirm()                                                    # 不 raise
    monkeypatch.undo()
    monkeypatch.setattr(rc, "mark_expiry_lock_flat", _boom)
    for _ in range(3):
        _step(confirm, clock)                                    # 不 raise


def test_at_most_one_read_per_call(tmp_path):
    _write_lock(tmp_path)
    confirm, adapter, clock = _make(tmp_path, True)
    for i in range(1, 6):
        before = adapter.n
        confirm()
        assert adapter.n - before <= 1
        clock.advance(GAP)


def test_default_clock_is_time_monotonic(tmp_path):
    import inspect
    import time
    sig = inspect.signature(rc.ExpiryFlatConfirmer.__init__)
    assert sig.parameters["monotonic_fn"].default is time.monotonic
