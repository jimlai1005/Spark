"""代理授權到期前 15 分鐘自動平倉停跟（plan 2026-12-24 Task 5A）。

對照表（plan Task 5A「測試」段 1–11 條 → 測試函式；每一條都斷言 FakeAdapter 上**實際記錄到的
動作**——撤單數、reduce-only 平倉數、鎖檔內容——不是「某函式被呼叫」）：
 1. 剩 901 秒：不寫鎖、不平倉                          → test_01_901s_left_no_lock_no_flatten
 2. 剩 900 秒、一倉兩單：鎖＋2 撤單＋1 reduce-only 平倉＋run_cycle 走已熔斷路徑
                                                      → test_02_900s_left_flattens_cancels_and_locks
 3. 剩 600 秒、無倉位無掛單：仍寫鎖                    → test_03_600s_left_flat_account_still_locks
 4. 已熔斷後下一輪不重複平倉（計數恆為 1）             → test_04_already_tripped_never_flattens_twice
 5. 視窗內 query_agents 拋例外（unknown）仍觸發         → test_05_unknown_in_window_uses_last_known_expiry
 6. 視窗內重查換到新金鑰（180 天後到期）：不觸發        → test_06_renewed_inside_window_does_not_flatten
 7. agent_expiry 的鎖＋續簽 → 鎖被刪、info 一則、不再 tripped
                                                      → test_07_renewal_unlocks_and_resumes
 8. 別的原因的鎖（drawdown）＋授權正常 → 回 False、逐位元組不變
                                                      → test_08_other_reason_lock_is_untouched_*（兩個）
 9. COPY_AGENT_EXPIRY_FLATTEN=false：剩 600 秒也不觸發  → test_09_flag_off_disables_flatten_and_unlock
10. status == unauthorized：不觸發                      → test_10_unauthorized_never_flattens（含 view 直接注入）
11. rearm_allowed_for 皆 False；冷靜期過後仍鎖定         → test_11_agent_expiry_is_never_rearmed_by_existing_paths

補充：vu 為 None／單位錯置（秒當毫秒）不觸發；wind_down 拋例外不中斷 cycle 且下一輪再試；
解鎖只認「剩餘 > 900 秒」（已過期的到期時刻不是續簽證據）；環境設定檔旗標解析。

全離線：Info／SDK Exchange 為替身、Adapter 為 FakeAdapter（子類，extraAgents 可動態改）；
run_cycle 在「未熔斷」時換成計數替身、在「已熔斷」時走真的 `run_cycle`（所以 report.tripped
來自真實的 is_tripped 短路）。假時鐘＝`rc._now_s`（AgentWatch 與到期判定共用的單一時鐘）。
"""
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from eth_account import Account

import scripts.run_copytrade as rc
from spark.agent_authz import AgentApproval
from spark.copytrade.agent_watch import AgentView, AgentWatch
from spark.copytrade.config import CopySettings
from spark.copytrade.killswitch import (ARM_FILE_RELPATH, REASON_AGENT_EXPIRY,
                                        auto_rearm_if_cooled_down, is_tripped,
                                        rearm_after_agent_renewal, rearm_allowed_for)
from spark.copytrade.loop import run_cycle as real_run_cycle
from spark.copytrade.notifier import RecordingNotifier
from spark.exchange.base import OpenOrder, Position
from spark.exchange.fakes import FakeAdapter
from spark.keystore.envfile import EnvFileKeyStore
from tests.test_run_copytrade_wiring import _LEADER, _ME, _wire_env

DAY_S = 86400


class _AgentAdapter(FakeAdapter):
    """FakeAdapter＋可動態改的 extraAgents 回應（`world.agents`／`world.agents_error`）。"""

    def __init__(self, world, **kw):
        super().__init__(**kw)
        self._world = world

    def query_agents(self, user):
        self.calls["query_agents"].append({"user": user})
        if self._world.agents_error is not None:
            raise self._world.agents_error
        return list(self._world.agents)


