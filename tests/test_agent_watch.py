"""agent_watch——引擎代理授權監看核心（plan 2026-12-24 Task 4）。

對照表（plan Task 4「測試」段條號 → 測試函式）：
 1 → test_decide_*
 2 → test_due_alert_*
 3 → test_should_check_*
 4 → test_tick_authorized_does_not_touch_key_files
 5 → test_tick_switches_to_staged_once
 6 → test_tick_switches_to_active_file_when_staged_missing
 7 → test_tick_unauthorized_alert_and_realert
 8 → test_tick_query_failure_*
 9 → test_expiry_threshold_alert_sent_once_*
10 → test_corrupt_state_file_*
11 → test_rebind_failure_*
12 → test_is_agent_rejection_*
13 → test_in_flatten_window_*
14 → test_expiry_warning_text_mentions_auto_flatten
"""
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from spark.agent_authz import DAY_MS, AgentApproval
from spark.copytrade.agent_watch import (
    AGENT_REJECT_PHRASES,
    CHECK_INTERVAL_S,
    EXPIRY_FLATTEN_LEAD_S,
    STAGED_FAST_POLL_S,
    UNAUTHORIZED_REALERT_S,
    UNKNOWN_WARN_AFTER,
    AgentView,
    AgentWatch,
    decide,
    due_alert,
    in_flatten_window,
    is_agent_rejection,
    should_check,
)
from spark.copytrade.notifier import Notifier, RecordingNotifier

USER = "0x" + "9" * 40
X = "0x" + "a" * 40   # 使用中
Y = "0x" + "b" * 40   # 預備／新
Z = "0x" + "c" * 40
NOW_S = 1_800_000_000.0
NOW_MS = int(NOW_S * 1000)


def ap(address: str, vu: int | None = None, name: str = "Filet") -> AgentApproval:
    return AgentApproval(address=address.lower(), name=name, valid_until_ms=vu)


def signer(address: str) -> SimpleNamespace:
    return SimpleNamespace(address=address)


# ── 1 decide ────────────────────────────────────────────────────────────

def test_decide_unknown_when_agents_none():
    v = decide(agents=None, in_use=X, active_file=Y, staged_file=Z)
    assert v == AgentView("unknown", X, None, None)


def test_decide_in_use_authorized_no_switch_even_if_files_also_listed():
    agents = [ap(X, 123), ap(Y, 456)]
    v = decide(agents=agents, in_use=X, active_file=Y, staged_file=Z)
    assert v == AgentView("authorized", X, 123, None)


def test_decide_in_use_match_is_case_insensitive():
    v = decide(agents=[ap(X, 5)], in_use=X.upper().replace("0X", "0x"),
               active_file=None, staged_file=None)
    assert v.status == "authorized" and v.address == X and v.switch_to is None


def test_decide_switch_to_active_file():
    v = decide(agents=[ap(Y, 77)], in_use=X, active_file=Y, staged_file=Z)
    assert v == AgentView("authorized", Y, 77, "active_file")


def test_decide_switch_to_staged_file():
    v = decide(agents=[ap(Z, 88)], in_use=X, active_file=Y, staged_file=Z)
    assert v == AgentView("authorized", Z, 88, "staged_file")


def test_decide_active_file_equal_in_use_is_not_switchable():
    # in_use 不在清單，active_file 與 in_use 相同 → 不算可換，改看預備檔
    v = decide(agents=[ap(Z, 9)], in_use=X, active_file=X, staged_file=Z)
    assert v.switch_to == "staged_file"
    v2 = decide(agents=[ap(Y, 9)], in_use=X, active_file=X, staged_file=None)
    assert v2 == AgentView("unauthorized", X, None, None)


def test_decide_unauthorized_when_nothing_listed():
    v = decide(agents=[ap(Z, 1)], in_use=X, active_file=Y, staged_file=None)
    assert v == AgentView("unauthorized", X, None, None)
    v = decide(agents=[], in_use=X, active_file=None, staged_file=None)
    assert v == AgentView("unauthorized", X, None, None)


# ── 2 due_alert ─────────────────────────────────────────────────────────

def _due(remaining_days: float, sent=frozenset()):
    return due_alert(valid_until_ms=NOW_MS + int(remaining_days * DAY_MS),
                     now_ms=NOW_MS, sent=frozenset(sent))


def test_due_alert_table():
    assert _due(20) is None
    assert _due(13.9) == 14
    assert _due(2) == 3
    assert _due(2, {14, 7, 3}) is None
    assert _due(0.5) == 1


def test_due_alert_expired_is_none():
    assert due_alert(valid_until_ms=NOW_MS, now_ms=NOW_MS, sent=frozenset()) is None
    assert due_alert(valid_until_ms=NOW_MS - 1, now_ms=NOW_MS, sent=frozenset()) is None


def test_due_alert_threshold_boundary_inclusive():
    assert due_alert(valid_until_ms=NOW_MS + 14 * DAY_MS, now_ms=NOW_MS, sent=frozenset()) == 14
    assert due_alert(valid_until_ms=NOW_MS + 14 * DAY_MS + 1, now_ms=NOW_MS, sent=frozenset()) is None


