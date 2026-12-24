"""tests/test_api_agent_renewal.py — 代理授權續簽端點、儀表板 status.agent、轉正與自癒
（plan 2026-12-24 Task 6）。

盯住的三件事：
(1) 轉正只能發生在 API 親自查到預備位址已在鏈上 `extraAgents` 之後。
(2) 讀不到鏈上資料 ≠ 未授權（D5）：`known False`，不顯示已到期、不讓 dashboard 502。
(3) 端點沒有 account 參數；任何回應與 log 不含私鑰。
"""
import json
import logging
import socket

import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from spark.agent_authz import DAY_MS, approval_valid_until_ms
from spark.keysvc.client import KeysvcError
from spark.publicapi.config import derive_account_id
from tests.publicapi_helpers import BUILDER, login, make_app, make_cfg

_REAL_SOCKET = socket.socket


@pytest.fixture(autouse=True)
def _allow_local_sockets(monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET)


NOW_S = 1_800_000_000.0
NOW_MS = int(NOW_S * 1000)
_LEADER = "0x" + "d4" * 20


class Clock:
    def __init__(self, t: float = NOW_S):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _client(app):
    return TestClient(app, base_url="https://testserver")


def _setup(tmp_path, *, days_left: int | float = 20, onchain_name: str | None = "Filet",
           onboarded: bool = True, activated: bool = False, clock: Clock | None = None):
    """app＋已登入錢包＋（可選）已 onboarding 的代理（鏈上有、到期 days_left 天後）。"""
    wallet = Account.create()
    account_id = derive_account_id(wallet.address)
    manifest = tmp_path / "followers.json"
    manifest.write_text(json.dumps({"followers": [{
        "account_id": account_id, "user_address": wallet.address.lower(),
        "builder_address": BUILDER, "network": "testnet", "label": "t",
        "leader_address": _LEADER}] if activated else []}))
    kw = {"followers_path": str(manifest)}
    clock = clock or Clock()
    app, cfg, store, keysvc, hl = make_app(tmp_path, cfg=make_cfg(tmp_path, **kw),
                                           now_fn=clock)
    client = _client(app)
    login(client, wallet=wallet)
    env = {"client": client, "wallet": wallet, "account_id": account_id,
           "store": store, "keysvc": keysvc, "hl": hl, "cfg": cfg, "clock": clock,
           "wallet_key": wallet.address.lower()}
    if onboarded:
        store.ensure_onboarding(account_id, wallet.address)
        addr = keysvc.generate(account_id)
        store.set_agent_address(account_id, addr)
        hl.agents[wallet.address.lower()] = [addr]
        if onchain_name is not None:
            hl.agent_names[addr] = onchain_name
        hl.agent_valid_until_ms[addr] = int(NOW_MS + days_left * DAY_MS)
        env["agent"] = addr
    return env


def _vu(ms: int) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _put_onchain(env, addr, *, days_left=180 - 1 / 24, name="Filet"):
    """模擬客戶簽完 approveAgent、新位址上鏈（同名取代舊的，舊位址立刻失效）。"""
    hl = env["hl"]
    hl.agents[env["wallet_key"]] = [addr]
    hl.agent_names[addr] = name
    hl.agent_valid_until_ms[addr] = int(NOW_MS + days_left * DAY_MS)


# ---------------------------------------------------------------- 1. payload

def test_payload_uses_staged_address_and_onchain_name(tmp_path):
    """T6-1：agentAddress＝預備位址、agentName＝鏈上登記名＋valid_until。"""
    e = _setup(tmp_path, onchain_name="Filet")
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 200, r.text
    body = r.json()
    staged = e["keysvc"].staged[e["account_id"]]
    vu = approval_valid_until_ms(NOW_MS)
    msg = body["typed_data"]["message"]
    assert msg["agentAddress"].lower() == staged
    assert msg["agentName"] == f"Filet valid_until {vu}"
    assert body["agent_address"] == staged
    assert body["valid_until"] == _vu(vu)
    assert e["keysvc"].promote_calls == []


def test_payload_falls_back_to_cfg_name_when_current_not_listed(tmp_path):
    """T6-1：目前代理不在鏈上（已到期）→ 用 cfg.agent_name。"""
    e = _setup(tmp_path, onchain_name="Filet")
    e["hl"].agents[e["wallet_key"]] = []          # 到期後 extraAgents 回空清單（E10）
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 200, r.text
    vu = approval_valid_until_ms(NOW_MS)
    assert r.json()["typed_data"]["message"]["agentName"] == f"filet valid_until {vu}"


def test_payload_empty_onchain_name_falls_back_to_cfg_name(tmp_path):
    e = _setup(tmp_path, onchain_name=None)       # 鏈上有代理但沒登記名
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 200, r.text
    vu = approval_valid_until_ms(NOW_MS)
    assert r.json()["typed_data"]["message"]["agentName"] == f"filet valid_until {vu}"


def test_payload_queries_chain_exactly_once(tmp_path):
    """plan：取名與 `_resolve_agent` 共用同一份清單，不得為了取名再查第二次。"""
    e = _setup(tmp_path)
    e["hl"].agents_calls = 0
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 200
    assert e["hl"].agents_calls == 1


def test_payload_no_agent_409(tmp_path):
    e = _setup(tmp_path, onboarded=False)
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "no_agent"
    assert e["keysvc"].stage_calls == []


def test_payload_bad_chain_id_400(tmp_path):
    e = _setup(tmp_path)
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 0})
    assert r.status_code == 400
    assert e["keysvc"].stage_calls == []


