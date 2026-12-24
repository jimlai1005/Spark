"""tests/integration/test_agent_rotation_testnet.py
代理金鑰輪替的測試網端到端（plan 2026-12-24 Task 8）。

離線單元測試用的是假交易所；這一條是唯一在 Hyperliquid **測試網**上真的走完
「正式金鑰授權 → 掛單 → 生成預備金鑰 → 客戶簽新金鑰 → 引擎監看元件發現並換簽章者 →
用新簽章者撤單 → 轉正」的證據，用來證明 plan 的 E4／E5／E8 與 D7／D8 在真實交易所成立。

只用 harness 的測試網常數；私鑰只活在 LocalAccount／keystore 檔內，不進任何輸出。
同一個測試只做**一次**代理替換（X→Y）：緊接著第二次替換會被拒
`User has pending agent removal`（E7）。
"""
from __future__ import annotations

import json
import time
from decimal import Decimal

import httpx
import pytest
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info

from spark.agent_authz import (
    agent_name_with_expiry,
    approval_valid_until_ms,
    days_left,
    find_agent,
)
from spark.copytrade.agent_watch import AgentWatch
from spark.copytrade.notifier import RecordingNotifier
from spark.exchange.hyperliquid import HyperliquidAdapter
from spark.keystore.envfile import EnvFileKeyStore
from spark.publicapi.approvals import build_approve_agent
from spark.publicapi.config import derive_account_id

from tests.integration.harness import (
    TESTNET_URL,
    Wallet,
    faucet_wallet,
    fund,
    new_wallet,
    sweep,
    wait_until,
)

pytestmark = pytest.mark.integration

_COIN = "BTC"
_AGENT_NAME = "filet"
_WALLET_CHAIN_ID = 421614  # Arbitrum Sepolia；與 probe 同值，Testnet 簽章的 signatureChainId


def _approve(owner: Wallet, agent_address: str, name: str) -> httpx.Response:
    """owner 主鑰簽 approveAgent 並直送測試網 /exchange（前端「直送 HL」的 Python 鏡像）。
    不經 harness.submit_user_signed，因為步驟 3 需要讀到被拒的錯誤字串。"""
    td, action = build_approve_agent(agent_address=agent_address, agent_name=name,
                                     wallet_chain_id=_WALLET_CHAIN_ID, is_mainnet=False)
    return httpx.post(f"{TESTNET_URL}/exchange", timeout=15.0,
                      json={"action": action, "nonce": action["nonce"],
                            "signature": owner.sign_typed(td)})


def _name_with_expiry() -> str:
    now_ms = int(time.time() * 1000)
    return agent_name_with_expiry(_AGENT_NAME, approval_valid_until_ms(now_ms))


def _open_oids(info: Info, address: str) -> list[int]:
    return [o["oid"] for o in info.open_orders(address) if o["coin"] == _COIN]


