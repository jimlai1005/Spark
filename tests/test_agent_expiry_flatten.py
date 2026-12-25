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
from spark.filet.engine_health import heartbeat_path_for
from spark.keystore.envfile import EnvFileKeyStore
from tests.test_run_copytrade_wiring import _LEADER, _ME, _exchange_dir, _wire_env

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
    # R16（plan 2026-12-24）：收尾在寫下鎖之前就失敗 → 本輪 run_cycle 是在「未上鎖」下跑的，
    # 可能在最後 15 分鐘內開了倉；cycle 結束前的第二次判定（R14）因此會**同一輪再試一次**。
    # 收尾是撤單＋reduce-only 平倉，重試安全；每次失敗都要大聲（正式環境靠 dedup_key 去重）。
    assert len(calls) == 2
    crit = [r for r in world.notifier.records
            if r[0] == "critical" and r[3] == "agent_expiry_wind_down_failed"]
    assert len(crit) == 2 and all("panic" in c[2] for c in crit)
    world.now += 10
    world.run()
    assert len(calls) == 4                                     # 仍未熔斷 → 下一輪再試（同樣兩次）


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


# ══ Task 10-fix1（第一輪審核修正）══════════════════════════════════════════
# F2（W1／R14）：run_cycle 之後再判一次到期視窗。F3（W2）：到期時刻取自使用中那把位址。
#
#  F2 (a) 剩 600 秒＋冷靜期早已屆滿的 drawdown 鎖 → 第一輪結束即 agent_expiry 鎖、收尾恰一次
#         → test_f2_a_cooled_down_drawdown_lock_in_window_becomes_expiry_lock_same_cycle
#     (b) 視窗內 leader_revoked 鎖 → 鎖逐位元組不變、沒有收尾
#         → test_f2_b_non_rearmable_lock_in_window_is_untouched
#     (c) 視窗外一般 cycle → 兩次判定、無 killswitch critical、不上鎖
#         → test_f2_c_outside_window_two_judgements_no_alert_no_lock
#     (d) 開頭就觸發 → 整輪收尾恰一次 → test_f2_d_trigger_at_start_flattens_exactly_once
#     (e) flatten 關閉的 (a) → 不上 agent_expiry 鎖
#         → test_f2_e_flag_off_does_not_lock_after_rearm
#  F3 兩個順序（陌生代理在前／在後）→ test_f3_engine_expiry_comes_from_our_in_use_agent

def _write_cooled_down_drawdown_arm(root):
    """tripped_at 在 30 天前的 drawdown 鎖：冷靜期早已屆滿，run_cycle 內的
    `auto_rearm_if_cooled_down` 會在這一輪把它解開（審核者重現腳本的同一種佈置）。"""
    from datetime import datetime, timedelta, timezone
    p = root / ARM_FILE_RELPATH
    p.parent.mkdir(parents=True, exist_ok=True)
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    p.write_text(json.dumps({"tripped_at": old, "current": "0", "peak": "0",
                             "drawdown_pct": "0", "reason": "drawdown",
                             "phase": "complete"}))
    return p


def _count_trips_and_judgements(monkeypatch):
    """包住 `rc.trip`（收尾＝trip）與 `rc.handle_agent_expiry`，回計數器。須在 start() 之前呼叫。"""
    counts = {"trip": 0, "judge": 0}
    real_trip, real_handle = rc.trip, rc.handle_agent_expiry

    def _trip(*a, **k):
        counts["trip"] += 1
        return real_trip(*a, **k)

    def _handle(*a, **k):
        counts["judge"] += 1
        return real_handle(*a, **k)

    monkeypatch.setattr(rc, "trip", _trip)
    monkeypatch.setattr(rc, "handle_agent_expiry", _handle)
    return counts


def test_f2_a_cooled_down_drawdown_lock_in_window_becomes_expiry_lock_same_cycle(
        world, monkeypatch):
    counts = _count_trips_and_judgements(monkeypatch)
    world.list_agents(world.active, vu_ms=world.vu_ms(600))
    arm = _write_cooled_down_drawdown_arm(world.state_root)
    world.start()
    world.run()

    # ⭐ 第一輪結束時：drawdown 鎖已被 run_cycle 內的自動恢復解開，同一輪又被第二次判定
    # 換成 agent_expiry 鎖；收尾恰一次，撤單與 reduce-only 平倉真的發生。
    assert arm.exists() and world.arm()["reason"] == "agent_expiry"
    assert counts["trip"] == 1
    assert len(world.cancels) == 2 and len(world.closes) == 1
    assert counts["judge"] == 2                                # 開頭一次、run_cycle 之後一次
    # 第二輪：已熔斷，不重複收尾
    world.now += 10
    rep = world.run()
    assert rep.tripped is True
    assert counts["trip"] == 1
    assert len(world.cancels) == 2 and len(world.closes) == 1