def test_due_alert_returns_smallest_unsent():
    # 剩 0.5 天、1 已發 → 沒有更小的；3 沒發過但 1 已發代表呼叫端已把 >=1 都記掉，這裡只驗規則本身
    assert _due(0.5, {1}) == 3


# ── 3 should_check ──────────────────────────────────────────────────────

def _sc(**over):
    kw = dict(now_s=10_000.0, last_check_s=9_900.0, force=False, signature_changed=False,
              staged_mtime_s=None, known_valid_until_ms=None)
    kw.update(over)
    return should_check(**kw)


def test_should_check_none_true():
    assert _sc() is False


def test_should_check_first_time():
    assert _sc(last_check_s=None) is True


def test_should_check_force():
    assert _sc(force=True) is True


def test_should_check_signature_changed():
    assert _sc(signature_changed=True) is True


def test_should_check_staged_fast_poll_window():
    assert _sc(staged_mtime_s=10_000.0 - STAGED_FAST_POLL_S) is True
    assert _sc(staged_mtime_s=10_000.0 - STAGED_FAST_POLL_S - 1) is False


def test_should_check_entering_flatten_window_or_expired():
    now_s = 10_000.0
    edge_ms = int(now_s * 1000) + EXPIRY_FLATTEN_LEAD_S * 1000
    assert _sc(known_valid_until_ms=edge_ms) is True
    assert _sc(known_valid_until_ms=edge_ms + 1) is False
    assert _sc(known_valid_until_ms=int(now_s * 1000) - 5) is True   # 已過本地時鐘


def test_should_check_interval():
    assert _sc(last_check_s=10_000.0 - CHECK_INTERVAL_S) is True
    assert _sc(last_check_s=10_000.0 - CHECK_INTERVAL_S + 1) is False


# ── 12 is_agent_rejection ───────────────────────────────────────────────

def test_is_agent_rejection_real_strings():
    assert is_agent_rejection("Must deposit before performing actions. User: 0x" + "1" * 40)
    assert is_agent_rejection("User or API Wallet 0x" + "1" * 40 + " does not exist.")
    assert len(AGENT_REJECT_PHRASES) == 2


def test_is_agent_rejection_negatives():
    assert not is_agent_rejection("Order must have minimum value of $10")
    assert not is_agent_rejection(None)
    assert not is_agent_rejection("")


# ── 13 in_flatten_window ────────────────────────────────────────────────

@pytest.mark.parametrize("remaining_s, expected", [
    (901, False), (900, True), (1, True), (0, False), (-1, False), (-3600, False),
])
def test_in_flatten_window_boundaries(remaining_s, expected):
    vu = NOW_MS + remaining_s * 1000
    assert in_flatten_window(valid_until_ms=vu, now_ms=NOW_MS) is expected


def test_in_flatten_window_none_false():
    assert in_flatten_window(valid_until_ms=None, now_ms=NOW_MS) is False


def test_in_flatten_window_unit_confusion_seconds_as_ms_false():
    # 把「秒」誤傳成 valid_until_ms（1813605880 秒 ≈ 2027-06）：必須是 False，不得觸發平倉
    assert in_flatten_window(valid_until_ms=1_813_605_880, now_ms=NOW_MS) is False
    assert in_flatten_window(valid_until_ms=int(NOW_S) + 600, now_ms=NOW_MS) is False


# ── AgentWatch 測試台 ───────────────────────────────────────────────────

class Clock:
    def __init__(self, t: float = NOW_S):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Env:
    """可操控的外部依賴；計數每個依賴被呼叫幾次。"""

    def __init__(self, tmp_path: Path, *, agents=None, in_use: str = X):
        self.agents = agents if agents is not None else []
        self.active = signer(in_use)
        self.staged = None
        self.sig = ("sig", 0)
        self.staged_mtime = None
        self.rebinds: list = []
        self.rebind_error: Exception | None = None
        self.q_calls = 0
        self.active_calls = 0
        self.staged_calls = 0
        self.clock = Clock()
        self.notifier = RecordingNotifier()
        self.state_path = tmp_path / "var" / "copytrade" / "agent_alerts.json"
        self.in_use = in_use

    def _query(self):
        self.q_calls += 1
        if isinstance(self.agents, Exception):
            raise self.agents
        return list(self.agents)

    def _load_active(self):
        self.active_calls += 1
        if isinstance(self.active, Exception):
            raise self.active
        return self.active

    def _load_staged(self):
        self.staged_calls += 1
        if isinstance(self.staged, Exception):
            raise self.staged
        return self.staged

    def _rebind(self, s):
        if self.rebind_error is not None:
            raise self.rebind_error
        self.rebinds.append(s)

    def watch(self, notifier: Notifier | None = None) -> AgentWatch:
        return AgentWatch(
            user_address=USER, in_use_address=self.in_use,
            query_agents=self._query, load_active=self._load_active,
            load_staged=self._load_staged, key_signature=lambda: self.sig,
            staged_mtime_s=lambda: self.staged_mtime, rebind=self._rebind,
            notifier=notifier or self.notifier, state_path=self.state_path,
            now_s=self.clock,
        )

    def levels(self, level: str):
        return [r for r in self.notifier.records if r[0] == level]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