def test_payload_unauthenticated_401(tmp_path):
    app, *_ = make_app(tmp_path)
    c = _client(app)
    assert c.post("/api/me/agent/renewal/payload", json={"chain_id": 1}).status_code == 401
    assert c.post("/api/me/agent/renewal/confirm").status_code == 401


def test_payload_chain_read_failure_is_502_and_stages_nothing(tmp_path):
    e = _setup(tmp_path)
    e["hl"].agents_error = RuntimeError("HL 429")
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 502
    assert e["keysvc"].stage_calls == []


def test_payload_keysvc_failure_is_502(tmp_path):
    e = _setup(tmp_path)
    e["keysvc"].stage_fail = OSError("socket gone")
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 502
    e["keysvc"].stage_fail = KeysvcError("keysvc 失敗: internal", code="internal")
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 502


def test_payload_promotes_already_onchain_staged_key_first(tmp_path):
    """上次簽完沒人按 confirm：預備位址已在鏈上 → payload 先轉正，再備新的預備金鑰。"""
    e = _setup(tmp_path)
    r1 = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    first = r1.json()["agent_address"]
    _put_onchain(e, first)
    r2 = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r2.status_code == 200, r2.text
    assert e["keysvc"].promote_calls == [e["account_id"]]
    assert e["store"].get_agent_address(e["account_id"]) == first
    assert r2.json()["agent_address"] != first          # 新的預備金鑰
    assert r2.json()["typed_data"]["message"]["agentName"].startswith("Filet valid_until ")


# ----------------------------------------------------------------- 2. 冪等

def test_payload_twice_returns_same_agent_address(tmp_path):
    """T6-2：連按兩次 → 同一個 agent_address（stage 冪等）。"""
    e = _setup(tmp_path)
    a = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614}).json()
    b = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614}).json()
    assert a["agent_address"] == b["agent_address"]
    assert len(e["keysvc"].stage_calls) == 2
    assert len(e["keysvc"].staged) == 1
    assert e["keysvc"].promote_calls == []      # 預備位址未上鏈 → 不得轉正


# ----------------------------------------------------------------- 3. confirm

def test_confirm_not_yet_onchain_409_and_no_promote(tmp_path):
    """T6-3：預備位址尚未在清單 → 409 not_yet_onchain，promote 未被呼叫。"""
    e = _setup(tmp_path)
    e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    old = e["store"].get_agent_address(e["account_id"])
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "not_yet_onchain"
    assert e["keysvc"].promote_calls == []
    assert e["store"].get_agent_address(e["account_id"]) == old


def test_confirm_onchain_promotes_once_and_updates_db(tmp_path):
    """T6-3：預備位址在清單 → promote 恰一次、DB 更新、authorized True、days_left 179。"""
    e = _setup(tmp_path)
    staged = e["client"].post("/api/me/agent/renewal/payload",
                              json={"chain_id": 421614}).json()["agent_address"]
    _put_onchain(e, staged)                  # 到期＝now+180d−1h
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["known"] is True and body["authorized"] is True
    assert body["days_left"] == 179
    assert body["valid_until"] == _vu(approval_valid_until_ms(NOW_MS))
    assert body["renewable"] is False
    assert e["keysvc"].promote_calls == [e["account_id"]]
    assert e["store"].get_agent_address(e["account_id"]) == staged
    assert e["keysvc"].staged == {}


def test_confirm_staged_still_exists_never_200(tmp_path):
    """變異 d 的守門：預備檔仍存在（尚未轉正）時 confirm 不得回 200——
    即使舊代理仍在鏈上（authorized True），也要 409，前端才不會誤判續簽完成。"""
    e = _setup(tmp_path)
    e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 409          # 舊代理仍有效，但預備檔還在
    assert e["keysvc"].staged != {}


def test_confirm_without_agent_409_no_agent(tmp_path):
    e = _setup(tmp_path, onboarded=False)
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "no_agent"


def test_confirm_chain_unreadable_with_staged_is_409_not_200(tmp_path):
    e = _setup(tmp_path)
    e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    e["hl"].agents_error = RuntimeError("down")
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 409
    assert e["keysvc"].promote_calls == []


def test_confirm_keysvc_unreachable_is_502(tmp_path):
    e = _setup(tmp_path)
    e["keysvc"].staged_fail = OSError("socket gone")
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 502


# ----------------------------------------------------------------- 4. 自癒

def test_selfheal_db_stale_keysvc_new_onchain(tmp_path):
    """T6-4：DB 是舊位址、keysvc 正式檔是新位址且在清單 → DB 更新、promote 未被呼叫。"""
    e = _setup(tmp_path, activated=True)
    new = "0x" + "ab" * 20
    e["keysvc"].generated[e["account_id"]] = new       # 正式檔已是新位址
    _put_onchain(e, new)                               # 舊位址已被取代
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    assert r.json()["status"]["agent"]["authorized"] is True
    assert e["store"].get_agent_address(e["account_id"]) == new
    assert e["keysvc"].promote_calls == []


def test_selfheal_promote_errors_but_keysvc_address_is_new(tmp_path):
    """R3：promote 回錯誤、但實際已轉正（keysvc.address 已是新位址且在鏈上）→ DB 仍被更新。"""
    e = _setup(tmp_path, activated=True)
    staged = e["keysvc"].stage(e["account_id"])
    _put_onchain(e, staged)
    e["keysvc"].promote_swaps_then_raises = KeysvcError("keysvc 失敗: internal",
                                                        code="internal")
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    a = r.json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is True
    assert e["keysvc"].promote_calls == [e["account_id"]]
    assert e["store"].get_agent_address(e["account_id"]) == staged