def test_agent_rotation_end_to_end(tmp_path):
    faucet = faucet_wallet()  # 缺水龍頭 → pytest.skip（見 harness）
    info = Info(TESTNET_URL, skip_ws=True)
    w = new_wallet()
    account_id = derive_account_id(w.address)
    ks = EnvFileKeyStore(tmp_path / "keys")
    notifier = RecordingNotifier()

    try:
        # ── 步驟 1：W 入金；生成正式金鑰 X、簽署授權；鏈上可查，效期約 180 天 ──────────
        try:
            fund(faucet, w.address, Decimal("12"))
        except TimeoutError:
            # 新錢包的 1 USDC 開戶費使 12 只到帳 11，harness 的 ≥0.99×12 檢查必逾時（已知）。
            # 不改 harness；改以實際餘額確認資金真的到了。
            value = Decimal(str(info.user_state(w.address)["marginSummary"]["accountValue"]))
            assert value > 5, f"入金後餘額仍不足（accountValue={value}）"

        x = Account.create()
        ks.import_agent_key(account_id, x.key.hex())
        x_signer = ks.get_agent_signer(account_id)
        assert x_signer.address == x.address

        resp = _approve(w, x.address, _name_with_expiry())
        assert resp.json().get("status") == "ok", resp.text[:200]

        sdk_ex = Exchange(x_signer, TESTNET_URL, account_address=w.address)
        adapter = HyperliquidAdapter("testnet", info=info, exchange=sdk_ex)

        assert wait_until(
            lambda: find_agent(adapter.query_agents(w.address), x.address) is not None,
            timeout=30), "X 的授權未在 30 秒內出現在 extraAgents"
        approval = find_agent(adapter.query_agents(w.address), x.address)
        assert approval is not None and approval.valid_until_ms is not None
        assert approval.name == _AGENT_NAME, "鏈上登記名應只留名字、不含 valid_until 後綴"
        left = days_left(approval.valid_until_ms, int(time.time() * 1000))
        assert left in (179, 180), f"效期應約 180 天，實得 {left}"

        # ── 步驟 2：X 掛一張遠離市價的 BTC 限價單（名目約 12 USDC）→ resting ───────────
        px = round(float(info.all_mids()[_COIN]) * 0.8 / 100) * 100
        sz = round(12 / px + 0.00001, 5)
        placed = sdk_ex.order(_COIN, True, sz, px, {"limit": {"tif": "Gtc"}})
        assert placed.get("status") == "ok", json.dumps(placed)[:200]
        status0 = placed["response"]["data"]["statuses"][0]
        assert isinstance(status0, dict) and "resting" in status0, json.dumps(placed)[:200]
        oid = status0["resting"]["oid"]
        assert wait_until(lambda: oid in _open_oids(info, w.address), timeout=30), \
            "掛單未出現在 open orders"

        # ── 步驟 3：授權仍有效時，同一把 X 再簽一次 → 被拒（E4）────────────────────────
        time.sleep(1.5)
        again = _approve(w, x.address, _name_with_expiry())
        assert "Extra agent already used" in again.text, again.text[:200]

        # ── 步驟 4：keystore 生成預備金鑰 Y；客戶簽 Y（同名）→ ok；X 立刻失效（E5）────
        y = Account.create()
        ks.stage_agent_key(account_id, y.key.hex())
        y_staged = ks.get_staged_agent_signer(account_id)
        assert y_staged is not None and y_staged.address == y.address
        time.sleep(1.5)
        replaced = _approve(w, y.address, _name_with_expiry())
        assert replaced.json().get("status") == "ok", replaced.text[:200]
        assert wait_until(
            lambda: find_agent(adapter.query_agents(w.address), y.address) is not None,
            timeout=30), "Y 的授權未在 30 秒內出現在 extraAgents"
        assert find_agent(adapter.query_agents(w.address), x.address) is None, \
            "同名取代後 X 應已不在 extraAgents"

        # ── 步驟 5：AgentWatch 發現使用中的 X 已失效、預備檔 Y 有授權 → 換簽章者 ────────
        watch = AgentWatch(
            user_address=w.address,
            in_use_address=x.address,
            query_agents=lambda: adapter.query_agents(w.address),
            load_active=lambda: ks.get_agent_signer(account_id),
            load_staged=lambda: ks.get_staged_agent_signer(account_id),
            key_signature=lambda: ks.key_files_signature(account_id),
            staged_mtime_s=lambda: ks.staged_mtime_s(account_id),
            rebind=adapter.rebind_agent_signer,
            notifier=notifier,
            state_path=tmp_path / "agent_alerts.json",
        )
        view = watch.tick(force=True)
        assert view.switch_to == "staged_file", view
        assert view.status == "authorized"
        assert view.address == y.address.lower()
        assert sdk_ex.wallet.address == y.address, "內層 SDK Exchange 的簽章者沒有換成 Y"

        # ── 步驟 6：用換過簽章者的同一個物件撤掉步驟 2 的掛單（E8：掛單屬於帳戶）──────
        assert adapter.cancel_order(None, _COIN, oid) is True, "換簽章者後撤單未被交易所接受"
        assert wait_until(lambda: oid not in _open_oids(info, w.address), timeout=30), \
            "撤單回報成功但掛單仍在簿上"

        # ── 步驟 7：轉正 → 再 tick：使用中已是 Y、授權有效、不需再換 ───────────────────
        ks.promote_staged(account_id, time.time())
        assert ks.get_staged_agent_signer(account_id) is None
        assert ks.get_agent_signer(account_id).address == y.address
        view2 = watch.tick(force=True)
        assert view2.status == "authorized", view2
        assert view2.switch_to is None, view2
        assert view2.address == y.address.lower()
    finally:
        # ── 步驟 8：收尾，把餘額掃回水龍頭（best-effort） ──────────────
        time.sleep(2)
        sweep(w, faucet)