# ── 4 ───────────────────────────────────────────────────────────────────

def test_tick_authorized_does_not_touch_key_files(env):
    vu = NOW_MS + 100 * DAY_MS
    env.agents = [ap(X, vu)]
    w = env.watch()
    v = w.tick()
    assert v == AgentView("authorized", X, vu, None)
    assert env.q_calls == 1
    assert env.active_calls == 0 and env.staged_calls == 0
    assert env.rebinds == []
    assert env.notifier.records == []


def test_tick_skips_query_when_no_check_due(env):
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    w = env.watch()
    first = w.tick()
    env.clock.advance(CHECK_INTERVAL_S - 1)
    second = w.tick()
    assert env.q_calls == 1
    assert second == first
    env.clock.advance(1)
    w.tick()
    assert env.q_calls == 2


def test_tick_force_and_signature_change_trigger_query(env):
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    w = env.watch()
    w.tick()
    env.clock.advance(1)
    w.tick(force=True)
    assert env.q_calls == 2
    env.clock.advance(1)
    w.tick()
    assert env.q_calls == 2
    env.sig = ("sig", 1)
    env.clock.advance(1)
    w.tick()
    assert env.q_calls == 3
    env.clock.advance(1)
    w.tick()   # 簽名已吸收，不再重複查
    assert env.q_calls == 3


# ── 5 ───────────────────────────────────────────────────────────────────

def test_tick_switches_to_staged_once(env):
    vu = NOW_MS + 170 * DAY_MS
    env.agents = [ap(Y, vu)]
    env.staged = signer(Y)
    w = env.watch()
    v = w.tick()
    assert v == AgentView("authorized", Y, vu, "staged_file")
    assert len(env.rebinds) == 1 and env.rebinds[0] is env.staged
    assert [r[0] for r in env.notifier.records] == ["info"]
    assert env.notifier.records[0][1] == "agent"
    assert w.snapshot()["address"] == Y
    # 之後再 tick：in_use 已是 Y，不再 rebind、不再載入檔案
    env.clock.advance(1)
    v2 = w.tick(force=True)
    assert v2.status == "authorized" and v2.address == Y and v2.switch_to is None
    assert len(env.rebinds) == 1
    assert env.active_calls == 1 and env.staged_calls == 1


# ── 6 ───────────────────────────────────────────────────────────────────

def test_tick_switches_to_active_file_when_staged_missing(env):
    # D8 競態：API 已轉正（預備檔不見了），正式檔就是新位址
    vu = NOW_MS + 170 * DAY_MS
    env.agents = [ap(Y, vu)]
    env.active = signer(Y)
    env.staged = None
    w = env.watch()
    v = w.tick()
    assert v == AgentView("authorized", Y, vu, "active_file")
    assert len(env.rebinds) == 1 and env.rebinds[0] is env.active


# ── 7 ───────────────────────────────────────────────────────────────────

def test_tick_unauthorized_alert_and_realert(env):
    env.agents = [ap(Z, NOW_MS + DAY_MS)]   # 別人的授權
    env.staged = signer(Y)
    w = env.watch()
    v = w.tick()
    assert v == AgentView("unauthorized", X, None, None)
    assert env.rebinds == []
    crits = env.levels("critical")
    assert len(crits) == 1
    _, cat, text, key = crits[0]
    assert cat == "agent" and key == "agent_unauthorized"
    assert USER in text and X in text and "按重新授權" in text and "無法下單" in text
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert len(env.levels("critical")) == 1
    env.clock.advance(UNAUTHORIZED_REALERT_S - CHECK_INTERVAL_S - 1)
    w.tick(force=True)
    assert len(env.levels("critical")) == 1
    env.clock.advance(1)
    w.tick(force=True)
    assert len(env.levels("critical")) == 2


def test_unauthorized_alert_survives_restart_dedup(env):
    env.agents = []
    env.watch().tick()
    assert len(env.levels("critical")) == 1
    env.clock.advance(60)
    env.watch().tick()   # 新進程、同狀態檔：不重發
    assert len(env.levels("critical")) == 1


def test_unauthorized_then_authorized_clears_alert_clock(env):
    env.agents = []
    w = env.watch()
    w.tick()
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    env.clock.advance(1)
    w.tick(force=True)
    assert json.loads(env.state_path.read_text())["unauthorized_alerted_at_s"] is None
    env.agents = []
    env.clock.advance(1)
    w.tick(force=True)
    assert len(env.levels("critical")) == 2   # 重新進入未授權 → 立即再告警


# ── 8 ───────────────────────────────────────────────────────────────────

def test_tick_query_failure_keeps_last_known_view_and_stays_quiet(env):
    vu = NOW_MS + 100 * DAY_MS
    env.agents = [ap(X, vu)]
    w = env.watch()
    good = w.tick()
    env.agents = RuntimeError("boom")
    for _ in range(UNKNOWN_WARN_AFTER - 1):
        env.clock.advance(1)
        v = w.tick(force=True)
        assert v == good          # D5：status 與 valid_until 都沿用
    assert env.notifier.records == []
    assert env.rebinds == [] and env.active_calls == 0 and env.staged_calls == 0