def test_promote_fails_without_swap_keeps_db_and_does_not_crash(tmp_path):
    """promote 失敗且未轉正：不改 DB、不 500；預備位址在鏈上＝引擎（D8）用得上，
    顯示 authorized True（鏈上為準，D4），下一次請求再試轉正。"""
    e = _setup(tmp_path, activated=True)
    old = e["agent"]
    staged = e["keysvc"].stage(e["account_id"])
    _put_onchain(e, staged)
    e["keysvc"].promote_fail = OSError("socket gone")
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    assert r.json()["status"]["agent"]["authorized"] is True
    assert e["store"].get_agent_address(e["account_id"]) == old
    assert e["keysvc"].staged != {}


def test_no_promote_when_staged_not_onchain_dashboard(tmp_path):
    """轉正只能發生在預備位址已在鏈上之後（含 dashboard 路徑）。"""
    e = _setup(tmp_path, activated=True)
    e["keysvc"].stage(e["account_id"])
    e["hl"].agents[e["wallet_key"]] = []        # 舊的到期、預備的也還沒上鏈
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    a = r.json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is False
    assert a["valid_until"] is None and a["days_left"] is None
    assert a["renewable"] is True
    assert e["keysvc"].promote_calls == []


def test_keysvc_down_during_resolve_does_not_raise(tmp_path):
    e = _setup(tmp_path, activated=True)
    e["hl"].agents[e["wallet_key"]] = []
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = KeysvcError("keysvc 失敗: internal", code="internal")
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    a = r.json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is False


# ----------------------------------------------------------------- 5. dashboard

def test_dashboard_agent_block_five_keys(tmp_path):
    e = _setup(tmp_path, activated=True, days_left=100)
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    a = r.json()["status"]["agent"]
    assert set(a) == {"known", "authorized", "valid_until", "days_left", "renewable"}
    assert a["known"] is True and a["authorized"] is True
    assert a["days_left"] == 100 and a["renewable"] is False
    assert a["valid_until"] == _vu(NOW_MS + 100 * DAY_MS)


@pytest.mark.parametrize("days,renewable", [(30, True), (31, False), (0, True),
                                            (29, True), (200, False)])
def test_dashboard_renewable_threshold(tmp_path, days, renewable):
    """T6-5：days_left 30 → renewable True、31 → False。"""
    e = _setup(tmp_path, activated=True, days_left=days)
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["days_left"] == days
    assert a["renewable"] is renewable


def test_dashboard_days_left_floor_boundary(tmp_path):
    """差 1 ms 不滿 31 天 → days_left 30 → renewable True。"""
    e = _setup(tmp_path, activated=True, days_left=0)
    e["hl"].agent_valid_until_ms[e["agent"]] = NOW_MS + 31 * DAY_MS - 1
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["days_left"] == 30 and a["renewable"] is True


def test_dashboard_chain_read_failure_is_known_false_not_502(tmp_path):
    """T6-5 / D5：hl.agents 拋例外 → known False、HTTP 200、其餘區塊照常；
    不得顯示已到期（authorized 不是 False）、不可 renewable。"""
    e = _setup(tmp_path, activated=True)
    e["hl"].agents_error = RuntimeError("HL 429")
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    body = r.json()
    assert body["status"]["agent"] == {"known": False, "authorized": None,
                                       "valid_until": None, "days_left": None,
                                       "renewable": False}
    assert body["status"]["state"] == "following"
    assert "equity" in body and "positions" in body
    assert e["keysvc"].promote_calls == []


def test_dashboard_unreadable_chain_never_reaches_resolve_side_effects(tmp_path):
    """讀不到鏈上資料時不得動 DB／keysvc（沒有證據就不改）。"""
    e = _setup(tmp_path, activated=True)
    old = e["agent"]
    e["keysvc"].generated[e["account_id"]] = "0x" + "cd" * 20   # 與 DB 不一致
    e["hl"].agents_error = RuntimeError("down")
    e["client"].get("/api/me/dashboard")
    assert e["store"].get_agent_address(e["account_id"]) == old


def test_dashboard_agent_null_when_not_activated(tmp_path):
    e = _setup(tmp_path, activated=False)
    body = e["client"].get("/api/me/dashboard").json()
    assert body["status"]["state"] == "inactive"
    assert body["status"]["agent"] is None


def test_dashboard_agent_null_when_no_agent_in_db(tmp_path):
    e = _setup(tmp_path, activated=True, onboarded=False)
    body = e["client"].get("/api/me/dashboard").json()
    assert body["status"]["agent"] is None
    assert body["status"]["state"] == "following"


# ----------------------------------------------------------------- 6. 快取

def test_cache_second_dashboard_within_ttl_skips_chain(tmp_path):
    """T6-6：300 秒內第二次 dashboard 不再呼叫 hl.agents；過期後再查。"""
    e = _setup(tmp_path, activated=True)
    e["client"].get("/api/me/dashboard")
    assert e["hl"].agents_calls == 1
    e["clock"].t += 299
    e["client"].get("/api/me/dashboard")
    assert e["hl"].agents_calls == 1
    e["clock"].t += 2
    e["client"].get("/api/me/dashboard")
    assert e["hl"].agents_calls == 2


def test_cache_failure_is_not_cached(tmp_path):
    e = _setup(tmp_path, activated=True)
    e["hl"].agents_error = RuntimeError("down")
    assert e["client"].get("/api/me/dashboard").json()["status"]["agent"]["known"] is False
    e["hl"].agents_error = None
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is True


