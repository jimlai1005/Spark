"""引擎接上代理授權監看（plan 2026-12-24 Task 5）——cycle() 接線、換簽章者、心跳。

對照表（plan Task 5「測試（至少）」六項 → 測試函式）：
 1. 使用中代理不在鏈上、預備檔在 → 之後下單的簽章者是預備位址（斷言下單路徑真的被走到）
      → test_unlisted_active_switches_to_staged_and_next_order_is_signed_by_staged
 2. 都不在 → run_cycle 仍被呼叫恰一次、心跳 agent_unauthorized / agent.status=unauthorized
      → test_nothing_listed_still_runs_cycle_once_and_marks_heartbeat
 3. 上一輪 record 帶 E6 字串 → 下一輪 tick(force=True)（spy）
      → test_agent_rejection_in_records_forces_next_tick（含負例：一般拒單不強制）
 4. shadow／dry → make_agent_watch 回 None、心跳 agent.known is False
      → test_make_agent_watch_none_when_not_applicable、test_dry_and_shadow_runs_have_no_agent_watch
 5. build_heartbeat 鍵集＝HEARTBEAT_FIELDS；心跳通過 _reject_secret_material
      → test_build_heartbeat_keys_equal_fields_with_and_without_agent、
        test_heartbeat_with_agent_block_passes_secret_scan
 6. 舊心跳（無 agent 鍵）經 ops._apply_heartbeat 不拋錯
      → test_apply_heartbeat_old_heartbeat_without_agent_key、test_apply_heartbeat_carries_agent_fields

全離線：Info／SDK Exchange 皆為替身；run_cycle 換成「用真的 ActionExecutor＋真的 HyperliquidAdapter
下一張單」的替身，所以簽章者的證據來自真實的接線（包含 ResilientExchange 包裝層）。
"""
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import pytest
from eth_account import Account

import scripts.run_copytrade as rc
from spark.copytrade.agent_watch import AgentWatch
from spark.copytrade.notifier import RecordingNotifier
from spark.copytrade.orders import OrderSpec
from spark.filet.engine_health import (HEARTBEAT_FIELDS, _reject_secret_material,
                                       build_heartbeat, heartbeat_path_for)
from spark.keystore.envfile import EnvFileKeyStore
from tests.test_run_copytrade_wiring import _LEADER, _ME, _wire_env

E6_DOES_NOT_EXIST = "User or API Wallet 0x{addr} does not exist."
E6_MUST_DEPOSIT = "Must deposit before performing actions. User: 0x{addr}"


def _far_future_ms() -> int:
    return int((time.time() + 100 * 86400) * 1000)