def test_tick_query_failure_warns_once_at_sixth(env):
    env.agents = RuntimeError("boom")
    w = env.watch()
    for _ in range(UNKNOWN_WARN_AFTER):
        env.clock.advance(1)
        v = w.tick(force=True)
        assert v.status == "unknown"       # 從未成功過
    warns = env.levels("warn")
    assert len(warns) == 1 and warns[0][3] == "agent_check_unknown"
    for _ in range(3):
        env.clock.advance(1)
        w.tick(force=True)
    assert len(env.levels("warn")) == 1
    assert env.levels("critical") == []


def test_tick_query_failure_after_unauthorized_stays_unauthorized_without_realert(env):
    env.agents = []
    w = env.watch()
    w.tick()
    env.agents = RuntimeError("x")
    env.clock.advance(5)
    v = w.tick(force=True)
    assert v.status == "unauthorized"
    assert len(env.levels("critical")) == 1


def test_tick_query_success_resets_unknown_streak(env):
    env.agents = RuntimeError("x")
    w = env.watch()
    for _ in range(UNKNOWN_WARN_AFTER - 1):
        env.clock.advance(1)
        w.tick(force=True)
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    env.clock.advance(1)
    w.tick(force=True)
    env.agents = RuntimeError("x")
    for _ in range(UNKNOWN_WARN_AFTER - 1):
        env.clock.advance(1)
        w.tick(force=True)
    assert env.levels("warn") == []


def test_query_failure_never_loads_key_files_or_rebinds(env):
    env.agents = RuntimeError("x")
    env.staged = signer(Y)
    w = env.watch()
    w.tick()
    assert env.active_calls == 0 and env.staged_calls == 0 and env.rebinds == []


def test_key_file_load_errors_are_treated_as_missing(env):
    env.agents = [ap(Z, NOW_MS + DAY_MS)]
    env.active = OSError("perm")
    env.staged = ValueError("bad")
    v = env.watch().tick()
    assert v.status == "unauthorized"
    assert env.rebinds == []


# ── 9 ───────────────────────────────────────────────────────────────────

def test_expiry_threshold_alert_sent_once_across_ticks(env):
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    w = env.watch()
    for _ in range(4):
        w.tick(force=True)
        env.clock.advance(1)
    warns = env.levels("warn")
    assert [r[3] for r in warns] == ["agent_expiring_14"]


def test_expiry_threshold_alert_survives_restart(env):
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    env.watch().tick()
    env.clock.advance(5)
    env.watch().tick()
    assert len(env.levels("warn")) == 1


def test_expiry_threshold_resets_when_valid_until_changes(env):
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    w = env.watch()
    w.tick()
    assert [r[3] for r in env.levels("warn")] == ["agent_expiring_14"]
    # 續簽（換新位址同名）後新的到期日也在 14 天內 → 重新從 14 開始
    env.agents = [ap(X, NOW_MS + int(13.5 * DAY_MS))]
    env.clock.advance(1)
    w.tick(force=True)
    assert [r[3] for r in env.levels("warn")] == ["agent_expiring_14", "agent_expiring_14"]


def test_expiry_progression_skips_already_passed_thresholds(env):
    # 啟動時剩 2 天：只發「3 天」，不補發 14、7
    env.agents = [ap(X, NOW_MS + 2 * DAY_MS)]
    w = env.watch()
    w.tick()
    assert [r[3] for r in env.levels("warn")] == ["agent_expiring_3"]
    # 之後走到剩 0.5 天 → 發「1 天」
    env.clock.advance(1.5 * 86400)
    w.tick(force=True)
    assert [r[3] for r in env.levels("warn")] == ["agent_expiring_3", "agent_expiring_1"]
    # 14、7 從未補發；3 不重發
    w.tick(force=True)
    assert len(env.levels("warn")) == 2


def test_no_expiry_alert_when_far_or_valid_until_missing(env):
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    env.watch().tick()
    assert env.notifier.records == []
    env2_state = env.state_path
    env2_state.unlink()
    env.agents = [ap(X, None)]
    env.watch().tick()
    assert env.notifier.records == []


# ── 14 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("threshold, remaining_days", [(14, 13.9), (7, 6.9), (3, 2.9), (1, 0.9)])
def test_expiry_warning_text_mentions_auto_flatten(env, threshold, remaining_days):
    vu = NOW_MS + int(remaining_days * DAY_MS)
    env.agents = [ap(X, vu)]
    env.watch().tick()
    warns = env.levels("warn")
    assert warns[-1][3] == f"agent_expiring_{threshold}"
    text = warns[-1][2]
    assert "到期前 15 分鐘會自動平倉並停止跟單" in text
    assert USER in text
    assert "按重新授權" in text and "策略狀態" in text
    iso = datetime.fromtimestamp(vu / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert iso in text


# ── 10 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("content", [
    "{not json",
    "[]",
    "null",
    '{"valid_until_ms": "x", "sent": [1], "unauthorized_alerted_at_s": null, "unknown_streak": 0}',
    '{"valid_until_ms": 1, "sent": "no", "unauthorized_alerted_at_s": null, "unknown_streak": 0}',
    '{"valid_until_ms": 1, "sent": [1], "unauthorized_alerted_at_s": null, "unknown_streak": -3}',
    "\x00\xff garbage",
])
def test_corrupt_state_file_treated_as_fresh(env, content):
    env.state_path.parent.mkdir(parents=True)
    env.state_path.write_text(content, encoding="utf-8", errors="ignore")
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    w = env.watch()
    v = w.tick()            # 不 raise
    assert v.status == "authorized"
    assert [r[3] for r in env.levels("warn")] == ["agent_expiring_14"]
    st = json.loads(env.state_path.read_text())   # 已被重寫為合法狀態
    assert set(st) == {"valid_until_ms", "sent", "unauthorized_alerted_at_s", "unknown_streak",
                       "unauthorized_alert_count"}   # U8（2026-12-25）新增鍵，主線程裁決 R23


