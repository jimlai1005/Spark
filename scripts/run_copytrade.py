"""跟單引擎 CLI 入口。

用法:
  SPARK_USER_ADDR=0x.. SPARK_BUILDER_ADDR=0x.. [SPARK_NETWORK=testnet] \\
  [SPARK_ACCOUNT_ID=..（live 模式必填）] [COPY_*..] \\
  uv run python -m scripts.run_copytrade [--once] [--dry-run] [--shadow] [--status]

旗標:
  --once     跑一輪同步、印 CycleReport 後退出
  --dry-run  強制 live=False（即使 COPY_LIVE_TRADING=true）
  --shadow   dry-run + VirtualBook + 每輪 ActionRecords 以 JSONL 追加到
             var/copytrade/shadow/YYYYMMDD.jsonl（Decimal 已存 str）
  --status   只讀報狀態（equity/回撤/部位/掛單/killswitch）後退出，零寫入

狀態根隔離:
  FILET_STATE_DIR  kill switch ARM 檔／alerts.log／shadow JSONL 的狀態根目錄。
                    缺省＝repo 根（保留 M1 單實例行為不變）。多 follower 共用
                    同一份 repo 時務必各自指定不同路徑——否則 follower A 觸發
                    的 kill switch ARM 檔會被 follower B 讀到而連坐停單。

leader 解析（per-follower ＋ 白名單二次驗證）:
  FILET_FOLLOWERS     follower manifest 路徑（預設＝repo 根下的
                      var/filet/followers.json，**絕對路徑**，不隨 CWD 漂移）。
  FILET_LEADERS_PATH  策劃 leader 白名單路徑。⭐ **必填、無預設、必須絕對路徑**
                      （2026-07-20；漏設即拒絕啟動，見 leader_resolve.require_leaders_path）
                      ——白名單同時餵 API、本引擎、activate CLI 與兩個快照 timer，
                      任一邊退回自己的預設值就會出現「兩份白名單」而沒有任何錯誤訊息。
  絕對路徑是硬性的：管理端 CLI 與引擎的 CWD 不同，相對路徑會讓兩邊驗不同檔，
  下架在一邊生效、引擎那邊仍放行（fail-open）。部署另見 deploy/RUNBOOK.md §5.5。
  本進程跟誰＝manifest 內自己那筆的 leader_address，缺值才回退 env
  COPY_LEADER_ADDRESS（**未移除，既有部署照舊可用**）。兩條路徑都要過白名單
  （例外只有「白名單檔不存在」時的 env 回退）。啟動時解析失敗即拒絕啟動；
  執行中每 cycle 重新解析：transient 失敗沿用上一個已驗證 leader ＋ critical；
  **撤銷**（enabled=false／條目被移除）則受控收尾（平倉＋鎖死 kill switch）。
  威脅模型與逐條規則見 spark/filet/leader_resolve.py 檔頭。

客戶簽章的換 leader（疊在上面那層解析之上）:
  FILET_PENDING_PATH  filet-api 的 pending.json 路徑；變更記錄檔＝它的同目錄
                      leader_changes.json（**與 API 共用同一個 env**，不另開旋鈕：
                      兩個 env 就有兩個能被半邊誤設的地方，設錯的症狀是「客戶按了
                      換 leader 卻永遠不生效」而兩邊 log 都正常）。未設則用
                      repo 根下的 var/filet/leader_changes.json。
  引擎每輪自己重新驗章（user_address 取自 manifest，不取自記錄），通過後再過一次
  白名單（is_still_permitted）才套用，並把已兌現的 nonce 記在自己的帳本
  <FILET_STATE_DIR>/var/filet/leader_change_ledger.json（原子寫）——API 的 nonce 存
  在它自己的 SQLite，引擎讀不到，沒有這份帳本同一筆記錄會每輪重複套用。
  **撤銷優先**：同一輪既有撤銷又有合法變更時，先收尾、不套用變更。
  威脅模型見 spark/filet/leader_change_apply.py 檔頭。

客戶簽章的風控設定與自助解除熔斷（2026-07-30）:
  記錄檔＝交換目錄下的 risk_settings.json（持續意圖）與 risk_unlock.json（一次性
  動作），與換 leader／資金設定共用同一個 FILET_EXCHANGE_DIR（漏設即拒絕啟動）。
  引擎每輪自己重新驗章（user_address 取自 manifest），通過後**再驗一次數值邊界**
  （risk_prefs 的合法區間），超界一律拒絕、絕不夾取。冪等靠**單調 issued_at 護欄**
  （<FILET_STATE_DIR>/var/copytrade/risk_applied.json，引擎自己的狀態根）：較舊的
  記錄被放回去＝回滾攻擊，拒絕並 critical。
  ⚠️ 本管線失效的安全方向是**沿用現狀**（不像資金設定會讓本輪零交易動作）——
  現狀是上一份客戶簽過的門檻或部署當下依客戶偏好寫入的 env 值，兩者都仍在執法。
  解鎖請求強制 600 秒時效，且必須晚於 ARM 檔的 tripped_at；leader 撤銷造成的鎖定
  不得由客戶自助解除。威脅模型見 spark/filet/risk_settings_apply.py 檔頭。

owner kill switch（暫停／平倉並撤銷，2026-08-28 Task 15）:
  暫停旗標＝交換目錄下 <user_address>/pause.json（**不**與換 leader 等三份記錄
  同一種佈局——它不是需要驗章的意圖記錄，是登入 session 直接寫入的布林狀態，見
  spark/filet/pause_flag.py）。引擎每輪讀取，讀不到旗標本身不算異常（未暫停過），
  但**讀取失敗**（IO/格式錯）fail-safe 視為暫停。暫停不 trip、不寫 ARM 檔，只把
  no_new_exposure 疊上（跳過新開倉/加倉，放行減倉/平倉）。
  平倉並撤銷＝交換目錄下 owner_close.json（一次性簽章請求，強制 600 秒時效，形狀
  同 risk_unlock 但方向相反——見 spark/filet/close_all.py 檔頭）。引擎每輪自己
  重新驗章，通過即重用既有 make_revocation_wind_down（reason=owner_close）觸發
  受控收尾（撤單→reduce-only 全平→halt，killswitch.trip）。冪等靠 is_tripped，
  不需要獨立的一次性消耗檔。owner_close 不進任何 rearm 清單，恢復僅能人工處理
  （見 deploy/RUNBOOK.md）。

keystore 選擇:
  FILET_KEYSTORE   缺省／keychain → MacKeychainBackend（Mac 開發）；
                    envfile → EnvFileKeyStore(FILET_KEYS_DIR，預設 /etc/filet/keys，VPS 用)。

安全設計:
  - live 條件 = COPY_LIVE_TRADING=true 且未加 --dry-run/--shadow/--status；啟動前
    印大字警告並再驗 env 確實存在（紅線 5：live 是人工決策）。
  - dry/shadow/status 完全不碰 Keychain（不取 signer、不需 SPARK_ACCOUNT_ID），
    adapter 以 exchange=None 建構——結構性保證零寫入。
  - import 階段不觸網：hyperliquid/keystore 皆延後到 main() 內 import。
  - 通知：COPY_TG_BOT_TOKEN 存在 → TelegramNotifier.from_env()，否則 NullNotifier；
    account_id 有值時再包一層 TaggedNotifier（多 follower 共頻道可歸屬告警）。
"""
import argparse
import json
import logging
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable

from spark.config import Settings
from spark.copytrade.agent_watch import (EXPIRY_FLATTEN_LEAD_S, AgentView, AgentWatch,
                                         in_flatten_window, is_agent_rejection)
from spark.copytrade.config import CopySettings
from spark.copytrade.equity import perp_equity_view, sample_coverage, update_lifetime_peak
from spark.copytrade.executor import ActionExecutor, ActionRecord, VirtualBook
from spark.copytrade.killswitch import (ALERTS_LOG_RELPATH, REASON_AGENT_EXPIRY,
                                        REASON_LEADER_REVOKED, REASON_OWNER_CLOSE,
                                        DrawdownStatus, agent_expiry_lock,
                                        announce_owner_close_history,
                                        check_drawdown, count_alerts,
                                        EXPIRY_FLAT_CONFIRM_MIN_GAP_S,
                                        EXPIRY_FLAT_CONFIRM_READS,
                                        expiry_flat_pending_tripped_at, halt_status,
                                        is_tripped, mark_expiry_lock_flat,
                                        rearm_after_agent_renewal, trip)