def test_f2_b_non_rearmable_lock_in_window_is_untouched(world, monkeypatch):
    counts = _count_trips_and_judgements(monkeypatch)
    world.list_agents(world.active, vu_ms=world.vu_ms(600))
    arm = _write_arm(world.state_root, "leader_revoked")      # 不可自動恢復
    before = arm.read_bytes()
    world.start()
    rep = world.run()
    assert arm.read_bytes() == before                          # 逐位元組不變
    assert counts["trip"] == 0 and world.closes == [] and world.cancels == []
    assert rep.tripped is True and counts["judge"] == 2


def test_f2_c_outside_window_two_judgements_no_alert_no_lock(world, monkeypatch):
    counts = _count_trips_and_judgements(monkeypatch)
    world.list_agents(world.active, vu_ms=world.vu_ms(901))   # 視窗外一格
    world.start()
    rep = world.run()
    assert counts["judge"] == 2                                # 兩次判定都跑了
    assert counts["trip"] == 0
    assert [r for r in world.notifier.records
            if r[0] == "critical" and r[1] == "killswitch"] == []
    _assert_no_actions(world)
    assert rep.tripped is False and world.live_cycles == 1


def test_f2_d_trigger_at_start_flattens_exactly_once(world, monkeypatch):
    counts = _count_trips_and_judgements(monkeypatch)
    world.list_agents(world.active, vu_ms=world.vu_ms(600))
    world.start()
    rep = world.run()
    assert rep.tripped is True
    assert counts["judge"] == 2 and counts["trip"] == 1        # 第二次判定不再收尾
    assert len(world.cancels) == 2 and len(world.closes) == 1
    assert len([r for r in world.notifier.records
                if r[0] == "critical" and r[3] == "agent_expiry_flatten"]) == 1


def test_f2_e_flag_off_does_not_lock_after_rearm(tmp_path, monkeypatch):
    w = _World(tmp_path, monkeypatch)
    monkeypatch.setenv("COPY_AGENT_EXPIRY_FLATTEN", "false")
    counts = _count_trips_and_judgements(monkeypatch)
    w.list_agents(w.active, vu_ms=w.vu_ms(600))
    arm = _write_cooled_down_drawdown_arm(w.state_root)
    w.start()
    w.run()
    assert counts["judge"] == 2 and counts["trip"] == 0
    assert not arm.exists()                                    # drawdown 鎖照常被解開，沒有 agent_expiry 鎖
    assert w.closes == [] and w.cancels == []


# ── F3：到期時刻必須取自「使用中那把」位址，不是清單裡別人的 ───────────────────

@pytest.mark.parametrize("stranger_first", [True, False])
def test_f3_engine_expiry_comes_from_our_in_use_agent(world, monkeypatch, stranger_first):
    stranger = Account.create()
    soon = world.vu_ms(600)                                    # 陌生代理 600 秒後到期
    ours_vu = world.vu_ms(180 * DAY_S)
    mine = AgentApproval(address=world.active.address.lower(), name="Filet",
                         valid_until_ms=ours_vu)
    other = AgentApproval(address=stranger.address.lower(), name="Bot", valid_until_ms=soon)
    world.agents = [other, mine] if stranger_first else [mine, other]
    views = []
    real_tick = AgentWatch.tick

    def _tick(self, **k):
        v = real_tick(self, **k)
        views.append(v)
        return v

    monkeypatch.setattr(AgentWatch, "tick", _tick)
    counts = _count_trips_and_judgements(monkeypatch)
    world.start()
    rep = world.run()
    assert views and views[-1].status == "authorized"
    assert views[-1].valid_until_ms == ours_vu                 # 取自我方那把
    assert views[-1].address == world.active.address.lower()
    assert counts["trip"] == 0 and world.closes == [] and world.cancels == []
    assert not world.arm_path.exists()
    assert rep.tripped is False and world.live_cycles == 1


# ── 10-fix2 G4（S-1）：run_cycle 拋例外時第二次判定也要跑 ───────────────────────