def test_state_file_binary_garbage_bytes(env):
    env.state_path.parent.mkdir(parents=True)
    env.state_path.write_bytes(b"\xff\xfe\x00\x01")
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    assert env.watch().tick().status == "authorized"


def test_unwritable_state_path_does_not_raise(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    e = Env(tmp_path)
    e.state_path = blocker / "sub" / "state.json"     # parent 是檔案 → mkdir 失敗
    e.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    v = e.watch().tick()
    assert v.status == "authorized"
    assert len(e.levels("warn")) == 1


# ── 11 ──────────────────────────────────────────────────────────────────

def test_rebind_failure_alerts_and_keeps_in_use(env):
    env.agents = [ap(Y, NOW_MS + 170 * DAY_MS)]
    env.staged = signer(Y)
    env.rebind_error = RuntimeError("no exchange")
    w = env.watch()
    v = w.tick()
    assert env.rebinds == []
    crits = env.levels("critical")
    assert any(r[3] == "agent_rebind_failed" for r in crits)
    assert not env.levels("info")
    # in_use 不變：使用中位址 X 仍不在清單 → 對外判定 unauthorized，且不帶新金鑰的到期日（不得拿它觸發平倉）
    assert v.status == "unauthorized" and v.address == X and v.valid_until_ms is None
    assert v.switch_to is None
    # 修復後下一次檢查就能換
    env.rebind_error = None
    env.clock.advance(1)
    v2 = w.tick(force=True)
    assert v2.switch_to == "staged_file" and len(env.rebinds) == 1


# ── 其他防呆 ─────────────────────────────────────────────────────────────

class _ExplodingNotifier(Notifier):
    def info(self, category, text, dedup_key=None):
        raise RuntimeError("tg down")

    warn = critical = info


def test_tick_never_raises_even_if_notifier_explodes(env):
    env.agents = []
    w = env.watch(notifier=_ExplodingNotifier())
    assert w.tick().status == "unauthorized"
    env.agents = [ap(Y, NOW_MS + int(1.9 * DAY_MS))]
    env.staged = signer(Y)
    assert w.tick(force=True).status == "authorized"


def test_tick_never_raises_when_dependencies_explode(env):
    def boom(*a, **k):
        raise RuntimeError("x")

    w = AgentWatch(
        user_address=USER, in_use_address=X, query_agents=lambda: [ap(X, 1)],
        load_active=boom, load_staged=boom, key_signature=boom, staged_mtime_s=boom,
        rebind=boom, notifier=RecordingNotifier(), state_path=env.state_path, now_s=env.clock)
    v = w.tick()
    assert isinstance(v, AgentView)


def test_unknown_view_keeps_valid_until_for_flatten_decision(env):
    # D14：重查失敗時 view 帶上次成功讀到的到期時刻
    vu = NOW_MS + 600 * 1000
    env.agents = [ap(X, vu)]
    w = env.watch()
    w.tick()
    env.agents = RuntimeError("down")
    env.clock.advance(1)
    v = w.tick()      # 已進視窗 → should_check 為真
    assert env.q_calls == 2
    assert v.status == "authorized" and v.valid_until_ms == vu
    assert in_flatten_window(valid_until_ms=v.valid_until_ms, now_ms=int(env.clock() * 1000))


def test_flatten_window_queries_every_tick(env):
    vu = NOW_MS + 800 * 1000
    env.agents = [ap(X, vu)]
    w = env.watch()
    w.tick()
    env.clock.advance(1)
    w.tick()
    env.clock.advance(1)
    w.tick()
    assert env.q_calls == 3


def test_staged_recent_mtime_polls_every_tick(env):
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS)]
    w = env.watch()
    w.tick()
    env.staged_mtime = env.clock() - 10
    env.clock.advance(1)
    w.tick()
    env.clock.advance(1)
    w.tick()
    assert env.q_calls == 3


def test_snapshot_shape(env):
    w = env.watch()
    assert w.snapshot() == {"known": False, "status": None, "address": None,
                            "valid_until_ms": None, "checked_at_s": None}
    vu = NOW_MS + 100 * DAY_MS
    env.agents = [ap(X, vu)]
    w.tick()
    assert w.snapshot() == {"known": True, "status": "authorized", "address": X,
                            "valid_until_ms": vu, "checked_at_s": NOW_S}
    # 讀取失敗：快照維持上次已知，checked_at_s 不前進（它代表最後一次「讀到鏈上」）
    env.agents = RuntimeError("x")
    env.clock.advance(5)
    w.tick(force=True)
    assert w.snapshot()["checked_at_s"] == NOW_S
    assert w.snapshot()["status"] == "authorized"