from spark.copytrade.loop import main_loop, run_cycle, tripped_report
from spark.copytrade.notifier import NullNotifier, Notifier, TelegramNotifier
from spark.copytrade.orders import ReconcileState
from spark.copytrade.vault_policy import apply_vault_policy
from spark.exchange.base import BuilderCode
from spark.filet.capital_settings_apply import (
    LEDGER_RELPATH as CAPITAL_LEDGER_RELPATH,
)
from spark.filet.close_all_apply import (CloseAllApplier, resolve_close_all_path,
                                         resolve_close_all_result_path)
from spark.filet.pause_flag import read_pause_flag_for_engine
from spark.filet.capital_settings import canonical_capital_values
from spark.filet.capital_settings_apply import (
    CapitalSettingsApplier,
    CapitalSettingsUnavailable,
    resolve_capital_settings_path,
)
from spark.filet.engine_health import (
    build_heartbeat,
    heartbeat_path_for,
    publish_heartbeat,
)
from spark.filet.leader_change_apply import (
    LEDGER_RELPATH,
    LeaderChangeApplier,
    require_exchange_dir,
    resolve_changes_path,
    resolve_user_leaders_path,
)
from spark.filet.leader_resolve import (
    DEFAULT_MANIFEST_PATH,
    LeaderResolution,
    LeaderResolutionError,
    LeaderWatch,
    require_leaders_path,
    resolve_leader,
)
from spark.filet.referral_apply import ReferralOptinApplier
from spark.filet.referral_optin import referral_optin_path_for
from spark.filet.risk_settings_apply import (
    RiskSettingsApplier,
    resolve_risk_settings_path,
    resolve_risk_unlock_path,
)
from spark.filet.tagged_notifier import TaggedNotifier
from spark.keystore.base import KeyStore

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[1]


def resolve_state_dir() -> Path:
    """狀態根：讀 env FILET_STATE_DIR，缺省回 _REPO_ROOT（保留 M1 單實例行為）。
    kill switch ARM 檔／alerts.log／shadow JSONL 全部掛在此根之下（per-follower 隔離）。
    相對路徑 → .resolve() 成絕對（T4 reviewer minor：避免 CWD 依賴——同一個相對路徑
    在不同啟動目錄下會靜默指向不同狀態根，讓 kill switch ARM 檔悄悄失聯）。"""
    raw = os.environ.get("FILET_STATE_DIR")
    return Path(raw).resolve() if raw else _REPO_ROOT


def select_keystore() -> KeyStore:
    """keystore 後端依 env FILET_KEYSTORE 選擇：
    未設／keychain（預設，Mac 開發）→ MacKeychainBackend；
    envfile（VPS）→ EnvFileKeyStore(root=FILET_KEYS_DIR，預設 /etc/filet/keys)。
    import 延後到函式內（保留 import 階段零網路/零 macOS 依賴）。"""
    backend = os.environ.get("FILET_KEYSTORE", "keychain")
    if backend == "envfile":
        from spark.keystore.envfile import EnvFileKeyStore
        keys_dir = os.environ.get("FILET_KEYS_DIR", "/etc/filet/keys")
        return EnvFileKeyStore(keys_dir)
    from spark.keystore.keychain import MacKeychainBackend
    return MacKeychainBackend()


def make_leader_resolver(account_id: str | None, user_addr: str,
                         env_default: str) -> Callable[[], LeaderResolution]:
    """產生「解析本 follower 該跟的 leader」的閉包（每次呼叫重讀檔案）。

    路徑取自 env（沿 panic_all／filet_daily_report 的 FILET_FOLLOWERS 慣例與
    filet_activate 的 FILET_LEADERS_PATH 慣例），在**建構時**讀一次即可——
    env 在進程生命期內不變；每輪要重讀的是**檔案內容**，那由閉包內的
    resolve_leader 每次呼叫負責。回傳的閉包供 LeaderWatch 每 cycle 呼叫。
    """
    manifest_path = os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH)
    # ⭐ 白名單路徑**必填無預設**（同 require_exchange_dir 的處理）：漏設就拒絕啟動，
    # 不得靜默退回 repo 內的預設檔——那會讓引擎放行的清單與 API／activate 讀的不是
    # 同一份，且錯的方向是 fail-open（已撤銷的 leader 仍被放行）。
    leaders_path = require_leaders_path()
    # ⭐ user registry 由**交換目錄**導出（review F2；與 leader_changes.json 同一條
    # 參數鏈、同一個 require 檢查）。受管 follower（有 account_id）必填——漏設就
    # 拒絕啟動，否則客戶合法准入的自訂 leader 引擎看不見，會被誤判成撤銷。
    # dry/shadow（無 account_id）沒有受管身分也不強制 exchange dir：無 registry。
    user_leaders_path = (resolve_user_leaders_path()
                         if account_id is not None else None)

    def _resolve() -> LeaderResolution:
        return resolve_leader(account_id=account_id, manifest_path=manifest_path,
                              leaders_path=leaders_path, env_default=env_default,
                              self_address=user_addr,
                              user_leaders_path=user_leaders_path)

    return _resolve


def make_effective_leader_resolver(base_resolve: Callable[[], LeaderResolution],
                                   *, account_id: str | None, notifier: Notifier,
                                   state_root: Path) -> Callable[[], LeaderResolution]:
    """把「客戶簽章的換 leader 記錄」疊在基礎解析之上，回傳每 cycle 用的解析閉包。

    ⭐ 撤銷優先是**結構性**的，不靠任何一行 if：`base_resolve()` 在參數位置先被
    求值，leader 被撤銷時它直接 raise LeaderRevokedError，applier 一行都不會跑
    （見 leader_change_apply 檔頭）。安全動作優先於便利動作——晚一輪換 leader 是
    客戶多等幾十秒，晚一輪收尾是繼續跟著一個已知出事的 leader 下單。

    `account_id` 為 None（dry/shadow 無身分）→ 原樣回傳 base_resolve：沒有帳號就
    沒有「哪一筆記錄是我的」，也沒有可信的 user_address 可比對簽章者。
    """
    if account_id is None:
        return base_resolve
    applier = LeaderChangeApplier(
        account_id=account_id,
        manifest_path=os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH),
        leaders_path=require_leaders_path(),   # 同上：必填無預設
        changes_path=resolve_changes_path(),
        # user registry 沿 changes_path 的同一條鏈（同一個 FILET_EXCHANGE_DIR）
        # 導出——review F2：不由 leaders_path 推導 sibling。
        user_leaders_path=resolve_user_leaders_path(),
        ledger_path=state_root / LEDGER_RELPATH,
        notifier=notifier)

    def _resolve() -> LeaderResolution:
        return applier.effective(base_resolve())

    return _resolve


def make_capital_settings_applier(*, account_id: str | None, notifier: Notifier,
                                  state_root: Path):
    """建立每 cycle 套用「客戶簽章資金設定」的 applier；無 account_id → None。

    `account_id` 為 None（dry/shadow 無身分）→ 回 None：沒有帳號就沒有「哪一筆記錄
    是我的」，也沒有可信的 user_address 可比對簽章者（沿 make_effective_leader_resolver
    的同一個決定）。

    形狀與換 leader 的 applier 一致，但**不是**同一個接線點：換 leader 疊在
    `LeaderResolution` 上（由 LeaderWatch 每輪解析），資金設定疊在 `CopySettings` 上
    （由 cycle 直接套）。兩者互不依賴——同一輪內兩者都能各自套用，見 cycle()。
    """
    if account_id is None:
        return None
    return CapitalSettingsApplier(
        account_id=account_id,
        manifest_path=os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH),
        settings_path=resolve_capital_settings_path(),
        ledger_path=state_root / CAPITAL_LEDGER_RELPATH,
        notifier=notifier)