def _order(oid: int) -> OpenOrder:
    return OpenOrder(oid=oid, coin="ETH", is_buy=True, limit_px=Decimal("1900"),
                     sz=Decimal("1"), reduce_only=False, is_trigger=False,
                     trigger_px=None, tpsl=None)


def _long_eth() -> Position:
    return Position(coin="ETH", szi=Decimal("2"), entry_px=Decimal("1900"), leverage=5,
                    is_cross=True, unrealized_pnl=Decimal("0"), margin_used=Decimal("100"))


class _World:
    def __init__(self, tmp_path, monkeypatch, *, positions=True, orders=2):
        self.now = float(int(time.time()))          # 整數秒：到期差值不被浮點誤差吃掉
        self.active = Account.create()
        self.staged = Account.create()
        self.agents: list[AgentApproval] = []
        self.agents_error: Exception | None = None
        self.notifier = RecordingNotifier()
        self.reports: list = []
        self.run_cycle_calls = 0                    # 全部 run_cycle 呼叫
        self.live_cycles = 0                        # 其中「未熔斷、走到替身」的輪數
        self.state_root = tmp_path / "state"
        world = self

        class _Info:
            def __init__(self, *a, **k):
                pass

        class _SDKExchange:
            def __init__(self, wallet, base_url=None, account_address=None, **k):
                self.wallet = wallet

        import hyperliquid.exchange
        import hyperliquid.info
        import spark.exchange.hyperliquid as hl
        monkeypatch.setattr(hyperliquid.info, "Info", _Info)
        monkeypatch.setattr(hyperliquid.exchange, "Exchange", _SDKExchange)

        def _make_adapter(*a, **k):
            world.adapter = _AgentAdapter(
                world,
                positions=[_long_eth()] if positions else [],
                open_orders=[_order(i + 1) for i in range(orders)],
                mids={"ETH": Decimal("2000")})
            return world.adapter

        monkeypatch.setattr(hl, "HyperliquidAdapter", _make_adapter)

        def _run_cycle(adapter, ex, settings, notifier, state, root):
            world.run_cycle_calls += 1
            if is_tripped(root):
                return real_run_cycle(adapter, ex, settings, notifier, state, root)
            world.live_cycles += 1
            return SimpleNamespace(tripped=False, skip_detail=None)

        monkeypatch.setattr(rc, "run_cycle", _run_cycle)
        monkeypatch.setattr(rc, "_now_s", lambda: world.now)
        monkeypatch.setattr(rc, "wrap_notifier", lambda inner, account_id: world.notifier)

        _wire_env(monkeypatch, tmp_path, manifest_leader=_LEADER,
                  allowlist=[{"address": _LEADER, "name": "Alpha"}])
        keys_dir = tmp_path / "keys"
        self.ks = EnvFileKeyStore(keys_dir)
        self.ks.import_agent_key("alice", self.active.key.hex())
        monkeypatch.setenv("FILET_KEYSTORE", "envfile")
        monkeypatch.setenv("FILET_KEYS_DIR", str(keys_dir))
        monkeypatch.setenv("FILET_STATE_DIR", str(self.state_root))
        monkeypatch.setenv("COPY_LIVE_TRADING", "true")
        monkeypatch.delenv("COPY_TG_BOT_TOKEN", raising=False)
        monkeypatch.delenv("COPY_AGENT_EXPIRY_FLATTEN", raising=False)
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch

    # ── 佈置 ──
    def start(self):
        """跑 main() 取得 cycle 閉包（main_loop 換成只存閉包）。"""
        box: dict = {}
        self.monkeypatch.setattr(rc, "main_loop",
                                 lambda mk_cycle, settings, notifier: box.update(cycle=mk_cycle))
        rc.main([])
        self._cycle = box["cycle"]

    def run(self):
        rep = self._cycle()
        self.reports.append(rep)
        return rep

    def at(self, secs_before_expiry: int, vu_ms: int):
        self.now = vu_ms / 1000 - secs_before_expiry

    def vu_ms(self, secs_from_now: int) -> int:
        return int((self.now + secs_from_now) * 1000)

    def list_agents(self, *accounts, vu_ms: int):
        self.agents = [AgentApproval(address=a.address.lower(), name="Filet", valid_until_ms=vu_ms)
                       for a in accounts]

    # ── 觀測（全部來自 FakeAdapter 實際記錄）──
    @property
    def cancels(self):
        return self.adapter.calls["cancel_order"]

    @property
    def closes(self):
        return self.adapter.calls["close_reduce_only"]

    @property
    def arm_path(self):
        return self.state_root / ARM_FILE_RELPATH

    def arm(self) -> dict:
        return json.loads(self.arm_path.read_text())

    def infos(self):
        return [r for r in self.notifier.records if r[0] == "info" and r[1] == "killswitch"]


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _World(tmp_path, monkeypatch)