class _World:
    """一次測試的全部替身與觀測點。"""

    def __init__(self, tmp_path, monkeypatch):
        self.active = Account.create()
        self.staged = Account.create()
        self.agents_raw: object = []          # extraAgents 的回應
        self.dead: set[str] = set()           # 這些位址簽的單會被交易所以 E6 拒絕
        self.reject_text = E6_DOES_NOT_EXIST
        self.sdk_orders: list[tuple[str, str]] = []   # (簽章者位址, coin)
        self.info_posts: list[dict] = []
        self.run_cycle_calls = 0
        self.seen_ex = None
        self.place_orders = True
        world = self

        class _Info:
            def __init__(self, *a, **k):
                pass

            def post(self, path, body):
                world.info_posts.append(body)
                if isinstance(world.agents_raw, Exception):
                    raise world.agents_raw
                return world.agents_raw

            def meta(self):
                return {"universe": [{"name": "ETH", "szDecimals": 4}]}

        class _SDKExchange:
            def __init__(self, wallet, base_url=None, account_address=None, **k):
                self.wallet = wallet
                world.sdk = self

            def order(self, coin, is_buy, sz, px, order_type, reduce_only=False, builder=None):
                addr = self.wallet.address
                world.sdk_orders.append((addr, coin))
                if addr.lower() in world.dead:
                    return {"status": "err",
                            "response": world.reject_text.format(addr=addr[2:].lower())}
                return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 1}}]}}}

        import hyperliquid.exchange
        import hyperliquid.info
        monkeypatch.setattr(hyperliquid.info, "Info", _Info)
        monkeypatch.setattr(hyperliquid.exchange, "Exchange", _SDKExchange)

        def _fake_run_cycle(adapter, ex, settings, notifier, state, root):
            world.run_cycle_calls += 1
            world.seen_ex = ex
            if world.place_orders:
                ex.place(OrderSpec(coin="ETH", is_buy=True, sz=Decimal("1"),
                                   limit_px=Decimal("2000")))
            return SimpleNamespace(tripped=False, skip_detail=None)

        monkeypatch.setattr(rc, "run_cycle", _fake_run_cycle)

        _wire_env(monkeypatch, tmp_path, manifest_leader=_LEADER,
                  allowlist=[{"address": _LEADER, "name": "Alpha"}])
        keys_dir = tmp_path / "keys"
        self.ks = EnvFileKeyStore(keys_dir)
        self.ks.import_agent_key("alice", self.active.key.hex())
        monkeypatch.setenv("FILET_KEYSTORE", "envfile")
        monkeypatch.setenv("FILET_KEYS_DIR", str(keys_dir))
        monkeypatch.setenv("FILET_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setenv("COPY_LIVE_TRADING", "true")
        monkeypatch.delenv("COPY_TG_BOT_TOKEN", raising=False)
        self.hb_path = heartbeat_path_for(tmp_path / "exchange", "alice")
        self.tmp_path = tmp_path

    def stage(self):
        self.ks.stage_agent_key("alice", self.staged.key.hex())

    def listed(self, *accounts, vu=None):
        vu = _far_future_ms() if vu is None else vu
        self.agents_raw = [{"name": "Filet", "address": a.address.lower(), "validUntil": vu}
                           for a in accounts]

    def heartbeat(self) -> dict:
        return json.loads(self.hb_path.read_text())


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _World(tmp_path, monkeypatch)


def _run_cycles(monkeypatch, n: int, hook=None):
    """以 main() 跑 n 輪 cycle()（main_loop 換成呼叫 n 次）；hook(i) 在第 i 輪之前執行。"""
    def _fake_main_loop(mk_cycle, settings, notifier):
        for i in range(n):
            if hook:
                hook(i)
            mk_cycle()

    monkeypatch.setattr(rc, "main_loop", _fake_main_loop)
    rc.main([])


# ── 1 ───────────────────────────────────────────────────────────────────

def test_unlisted_active_switches_to_staged_and_next_order_is_signed_by_staged(world, monkeypatch):
    world.stage()
    world.listed(world.staged)          # 鏈上只有預備位址（客戶已簽新授權）
    _run_cycles(monkeypatch, 1)

    assert world.run_cycle_calls == 1
    # ⭐ 下單路徑真的被走到（不是整段被跳過所以沒人簽錯）
    assert len(world.seen_ex.records) > 0
    assert world.seen_ex.records[-1].kind == "place" and world.seen_ex.records[-1].payload["ok"] is True
    # ⭐ SDK 層實際簽章者＝預備位址（證明換的是 ResilientExchange 內層的 wallet）
    assert world.sdk_orders == [(world.staged.address, "ETH")]
    # executor 持有的 signer 也同步換了（傳給 adapter 的參數與實際簽章者一致，不留兩套說法）
    assert world.seen_ex._signer.address == world.staged.address
    hb = world.heartbeat()
    assert hb["agent"]["status"] == "authorized"
    assert hb["agent"]["address"] == world.staged.address.lower()
    assert hb["last_cycle"]["result"] == "ok"


def test_authorized_active_is_never_switched_and_still_signs(world, monkeypatch):
    world.stage()                        # 預備檔在，但使用中仍有效 → 不動
    world.listed(world.active, world.staged)
    _run_cycles(monkeypatch, 2)
    assert world.sdk_orders == [(world.active.address, "ETH")] * 2
    assert world.heartbeat()["agent"]["address"] == world.active.address.lower()


# ── 2 ───────────────────────────────────────────────────────────────────

def test_nothing_listed_still_runs_cycle_once_and_marks_heartbeat(world, monkeypatch):
    world.stage()
    world.agents_raw = []
    world.place_orders = False
    _run_cycles(monkeypatch, 1)

    assert world.run_cycle_calls == 1     # ⭐ D6：未授權也照跑 run_cycle，恰一次
    hb = world.heartbeat()
    assert hb["last_cycle"]["result"] == "agent_unauthorized"
    assert "代理授權不在鏈上" in hb["last_cycle"]["detail"]
    assert hb["agent"]["known"] is True
    assert hb["agent"]["status"] == "unauthorized"
    assert hb["agent"]["valid_until_ms"] is None


def test_tripped_report_with_unauthorized_keeps_result_tripped(world, monkeypatch):
    """Task 10-fix1 F5：本輪 `report.tripped` 且授權 unauthorized（例如 U5 平倉後授權過期）
    → 心跳 `last_cycle.result` 維持 `tripped`，不被覆寫成 `agent_unauthorized`
    （營運面板才分得出「已熔斷」與「只是授權沒了」）。"""
    world.agents_raw = []                  # unauthorized
    world.place_orders = False
    calls = []

    def _tripped_run_cycle(adapter, ex, settings, notifier, state, root):
        calls.append(1)
        return SimpleNamespace(tripped=True, skip_detail="kill switch 已熔斷")

    monkeypatch.setattr(rc, "run_cycle", _tripped_run_cycle)
    _run_cycles(monkeypatch, 1)
    assert calls == [1]                    # ⭐ 真的走到 run_cycle 那一行
    hb = world.heartbeat()
    assert hb["agent"]["status"] == "unauthorized"   # 授權判定本身照實記錄
    assert hb["last_cycle"]["result"] == "tripped"
    assert "代理授權不在鏈上" not in (hb["last_cycle"]["detail"] or "")


def test_unknown_read_failure_does_not_mark_unauthorized_and_runs_cycle(world, monkeypatch):
    world.agents_raw = RuntimeError("HL down")      # D5：讀不到 ≠ 未授權
    world.place_orders = False
    _run_cycles(monkeypatch, 1)
    assert world.run_cycle_calls == 1
    hb = world.heartbeat()
    assert hb["last_cycle"]["result"] == "no_action"
    assert hb["agent"] == {"known": False, "status": None, "address": None,
                           "valid_until_ms": None, "checked_at_s": None}


# ── 3 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text, expect_force", [
    (E6_DOES_NOT_EXIST, True),
    (E6_MUST_DEPOSIT, True),
    ("Order must have minimum value of $10", False),
])
def test_agent_rejection_in_records_forces_next_tick(world, monkeypatch, text, expect_force):
    world.listed(world.active)                      # 鏈上還認得它（拒單是別的原因／剛被取代的競態）
    world.dead = {world.active.address.lower()}
    world.reject_text = text
    forces: list[bool] = []
    orig = AgentWatch.tick

    def _spy(self, *, force=False):
        forces.append(force)
        return orig(self, force=force)

    monkeypatch.setattr(AgentWatch, "tick", _spy)
    _run_cycles(monkeypatch, 3)

    assert world.run_cycle_calls == 3
    # 第 1 輪一律 False；第 2 輪取決於第 1 輪的 record；force 只管一輪（第 3 輪回 False 除非再被拒）
    assert forces[0] is False
    assert forces[1] is expect_force
    # 每輪都有被拒的單 → 第 3 輪同樣由第 2 輪的 record 決定
    assert forces[2] is expect_force