def make_risk_settings_applier(*, account_id: str | None, notifier: Notifier,
                               state_root: Path):
    """建立每 cycle 套用「客戶簽章風控設定」的 applier；無 account_id → None。

    形狀與資金設定的 applier 一致（同一條 `FILET_EXCHANGE_DIR` 參數鏈、同一個
    manifest 信任錨），差別有二，都寫在 `risk_settings_apply` 檔頭：
    (a) 本 applier **絕不 raise**——風控管線失效的安全方向是「沿用現狀」（上一份
        客戶簽過的門檻，或部署當下依客戶偏好寫進 env 的值），不是停止跟單；
    (b) 冪等靠**單調 issued_at 護欄**（狀態檔落在引擎自己的狀態根），不是 nonce 帳本
        ——風控設定是持續意圖，同一筆記錄每輪都會被讀到。

    `account_id` 為 None（dry/shadow 無身分）→ 回 None（沿同檔其他 factory 的決定：
    沒有帳號就沒有「哪一筆記錄是我的」，也沒有可信的 user_address 可比對簽章者）。
    """
    if account_id is None:
        return None
    return RiskSettingsApplier(
        account_id=account_id,
        manifest_path=os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH),
        settings_path=resolve_risk_settings_path(),
        unlock_path=resolve_risk_unlock_path(),
        state_root=state_root,
        notifier=notifier)


def make_referral_applier(*, account_id: str | None, settings: CopySettings,
                          adapter, notifier: Notifier, live: bool):
    """建立每 cycle 冪等套用「客戶簽章推薦碼 opt-in」的 applier；不符任一前提 → None。

    三個前提都必須成立才建（沿其餘 `make_*_applier` factory 的同一個決定）：
    - `account_id` 有值：沒有帳號就沒有「哪一筆記錄是我的」，也沒有可信的
      user_address 可比對簽章者。
    - `live` 為真：`setReferrer` 是一筆需要 agent 私鑰簽的 L1 action，
      dry-run／shadow 沒有 signer，送了也沒有意義。
    - `settings.referral_code` 有值：功能未部署（單一來源
      `/etc/filet/referral.env` 未建）或客戶所在的部署尚未啟用時，env 缺這一鍵，
      維持**逐位元組不變**的既有行為（不建 applier，`cycle()` 完全不呼叫它）。
    """
    if account_id is None or not live or settings.referral_code is None:
        return None
    return ReferralOptinApplier(
        account_id=account_id,
        manifest_path=os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH),
        optin_path=referral_optin_path_for(require_exchange_dir()),
        expected_code=settings.referral_code,
        adapter=adapter,
        notifier=notifier)


def _now_s() -> float:
    """引擎的牆鐘（秒）。`AgentWatch` 與 `handle_agent_expiry` 的判定共用**這一個**時鐘來源
    （工程原則 1：到期時刻與「現在」必須同源）；測試以 monkeypatch 此函式注入假時鐘。"""
    return time.time()


def make_agent_watch(*, ks, account_id: str | None, user_addr: str, signer, adapter, ex,
                     notifier: Notifier, state_root: Path) -> AgentWatch | None:
    """建立引擎的代理授權監看（plan 2026-12-24 Task 5）；不適用 → None（行為與以前逐位元組相同）。

    只在 live（有 signer）且 keystore 是 `EnvFileKeyStore`（有預備金鑰與金鑰檔簽名可讀）時建立；
    dry／shadow（signer 為 None、無 ks）、Mac Keychain 開發後端、無 account_id 一律回 None。

    `rebind` 依序換 adapter 的 SDK 錢包（實際簽章者）與 executor 的 signer（傳給 adapter 的
    參數，adapter 忽略它）。第一步 raise → 兩者都沒換，AgentWatch 視為未換並發 critical，
    下一次查核會重試。
    """
    if ks is None or signer is None or account_id is None:
        return None
    from spark.keystore.envfile import EnvFileKeyStore
    if not isinstance(ks, EnvFileKeyStore):
        return None

    def _rebind(new_signer) -> None:
        adapter.rebind_agent_signer(new_signer)
        ex.rebind_signer(new_signer)

    return AgentWatch(
        user_address=user_addr, in_use_address=signer.address,
        query_agents=lambda: adapter.query_agents(user_addr),
        load_active=lambda: ks.get_agent_signer(account_id),
        load_staged=lambda: ks.get_staged_agent_signer(account_id),
        key_signature=lambda: ks.key_files_signature(account_id),
        staged_mtime_s=lambda: ks.staged_mtime_s(account_id),
        rebind=_rebind, notifier=notifier,
        state_path=state_root / "var" / "copytrade" / "agent_alerts.json",
        expiry_lock=lambda: agent_expiry_lock(state_root),
        now_s=lambda: _now_s())     # 晚綁定：測試可替換 `_now_s`


def agent_rejected_in(records) -> bool:
    """這批 ActionRecord 裡有沒有「代理不存在／被取代」的拒單（E6 片語）。
    只有 `place` 記錄帶 `error`；其餘 kind 無此鍵。絕不 raise（跑在 cycle() 內）。"""
    for r in records:
        try:
            err = r.payload.get("error")
        except Exception:  # noqa: BLE001
            continue
        if isinstance(err, str) and is_agent_rejection(err):
            return True
    return False


def handle_agent_expiry(agent_view: AgentView | None, *, state_root: Path,
                        notifier: Notifier, wind_down: Callable[[], None],
                        now_ms: int, flatten_enabled: bool = True) -> None:
    """代理授權到期前 15 分鐘自動平倉停跟（plan 2026-12-24 Task 5A／D13–D15）。

    每輪 `agent_watch.tick` 之後呼叫一次，做兩件互斥的事（視窗內外各一）：

    a. **解鎖**：本輪授權判定 `authorized`、到期時刻已知且**距今超過 900 秒**（＝已續簽到
       遠期）→ `rearm_after_agent_renewal`（它自己只認 reason＝`agent_expiry` 的鎖，
       其他原因的鎖一個字都不動）。判準用「剩餘 > 900 秒」而不是「不在視窗內」：到期時刻
       已過的值（時鐘偏差、陳舊）不在視窗內，卻絕不是續簽的證據。
    b. **觸發**：到期時刻落在 `0 < vu − now ≤ 900 秒` 且尚未熔斷 → `wind_down()`（重用
       `killswitch.trip`，reason＝`agent_expiry`）。`unknown` 但 view 帶著上次成功讀到的到期
       時刻同樣觸發（D14：到期時刻是該位址的鏈上常數）；`unauthorized` 一律不觸發
       （授權已不在鏈上＝已無法下單，平倉單只會被拒）。**寧可漏觸發也不可誤觸發**：
       vu 為 None、單位不對（`in_flatten_window` 對秒級誤值回 False）、已過期，全部不動。

    `flatten_enabled=False`（`COPY_AGENT_EXPIRY_FLATTEN=false`）**只關掉 b（觸發）**，a（解鎖）
    照常——否則誤觸後把開關關掉，`agent_expiry` 的鎖反而永遠解不開（plan R7）。

    `wind_down` 拋例外不得讓 cycle() 中斷也不得無聲：沿 `LeaderWatch._wind_down`／
    `CloseAllApplier.consume` 的既有作法——logger.exception ＋ critical，下一輪仍未熔斷就
    再試（trip 已寫下 ARM 才失敗的情況下，下一輪走既有已熔斷路徑，殘留暴險由 trip 自己
    的 critical 揭露）。本函式絕不 raise。
    """
    if agent_view is None:
        return
    try:
        vu = agent_view.valid_until_ms
        if (agent_view.status == "authorized" and vu is not None
                and vu - now_ms > EXPIRY_FLATTEN_LEAD_S * 1000):
            rearm_after_agent_renewal(state_root, notifier)
        if (flatten_enabled and agent_view.status in ("authorized", "unknown")
                and in_flatten_window(valid_until_ms=vu, now_ms=now_ms)
                and not is_tripped(state_root)):
            notifier.critical(
                "killswitch",
                f"**代理授權將在 {EXPIRY_FLATTEN_LEAD_S // 60} 分鐘內到期**（到期時刻 "
                f"{datetime.fromtimestamp(vu / 1000, tz=timezone.utc).isoformat()}）——"
                f"自動撤單、reduce-only 平掉全部部位並停止跟單；錢包主人續簽後會自動恢復",
                dedup_key="agent_expiry_flatten")
            wind_down()
    except Exception as e:  # noqa: BLE001 —— 收尾失敗必須大聲，但不得炸掉 cycle
        logger.exception("代理授權到期收尾失敗")
        try:
            notifier.critical(
                "killswitch",
                f"**代理授權到期自動平倉失敗**（{e!r}）——部位可能仍在、kill switch 可能"
                f"未鎖死，需**人工確認**；緊急全平：uv run python -m scripts.panic --yes",
                dedup_key="agent_expiry_wind_down_failed")
        except Exception:  # noqa: BLE001
            logger.exception("代理授權到期收尾失敗的告警也送不出去")