def _assert_no_actions(w: _World):
    assert w.cancels == [] and w.closes == []
    assert not w.arm_path.exists()


# ── 1 ─────────────────────────────────────────────────────────────────

def test_01_901s_left_no_lock_no_flatten(world):
    vu = world.vu_ms(901)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    rep = world.run()
    _assert_no_actions(world)
    assert world.adapter.calls["get_positions"] == []        # wind_down 根本沒被走到
    assert world.live_cycles == 1 and getattr(rep, "tripped") is False


def test_01_unknown_with_901s_left_does_not_flatten(world):
    """unknown 路徑（沒有「剛讀到遠期授權」的解鎖分支）在 901 秒時同樣不觸發。"""
    vu = world.vu_ms(2000)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    world.run()
    world.at(901, vu)
    world.agents_error = RuntimeError("HL info down")
    world.run()
    _assert_no_actions(world)
    assert world.adapter.calls["get_positions"] == []


# ── 2 ─────────────────────────────────────────────────────────────────

def test_02_900s_left_flattens_cancels_and_locks(world):
    vu = world.vu_ms(900)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    rep = world.run()

    # ⭐ 撤單與 reduce-only 平倉真的發生（計數 > 0），而且是我方簽章者簽的
    assert len(world.cancels) == 2 > 0
    assert sorted(c["oid"] for c in world.cancels) == [1, 2]
    assert all(c["agent_signer"].address == world.active.address for c in world.cancels)
    assert len(world.closes) == 1 > 0
    close = world.closes[0]
    assert (close["coin"], close["is_buy"], close["size"]) == ("ETH", False, Decimal("2"))
    assert close["agent_signer"].address == world.active.address
    # 鎖檔存在、reason＝agent_expiry、trip 走完（phase=complete）
    arm = world.arm()
    assert arm["reason"] == REASON_AGENT_EXPIRY == "agent_expiry"
    assert arm["phase"] == "complete" and arm["cancelled"] == 2 and arm["closed"] == ["ETH"]
    assert arm["failures"] == []
    # run_cycle 走已熔斷路徑（真的 run_cycle 的 is_tripped 短路），同一輪
    assert rep.tripped is True
    assert world.run_cycle_calls == 1 and world.live_cycles == 0


# ── 3 ─────────────────────────────────────────────────────────────────

def test_03_600s_left_flat_account_still_locks(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch, positions=False, orders=0)
    w.list_agents(w.active, vu_ms=w.vu_ms(600))
    w.start()
    rep = w.run()
    assert w.cancels == [] and w.closes == []                 # 沒東西可平
    assert w.arm()["reason"] == "agent_expiry"                # 但最後 15 分鐘不得再開新倉
    assert rep.tripped is True and w.live_cycles == 0


# ── 4 ─────────────────────────────────────────────────────────────────

def test_04_already_tripped_never_flattens_twice(world):
    vu = world.vu_ms(900)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    world.run()
    arm_bytes = world.arm_path.read_bytes()
    for _ in range(3):
        world.now += 10                                       # 仍在視窗內、授權仍有效
        rep = world.run()
        assert rep.tripped is True
        assert is_tripped(world.state_root)                   # 視窗內不得被「解鎖」刪掉
    # ⭐ 計數恆為 1：wind_down 只跑過一次（讀部位一次、撤單 2、平倉 1）
    assert len(world.adapter.calls["get_positions"]) == 1
    assert len(world.cancels) == 2 and len(world.closes) == 1
    assert world.arm_path.read_bytes() == arm_bytes           # 鎖檔也沒被重寫
    assert world.live_cycles == 0