def test_unauthorized_realert_when_clock_went_backwards(env):
    env.agents = []
    env.watch().tick()
    assert len(env.levels("critical")) == 1
    env.clock.advance(-3600)          # 狀態檔的告警時刻在「未來」
    env.watch().tick()
    assert len(env.levels("critical")) == 2


# ── T4-fix1：發送失敗不記為已發 ────────────────────────────────────────────

class _FlakyNotifier(RecordingNotifier):
    """前 N 次呼叫回 False（發送失敗），之後回 True；不論成敗都記錄呼叫。"""

    def __init__(self, fail_first: int):
        super().__init__()
        self.fail_first = fail_first
        self.calls = 0

    def _ret(self) -> bool:
        self.calls += 1
        return self.calls > self.fail_first

    def info(self, category, text, dedup_key=None):
        super().info(category, text, dedup_key)
        return self._ret()

    def warn(self, category, text, dedup_key=None):
        super().warn(category, text, dedup_key)
        return self._ret()

    def critical(self, category, text, dedup_key=None):
        super().critical(category, text, dedup_key)
        return self._ret()


def test_threshold_alert_resent_after_notifier_returned_false(env):
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    n = _FlakyNotifier(fail_first=1)
    w = env.watch(notifier=n)
    w.tick()
    assert [r[3] for r in n.records] == ["agent_expiring_14"]   # 第一次：回 False
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert [r[3] for r in n.records] == ["agent_expiring_14"] * 2   # 重送一次，成功
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert len(n.records) == 2   # 成功後不再送


def test_threshold_alert_resent_after_notifier_raised(env):
    env.agents = [ap(X, NOW_MS + int(13.9 * DAY_MS))]
    w = env.watch(notifier=_ExplodingNotifier())
    w.tick()
    ok = RecordingNotifier()
    w2 = env.watch(notifier=ok)   # 新進程、同狀態檔：上次沒送成功，這次要補
    env.clock.advance(CHECK_INTERVAL_S)
    w2.tick()
    assert [r[3] for r in ok.records] == ["agent_expiring_14"]


def test_unauthorized_alert_resent_after_notifier_returned_false(env):
    env.agents = []
    n = _FlakyNotifier(fail_first=1)
    w = env.watch(notifier=n)
    w.tick()
    assert [r[3] for r in n.records] == ["agent_unauthorized"]   # 回 False
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert [r[3] for r in n.records] == ["agent_unauthorized"] * 2   # 重送一次，成功
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert len(n.records) == 2   # 成功後 600 秒內不再送


# ── plan 2026-12-24 T10-fix2 G5（S-2／R19）：從未成功前，讀取失敗不推進查核時鐘 ──

def test_g5_n_first_reads_failing_retry_every_tick_then_back_to_600s(env):
    """(n)：啟動後連續 3 次讀取失敗，3 次 tick（不 force、每輪 +60 秒）各查一次；第 4 次
    成功；之後再失敗 → 回到 600 秒節奏（D10 不變）。"""
    env.agents = RuntimeError("HL 429")
    w = env.watch()
    for i in range(3):
        v = w.tick()                       # 不 force
        assert v.status == "unknown"
        assert env.q_calls == i + 1        # 每輪都查
        env.clock.advance(60)
    assert env.q_calls == 3
    vu = NOW_MS + 100 * DAY_MS
    env.agents = [ap(X, vu)]
    v = w.tick()                           # 第 4 次：成功
    assert env.q_calls == 4
    assert v.status == "authorized"
    # 成功過一次之後，失敗照舊走 600 秒
    env.agents = RuntimeError("HL 429")
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick()
    assert env.q_calls == 5                # 600 秒到了 → 查（失敗）
    for _ in range(5):
        env.clock.advance(60)
        w.tick()
    assert env.q_calls == 5                # 600 秒內不再查
    env.clock.advance(300)
    w.tick()
    assert env.q_calls == 6


def test_g5_unknown_streak_and_sixth_warn_unchanged(env):
    """`unknown_streak` 與「連續 6 次」warn 行為不變（不 force 也一樣）。"""
    env.agents = RuntimeError("down")
    w = env.watch()
    for _ in range(UNKNOWN_WARN_AFTER + 2):
        w.tick()
        env.clock.advance(60)
    assert env.q_calls == UNKNOWN_WARN_AFTER + 2
    warns = env.levels("warn")
    assert len(warns) == 1 and warns[0][3] == "agent_check_unknown"


# ══ plan 2026-12-24 Task 11（U8／R22）：到期鎖定期間的「已到期」告警每天一則、最多三則 ═════════════
#  (h) 有鎖：t0／+24h／+48h 各一則、之後不發      (i) 計數跨重啟保留
#  (j) 授權回來後計數歸零                          (k) 沒有鎖：不設上限、文字不變
#  (l) 舊格式狀態檔缺新鍵 → sent 保留、計數 0      (m) 發送失敗不累加
#  (n) expiry_lock 拋例外 → 當沒有鎖、tick 不 raise  (o) residual_exposure → 文字含「殘留暴險」