class ExpiryFlatConfirmer:
    """向交易所**連續多輪**確認 `agent_expiry` 鎖之後帳戶真的清空，才寫「已確認清空」標記
    （plan R25／R27／R28）。`cycle()` 每輪呼叫一次 `confirmer()`；絕不 raise。

    ⭐ 靜音（`killswitch.agent_expiry_lock`）只建立在這裡讀到的事實上，不是鎖檔的記載：
    鎖檔只說「我們做過什麼」，單張撤單失敗、IOC 部分成交、快照之後才成交的掛單，鎖檔都長得
    像乾淨完成。只呼叫 `adapter.account_is_flat(ex.my_address)`——它對原始回應做嚴格的形狀驗證
    （缺欄位、非預期型別一律 raise），**不**走交易路徑上寬鬆解析的 `get_positions`／
    `get_open_orders`（2xx 但內容不是帳戶資料時它們會回空清單＝假的「已清空」）。

    ⭐ R28：一次觀察不是事實（第四輪 C1：殘留掛單在單次確認的兩個讀取之間成交仍會被判成清空）。
    永久靜音要求**連續** `EXPIRY_FLAT_CONFIRM_READS` 次讀到清空，且每次計入的讀取相隔至少
    `EXPIRY_FLAT_CONFIRM_MIN_GAP_S` 秒（輪距被設很短時不讓三次擠在同一瞬間）。規則：
    a. 不 pending（沒鎖、別種鎖、未完成、已確認）→ `streak = 0`、不讀交易所；
    b. pending 但 `tripped_at` 與追蹤中的不同（新的一把鎖）→ 先歸零、改追蹤新的；
    c. `streak > 0` 且距上一次計入不到最小間隔 → 本輪不讀、不加、不歸零；
    d. 每輪最多讀一次：拋例外（讀不到 ≠ 沒部位）或回傳值 `is not True` → 歸零；`is True` → +1；
    e. 達到門檻 → `mark_expiry_lock_flat`；回 False（寫檔失敗）時 `streak` 不動，下一輪再讀再試。
    狀態只在記憶體：程序重啟＝從 0 重來（方向安全：只會讓靜音更晚）。只有讀取，沒有任何交易所寫入。
    """

    def __init__(self, adapter, ex, state_root: Path, *, monotonic_fn=time.monotonic) -> None:
        self._adapter = adapter
        self._ex = ex
        self._state_root = state_root
        self._monotonic = monotonic_fn
        self._tracked: str | None = None
        self._streak = 0
        self._last_counted: float | None = None

    @property
    def streak(self) -> int:
        return self._streak

    def __call__(self) -> None:
        try:
            self._run()
        except Exception:  # noqa: BLE001 —— 跑在 cycle() 內，絕不 raise
            logger.exception("到期鎖清空確認失敗")

    def _run(self) -> None:
        tripped_at = expiry_flat_pending_tripped_at(self._state_root)
        if tripped_at is None:
            self._streak = 0
            self._tracked = None
            self._last_counted = None
            return
        if tripped_at != self._tracked:
            self._tracked = tripped_at
            self._streak = 0
            self._last_counted = None
        if self._streak > 0 and self._last_counted is not None:
            if self._monotonic() - self._last_counted < EXPIRY_FLAT_CONFIRM_MIN_GAP_S:
                return
        try:
            flat = self._adapter.account_is_flat(self._ex.my_address)
        except Exception as e:  # noqa: BLE001 —— 讀不到／回應格式不對 ≠ 沒部位：歸零
            logger.warning("到期鎖清空確認：讀取交易所失敗或回應格式不對，連續次數歸零（%r）", e)
            self._streak = 0
            self._last_counted = None
            return
        if flat is not True:
            self._streak = 0
            self._last_counted = None
            return
        self._streak += 1
        self._last_counted = self._monotonic()
        if self._streak >= EXPIRY_FLAT_CONFIRM_READS:
            mark_expiry_lock_flat(self._state_root)


def make_heartbeat_publisher(*, account_id: str | None, state_root: Path,
                             now_fn=time.time):
    """建立「每 cycle 發布一份健康摘要到交換目錄」的閉包；無 account_id → None。

    ⭐⭐ 為什麼引擎要主動發布，而不是讓面板去讀狀態根（完整論證見
    `spark.filet.engine_health` 檔頭）：面板需要五個摘要值，狀態根裡裝的是引擎的
    全部狀態（equity 樣本、kill switch ARM 檔、兩份已兌現帳本、告警流水）。
    為了讀五個數字而把整包交給另一個進程，是拿廣泛的讀取權換窄的資訊需求。
    **發布一份窄的產物，優於開放廣泛的讀取權**——與換 leader 的設計同構，只是通道反向。

    `account_id` 為 None（dry/shadow 無身分）→ 回 None：心跳是 per-follower 的，
    沒有帳號就沒有「這是誰的心跳」（沿 make_capital_settings_applier 的同一個決定）。

    落點在建構時解出一次（`require_exchange_dir` 未設 env 即 raise ⇒ 拒絕啟動，與
    換 leader／資金設定同一條「半邊漏設不得靜默無效」的規則）；每輪重讀的是狀態根
    的內容，那由閉包內每次呼叫負責。
    """
    if account_id is None:
        return None
    path = heartbeat_path_for(require_exchange_dir(), account_id)

    def _publish(*, leader, settings, applied_capital, applied_risk, result: str,
                 detail: str | None, agent: dict | None = None) -> bool:
        """⚠️ **絕不 raise**：心跳是可觀測性，不是安全關鍵路徑（工程原則 3 的邊界）。

        `settings` 為 None ⇒ 本輪根本沒解出設定（leader 撤銷／資金設定不可判定），
        資金那一格回 `source="unavailable"` ＋ 全 null，**不回上一輪的值**：面板顯示
        一組本輪沒有被用來下單的數字，比顯示「不知道」危險。
        """
        try:
            now_s = float(now_fn())
            # kill switch 與樣本覆蓋度由引擎**自己**讀自己的狀態根（它讀得到，
            # 這正是本機制的重點）；讀取失敗一律回 None ＝未知，不回「沒觸發」。
            try:
                tripped = bool(is_tripped(state_root))
            except OSError:
                tripped = None
            # 熔斷原因與「客戶能不能自助恢復」一併發布（見 killswitch.halt_status）。
            # 讀不到一律 None ＝未知，與上面 tripped 同一個方向。
            try:
                risk_halt = halt_status(state_root)
            except OSError:
                risk_halt = None
            try:
                cov = sample_coverage(state_root, now_fn=lambda: now_s)
            except OSError:
                cov = None
            # ⭐ 告警數同理由引擎自己數（面板那一側在狀態根不可讀／路徑漂移時
            # 恆為未知，心跳是唯一來源）。共用 `killswitch.count_alerts`——直讀端
            # 與心跳端各數一次會漂移，而面板會並排顯示這兩個數（工程原則 1）。
            # 它已把「讀不到」回成 None（不是 0），這裡不再補一層 try。
            alerts_count = count_alerts(state_root / ALERTS_LOG_RELPATH)
            alloc = util = None
            full = None
            capital_source = "unavailable"
            changed_at = None
            # 風控那一格的來源標記與 `capital` 同形狀：`applied_risk` 非 None ⇒ 這組
            # 門檻是客戶自己簽的；None 且本輪有 settings ⇒ 仍是部署時寫進 env 的值。
            # 兩者都必須與**本輪真正用來判定風險的那組 settings** 出自同一次求值
            # （工程原則 1，見 RiskSettingsApplier.last_applied）。
            risk_source = "unavailable"
            risk_changed_at = None
            if settings is not None:
                risk_source = ("customer_signed" if applied_risk is not None
                               else "env_default")
                if applied_risk is not None:
                    risk_changed_at = datetime.fromtimestamp(
                        applied_risk.applied_at, timezone.utc).isoformat()
                # canonical 化：與客戶簽章記錄／帳本裡的字串形式同一個產生器，
                # 兩邊結構上不可能組出不同的字串（工程原則 1）——`/api/me/capital`
                # 要拿它與「已提交但未套用」的記錄相減，兩側必須同基準。
                _, alloc, _, util = canonical_capital_values(
                    settings.allocated_capital, settings.capital_utilization)
                full = bool(settings.use_full_equity)
                capital_source = ("customer_signed" if applied_capital is not None
                                  else "env_default")
                if applied_capital is not None:
                    changed_at = datetime.fromtimestamp(
                        applied_capital.applied_at, timezone.utc).isoformat()
            payload = build_heartbeat(
                account_id=account_id, now_s=now_s, killswitch_tripped=tripped,
                coverage=cov, alerts_count=alerts_count,
                leader_address=(leader.address if leader is not None else None),
                leader_source=(leader.source if leader is not None else None),
                # kind 與 apply_vault_policy 同一個 LeaderResolution（同源，
                # 工程原則 1）：心跳宣稱的 kind ＝ 本輪真正拿去套 vault 保護的 kind。
                leader_kind=(leader.kind if leader is not None else None),
                allocated_capital=alloc, capital_utilization=util,
                use_full_equity=full, capital_source=capital_source,
                capital_changed_at=changed_at,
                # None（不是 True）當 settings 還沒載入：面板不得把「未知」畫成「有風控」。
                risk_controls_enabled=(bool(settings.risk_controls_enabled)
                                       if settings is not None else None),
                risk_source=risk_source, risk_changed_at=risk_changed_at,
                # ⭐ 本輪**實際在執法**的門檻（見 engine_health 該欄位的註解）。
                # 來源刻意是 `settings`（產生本輪 CopySettings 的同一個物件），
                # 不是重讀狀態檔——重讀會讓心跳宣稱一組本輪沒被用到的門檻。
                risk_prefs=_risk_prefs_snapshot(settings),
                risk_halt=risk_halt,
                cycle_result=result, cycle_detail=detail, agent=agent)
        except Exception:  # noqa: BLE001 — 見 docstring：組不出心跳也不得中斷跟單
            logger.exception("心跳組裝失敗（跟單不受影響）")
            return False
        return publish_heartbeat(path, payload)

    return _publish