# ── 5 ─────────────────────────────────────────────────────────────────

def test_05_unknown_in_window_uses_last_known_expiry(world):
    vu = world.vu_ms(1200)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    world.run()                                               # 視窗外成功讀到 vu
    _assert_no_actions(world)

    world.at(600, vu)
    world.agents_error = RuntimeError("HL info down")         # 視窗內重查失敗 → unknown
    rep = world.run()
    assert world.adapter.calls["query_agents"][-1] == {"user": _ME}   # 確實重查了且失敗
    assert world.arm()["reason"] == "agent_expiry"
    assert len(world.cancels) == 2 and len(world.closes) == 1
    assert rep.tripped is True


# ── 6 ─────────────────────────────────────────────────────────────────

def test_06_renewed_inside_window_does_not_flatten(world):
    vu_old = world.vu_ms(3000)
    world.list_agents(world.active, vu_ms=vu_old)
    world.start()
    world.run()
    _assert_no_actions(world)

    # 客戶在視窗內續簽：預備金鑰已授權、到期在 180 天後；舊的已被取代
    world.ks.stage_agent_key("alice", world.staged.key.hex())
    world.at(600, vu_old)
    world.list_agents(world.staged, vu_ms=int((world.now + 180 * DAY_S) * 1000))
    rep = world.run()

    assert world.adapter.calls["rebind_agent_signer"] == [{"address": world.staged.address}]
    assert world.closes == [] and world.cancels == []         # ⭐ 平倉數為 0
    assert not world.arm_path.exists()
    assert world.adapter.calls["get_positions"] == []
    assert rep.tripped is False and world.live_cycles == 2


# ── 7 ─────────────────────────────────────────────────────────────────

def test_07_renewal_unlocks_and_resumes(world):
    vu_old = world.vu_ms(600)
    world.list_agents(world.active, vu_ms=vu_old)
    world.start()
    assert world.run().tripped is True
    assert world.arm()["reason"] == "agent_expiry"
    assert world.infos() == []

    # 續簽：預備金鑰授權、180 天後到期
    world.ks.stage_agent_key("alice", world.staged.key.hex())
    world.now += 20
    world.list_agents(world.staged, vu_ms=int((world.now + 180 * DAY_S) * 1000))
    rep = world.run()

    assert not world.arm_path.exists()                        # 鎖被刪
    assert len(world.infos()) == 1
    assert world.infos()[0][2] == "代理授權已更新，解除到期鎖定、恢復跟單"
    assert rep.tripped is False and world.live_cycles == 1    # 本輪起走正常路徑
    assert world.run().tripped is False and world.live_cycles == 2
    assert len(world.closes) == 1                             # 沒有第二次平倉


# ── 8 ─────────────────────────────────────────────────────────────────

def _write_arm(root, reason):
    from datetime import datetime, timezone
    p = root / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    payload = {"tripped_at": datetime.now(timezone.utc).isoformat(), "current": "0", "peak": "0",
               "drawdown_pct": "0", "breached": False, "phase": "complete", "cancelled": 0,
               "orders_not_cancelled": False, "closed": [], "failures": []}
    if reason is not None:
        payload["reason"] = reason
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return p


@pytest.mark.parametrize("reason", ["drawdown", "total_drawdown", "cost_breach",
                                    "leader_revoked", "owner_close", "", None, 7])