def test_force_flag_is_consumed_after_one_tick(world, monkeypatch):
    world.listed(world.active)
    world.dead = {world.active.address.lower()}
    forces: list[bool] = []
    orig = AgentWatch.tick

    def _spy(self, *, force=False):
        forces.append(force)
        return orig(self, force=force)

    monkeypatch.setattr(AgentWatch, "tick", _spy)

    def _hook(i):
        if i == 1:
            world.dead = set()           # 第 2 輪起不再被拒

    _run_cycles(monkeypatch, 3, hook=_hook)
    # 輪 1 被拒 → 輪 2 force；輪 2 沒被拒 → 輪 3 不 force
    assert forces == [False, True, False]


# ── 4 ───────────────────────────────────────────────────────────────────

def test_make_agent_watch_none_when_not_applicable(tmp_path):
    ks = EnvFileKeyStore(tmp_path / "k")
    signer = SimpleNamespace(address="0x" + "a" * 40)
    common = dict(user_addr=_ME, adapter=object(), ex=object(),
                  notifier=RecordingNotifier(), state_root=tmp_path)
    assert rc.make_agent_watch(ks=None, account_id="alice", signer=None, **common) is None   # dry／shadow
    assert rc.make_agent_watch(ks=ks, account_id="alice", signer=None, **common) is None
    assert rc.make_agent_watch(ks=ks, account_id=None, signer=signer, **common) is None
    assert rc.make_agent_watch(ks=object(), account_id="alice", signer=signer, **common) is None  # 非 EnvFile
    assert isinstance(rc.make_agent_watch(ks=ks, account_id="alice", signer=signer, **common),
                      AgentWatch)                                                              # 正控制組


@pytest.mark.parametrize("flag", ["--dry-run", "--shadow"])
def test_dry_and_shadow_runs_have_no_agent_watch(world, monkeypatch, flag):
    import spark.exchange.hyperliquid as hl

    class _Adapter:
        def __init__(self, *a, **k):
            pass

        def get_positions(self, address):
            return []

        def query_agents(self, user):
            raise AssertionError("dry／shadow 不得查 extraAgents")

    monkeypatch.setattr(hl, "HyperliquidAdapter", _Adapter)
    ticks: list = []
    monkeypatch.setattr(AgentWatch, "tick", lambda self, **k: ticks.append(1))
    world.place_orders = False
    rc.main(["--once", flag])
    assert ticks == [] and world.run_cycle_calls == 1
    hb = world.heartbeat()
    assert hb["agent"]["known"] is False
    assert hb["last_cycle"]["result"] == "no_action"
    assert world.info_posts == []


# ── 5 ───────────────────────────────────────────────────────────────────