def test_g4_second_judgement_runs_even_when_run_cycle_raises(world):
    """別種鎖在 `run_cycle` 內被解開（模擬 auto_rearm）、之後同一輪拋例外：該輪結束時鎖已是
    `agent_expiry`（平倉＋撤單真的發生），且例外照樣傳到原本的處理路徑。"""
    world.list_agents(world.active, vu_ms=world.vu_ms(600))
    arm = _write_cooled_down_drawdown_arm(world.state_root)
    world.start()
    calls = {"n": 0}

    def _run_cycle_then_boom(adapter, ex, settings, notifier, state, root):
        calls["n"] += 1
        arm.unlink()                       # 模擬 run_cycle 內 auto_rearm 解開別種鎖
        raise RuntimeError("run_cycle exploded after rearm")

    world.monkeypatch.setattr(rc, "run_cycle", _run_cycle_then_boom)
    with pytest.raises(RuntimeError, match="exploded after rearm"):
        world.run()
    assert calls["n"] == 1
    assert arm.exists() and world.arm()["reason"] == "agent_expiry"
    assert len(world.cancels) == 2 and len(world.closes) == 1
    # 第三輪審核 S-C：例外那一輪心跳照發（result=error），而且看得到第二次判定剛寫下的鎖
    # （內層 finally 先於外層 finally）。
    hb = _heartbeat(world)
    assert hb["last_cycle"]["result"] == "error"
    assert hb["killswitch_tripped"] is True


def _heartbeat(world) -> dict:
    return json.loads(
        heartbeat_path_for(_exchange_dir(world.tmp_path), "alice").read_text())


def test_g4_run_cycle_exception_still_publishes_error_heartbeat_path(world):
    """例外往外傳的行為不變：沒有鎖要處理（視窗外）時，原例外原樣離開 `cycle()`，
    而且這一輪的心跳照發、`result=error`（工程原則 6：面板不得停在上一輪的 ok）。"""
    world.list_agents(world.active, vu_ms=world.vu_ms(901))
    world.start()

    def _boom(*a, **k):
        raise ValueError("plain failure")

    world.monkeypatch.setattr(rc, "run_cycle", _boom)
    with pytest.raises(ValueError, match="plain failure"):
        world.run()
    _assert_no_actions(world)
    hb = _heartbeat(world)
    assert hb["last_cycle"]["result"] == "error"
    assert hb["killswitch_tripped"] is False


# ── 10-fix2 G5(o)（S-2／R19）：到期前 9 分鐘重啟、第一次讀取失敗 ───────────────────

def test_g5_o_restart_inside_last_10_min_first_read_fails_flattens_on_second_cycle(world):
    vu = world.vu_ms(0) + 540_000                              # 重啟時距到期 9 分鐘
    world.list_agents(world.active, vu_ms=vu)
    world.agents_error = RuntimeError("HL info 429")           # 第一次讀取失敗
    world.at(540, vu)
    world.start()
    world.run()
    assert world.adapter.calls["query_agents"] != []
    assert not world.arm_path.exists()                         # 讀不到＝不知道到期時刻，不動
    _assert_no_actions(world)
    n_queries = len(world.adapter.calls["query_agents"])
    world.agents_error = None                                  # 第二輪（+60 秒）成功
    world.now += 60
    world.run()
    assert len(world.adapter.calls["query_agents"]) == n_queries + 1   # 沒有等 600 秒
    assert world.arm_path.exists() and world.arm()["reason"] == "agent_expiry"
    assert len(world.cancels) == 2 and len(world.closes) == 1


# ══ plan 2026-12-24 Task 11（U8／R22）(p)：接線——到期鎖定期間只剩 agent_unauthorized 一種告警 ══════

def test_u8_p_wiring_expiry_lock_period_sends_only_the_composed_daily_alert(world):
    """真的經 `rc.main` 建出來的 AgentWatch：鎖是 agent_expiry、鏈上未授權 → 發「已自動平倉」那則，
    整段時間沒有 dedup_key=="tripped" 與 "rearm_blocked:agent_expiry" 的記錄，且最多三則。"""
    vu = world.vu_ms(600)
    world.list_agents(world.active, vu_ms=vu)
    world.start()
    assert world.run().tripped is True                        # 剩 600 秒：平倉＋上 agent_expiry 鎖
    assert world.arm()["reason"] == "agent_expiry"
    assert len(world.closes) == 1

    world.agents = []                                         # 到期：鏈上查不到
    world.now = vu / 1000 + 60
    for _ in range(5):                                        # 到期後第 0、1、2、3、4 天
        rep = world.run()
        assert rep.tripped is True
        world.now += DAY_S

    keys = [r[3] for r in world.notifier.records]
    assert "tripped" not in keys
    assert "rearm_blocked:agent_expiry" not in keys
    assert not any(r[0] == "warn" and r[1] == "killswitch" for r in world.notifier.records)
    unauth = [r for r in world.notifier.records if r[3] == "agent_unauthorized"]
    assert len(unauth) == 3
    for i, r in enumerate(unauth, start=1):
        assert r[0] == "critical" and "已自動平倉" in r[2] and f"第 {i}／3 則" in r[2]
        assert "無人管理" not in r[2]
    assert world.arm_path.exists() and world.arm()["reason"] == "agent_expiry"   # 鎖仍在、沒被刪
    assert len(world.closes) == 1                             # 沒有第二次平倉