def _risk_prefs_snapshot(settings) -> dict | None:
    """本輪生效中的風控門檻，投影成與客戶簽章記錄同形狀的 canonical 字串 dict。

    ⭐ 由 `risk_prefs.RISK_PARAM_SPECS` 驅動（不逐欄位手寫）：新增一個可調參數時，
    心跳會自動跟著帶上它，不必記得回來改這裡——漏掉的症狀是「客戶改了但頁面說
    已生效」，而那正是這一格要修的問題。settings 尚未載入 → None（未知）。

    ⚠️⚠️ **刻意不走 `canonical_prefs`**（2026-07-30 部署時實機發現）：那個函式驗的是
    「客戶**可以選**什麼」，而這裡回報的是「引擎**正在執行**什麼」——兩者不是同一個
    問題。營運端人工設定的值合法地可以落在客戶可選區間之外（實例：某 follower 的
    `COPY_MAX_DRAWDOWN_PCT=0.99`，客戶區間是 [0.05, 0.50]），拿客戶的區間去驗證它
    會讓心跳整格變成 null——**回報功能因為值「太危險」而拒絕回報那個值**，正好在最
    需要看到它的時候沉默。格式化用 `f"{v:f}"`（定點、不用科學記號），不做任何判定。
    """
    if settings is None:
        return None
    from spark.filet.risk_prefs import RISK_PARAM_SPECS
    from spark.filet.risk_settings_apply import copy_settings_field
    try:
        out: dict = {"enabled": bool(settings.risk_controls_enabled)}
        for spec in RISK_PARAM_SPECS:
            # spec → CopySettings 欄位名的對映只有一份（copy_settings_field），
            # 這裡不自己再推導一次：兩份推導會在新增參數時安靜地分岔。
            v = getattr(settings, copy_settings_field(spec))
            out[spec["name"]] = bool(v) if spec["type"] == "bool" else f"{v:f}"
        # ⭐ 2026-09-29 審查 W3：cooldown 報**引擎實際執行**的值（地板後），
        # 否則頁面上 cooldown_hours 與由它推出的 resume_at／note 不同源（工程原則 1）。
        from spark.copytrade.config import effective_cooldown_hours
        out["cooldown_hours"] = f"{effective_cooldown_hours(settings):f}"
        return out
    except Exception:  # noqa: BLE001 — 心跳是可觀測性，組不出來不得影響跟單
        logger.warning("風控門檻投影失敗（心跳該格為未知）", exc_info=True)
        return None


def make_revocation_wind_down(adapter, ex, notifier: Notifier, root: Path, *,
                              reason: str = REASON_LEADER_REVOKED
                              ) -> Callable[[], None]:
    """**受控收尾**閉包（交給 LeaderWatch 在偵測到撤銷時呼叫；2026-08-28 起
    Task 15 的「平倉並撤銷」收尾也重用本函式，只換 `reason`——見
    `make_close_all_applier` 的呼叫端，兩者共用同一條收尾路徑，不新造平倉邏輯）。

    ⭐ 刻意重用 `killswitch.trip`，不另寫一套收尾：trip 的順序（lock-first 寫 ARM →
    撤全部掛單 → reduce-only 全平 → 覆寫 ARM → 持久告警）是紅線，兩套實作必然漂移，
    而漂移的那一套只在真出事時才會被執行到——那正是最不能出錯的時刻。

    `reason` 讓 ARM 檔寫出鎖死的真正理由（回撤數字在這條路徑上全是 0，沒有 reason
    的話操作者只會看到一份看不出所以然的 payload）。預設 `leader_revoked`（既有
    行為不變）；`owner_close`＝客戶簽章要求平倉並撤銷（見 killswitch.py 的
    `REASON_OWNER_CLOSE` 常數與其恢復語意——不進任何 rearm 清單，只能人工處理）。
    """
    def _wind_down() -> None:
        positions = {p.coin: p for p in adapter.get_positions(ex.my_address)}
        trip(ex, positions, notifier, root,
             DrawdownStatus(current=Decimal("0"), peak=Decimal("0"),
                            drawdown_pct=Decimal("0"), breached=False),
             reason=reason)

    return _wind_down


def make_close_all_applier(*, account_id: str | None, notifier: Notifier):
    """建立每 cycle 消化「客戶簽章的平倉並撤銷」請求的 applier；無 account_id → None。

    形狀與 `make_risk_settings_applier` 一致（同一個「dry/shadow 無身分就沒有可信
    比對基準」的決定）。落點（`resolve_close_all_path`）與換 leader／資金／風控
    設定同一個 `FILET_EXCHANGE_DIR`，各自一個檔（見 `filet/close_all.py` 檔頭）。
    """
    if account_id is None:
        return None
    return CloseAllApplier(
        account_id=account_id,
        manifest_path=os.environ.get("FILET_FOLLOWERS", DEFAULT_MANIFEST_PATH),
        request_path=resolve_close_all_path(),
        result_path=resolve_close_all_result_path(account_id),
        notifier=notifier)


def make_pause_reader(*, account_id: str | None, user_addr: str
                      ) -> Callable[[Notifier], bool] | None:
    """建立每 cycle 讀「owner 暫停旗標」的閉包；無 account_id → None（沿同檔其他
    factory 的既有決定：dry/shadow 沒有受管身分，本旗標只服務受管 follower）。

    刻意回傳「吃 notifier」的閉包而非直接吃 notifier 綁死：呼叫端（`cycle()`）
    每輪用的是同一個已包好 `TaggedNotifier` 的 notifier 物件，讓它在呼叫點傳入，
    與其餘 applier 的建構期綁定方式不同純粹是因為 `read_pause_flag_for_engine`
    是純函式（無需要跨輪保留的內部狀態），沒有理由多包一層 class。
    """
    if account_id is None:
        return None
    exchange_dir = require_exchange_dir()

    def _read(notifier: Notifier) -> bool:
        return read_pause_flag_for_engine(exchange_dir, user_addr, notifier)

    return _read