def test_08_other_reason_lock_is_untouched_direct(tmp_path, reason):
    arm = _write_arm(tmp_path, reason if reason != 7 else None)
    if reason == 7:                                           # 非字串 reason
        d = json.loads(arm.read_text())
        d["reason"] = 7
        arm.write_text(json.dumps(d))
    before = arm.read_bytes()
    n = RecordingNotifier()
    assert rearm_after_agent_renewal(tmp_path, n) is False
    assert arm.read_bytes() == before                         # 逐位元組比對
    assert n.records == []
    # 正控制組：同一份函式對 agent_expiry 的鎖確實會解（否則上面的 False 沒有證據力）
    arm.write_text(json.dumps({**json.loads(before), "reason": "agent_expiry"}))
    assert rearm_after_agent_renewal(tmp_path, n) is True
    assert not arm.exists()


def test_08_other_reason_lock_is_untouched_through_cycle(world):
    arm = _write_arm(world.state_root, "drawdown")
    before = arm.read_bytes()
    world.list_agents(world.active, vu_ms=world.vu_ms(180 * DAY_S))   # 授權正常、遠期到期
    world.start()
    rep = world.run()
    assert arm.read_bytes() == before                         # ⭐ cycle 路徑也不動它
    assert rep.tripped is True and world.live_cycles == 0
    assert world.infos() == []
    assert world.closes == [] and world.cancels == []


def test_08_unreadable_or_missing_lock_is_untouched(tmp_path):
    n = RecordingNotifier()
    assert rearm_after_agent_renewal(tmp_path, n) is False    # 無鎖
    p = tmp_path / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True)
    p.write_text("{not json")
    assert rearm_after_agent_renewal(tmp_path, n) is False    # 壞檔
    assert p.read_text() == "{not json"
    p.write_text(json.dumps({"reason": "agent_expiry"}))      # 缺 tripped_at＝解析不出來
    before = p.read_bytes()
    assert rearm_after_agent_renewal(tmp_path, n) is False
    assert p.read_bytes() == before and n.records == []


def test_08_unlink_failure_keeps_lock_and_alerts(tmp_path, monkeypatch):
    arm = _write_arm(tmp_path, "agent_expiry")
    n = RecordingNotifier()
    real_unlink = type(arm).unlink

    def _boom(self, *a, **k):
        raise PermissionError("nope")

    monkeypatch.setattr(type(arm), "unlink", _boom)
    assert rearm_after_agent_renewal(tmp_path, n) is False
    monkeypatch.setattr(type(arm), "unlink", real_unlink)
    assert arm.exists()
    assert [r[0] for r in n.records] == ["critical"]


# ── 9 ─────────────────────────────────────────────────────────────────

def test_09_flag_off_disables_flatten_but_still_unlocks(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch)
    monkeypatch.setenv("COPY_AGENT_EXPIRY_FLATTEN", "false")
    w.list_agents(w.active, vu_ms=w.vu_ms(600))
    w.start()
    rep = w.run()
    _assert_no_actions(w)
    assert w.adapter.calls["get_positions"] == []
    assert rep.tripped is False and w.live_cycles == 1
    # R7：開關只關「觸發」，不關「解鎖」——誤觸後關掉開關，agent_expiry 的鎖仍會在授權
    # 確認為遠期到期時自動解除（否則關開關反而讓鎖永遠解不開）。
    _write_arm(w.state_root, "agent_expiry")
    w.list_agents(w.active, vu_ms=w.vu_ms(180 * DAY_S))
    w.now += 10
    assert w.run().tripped is False and not w.arm_path.exists()
    # 其他原因的鎖在開關關閉時同樣不受影響
    _write_arm(w.state_root, "drawdown")
    before = w.arm_path.read_bytes()
    w.now += 10
    assert w.run().tripped is True and w.arm_path.read_bytes() == before


def test_09_flag_parsing():
    assert CopySettings.from_env({}).agent_expiry_flatten is True       # 缺省＝開
    assert CopySettings.from_env({"COPY_AGENT_EXPIRY_FLATTEN": "false"}).agent_expiry_flatten is False
    assert CopySettings.from_env({"COPY_AGENT_EXPIRY_FLATTEN": "true"}).agent_expiry_flatten is True


# ── 10 ────────────────────────────────────────────────────────────────