def test_cache_confirm_refreshes_immediately(tmp_path):
    """T6-6：confirm 之後立刻查到新值（略過並覆寫快取）。"""
    e = _setup(tmp_path, activated=True, days_left=5)
    before = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert before["days_left"] == 5 and before["renewable"] is True
    staged = e["client"].post("/api/me/agent/renewal/payload",
                              json={"chain_id": 421614}).json()["agent_address"]
    _put_onchain(e, staged)
    assert e["client"].post("/api/me/agent/renewal/confirm").status_code == 200
    calls = e["hl"].agents_calls
    after = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert e["hl"].agents_calls == calls          # 命中 confirm 覆寫的快取
    assert after["days_left"] == 179 and after["renewable"] is False


def test_cache_is_per_account(tmp_path):
    e = _setup(tmp_path, activated=True, days_left=10)
    e["client"].get("/api/me/dashboard")
    # 另一個帳號走自己的快取格（鍵＝account_id），不吃別人的值
    other = _client(e["client"].app)
    w2 = login(other)
    acct2 = derive_account_id(w2.address)
    e["store"].ensure_onboarding(acct2, w2.address)
    a2 = e["keysvc"].generate(acct2)
    e["store"].set_agent_address(acct2, a2)
    e["hl"].agents[w2.address.lower()] = [a2]
    e["hl"].agent_valid_until_ms[a2] = NOW_MS + 90 * DAY_MS
    # 該帳號未被 manifest 啟用 → dashboard.agent 為 None；改以 confirm 取值
    r = other.post("/api/me/agent/renewal/confirm")
    assert r.status_code == 200
    assert r.json()["days_left"] == 90


# ----------------------------------------------------------------- 7. 別人的帳號

def test_session_only_touches_own_account(tmp_path):
    """T6-7：端點沒有 account 參數——fake keysvc 只收到 session 自己的 account_id。"""
    a = _setup(tmp_path)
    app = a["client"].app
    other = _client(app)
    wb = login(other)
    acct_b = derive_account_id(wb.address)
    a["store"].ensure_onboarding(acct_b, wb.address)
    addr_b = a["keysvc"].generate(acct_b)
    a["store"].set_agent_address(acct_b, addr_b)
    a["hl"].agents[wb.address.lower()] = [addr_b]

    # A 嘗試用 body／query 夾帶 B 的 account → 被忽略（pydantic 忽略多餘欄位、端點不讀 query）
    r = a["client"].post(f"/api/me/agent/renewal/payload?account_id={acct_b}",
                         json={"chain_id": 421614, "account_id": acct_b})
    assert r.status_code == 200
    a["client"].post(f"/api/me/agent/renewal/confirm?account_id={acct_b}",
                     json={"account_id": acct_b})
    assert set(a["keysvc"].stage_calls) == {a["account_id"]}
    assert acct_b not in a["keysvc"].staged
    assert a["keysvc"].promote_calls == []
    assert a["store"].get_agent_address(acct_b) == addr_b


# ----------------------------------------------------------------- 8. 私鑰

def test_no_secret_in_responses_or_logs(tmp_path, caplog):
    """T6-8：任何回應與 caplog 不含 fake 私鑰字串。"""
    caplog.set_level(logging.DEBUG)
    e = _setup(tmp_path, activated=True)
    e["keysvc"].secret_keys[e["account_id"]] = "5ec2e7" * 10 + "abcd"
    texts = []
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    texts.append(r.text)
    staged = r.json()["agent_address"]
    texts.append(e["client"].post("/api/me/agent/renewal/confirm").text)
    _put_onchain(e, staged)
    e["keysvc"].promote_swaps_then_raises = KeysvcError("keysvc 失敗: internal",
                                                        code="internal")
    texts.append(e["client"].post("/api/me/agent/renewal/confirm").text)
    texts.append(e["client"].get("/api/me/dashboard").text)
    e["hl"].agents_error = RuntimeError("down")
    texts.append(e["client"].post("/api/me/agent/renewal/payload",
                                  json={"chain_id": 421614}).text)
    blob = "\n".join(texts) + "\n" + caplog.text
    for k, v in e["keysvc"].secret_keys.items():
        assert v not in blob, k


# ------------------------------------------------ 7B. 授權到期停跟時的畫面一致性
# plan 2026-12-24 Task 7B（R11）：熔斷原因取自心跳既有的 `risk.halt.reason`。

def _write_hb(env, *, tripped=True, reason="agent_expiry", halt="auto",
              risk="auto", age_s=5.0, cooldown_hours=None):
    """以引擎的同一個產生器寫心跳（時間軸跟 fake clock 走）。`halt`／`risk` 傳
    "auto" 用 reason 組出 `risk.halt`；傳其他值則原樣塞進心跳（壞形狀測試用）。"""
    from spark.filet.engine_health import (build_heartbeat, heartbeat_path_for,
                                           write_heartbeat)
    risk_halt = ({"tripped": True, "reason": reason,
                  "resumable": reason in ("drawdown", "total_drawdown", "cost_breach"),
                  "residual_exposure": False,
                  "tripped_at": "2026-12-24T02:00:00+00:00"}
                 if halt == "auto" else halt)
    prefs = ({"enabled": True, "cooldown_hours": cooldown_hours}
             if cooldown_hours is not None else None)
    payload = build_heartbeat(
        account_id=env["account_id"], now_s=NOW_S - age_s,
        killswitch_tripped=tripped, coverage=None, alerts_count=0,
        leader_address=_LEADER, leader_source="manifest", leader_kind="standard",
        allocated_capital="1000.00", capital_utilization="0.5000",
        use_full_equity=False, capital_source="customer_signed",
        capital_changed_at=None, risk_controls_enabled=True,
        risk_source="customer_signed", risk_changed_at=None,
        risk_prefs=prefs, risk_halt=risk_halt,
        cycle_result="no_action", cycle_detail=None)
    if risk != "auto":
        payload["risk"] = risk
    write_heartbeat(heartbeat_path_for(env["cfg"].exchange_dir, env["account_id"]),
                    payload)