def _hb_kwargs(**over):
    base = dict(
        account_id="alice", now_s=1_800_000_000.0, killswitch_tripped=False, coverage=None,
        alerts_count=0, leader_address=_LEADER, leader_source="manifest", leader_kind="standard",
        allocated_capital=None, capital_utilization=None, use_full_equity=None,
        capital_source="env_default", capital_changed_at=None, risk_controls_enabled=True,
        risk_source="env_default", risk_changed_at=None, risk_prefs=None, risk_halt=None,
        cycle_result="ok", cycle_detail=None)
    base.update(over)
    return base


_SNAP = {"known": True, "status": "authorized", "address": "0x" + "ab" * 20,
         "valid_until_ms": 1_813_604_030_960, "checked_at_s": 1_800_000_000.0}


def test_build_heartbeat_keys_equal_fields_with_and_without_agent():
    assert HEARTBEAT_FIELDS[-1] == "agent"
    with_agent = build_heartbeat(**_hb_kwargs(agent=_SNAP))
    without = build_heartbeat(**_hb_kwargs())
    assert tuple(with_agent.keys()) == HEARTBEAT_FIELDS
    assert tuple(without.keys()) == HEARTBEAT_FIELDS
    assert with_agent["agent"] == _SNAP
    assert without["agent"] == {"known": False, "status": None, "address": None,
                                "valid_until_ms": None, "checked_at_s": None}


def test_heartbeat_with_agent_block_passes_secret_scan(tmp_path):
    payload = build_heartbeat(**_hb_kwargs(agent=_SNAP))
    _reject_secret_material(payload)                 # 不得 raise
    # 多帶的欄位（例如有人誤把別的東西塞進快照）不會進心跳
    leaky = build_heartbeat(**_hb_kwargs(agent={**_SNAP, "private_key": "0x" + "1" * 64}))
    assert "private_key" not in leaky["agent"]
    _reject_secret_material(leaky)


def test_real_snapshot_shape_matches_heartbeat_agent_block(tmp_path):
    """AgentWatch.snapshot() 的鍵集＝心跳 agent 區塊的鍵集（兩邊不得各自漂移）。"""
    w = AgentWatch(user_address=_ME, in_use_address="0x" + "a" * 40,
                   query_agents=lambda: [], load_active=lambda: None, load_staged=lambda: None,
                   key_signature=lambda: (), staged_mtime_s=lambda: None, rebind=lambda s: None,
                   notifier=RecordingNotifier(), state_path=tmp_path / "s.json")
    w.tick()
    snap = w.snapshot()
    assert set(build_heartbeat(**_hb_kwargs(agent=snap))["agent"]) == set(snap)


# ── 6 ───────────────────────────────────────────────────────────────────

def _row():
    return {"basis": "heartbeat", "alerts": 0, "killswitch_known": True, "error": None,
            "agent_status": None, "agent_valid_until_ms": None}


def _hb_read(data):
    return SimpleNamespace(status="ok", at="2026-12-24T00:00:00+00:00", age_s=1.0, data=data)


def test_apply_heartbeat_old_heartbeat_without_agent_key():
    from spark.publicapi.ops import _apply_heartbeat
    old = build_heartbeat(**_hb_kwargs())
    del old["agent"]                                  # 舊引擎寫的心跳沒有 agent 鍵
    row = _apply_heartbeat(_row(), _hb_read(old))
    assert row["agent_status"] is None and row["agent_valid_until_ms"] is None
    assert row["last_cycle"] == {"result": "ok", "detail": None}


def test_apply_heartbeat_carries_agent_fields():
    from spark.publicapi.ops import _apply_heartbeat
    row = _apply_heartbeat(_row(), _hb_read(build_heartbeat(**_hb_kwargs(agent=_SNAP))))
    assert row["agent_status"] == "authorized"
    assert row["agent_valid_until_ms"] == 1_813_604_030_960
    # 沒監看（known=False）→ 維持未知，不編造
    row2 = _apply_heartbeat(_row(), _hb_read(build_heartbeat(**_hb_kwargs())))
    assert row2["agent_status"] is None and row2["agent_valid_until_ms"] is None


def test_follower_health_rows_always_have_agent_keys(tmp_path):
    """沒有心跳（missing）的列也恆定帶 agent_status／agent_valid_until_ms＝None（不是缺鍵）。"""
    from spark.publicapi.ops import follower_health
    ref = SimpleNamespace(account_id="alice", label="", network="mainnet")
    row = follower_health(
        ref, tmp_path / "nope", now_fn=time.time, coverage_fn=lambda *a, **k: None,
        killswitch_fn=lambda *a, **k: False, alerts_path_fn=lambda *a, **k: tmp_path / "x",
        heartbeat_fn=None)
    assert row["agent_status"] is None and row["agent_valid_until_ms"] is None