from spark.copytrade.agent_watch import EXPIRY_LOCK_ALERT_MAX  # noqa: E402

_LOCK = {"tripped": True, "reason": "agent_expiry", "tripped_at": "x",
         "residual_exposure": False, "resumable": False}


def _lock_watch(env: Env, lock, notifier: Notifier | None = None) -> AgentWatch:
    """與 `Env.watch` 同一組注入，多帶 `expiry_lock`（`lock` 是回 dict|None 的 callable）。"""
    return AgentWatch(
        user_address=USER, in_use_address=env.in_use,
        query_agents=env._query, load_active=env._load_active,
        load_staged=env._load_staged, key_signature=lambda: env.sig,
        staged_mtime_s=lambda: env.staged_mtime, rebind=env._rebind,
        notifier=notifier or env.notifier, state_path=env.state_path,
        now_s=env.clock, expiry_lock=lock,
    )


def _unauth_texts(env: Env) -> list[str]:
    return [r[2] for r in env.levels("critical") if r[3] == "agent_unauthorized"]


def _day(env: Env, w: AgentWatch) -> None:
    env.clock.advance(UNAUTHORIZED_REALERT_S)
    w.tick(force=True)


def test_u8_h_locked_alert_three_days_then_silence(env):
    env.agents = []                                   # 授權不在鏈上
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()
    _day(env, w)
    _day(env, w)
    texts = _unauth_texts(env)
    assert len(texts) == 3 == EXPIRY_LOCK_ALERT_MAX
    for i, t in enumerate(texts, start=1):
        assert "已自動平倉" in t and f"第 {i}／3 則" in t
        assert "已向交易所確認無永續部位、無掛單" in t         # R25：文字明說這是交易所讀到的事實
        assert "無人管理" not in t
        assert "不需人工處理" in t and USER in t and X in t
        assert "殘留暴險" not in t
    for _ in range(2):                                # +72h、+96h
        _day(env, w)
    assert len(_unauth_texts(env)) == 3
    # 發出去的等級與 dedup_key 沿用既有
    assert all(r[0] == "critical" and r[1] == "agent" and r[3] == "agent_unauthorized"
               for r in env.notifier.records)


def test_u8_h_cap_does_not_fire_inside_the_24h_window(env):
    env.agents = []
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()
    env.clock.advance(UNAUTHORIZED_REALERT_S - 1)
    w.tick(force=True)
    assert len(_unauth_texts(env)) == 1               # 24h 內不重發


def test_u8_i_count_survives_restart(env):
    env.agents = []
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()
    _day(env, w)
    _day(env, w)
    assert len(_unauth_texts(env)) == 3
    w2 = _lock_watch(env, lambda: dict(_LOCK))        # 新進程、同狀態檔
    assert json.loads(env.state_path.read_text())["unauthorized_alert_count"] == 3
    _day(env, w2)
    _day(env, w2)
    assert len(_unauth_texts(env)) == 3               # 第 4 則仍不發


def test_u8_j_authorized_resets_count_then_next_expiry_starts_at_one(env):
    env.agents = []
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()
    _day(env, w)
    assert len(_unauth_texts(env)) == 2
    env.agents = [ap(X, NOW_MS + 100 * DAY_MS + 5 * UNAUTHORIZED_REALERT_S * 1000)]   # 續簽回來
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick(force=True)
    assert json.loads(env.state_path.read_text())["unauthorized_alert_count"] == 0
    env.agents = []                                   # 下一次到期
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick(force=True)
    texts = _unauth_texts(env)
    assert len(texts) == 3 and "第 1／3 則" in texts[-1]


def test_u8_k_no_lock_keeps_unlimited_daily_realert_with_original_text(env):
    env.agents = []
    w = _lock_watch(env, lambda: None)
    w.tick()
    for _ in range(4):                                # 共 5 則，超過 3
        _day(env, w)
    texts = _unauth_texts(env)
    assert len(texts) == 5
    for t in texts:
        assert t == (f"代理授權不在鏈上：錢包 {USER}，使用中的代理 {X}。"
                     "引擎無法下單，既有部位無人管理；請錢包主人到儀表板按重新授權。")
    # 預設參數（不傳 expiry_lock）行為相同
    assert json.loads(env.state_path.read_text())["unauthorized_alert_count"] == 5


def test_u8_l_old_format_state_file_keeps_sent_and_counts_zero(env):
    env.state_path.parent.mkdir(parents=True)
    env.state_path.write_text(json.dumps({
        "valid_until_ms": NOW_MS + 5 * DAY_MS, "sent": [14, 7],
        "unauthorized_alerted_at_s": NOW_S - 100.0, "unknown_streak": 2}))
    w = env.watch()
    assert w._state.sent == frozenset({14, 7})
    assert w._state.valid_until_ms == NOW_MS + 5 * DAY_MS
    assert w._state.unauthorized_alerted_at_s == NOW_S - 100.0
    assert w._state.unknown_streak == 2
    assert w._state.unauthorized_alert_count == 0