def test_10_unauthorized_never_flattens(world):
    world.agents = []                                         # 已過期：鏈上查不到（E10）
    world.start()
    rep = world.run()
    _assert_no_actions(world)
    assert world.adapter.calls["get_positions"] == []
    assert rep.tripped is False and world.live_cycles == 1


def test_10_unauthorized_view_with_window_expiry_is_ignored(world, monkeypatch):
    """防線獨立於 AgentWatch 目前「unauthorized 不帶 vu」的行為：即使 view 帶著視窗內的 vu。"""
    vu = world.vu_ms(600)
    monkeypatch.setattr(AgentWatch, "tick", lambda self, **k: AgentView(
        "unauthorized", world.active.address.lower(), vu, None))
    world.start()
    world.run()
    _assert_no_actions(world)
    assert world.adapter.calls["get_positions"] == []


def test_10_never_known_expiry_does_not_flatten(world):
    world.agents_error = RuntimeError("HL down")              # 從未成功讀到：vu 為 None
    world.start()
    for _ in range(3):
        world.now += 600
        world.run()
    _assert_no_actions(world)


@pytest.mark.parametrize("bad_vu", [None, 1_813_605_880, 0, -5])   # 秒當毫秒、零、負值
def test_10_garbage_expiry_values_do_not_flatten(world, monkeypatch, bad_vu):
    monkeypatch.setattr(AgentWatch, "tick", lambda self, **k: AgentView(
        "authorized", world.active.address.lower(), bad_vu, None))
    world.start()
    world.run()
    _assert_no_actions(world)


def test_expired_expiry_time_is_not_a_renewal_proof(world, monkeypatch):
    """authorized 但到期時刻已過（陳舊／時鐘偏差）：不平倉（已無法下單）、也**不解鎖**。"""
    arm = _write_arm(world.state_root, "agent_expiry")
    before = arm.read_bytes()
    past = world.vu_ms(-100)
    monkeypatch.setattr(AgentWatch, "tick", lambda self, **k: AgentView(
        "authorized", world.active.address.lower(), past, None))
    world.start()
    rep = world.run()
    assert arm.read_bytes() == before and rep.tripped is True
    assert world.closes == [] and world.cancels == []


# ── wind_down 失敗不得中斷 cycle、不得無聲、下一輪再試 ─────────────────

def test_wind_down_exception_is_loud_and_retried(world, monkeypatch):
    calls = []

    def _boom(*a, **k):
        calls.append(1)
        raise RuntimeError("lock write failed")

    monkeypatch.setattr(rc, "trip", _boom)
    world.list_agents(world.active, vu_ms=world.vu_ms(600))
    world.start()
    rep = world.run()                                          # 不得 raise
    assert rep is not None and world.run_cycle_calls == 1      # run_cycle 照跑（D6 精神）
    assert len(calls) == 1
    crit = [r for r in world.notifier.records
            if r[0] == "critical" and r[3] == "agent_expiry_wind_down_failed"]
    assert len(crit) == 1 and "panic" in crit[0][2]
    world.now += 10
    world.run()
    assert len(calls) == 2                                     # 仍未熔斷 → 下一輪再試


# ── 11 ────────────────────────────────────────────────────────────────

def test_11_agent_expiry_is_never_rearmed_by_existing_paths(tmp_path):
    assert rearm_allowed_for("agent_expiry") is False
    assert rearm_allowed_for("agent_expiry", manual=True) is False
    arm = _write_arm(tmp_path, "agent_expiry")
    before = arm.read_bytes()
    n = RecordingNotifier()
    settings = CopySettings()
    far = time.time() + 365 * DAY_S                           # 冷靜期早已過
    assert auto_rearm_if_cooled_down(tmp_path, settings, n, now_s=far) is False
    assert arm.exists() and arm.read_bytes() == before        # 維持鎖定
    # 正控制組：同一份檔、同一個「冷靜期已過」的時間，換成 drawdown 就會被解鎖
    _write_arm(tmp_path, "drawdown")
    assert auto_rearm_if_cooled_down(tmp_path, settings, n, now_s=far) is True
    assert not arm.exists()