# ══ plan 2026-12-24 Task 11-fix1（R24）(q)(r)(t)：真實接線下，只有「已平倉完成」的到期鎖才靜音 ══════

def _write_lock(world, *, reason, phase="complete", **extra):
    """直接寫鎖檔（形狀對齊 `killswitch.trip`）；`phase=None` ＝ 缺這個鍵。tripped_at＝現在
    （冷靜期內，避免 run_cycle 內的自動恢復把它解開）。"""
    from datetime import datetime, timezone
    payload = {"tripped_at": datetime.now(timezone.utc).isoformat(), "current": "0",
               "peak": "0", "drawdown_pct": "0", "reason": reason, **extra}
    if phase is not None:
        payload["phase"] = phase
    world.arm_path.parent.mkdir(parents=True, exist_ok=True)
    world.arm_path.write_text(json.dumps(payload))


def _five_days_unauthorized(world):
    """鏈上查不到使用中的代理，連跑 5 天（每輪間隔 24h）。"""
    world.agents = []
    for _ in range(5):
        assert world.run().tripped is True
        world.now += DAY_S
    return [r for r in world.notifier.records if r[3] == "agent_unauthorized"]


@pytest.mark.parametrize("phase", ["flatten_in_progress", None])
def test_u8_q_wiring_unfinished_expiry_lock_stays_loud(world, phase):
    """(q) 平倉途中進程被終止（鎖停在 flatten_in_progress／缺 phase）：loop 的 tripped critical、
    auto_rearm 的 rearm_blocked warn 照發；agent_unauthorized 是「既有部位無人管理」且第 4、5 天照發。"""
    world.list_agents(world.active, vu_ms=world.vu_ms(86400))
    world.start()
    _write_lock(world, reason="agent_expiry", phase=phase)
    unauth = _five_days_unauthorized(world)
    keys = [r[3] for r in world.notifier.records]
    assert "tripped" in keys and "rearm_blocked:agent_expiry" in keys
    assert len(unauth) == 5
    for r in unauth:
        assert r[0] == "critical" and "既有部位無人管理" in r[2]
        assert "已自動平倉" not in r[2] and "／3 則" not in r[2]


def test_u8_r_wiring_residual_exposure_alerts_daily_but_loop_and_rearm_stay_silent(world):
    """(r) phase=complete、failures 非空：agent_unauthorized 每天一則（5 天 5 則）、每則含「殘留暴險」、
    不含「第」「／3 則」；loop 與 auto_rearm 仍靜音。"""
    world.list_agents(world.active, vu_ms=world.vu_ms(86400))
    world.start()
    _write_lock(world, reason="agent_expiry", failures=["ETH"])
    unauth = _five_days_unauthorized(world)
    keys = [r[3] for r in world.notifier.records]
    assert "tripped" not in keys and "rearm_blocked:agent_expiry" not in keys
    assert len(unauth) == 5
    for r in unauth:
        assert "殘留暴險" in r[2] and "已自動平倉" in r[2]
        assert "第" not in r[2] and "／3 則" not in r[2]


@pytest.mark.parametrize("reason", ["leader_revoked", "drawdown"])
def test_u8_t_wiring_other_lock_does_not_cap_or_rewrite_unauthorized_alert(world, reason):
    """(t)＝W2：狀態根是別種鎖＋鏈上未授權：告警是「既有部位無人管理」、第 4、5 天照發（不套三則上限）。"""
    world.list_agents(world.active, vu_ms=world.vu_ms(86400))
    world.start()
    _write_lock(world, reason=reason)
    unauth = _five_days_unauthorized(world)
    assert len(unauth) == 5
    for r in unauth:
        assert r[0] == "critical" and "既有部位無人管理" in r[2]
        assert "已自動平倉" not in r[2] and "／3 則" not in r[2]