def wrap_notifier(inner: Notifier, account_id: str | None) -> Notifier:
    """account_id 有值 → 包 TaggedNotifier（多 follower 共頻道時可歸屬告警）；
    account_id 為 None（dry/shadow 無 account）→ 原樣回傳 inner，不炸。"""
    if account_id is None:
        return inner
    return TaggedNotifier(inner, account_id)

USAGE = (
    "用法: SPARK_USER_ADDR=0x.. SPARK_BUILDER_ADDR=0x.. [SPARK_NETWORK=testnet] \\\n"
    "      [SPARK_ACCOUNT_ID=..（live 必填）] [COPY_*..] \\\n"
    "      uv run python -m scripts.run_copytrade [--once] [--dry-run] [--shadow] [--status]\n"
    "live 需 COPY_LIVE_TRADING=true 且不加 --dry-run/--shadow；dry/shadow/status 不碰 Keychain。"
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_copytrade", description="Hyperliquid 跟單引擎（live 預設關）")
    p.add_argument("--once", action="store_true", help="跑一輪同步後退出")
    p.add_argument("--dry-run", action="store_true",
                   help="強制 live=False（即使 COPY_LIVE_TRADING=true）")
    p.add_argument("--shadow", action="store_true",
                   help="dry-run + 虛擬掛單簿 + ActionRecords 落 JSONL")
    p.add_argument("--status", action="store_true", help="只讀報狀態後退出（零寫入）")
    return p


def _resolve_live(args: argparse.Namespace, settings: CopySettings) -> bool:
    """live 判定：任一唯讀/乾跑旗標都強制關閉，否則依 COPY_LIVE_TRADING。"""
    if args.dry_run or args.shadow or args.status:
        return False
    return settings.live_trading


def _append_shadow(records: list[ActionRecord], shadow_dir: Path,
                   day=None) -> Path:
    """本輪 ActionRecords 追加到 shadow_dir/YYYYMMDD.jsonl（UTC 日切）。
    payload 數值已為 str（ActionRecord 紅線），直接 json.dumps 不需 Decimal encoder。"""
    day = day if day is not None else datetime.now(timezone.utc).date()
    shadow_dir.mkdir(parents=True, exist_ok=True)
    path = shadow_dir / f"{day:%Y%m%d}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(
                {"ts": r.ts, "kind": r.kind, "coin": r.coin, "payload": r.payload},
                ensure_ascii=False) + "\n")
    return path


def _print_live_warning(network: str, settings: CopySettings) -> None:
    print("=" * 64)
    print("  ██  LIVE TRADING — 真實下單模式  ██")
    print(f"  network={network}  leader={settings.leader_address}")
    print(f"  max_drawdown={settings.max_drawdown_pct}  "
          f"flatten_on_breach={settings.flatten_on_breach}")
    print("  中止請 Ctrl-C；緊急全平：uv run python -m scripts.panic --yes")
    print("=" * 64)