def _status(env):
    r = env["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    return r.json()["status"]


def test_7b_a_expiry_lock_projects_halt_reason(tmp_path):
    e = _setup(tmp_path, activated=True)
    _write_hb(e, reason="agent_expiry")
    st = _status(e)
    assert st["state"] == "halted"
    assert st["halt_reason"] == "agent_expiry"


@pytest.mark.parametrize("reason", ["drawdown", "total_drawdown", "cost_breach",
                                    "leader_revoked", "owner_close", ""])
def test_7b_b_other_reasons_do_not_leak_halt_reason(tmp_path, reason):
    e = _setup(tmp_path, activated=True)
    _write_hb(e, reason=reason)
    st = _status(e)
    assert st["state"] == "halted"
    assert st["halt_reason"] is None


def test_7b_c_not_tripped_or_stale_or_malformed_never_raises(tmp_path):
    e = _setup(tmp_path, activated=True)
    # tripped False（即使 halt 區塊殘留 agent_expiry）
    _write_hb(e, tripped=False, reason="agent_expiry")
    assert _status(e)["halt_reason"] is None
    # 心跳過期
    _write_hb(e, reason="agent_expiry", age_s=3600.0)
    assert _status(e)["halt_reason"] is None
    # halt 為 None
    _write_hb(e, halt=None)
    assert _status(e)["halt_reason"] is None
    # halt 不是 dict
    _write_hb(e, halt="agent_expiry")
    assert _status(e)["halt_reason"] is None
    # risk 缺席
    from spark.filet.engine_health import heartbeat_path_for, write_heartbeat
    _write_hb(e, reason="agent_expiry")
    import json as _json
    path = heartbeat_path_for(e["cfg"].exchange_dir, e["account_id"])
    with open(path) as f:
        payload = _json.load(f)
    del payload["risk"]
    write_heartbeat(path, payload)
    st = _status(e)
    assert st["state"] == "halted" and st["halt_reason"] is None
    # 沒有心跳檔
    import os
    os.unlink(path)
    assert _status(e)["halt_reason"] is None


def test_7b_d_inactive_account_has_key_with_none(tmp_path):
    e = _setup(tmp_path, activated=False)
    st = _status(e)
    assert st["state"] == "inactive"
    assert "halt_reason" in st and st["halt_reason"] is None


def test_7b_e_risk_endpoint_agent_expiry_note_and_no_resume_at(tmp_path):
    e = _setup(tmp_path, activated=True)
    # 帶著冷靜期設定：其他 reason 會算出 resume_at，agent_expiry 不得有
    _write_hb(e, reason="agent_expiry", cooldown_hours="12")
    h = e["client"].get("/api/me/risk").json()["halted"]
    assert h["tripped"] is True and h["reason"] == "agent_expiry"
    assert "重新授權" in h["note"]
    assert "請聯絡我們" not in h["note"]
    assert "leader" not in h["note"]
    assert h["resume_at"] is None
    assert h["resumable"] is False


def test_7b_f_other_reasons_note_and_resume_at_unchanged(tmp_path):
    """釘住不變式：leader_revoked／drawdown 的 note 與 resume_at 與改動前相同。"""
    e = _setup(tmp_path, activated=True)
    _write_hb(e, reason="leader_revoked", cooldown_hours="12")
    h = e["client"].get("/api/me/risk").json()["halted"]
    assert h["note"] == ("你的跟單目前因 leader 被撤銷而停止交易。這不是風控熔斷，"
                         "**無法**由你自助恢復——請聯絡我們。")
    assert h["resume_at"] == "2026-12-24T14:00:00+00:00"

    _write_hb(e, reason="drawdown", cooldown_hours="12")
    h = e["client"].get("/api/me/risk").json()["halted"]
    assert h["note"] == ("你的跟單目前因風控熔斷而停止交易。冷靜期（12 小時）屆滿後會"
                         "自動恢復；要立即恢復請在本頁簽署一次「立即恢復跟單」。")
    assert h["resume_at"] == "2026-12-24T14:00:00+00:00"
    assert h["resumable"] is True


@pytest.mark.parametrize("data", [
    {"risk": "agent_expiry"}, {"risk": None}, {"risk": []},
    {"risk": {"halt": "agent_expiry"}}, {"risk": {"halt": None}},
    {"risk": {"halt": {}}}, {"risk": {"halt": {"reason": None}}},
    {"risk": {"halt": {"reason": ["agent_expiry"]}}}, {}, None])
def test_7b_c_halt_reason_helper_tolerates_malformed_heartbeat(data):
    """risk／halt 形狀壞掉（缺鍵、不是 dict）一律當 None、不得 raise。
    直接測投影函式：同一份壞 `risk` 在 `_dashboard_guards` 另有既有的失敗路徑，
    走整個 endpoint 會被那條路徑遮住。"""
    from spark.filet.engine_health import HeartbeatRead
    from spark.publicapi.app import _dashboard_halt_reason
    hb = HeartbeatRead("ok", at="x", age_s=1.0, data=data)
    assert _dashboard_halt_reason(hb, True) is None


def test_7b_c_halt_reason_helper_positive_and_gates():
    from spark.filet.engine_health import HeartbeatRead
    from spark.publicapi.app import _dashboard_halt_reason
    data = {"risk": {"halt": {"reason": "agent_expiry"}}}
    assert _dashboard_halt_reason(HeartbeatRead("ok", data=data), True) == "agent_expiry"
    assert _dashboard_halt_reason(HeartbeatRead("ok", data=data), False) is None
    assert _dashboard_halt_reason(HeartbeatRead("ok", data=data), None) is None
    assert _dashboard_halt_reason(HeartbeatRead("stale"), True) is None


# ------------------------------------------ 10-fix1 F1（R13）：金鑰服務讀不到 ≠ 已到期

def _renewed_but_unpromoted(tmp_path):
    """DB 位址 X 已不在鏈上；預備位址 Y 已在鏈上（客戶剛簽完、尚未轉正）。"""
    e = _setup(tmp_path, activated=True, days_left=5)
    y = e["client"].post("/api/me/agent/renewal/payload",
                         json={"chain_id": 421614}).json()["agent_address"].lower()
    _put_onchain(e, y)                    # 同名取代 X：鏈上只剩 Y
    e["clock"].t += 301                   # 讓 payload 順手寫入的快取失效
    e["y"] = y
    return e


def test_f1_a_keysvc_down_is_unknown_not_expired_and_not_cached(tmp_path):
    e = _renewed_but_unpromoted(tmp_path)
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a == {"known": False, "authorized": None, "valid_until": None,
                 "days_left": None, "renewable": False}
    assert e["keysvc"].promote_calls == []
    # 金鑰服務恢復、時鐘只前進 120 秒（仍在 300 秒 TTL 內）：unknown 不得被快取
    e["keysvc"].address_fail = None
    e["keysvc"].staged_fail = None
    e["clock"].t += 120
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is True
    assert a["days_left"] == 179
    assert e["keysvc"].promote_calls == [e["account_id"]]
    assert e["store"].get_agent_address(e["account_id"]) == e["y"]


def test_f1_b_only_staged_read_fails_with_nonempty_chain_is_unknown(tmp_path):
    """address 正常（等於 DB 位址、但已不在鏈上）、只有 staged_address 失敗：鏈上那把可能
    就是預備金鑰，看不到 → unknown。"""
    e = _renewed_but_unpromoted(tmp_path)
    assert e["keysvc"].address(e["account_id"]) == e["agent"]
    e["keysvc"].staged_fail = KeysvcError("keysvc 失敗: internal", code="internal")
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is False and a["authorized"] is None
    assert a["renewable"] is False


def test_f1_b2_only_address_read_fails_with_nonempty_chain_is_unknown(tmp_path):
    """正式檔位址讀不到、預備檔不存在（例如剛轉正完）：鏈上那把可能就是新的正式檔 → unknown。"""
    e = _renewed_but_unpromoted(tmp_path)
    e["keysvc"].staged.clear()
    e["keysvc"].address_fail = OSError("socket gone")
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is False and a["authorized"] is None


def test_f1_c_keysvc_down_but_chain_empty_is_still_expired(tmp_path):
    """鏈上清單為空＝確定沒有授權（E10），與金鑰服務是否讀得到無關。"""
    e = _setup(tmp_path, activated=True)
    e["hl"].agents[e["wallet_key"]] = []
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is False
    assert a["renewable"] is True


def test_f1_d_keysvc_ok_and_only_strangers_agent_on_chain_is_expired(tmp_path):
    """金鑰服務都讀得到、鏈上只有別人的代理 → 確定未授權（不退化成 unknown）。"""
    e = _setup(tmp_path, activated=True)
    stranger = "0x" + "5a" * 20
    e["hl"].agents[e["wallet_key"]] = [stranger]
    e["hl"].agent_valid_until_ms[stranger] = NOW_MS + 90 * DAY_MS
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is False
    assert a["valid_until"] is None and a["renewable"] is True


def test_f1_e_payload_in_unknown_situation_is_502_and_never_stages(tmp_path):
    e = _renewed_but_unpromoted(tmp_path)
    before = list(e["keysvc"].stage_calls)
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    r = e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    assert r.status_code == 502
    assert r.json()["detail"] == "金鑰服務暫時不可用"
    assert e["keysvc"].stage_calls == before        # 沒有新的 stage 呼叫
    assert e["keysvc"].promote_calls == []


def test_f1_payload_unknown_result_is_not_cached(tmp_path):
    """payload 路徑也不快取 unknown：之後 dashboard 立刻查得到確定值。"""
    e = _renewed_but_unpromoted(tmp_path)
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    assert e["client"].post("/api/me/agent/renewal/payload",
                            json={"chain_id": 421614}).status_code == 502
    e["keysvc"].address_fail = None
    e["keysvc"].staged_fail = None
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is True


# ------------------------------------------ 10-fix1 F3（W2）：到期時刻取自我方那把

@pytest.mark.parametrize("stranger_first", [True, False])
def test_f3_api_days_left_comes_from_our_agent_not_a_strangers(tmp_path, stranger_first):
    """客戶另有別的具名代理（排第一、600 秒後到期）：days_left 必須取自我方那把。"""
    e = _setup(tmp_path, activated=True, days_left=100)
    stranger = "0x" + "5a" * 20
    e["hl"].agent_valid_until_ms[stranger] = NOW_MS + 600 * 1000
    ours = e["agent"]
    e["hl"].agents[e["wallet_key"]] = ([stranger, ours] if stranger_first
                                       else [ours, stranger])
    a = e["client"].get("/api/me/dashboard").json()["status"]["agent"]
    assert a["authorized"] is True
    assert a["days_left"] == 100
    assert a["valid_until"] == _vu(NOW_MS + 100 * DAY_MS)
    assert a["renewable"] is False


# ------------------------------------------ 10-fix2 G1（R17）：續簽進行中不得留著舊快取
# 注意：這一組**不得**用把時鐘推過 300 秒的方式繞開快取（那正是第一輪新測試漏掉
# W-A 的原因）。

def _before_renewal(tmp_path, *, expired: bool):
    e = _setup(tmp_path, activated=True, days_left=5)
    if expired:
        e["hl"].agents[e["wallet_key"]] = []          # E10：到期後清單為空
    return e


def _dash_agent(e):
    return e["client"].get("/api/me/dashboard").json()["status"]["agent"]


@pytest.mark.parametrize("expired", [True, False], ids=["expired", "five_days_left"])
@pytest.mark.parametrize("dashboard_between", [False, True],
                         ids=["payload_then_confirm", "dashboard_read_in_between"])
def test_g1_a_b_confirm_unknown_leaves_no_pre_renewal_cache(tmp_path, expired,
                                                            dashboard_between):
    """(a)(b)：客戶簽完、confirm 那一刻金鑰服務讀不到（502）；恢復後 +5 秒的 dashboard
    必須看到新狀態（authorized True、days_left 179），不是續簽前的「已到期／剩 4 天」。"""
    e = _before_renewal(tmp_path, expired=expired)
    c = e["client"]
    y = c.post("/api/me/agent/renewal/payload",
               json={"chain_id": 421614}).json()["agent_address"].lower()
    if dashboard_between:
        # 客戶簽名期間別的讀取（例如重新整理）把續簽前狀態寫進快取
        e["clock"].t += 10
        before = _dash_agent(e)
        assert before["known"] is True
        assert before["authorized"] is (not expired)
    _put_onchain(e, y)                        # 簽完、Y 上鏈取代 X
    e["clock"].t += 20
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    r = c.post("/api/me/agent/renewal/confirm")
    assert r.status_code == 502
    e["keysvc"].address_fail = None           # 5 秒後恢復
    e["keysvc"].staged_fail = None
    e["clock"].t += 5
    a = _dash_agent(e)
    assert a["known"] is True and a["authorized"] is True
    assert a["days_left"] == 179
    assert a["renewable"] is False
    assert e["keysvc"].promote_calls == [e["account_id"]]


def test_g1_a_hl_read_failure_at_confirm_also_clears_cache(tmp_path):
    """confirm 那一刻是 HL info 讀不到（不是金鑰服務）：同樣不得留著舊快取。"""
    e = _before_renewal(tmp_path, expired=True)
    c = e["client"]
    y = c.post("/api/me/agent/renewal/payload",
               json={"chain_id": 421614}).json()["agent_address"].lower()
    e["clock"].t += 10
    assert _dash_agent(e)["authorized"] is False        # 快取寫入續簽前狀態
    _put_onchain(e, y)
    e["hl"].agents_error = RuntimeError("HL 429")
    assert c.post("/api/me/agent/renewal/confirm").status_code == 409  # 預備檔仍在
    e["hl"].agents_error = None
    e["clock"].t += 5
    a = _dash_agent(e)
    assert a["known"] is True and a["authorized"] is True and a["days_left"] == 179


def test_g1_c_confirm_409_not_yet_onchain_leaves_no_cache(tmp_path):
    """(c)：payload 之後、confirm 之前新位址還沒上鏈 → confirm 409；新位址上鏈、+5 秒 →
    dashboard（非 fresh）authorized True（由 dashboard 路徑轉正）。"""
    e = _before_renewal(tmp_path, expired=False)
    c = e["client"]
    y = c.post("/api/me/agent/renewal/payload",
               json={"chain_id": 421614}).json()["agent_address"].lower()
    e["clock"].t += 3
    r = c.post("/api/me/agent/renewal/confirm")
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "not_yet_onchain"
    assert e["keysvc"].promote_calls == []
    _put_onchain(e, y)
    e["clock"].t += 5
    a = _dash_agent(e)
    assert a["known"] is True and a["authorized"] is True
    assert a["days_left"] == 179
    assert e["keysvc"].promote_calls == [e["account_id"]]     # dashboard 路徑轉正
    assert e["store"].get_agent_address(e["account_id"]) == y


def test_g1_confirm_keysvc_staged_read_failure_502_leaves_no_cache(tmp_path):
    """confirm 在 `_agent_authz` 之後讀 staged_address 失敗（502）：fresh 呼叫剛寫進的
    （續簽前）狀態也要刪。"""
    e = _before_renewal(tmp_path, expired=False)
    c = e["client"]
    y = c.post("/api/me/agent/renewal/payload",
               json={"chain_id": 421614}).json()["agent_address"].lower()
    # Y 尚未上鏈、舊代理 X 仍在鏈上：confirm 的 fresh 解析得到「X 有效、剩 5 天」並寫快取，
    # 隨後 confirm 自己讀 staged_address 失敗 → 502。
    e["keysvc"].staged_fail = OSError("socket gone")
    assert c.post("/api/me/agent/renewal/confirm").status_code == 502
    e["keysvc"].staged_fail = None
    _put_onchain(e, y)
    e["clock"].t += 5
    a = _dash_agent(e)
    assert a["authorized"] is True and a["days_left"] == 179


def test_g1_d_payload_never_writes_cache(tmp_path):
    """(d)：payload 不寫快取——payload 之後直接改鏈上清單、+5 秒 dashboard 反映新清單。"""
    e = _before_renewal(tmp_path, expired=False)
    c = e["client"]
    y = c.post("/api/me/agent/renewal/payload",
               json={"chain_id": 421614}).json()["agent_address"].lower()
    calls = e["hl"].agents_calls
    _put_onchain(e, y)
    e["clock"].t += 5
    a = _dash_agent(e)
    assert e["hl"].agents_calls == calls + 1        # 沒有命中 payload 留下的快取
    assert a["authorized"] is True and a["days_left"] == 179


def test_g1_payload_drops_existing_cache(tmp_path):
    """payload 一律刪掉既有快取（不只是不寫）。"""
    e = _before_renewal(tmp_path, expired=False)
    assert _dash_agent(e)["days_left"] == 5            # 寫入快取
    e["client"].post("/api/me/agent/renewal/payload", json={"chain_id": 421614})
    calls = e["hl"].agents_calls
    _dash_agent(e)
    assert e["hl"].agents_calls == calls + 1


def test_g1_payload_unknown_502_also_drops_existing_cache(tmp_path):
    """payload 在「金鑰服務讀不到、看不清現況」而回 502 的那條路也要刪掉既有快取。
    情境：客戶按過續簽（預備金鑰 Y 已備）→ 儀表板把「舊金鑰剩 5 天」寫進快取 → 客戶在錢包
    簽完（Y 上鏈取代舊金鑰）但沒走到 confirm → 300 秒內再按一次續簽、此時金鑰服務讀不到。
    快取描述的是續簽前的狀態，不能留著。"""
    e = _before_renewal(tmp_path, expired=False)
    y = e["client"].post("/api/me/agent/renewal/payload",
                         json={"chain_id": 421614}).json()["agent_address"].lower()
    assert _dash_agent(e)["days_left"] == 5            # 寫入快取（續簽前狀態）
    _put_onchain(e, y)                                 # 同名取代：鏈上只剩 Y
    e["keysvc"].address_fail = OSError("socket gone")
    e["keysvc"].staged_fail = OSError("socket gone")
    assert e["client"].post("/api/me/agent/renewal/payload",
                            json={"chain_id": 421614}).status_code == 502
    e["keysvc"].address_fail = None
    e["keysvc"].staged_fail = None
    calls = e["hl"].agents_calls
    a = _dash_agent(e)
    assert e["hl"].agents_calls == calls + 1           # 重查，不吃舊快取
    assert a["authorized"] is True and a["days_left"] != 5


def test_g1_unknown_result_drops_existing_cache(tmp_path):
    """`_agent_authz`：結果不是 known → 刪掉既有快取項目（不只是不寫）。fresh 路徑
    （confirm）讀不到時，之後 TTL 內的 dashboard 必須重查而不是吃舊值。"""
    e = _before_renewal(tmp_path, expired=False)
    assert _dash_agent(e)["days_left"] == 5            # 快取＝續簽前狀態
    e["hl"].agents_error = RuntimeError("HL 429")
    e["client"].post("/api/me/agent/renewal/confirm")  # fresh、讀不到
    e["hl"].agents_error = None
    calls = e["hl"].agents_calls
    _dash_agent(e)
    assert e["hl"].agents_calls == calls + 1


def test_g1_e_no_renewal_action_cache_still_works(tmp_path):
    """(e)：沒有續簽動作時，300 秒內第二次 dashboard 仍不再呼叫 hl.agents。"""
    e = _setup(tmp_path, activated=True)
    _dash_agent(e)
    n = e["hl"].agents_calls
    e["clock"].t += 100
    _dash_agent(e)
    assert e["hl"].agents_calls == n


# ------------------------------------------ 10-fix2 G7（S-4）

def test_g7_promote_fails_then_keysvc_address_fails_keeps_db_address(tmp_path):
    """promote 失敗、隨後 `keysvc.address` 也失敗：DB 的 agent_address 不變（不得被寫成
    None）、回 authorized True。"""
    e = _setup(tmp_path, activated=True)
    old = e["agent"]
    staged = e["keysvc"].stage(e["account_id"])
    _put_onchain(e, staged)
    e["keysvc"].promote_fail = OSError("socket gone")
    real_address = e["keysvc"].address

    def address(account_id):
        # 第一次（resolve 步驟 2）正常（＝舊位址）；promote 失敗後的重讀失敗
        if e["keysvc"].promote_calls:
            raise OSError("socket gone")
        return real_address(account_id)

    e["keysvc"].address = address
    r = e["client"].get("/api/me/dashboard")
    assert r.status_code == 200
    a = r.json()["status"]["agent"]
    assert a["known"] is True and a["authorized"] is True
    assert e["keysvc"].promote_calls == [e["account_id"]]
    assert e["store"].get_agent_address(e["account_id"]) == old


def test_g1_resolve_unknown_drops_cache_even_when_confirm_returns_200(tmp_path):
    """`_resolve_agent` 回 unknown（金鑰服務正式檔位址讀不到、鏈上是別的位址）、預備檔
    不存在 → confirm 回 200 `known False`：這條路徑沒有 409／502 的刪除，只靠
    `_agent_authz` 自己刪舊快取。"""
    e = _before_renewal(tmp_path, expired=False)
    assert _dash_agent(e)["days_left"] == 5            # 快取＝續簽前狀態
    y = "0x" + "ab" * 20
    e["keysvc"].generated[e["account_id"]] = y         # 已轉正、DB 還是舊位址
    _put_onchain(e, y)
    e["keysvc"].address_fail = OSError("socket gone")
    r = e["client"].post("/api/me/agent/renewal/confirm")
    assert r.status_code == 200 and r.json()["known"] is False
    e["keysvc"].address_fail = None
    e["clock"].t += 5
    a = _dash_agent(e)
    assert a["known"] is True and a["authorized"] is True and a["days_left"] == 179