@pytest.mark.parametrize("bad", ["3", -1, 1.5, True, None, [1]])
def test_u8_l_bad_count_value_is_corrupt_state_fresh(env, bad):
    env.state_path.parent.mkdir(parents=True)
    env.state_path.write_text(json.dumps({
        "valid_until_ms": 1, "sent": [14], "unauthorized_alerted_at_s": None,
        "unknown_streak": 0, "unauthorized_alert_count": bad}))
    w = env.watch()
    assert w._state.sent == frozenset() and w._state.unauthorized_alert_count == 0


def test_u8_m_failed_delivery_does_not_count_or_advance_clock(env):
    env.agents = []
    n = _FlakyNotifier(fail_first=1)
    w = _lock_watch(env, lambda: dict(_LOCK), notifier=n)
    w.tick()
    assert len(n.records) == 1                        # 第一次回 False
    assert w._state.unauthorized_alert_count == 0
    assert w._state.unauthorized_alerted_at_s is None
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick(force=True)
    assert len(n.records) == 2                        # 下一輪就重送
    assert "第 1／3 則" in n.records[1][2]            # 失敗那次沒佔掉序號
    assert w._state.unauthorized_alert_count == 1


def test_u8_n_expiry_lock_raising_is_treated_as_no_lock(env):
    env.agents = []

    def _boom():
        raise OSError("disk")

    w = _lock_watch(env, _boom)
    w.tick()                                          # 不 raise
    for _ in range(4):
        _day(env, w)
    texts = _unauth_texts(env)
    assert len(texts) == 5                            # 沒有上限
    assert all("既有部位無人管理" in t for t in texts)


def test_u8_o_residual_flag_no_longer_changes_text_it_is_the_same_nth_of_three_alert(env):
    """(o，R25 改寫) 拿到 lock ＝ 引擎已讀到帳戶清空；`residual_exposure` 旗標不再有特例文字。"""
    env.agents = []
    w = _lock_watch(env, lambda: {**_LOCK, "residual_exposure": True})
    w.tick()
    text = _unauth_texts(env)[0]
    assert "殘留暴險" not in text and "第 1／3 則，每天一則" in text
    assert "已向交易所確認無永續部位、無掛單" in text


# ══ plan 2026-12-24 Task 11-fix2（R25）══════════════════════════════════════════════════

def test_u8_ae_residual_flag_true_still_gets_three_message_cap_with_nth_of_three(env):
    """(ae) lock 的 residual_exposure 為真也照樣三則上限、帶「第 n／3 則」、第 4、5 天不發。"""
    env.agents = []
    w = _lock_watch(env, lambda: {**_LOCK, "residual_exposure": True})
    w.tick()
    for _ in range(4):
        _day(env, w)
    texts = _unauth_texts(env)
    assert len(texts) == 3
    for i, t in enumerate(texts, start=1):
        assert f"第 {i}／3 則" in t and "殘留暴險" not in t


def test_u8_ae_residual_flag_true_with_large_preset_count_stays_silent(env):
    """(ae，審核 S1) 狀態檔預置計數為大數（50）：有 lock（含 residual 旗標）就不發。"""
    env.state_path.parent.mkdir(parents=True)
    env.state_path.write_text(json.dumps({
        "valid_until_ms": 1, "sent": [], "unauthorized_alerted_at_s": None,
        "unknown_streak": 0, "unauthorized_alert_count": 50}))
    env.agents = []
    w = _lock_watch(env, lambda: {**_LOCK, "residual_exposure": True})
    w.tick()
    _day(env, w)
    assert _unauth_texts(env) == []


# ══ plan 2026-12-24 Task 11-fix1（R24）══════════════════════════════════════════════════

def test_u8_r_residual_exposure_cap_applies_again_when_lock_has_no_residual(env):
    """無殘留的鎖仍是三則上限（與 residual 分支互不影響）。"""
    env.agents = []
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()
    for _ in range(4):
        _day(env, w)
    assert len(_unauth_texts(env)) == 3


def test_u8_u_authorized_with_same_valid_until_also_resets_count(env):
    """(u)＝S1：同一把授權（valid_until_ms 沒變）短暫判 unauthorized 後回到 authorized，計數歸零；
    之後真正到期時第一則是「第 1／3 則」。"""
    vu = NOW_MS + 100 * DAY_MS
    env.agents = [ap(X, vu)]
    w = _lock_watch(env, lambda: dict(_LOCK))
    w.tick()                                          # authorized，記下 valid_until_ms
    assert w._state.valid_until_ms == vu
    env.agents = []                                   # 暫時不在鏈上
    _day(env, w)
    _day(env, w)
    assert len(_unauth_texts(env)) == 2
    assert w._state.unauthorized_alert_count == 2
    env.agents = [ap(X, vu)]                          # 同一個 valid_until_ms 回來
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick(force=True)
    assert w._state.valid_until_ms == vu              # 確認真的沒變
    assert w._state.unauthorized_alert_count == 0
    assert json.loads(env.state_path.read_text())["unauthorized_alert_count"] == 0
    env.agents = []
    env.clock.advance(CHECK_INTERVAL_S)
    w.tick(force=True)
    assert "第 1／3 則" in _unauth_texts(env)[-1]