def _print_status(adapter, user_addr: str, settings: CopySettings, root: Path) -> None:
    """只讀報狀態（零寫入：adapter 以 exchange=None 建構＋perp_equity_view(persist=False)）。

    equity 基準與引擎判定一致（perp accountValue + 滾動樣本，findings F1）——
    顯示與判定同基準才不會誤導操作者對緩衝的判斷。
    """
    ev = perp_equity_view(adapter, user_addr, root, persist=False)
    cov = sample_coverage(root)
    lifetime = update_lifetime_peak(root, ev.current, persist=False)
    st = check_drawdown(ev, settings.max_drawdown_pct)
    breach_tag = "（已超過上限！）" if st.breached else ""
    print(f"equity: current=${ev.current} week_peak=${ev.recent_peak} "
          f"drawdown={st.drawdown_pct} / 上限 {settings.max_drawdown_pct}{breach_tag}")
    if not cov.sufficient:
        print(f"  ⚠️ 回撤保護尚未生效：樣本 {cov.count} 筆／最舊 "
              f"{cov.oldest_age_s / 60:.0f} 分鐘"
              f"{'（樣本檔讀取失敗！）' if cov.read_error else ''}")
    if lifetime > 0 and settings.max_total_drawdown_pct > 0:
        total_dd = (lifetime - ev.current) / lifetime if lifetime > 0 else Decimal("0")
        print(f"  全期高水位={lifetime} 總回撤={total_dd} / 絕對底線 "
              f"{settings.max_total_drawdown_pct}")
    positions = adapter.get_positions(user_addr)
    print(f"positions ({len(positions)}):")
    for p in positions:
        side = "long" if p.szi > 0 else "short"
        print(f"  {p.coin:10s} {side:5s} size={abs(p.szi)} entry={p.entry_px} "
              f"lev={p.leverage}x{'C' if p.is_cross else 'I'} upnl={p.unrealized_pnl}")
    orders = adapter.get_open_orders(user_addr)
    print(f"open orders ({len(orders)}):")
    for o in orders:
        print(f"  oid={o.oid} {o.coin} {'B' if o.is_buy else 'S'} {o.sz}@{o.limit_px}"
              f"{' [RO]' if o.reduce_only else ''}{' [trigger]' if o.is_trigger else ''}")
    tripped = is_tripped(root)
    print(f"killswitch tripped: {tripped}"
          + ("（re-arm＝人工刪 var/copytrade/killswitch.tripped）" if tripped else ""))


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    user_addr = os.environ.get("SPARK_USER_ADDR")
    builder_addr = os.environ.get("SPARK_BUILDER_ADDR")
    if not user_addr or not builder_addr:
        missing = [k for k in ("SPARK_USER_ADDR", "SPARK_BUILDER_ADDR")
                   if not os.environ.get(k)]
        print(USAGE)
        print(f"缺少環境變數: {', '.join(missing)}")
        raise SystemExit(2)

    copy_settings = CopySettings.from_env()
    live = _resolve_live(args, copy_settings)
    network = os.environ.get("SPARK_NETWORK", "testnet")
    account_id = os.environ.get("SPARK_ACCOUNT_ID")
    if live and not account_id:
        print(USAGE)
        print("缺少環境變數: SPARK_ACCOUNT_ID（live 模式需 Keychain 的 agent key）")
        raise SystemExit(2)

    settings = Settings(builder_address=builder_addr,
                        account_id=account_id or "acct", network=network)

    # 狀態根與 notifier 都是純本地建構（讀 env／存欄位，零網路），刻意提到 leader
    # 解析之前：解析現在也要套用客戶簽章的換 leader 記錄，而那需要狀態根（引擎自己的
    # 已兌現 nonce 帳本落在那裡）與一個能發 critical 的 notifier。
    state_root = resolve_state_dir()
    notifier = (TelegramNotifier.from_env()
                if os.environ.get("COPY_TG_BOT_TOKEN") else NullNotifier())
    notifier = wrap_notifier(notifier, account_id)
    # Task 3（owner_close 生命週期）：notifier／state_root 就緒後立刻提示歸檔歷史，
    # 涵蓋全部模式（含 --once／shadow／--status）——純讀檔＋無歸檔即靜默，無副作用。
    announce_owner_close_history(state_root, notifier)

    # ⭐ leader 解析＋白名單二次驗證，刻意放在建立 Info／取 key 之前：純檔案 IO，
    # 失敗要在碰網路與 Keychain 之前就拒絕啟動（威脅模型見 leader_resolve.py 檔頭）。
    # --status 是零寫入的診斷路徑，刻意豁免：設定壞掉的時候正是最需要它能跑的時候，
    # 讓它因 leader 解析失敗而停擺等於拿走唯一的排查工具（它也不會下任何單）。
    # ⭐ 啟動時就走**含客戶簽章變更**的完整解析（不只每 cycle）：否則每次重啟都會先
    # 退回 manifest 的舊 leader、第一輪再換回來——一次沒有意義的部位收斂，還會在每次
    # 重啟時發一則假的「leader 已變更」告警。
    resolve_leader_fn = make_effective_leader_resolver(
        make_leader_resolver(account_id, user_addr, copy_settings.leader_address),
        account_id=account_id, notifier=notifier, state_root=state_root)
    resolution: LeaderResolution | None = None
    if not args.status:
        try:
            resolution = resolve_leader_fn()
        except LeaderResolutionError as e:
            print(f"leader 解析失敗，拒絕啟動：{e}")
            raise SystemExit(2) from e
        # 解析結果覆蓋 env 值，之後所有讀 settings.leader_address 的路徑
        # （live 警告、run_cycle）都吃同一個已驗證位址——單一真相，不並存兩個來源。
        # 不變式：resolve_leader_fn() 只會回 LeaderResolution 或 raise，
        # 故此處 resolution 必非 None（見下方 LeaderWatch 前的 assert）。
        assert resolution is not None
        # vault leader 保護（2026-07-31）：按解析出的 kind 收緊槓桿上限＋強制
        # 流量中性化（單一常數來源見 vault_policy.py）。塞進同一個指派：本輪
        # 設定仍只有一個產生點，不並存兩個都自稱設定的物件。
        copy_settings = apply_vault_policy(
            replace(copy_settings, leader_address=resolution.address),
            resolution.kind)
        print(f"[leader] {resolution.address}（來源 {resolution.source}"
              f"／kind {resolution.kind}）")

    # 網路依賴延後到這裡才 import/建構（import 階段零網路）。
    from hyperliquid.info import Info

    from spark.exchange.hyperliquid import HyperliquidAdapter

    info = Info(settings.api_url, skip_ws=True)

    if args.status:
        adapter = HyperliquidAdapter(network, info=info, exchange=None)
        _print_status(adapter, user_addr, copy_settings, state_root)
        return

    if live:
        _print_live_warning(network, copy_settings)
        # 再驗 env 確實存在（防 from_env 注入路徑與 os.environ 不一致的漂移）。
        raw = (os.environ.get("COPY_LIVE_TRADING") or "").split("#", 1)[0].strip()
        if raw.lower() != "true":
            print("live 模式要求環境變數 COPY_LIVE_TRADING=true 確實存在，中止。")
            raise SystemExit(2)
        from hyperliquid.exchange import Exchange

        ks = select_keystore()
        signer = ks.get_agent_signer(account_id)
        adapter = HyperliquidAdapter(
            network, info=info,
            exchange=Exchange(signer, settings.api_url, account_address=user_addr))
    else:
        ks = None
        signer = None  # shadow/dry 零 Keychain
        adapter = HyperliquidAdapter(network, info=info, exchange=None)

    ex = ActionExecutor(
        adapter, signer, BuilderCode(b=builder_addr, f=settings.f),
        live=live, my_address=user_addr, settings=copy_settings,
        virtual_book=VirtualBook() if args.shadow else None)
    state = ReconcileState()

    mode = "LIVE" if live else ("SHADOW" if args.shadow else "DRY-RUN")
    print(f"[{mode}] network={network} leader={copy_settings.leader_address} "
          f"me={user_addr} interval={copy_settings.interval_s}s")

    shadow_dir = state_root / "var" / "copytrade" / "shadow"
    # 每 cycle 重新解析 leader：客戶換 leader 不必重啟服務、不必給 web 層提權；
    # transient 失敗沿用上一個已驗證值＋critical（refresh() 不 raise，跟單不中斷）；
    # **撤銷**（enabled=false／條目被移除）則走 on_revoked 受控收尾並回 None。
    # 不變式：走到這裡代表 args.status 為 False（--status 早已 return），所以上面的
    # `if not args.status` 區塊必定執行過、resolution 必非 None。這個不變式目前只靠
    # 「--status 提前 return」維持——把它寫成 assert，讓未來有人在中間插入新分支時
    # 是在這裡炸掉，而不是把 None 餵進 LeaderWatch 後在第一輪 refresh 才神祕失敗。
    assert resolution is not None
    watch = LeaderWatch(resolution, resolve_leader_fn, notifier,
                        on_revoked=make_revocation_wind_down(
                            adapter, ex, notifier, state_root))
    capital_applier = make_capital_settings_applier(
        account_id=account_id, notifier=notifier, state_root=state_root)
    risk_applier = make_risk_settings_applier(
        account_id=account_id, notifier=notifier, state_root=state_root)
    referral_applier = make_referral_applier(
        account_id=account_id, settings=copy_settings, adapter=adapter,
        notifier=notifier, live=live)
    # ⭐ Task 15 kill switch 第二級（平倉並撤銷）：重用 make_revocation_wind_down，
    # 只換 reason——同一條收尾路徑，不新造平倉邏輯（見該函式 docstring）。
    close_all_applier = make_close_all_applier(account_id=account_id, notifier=notifier)
    owner_close_wind_down = make_revocation_wind_down(
        adapter, ex, notifier, state_root, reason=REASON_OWNER_CLOSE)
    # 代理授權到期前 15 分鐘自動平倉（plan 2026-12-24 U5／D13）：同一條收尾路徑，換 reason。
    expiry_wind_down = make_revocation_wind_down(
        adapter, ex, notifier, state_root, reason=REASON_AGENT_EXPIRY)
    # 第一級（暫停）：純讀檔閉包，見 make_pause_reader docstring。
    pause_reader = make_pause_reader(account_id=account_id, user_addr=user_addr)
    publish_hb = make_heartbeat_publisher(account_id=account_id,
                                          state_root=state_root)
    # 代理授權監看（plan 2026-12-24 T5）：不適用（dry／shadow／非 EnvFileKeyStore）→ None，
    # 此時 cycle() 對它的每一處引用都被 `if agent_watch` 跳過，行為與以前相同。
    agent_watch = make_agent_watch(
        ks=ks, account_id=account_id, user_addr=user_addr, signer=signer,
        adapter=adapter, ex=ex, notifier=notifier, state_root=state_root)
    # 上一輪有寫入被交易所以「代理不存在」類片語拒絕 → 下一輪強制查鏈上（D10）。
    agent_force = [False]
    # R28：連續多輪確認帳戶清空的記憶體狀態（重啟＝從 0 重來）。
    confirm_expiry_flat = ExpiryFlatConfirmer(adapter, ex, state_root)

    def cycle():
        # ⭐ 心跳的本輪快照。每個出口在 return 之前更新它，`finally` 統一發布一次
        # ——包含例外離開的那條路徑（`result` 的初值就是 error，所以「引擎炸了」
        # 這件事本身也會被發布出去，而不是變成一段沉默）。
        # `settings` 與 `capital` **一起**在同一行設定：來源標記必須與本輪真正用來
        # 下單的那組值出自同一次求值（工程原則 1，見 CapitalSettingsApplier.last_applied）。
        hb = {"leader": None, "settings": None, "capital": None, "risk": None,
              "result": "error", "detail": "本輪未完成（例外中斷）", "agent": None}
        try:
            # ⭐ 代理授權監看（D6）：只偵測、告警、換金鑰；**不影響 run_cycle 是否被呼叫**。
            # tick 絕不 raise。
            agent_view = agent_watch.tick(force=agent_force[0]) if agent_watch else None
            agent_force[0] = False
            hb["agent"] = agent_watch.snapshot() if agent_watch else None
            # ⭐ U5：到期前 15 分鐘平倉停跟／續簽後解鎖。**不 return**：下面 `run_cycle`
            # 開頭的 `is_tripped` 短路會自然接手（與 owner_close 同一個設計理由）。
            if agent_watch is not None:
                handle_agent_expiry(agent_view, state_root=state_root, notifier=notifier,
                                    wind_down=expiry_wind_down,
                                    now_ms=int(_now_s() * 1000),
                                    flatten_enabled=copy_settings.agent_expiry_flatten)
                # R25／R28：靜音只建立在交易所讀到的事實上——鎖已完成但尚未確認清空時，
                # 這裡每輪讀一次；連續三輪都讀到「無部位、無掛單」才寫標記，其餘維持大聲。
                confirm_expiry_flat()
            res = watch.refresh()
            if res is None:
                # leader 已被撤銷、收尾已執行（或已大聲失敗）→ 本輪起零交易動作。
                # 刻意不倚賴「trip 寫了 ARM 檔所以 run_cycle 會自己短路」：ARM 寫入失敗時
                # 那個短路不存在，而「停止開新倉」不能建立在另一個動作成功的前提上。
                hb["result"] = "revoked"
                hb["detail"] = "leader 已被撤銷，收尾已執行；本輪起零交易動作"
                return tripped_report()
            hb["leader"] = res
            # ⭐ Task 15 kill switch 第二級：owner 簽章的「平倉並撤銷」請求，優先序
            # 緊接在 leader 撤銷之後（同一種「客戶／治理層主動要求退出」，見
            # loop.py 檔頭對三道閘門優先序的說明）。刻意**不**在此提前 return——
            # `wind_down()` 成功會寫下 ARM 檔，下面 `run_cycle` 開頭的 `is_tripped`
            # 短路會自然接手（結構性冪等，不必在這裡另開一條「本輪已收尾」分支）。
            if close_all_applier is not None:
                close_all_applier.consume(state_root, owner_close_wind_down)
            # 位址沒變就沿用同一個 settings 物件（避免每輪無謂重建）；變了才 replace，
            # 讓 run_cycle 的 leader 讀取與本輪解析結果同源（工程原則 1）。
            # ⭐ vault 保護**每輪**按本輪解析出的 kind 重套（引擎自衛的不可繞過
            # 執行點：簽章換 leader 不會重寫 env，watcher 那層對它是盲的）。
            # apply_vault_policy 對 standard 回原物件、對已套用者 idempotent，
            # 「沒變就不重建」的性質保持不變；仍是單一設定物件，無中間變數逃逸。
            cs = apply_vault_policy(
                copy_settings if res.address == copy_settings.leader_address
                else replace(copy_settings, leader_address=res.address),
                res.kind)
            # ⭐ 資金設定疊在**已解析 leader 的** settings 之上。順序與換 leader 無關
            # （兩者改的是不同欄位），但擺在後面讓「本輪最終用的 settings」只有一個
            # 產生點——中間插一個 run_cycle 就會出現兩個都自稱是本輪設定的物件。
            if capital_applier is not None:
                try:
                    cs = capital_applier.effective(cs)
                except CapitalSettingsUnavailable:
                    # ⭐⭐ 帳本遺失／讀不到／內容超界 ⇒ **本輪零交易動作**，
                    # 絕不用 env 預設值繼續跑。applier 已發過指名事件的 critical。
                    # 退回預設是一次沒有客戶授權的曝險變更，而且全程安靜——這正是
                    # 整個模組要防的事（見 capital_settings_apply 檔頭）。
                    hb["detail"] = ("資金設定無法判定（帳本遺失／讀不到／內容超界），"
                                    "本輪零交易動作")
                    return tripped_report()
            # ⭐ 客戶簽章的風控設定（2026-07-30）。兩件事的順序是刻意的：
            # (1) 先消化「立即解除熔斷」請求——它必須在 run_cycle 的 kill switch
            #     短路**之前**發生，否則客戶按下恢復之後還要白白多等一輪
            #     （沿 loop.run_cycle 把 auto_rearm 排在 is_tripped 之前的同一個理由）。
            # (2) 再套用門檻，疊在資金設定之後，讓「本輪最終用的 settings」只有一個
            #     產生點。本 applier **絕不 raise**（風控管線失效的安全方向是沿用
            #     現狀，見 risk_settings_apply 檔頭），所以這裡沒有 except 分支。
            if risk_applier is not None:
                risk_applier.consume_unlock_request(state_root)
                cs = risk_applier.effective(cs)
            # ⭐ Task 15 kill switch 第一級（暫停）：疊在最後，讓「本輪最終用的
            # settings」仍只有一個產生點（同資金/風控設定的既有順序理由）。
            # `pause_reader` 內部對 IO 錯誤 fail-safe 視為暫停（見 pause_flag.py）。
            if pause_reader is not None:
                cs = replace(cs, paused=pause_reader(notifier))
            hb["settings"] = cs
            hb["capital"] = (capital_applier.last_applied
                             if capital_applier is not None else None)
            hb["risk"] = (risk_applier.last_applied
                          if risk_applier is not None else None)
            # ⭐ 客戶簽章的推薦碼 opt-in（2026-09-19）：不疊在 `cs` 上、不影響下單
            # 邏輯，純粹是「有沒有一筆待送出的 setReferrer」的旁路動作，所以擺在
            # settings 的產生點之後、`run_cycle` 之前——本輪最終用的 settings 仍只
            # 有一個產生點。`apply_once` 絕不 raise（見 referral_apply 檔頭）。
            if referral_applier is not None:
                referral_applier.apply_once()
            start = len(ex.records)
            try:
                report = run_cycle(adapter, ex, cs, notifier, state, state_root)
                if args.shadow:
                    _append_shadow(ex.records[start:], shadow_dir)
                if agent_watch is not None and agent_rejected_in(ex.records[start:]):
                    agent_force[0] = True
            finally:
                # ⭐ U5 第二次判定（plan R14／Task 10-fix1 F2）：開頭那次只看得到「進 cycle 時」
                # 的鎖。帶著別種原因的鎖（回撤／成本熔斷）進入平倉視窗時，開頭那次因 `is_tripped`
                # 而略過觸發；之後 `risk_applier.consume_unlock_request` 或 `run_cycle` 內的
                # `auto_rearm_if_cooled_down` 可能在同一輪把鎖解開並照常跟單——最後 15 分鐘內
                # 開了新倉，最壞（解鎖落在到期前最後一輪）新倉在授權失效後無人管理。`run_cycle`
                # 不得改（plan §4），所以在它之後再判一次：此輪若有新倉，當輪就收掉並上
                # `agent_expiry` 鎖。`handle_agent_expiry` 冪等（已上鎖不重複平倉、視窗外不動作、
                # 同一個 agent_view），`now_ms` 重取牆鐘。殘留（接受）：`run_cycle` 執行期間剛好
                # 跨過到期時刻時，這裡已不在視窗內。
                # ⭐ 第二輪審核 S-1（Task 10-fix2 G4）：放在 `finally`——`run_cycle` 在「解鎖、下單」之後才拋例外時，
                # 這次判定也要跑（否則新倉要等下一輪開頭才被收，若這輪就是到期前最後一輪，
                # 新倉就無人管理）。`handle_agent_expiry` 絕不 raise，所以不會蓋掉
                # `run_cycle` 的原例外；例外照常往外傳到外層 `finally` 發心跳。
                if agent_watch is not None:
                    handle_agent_expiry(agent_view, state_root=state_root, notifier=notifier,
                                        wind_down=expiry_wind_down,
                                        now_ms=int(_now_s() * 1000),
                                        flatten_enabled=copy_settings.agent_expiry_flatten)
            # 三種正常結局分開回報：`tripped`（kill switch 已跳，零動作）、`ok`
            # （本輪真的下了單）、`no_action`（跑完但無事可做——絕大多數 cycle）。
            # 合成一個「成功」會讓面板分不出「引擎在跟單」與「引擎已熔斷但還活著」。
            # `getattr` 而非 `report.tripped`：心跳是可觀測性，不得因為 run_cycle 改了
            # 回傳型別（或測試替身回了別的東西）而把跟單這一輪打成 AttributeError。
            hb["result"] = ("tripped" if getattr(report, "tripped", False)
                            else "ok" if len(ex.records) > start else "no_action")
            hb["detail"] = getattr(report, "skip_detail", None)
            if (agent_view is not None and agent_view.status == "unauthorized"
                    and hb["result"] != "tripped"):
                hb["result"] = "agent_unauthorized"
                hb["detail"] = "代理授權不在鏈上（已到期或被取代），寫入會被交易所拒絕"
            return report
        finally:
            if publish_hb is not None:
                publish_hb(leader=hb["leader"], settings=hb["settings"],
                           applied_capital=hb["capital"], applied_risk=hb["risk"],
                           result=hb["result"], detail=hb["detail"],
                           agent=hb["agent"])

    if args.once:
        print(cycle())
        return
    main_loop(cycle, copy_settings, notifier)


if __name__ == "__main__":
    main()
