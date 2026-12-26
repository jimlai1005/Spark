# 代理授權到期：180 天、到期監控、儀表板一鍵續簽 Implementation Plan

> **For agentic workers:** 逐 task 由主線程派工（`builder`／`reviewer`），只讀本檔；plan 沒涵蓋的決策先回報主線程，不得自行決定。
> 狀態（2026-12-24）：**已完成、已合併、已部署**——五輪審核收斂（0 Critical／0 Warning）後使用者同意部署（U7）；main ff 到 `daa9f74` 並 push，13:37–13:45 UTC 整包部署到正式機（記錄：`deploy/RUNBOOK.md` 附錄 B 最末一則）。分支 `feat/agent-expiry-renewal` 已併入 main。進度見檔尾 §9。
> 追加（2026-12-26）：U8「到期鎖定期間的 Telegram 訊息合成一則、每天一次、最多三則」——Task 11 至 11-fix4，五輪審核收斂（0 Critical／0 Warning），分支 `fix/agent-expiry-lock-alerts` 已併入 main（`dbacc52`）並 push；2026-12-26 14:30–14:38 UTC 七檔熱修部署到正式機（記錄：`deploy/RUNBOOK.md` 附錄 B 最末一則）。
> 先前狀態：使用者已確認、同意派工（原話「其他沒問題了，可以派工」；同時追加 U5、U6）。

**Goal:** Hyperliquid 代理授權到期不再無聲斷跟單：新授權一律 180 天、引擎會發現並告警、到期前 15 分鐘自動平倉停跟（不留無人管理的部位）、儀表板「策略狀態」顯示到期日並可一鍵續簽（續簽不中斷跟單、不重啟引擎）。

**Architecture:** 續簽＝換一把新代理金鑰、用鏈上同名取代舊的（HL 不接受同一把位址提前續簽，見 §1）。金鑰服務新增「預備金鑰／轉正」；引擎每輪以鏈上 `extraAgents` 為唯一真相，在「使用中／正式檔／預備檔」三把候選中換用有授權的那一把（進程內換簽章者，不重啟）。API 以同一個純函式模組解讀 `extraAgents`，供儀表板顯示與轉正判定。

**Tech Stack:** Python 3.11、uv、pytest（全離線，autouse socket-ban）、hyperliquid-python-sdk、FastAPI、Next.js＋vitest。

---

## 1. 背景與證據

事故：`0x438B…dce9`（unit `f438b3…`）的 filet 代理授權約 2026-12-21 03:19 UTC 到期，引擎照常運轉、心跳 `last_cycle: ok`、告警 0，12-23 08:01 UTC leader 開 SOL 多單沒被鏡射；使用者自己發現。12-23 18:53 UTC 使用者到 HL 官網重簽後 7 秒恢復。

實測事實（以下每一條都是真實回應，不是文件推論）：

| # | 事實 | 來源 |
|---|---|---|
| E1 | 具名代理不帶 `valid_until` → 效期**恰好 90 天** | 測試網探針：`extraAgents` 回 `days_left=90.0`；主網 `0x6b3e7…` 09-28 14:45 授權、`validUntil`=12-27 14:45:09 UTC |
| E2 | `agentName="<名> valid_until <epoch ms>"` 可設到期；鏈上 `name` 只留 `<名>` | 主網 12-23 使用者簽的 `'Filet valid_until 1813604030960'` → `extraAgents` 回 `{'name':'Filet','address':'0x8497…','validUntil':1813604030960}` |
| E3 | `valid_until` 超過現在＋180 天 → 被拒，錯誤字串是誤導性的 `Agent valid_until already expired.` | 測試網探針 P4 |
| E4 | **授權仍有效時，重簽同一把位址（同名或異名）→ 被拒 `Extra agent already used.`** | 測試網探針 P2、P3 |
| E5 | 新位址＋同名 → 接受；舊位址立刻失效；`extraAgents` 只剩新的 | 測試網探針 P5 |
| E6 | 被取代的舊代理送單，錯誤字串有兩種：`Must deposit before performing actions. User: 0x…`（剛被取代時）與 `User or API Wallet 0x… does not exist.` | 測試網探針 P5、P6 |
| E7 | 取代後立刻再取代一次 → 被拒 `User has pending agent removal`（持續多久未量） | 測試網探針二 [4] |
| E8 | 掛單不受代理取代影響（掛單屬於帳戶，不屬於代理） | 測試網探針二 [3] |
| E9 | 到期後重簽同一把位址 → 接受 | 主網 12-23 `0x8497…` |
| E10 | 到期的代理不再出現在 `extraAgents`（查不到到期日） | 主網 12-23 到期後查詢回空清單 |
| E11 | `extraAgents` 回應欄位名 `name`／`address`／`validUntil`（ms） | E1、E2 的真實回應 |
| E12 | 先以 `approveAgent(agentAddress=0x000…000, agentName=<名>)` 移除、8 秒後重簽**同一把位址**（新名、新 `valid_until`）→ 接受。即「兩次簽章、同一把金鑰」也是可行的續簽路徑；本 plan 不採用（兩次簽章之間若中斷，follower 會落在無授權狀態），僅記錄。 | 主網 12-23 19:24:36／19:24:44 UTC，`0x438B…` 使用者在 HL 官網把 `Filet` 改回 `filet`；現況 `filet`／`0x8497…`／到期 2027-06-21 19:24:40 UTC |

探針腳本（測試網專用、不印金鑰）在 session scratchpad，T8 會把它轉成 repo 內的整合測試。

## 2. 使用者裁決（2026-12-24）

| # | 裁決 |
|---|---|
| U1 | 續簽機制＝**換新金鑰續簽**（到期前隨時可續、不中斷）。 |
| U2 | Telegram 告警：到期前 **14／7／3／1 天**各一次＋到期（授權不在鏈上）當下嚴重告警。 |
| U3 | 儀表板「策略狀態」卡：**到期日常駐**；「重新授權」按鈕**剩 ≤30 天或已到期才出現**。不放紅框警示，只用數字變色（沿 2026-09-29 裁決）。 |
| U4 | `0x6b3e7…c232c`（12-27 14:45 UTC 到期）不趕本功能，到期後由錢包主人到 HL 官網手動重簽。 |
| U5 | **到期前 15 分鐘自動平掉所有倉位並停止跟單**，避免授權失效後留下無人管理的部位。 |
| U6 | 儀表板「策略狀態」卡要記載 U5，但不佔版面：用 hover／點擊才展開的提示，不整句常駐。 |
| U7 | （審核收斂後）**同意部署、合併並 push、更新文件**（原話「看起來沒問題啊，部署上正式吧，然後幫我合併上傳git，更新文件」）。主線程據此採用結案報告中的建議與現狀：兩顆引擎（含 `0x6b3e7…c232c`）一起升級（取代 U4 的「不趕」——它現在受 U5 保護，12-27 14:30 UTC 前未續簽會自動平倉停跟）；R20、R21 兩個行為保留；到期停跟時的一行中性說明保留；`agent_expiry` 鎖期間既有 TG 訊息文字不改（仍不動 `loop.py`）。後四項使用者沒有逐項回覆，是依「看起來沒問題」沿用現狀，之後要改再另開 task。 |
| U8 | （部署後，2026-12-25）確認 U7 沿用的三項：兩顆引擎一起升級、R20／R21 兩個按鈕行為保留、到期停跟時那一行中性說明留下。並要求**把到期鎖定期間的 Telegram 訊息改掉**：原本每 15 分鐘重複的兩則（「只能人工處理」「re-arm＝人工刪除該檔」）→ **合成一則、每天一次、只出現三天，之後不再出現**（原話「合成一則，每天一次。只出現三天就好。後面就不用再出現了。」）；審核通過後**直接部署**。此項解除 §4「不動 `loop.py`／既有熔斷路徑」的限制，範圍僅限 Task 11 列出的改動。 |

## 3. 主線程設計決定（實作不得更動；有疑義回報）

| # | 決定 |
|---|---|
| D1 | 效期＝簽 payload 當下＋180 天−1 小時（E3 的安全邊際）。新用戶 onboarding 與續簽同一個函式產生。 |
| D2 | 續簽**一律換新位址**（含已到期的情況），不走「同位址重簽」——單一路徑，且避開 E4。onboarding 精靈的既有卡片（未授權時同位址簽）維持原行為，只多帶 `valid_until`（E9 證實可行）。 |
| D3 | 續簽用的名字＝**鏈上目前登記在我方代理位址上的 `name`**（例：`0x438B…` 是 `Filet`）；查不到（已到期）才用 `cfg.agent_name`。理由：同名才會取代舊的（E5），否則舊金鑰會多活到它自己的到期日。 |
| D4 | **鏈上 `extraAgents` 是授權的唯一真相**。引擎與 API 都用 `spark/agent_authz.py` 的同一個解析函式（工程原則 1）。 |
| D5 | **讀不到 ≠ 未授權**：`extraAgents` 讀取失敗一律是 `unknown`，沿用上一次已知狀態，不告警「已到期」、不顯示「已到期」、不換金鑰。 |
| D6 | 引擎在「未授權」狀態下 **`run_cycle` 行為不變**（照跑，寫入被交易所拒絕——這是 12-21～12-23 的既有行為，已知無副作用）；本 plan 只加偵測、告警、心跳與換金鑰。理由：跳過 `run_cycle` 會造成權益樣本缺口，恢復後對回撤熔斷的影響未驗證，不在本次引入。 |
| D7 | 引擎換金鑰在**進程內**完成（換 SDK `Exchange.wallet` 與 `ActionExecutor._signer`），不重啟——重啟第一輪會重算倍率。 |
| D8 | 引擎候選金鑰三把：使用中（記憶體）、正式檔 `agent.key`、預備檔 `agent.next.key`。使用中有授權就不動；否則依序試正式檔、預備檔，哪把在 `extraAgents` 裡就換哪把；都不在＝未授權。涵蓋「API 先轉正、引擎後發現」的競態。 |
| D9 | 轉正（預備檔→正式檔）由 API 在**親自查到預備位址已在鏈上**之後才呼叫金鑰服務；轉正全程 `agent.key` 永遠存在（先硬連結舊檔為 `agent.key.retired-<epoch>`，再 `os.replace`）。舊檔保留不自動刪。 |
| D10 | 引擎查 `extraAgents` 的時機：啟動第一輪；每 600 秒；金鑰檔簽名（`agent.key`／`agent.next.key` 的 inode＋mtime）變了；預備檔 mtime 在 1800 秒內則每輪；本地時鐘已過已知到期時刻；上一輪有寫入被拒且錯誤字串含 E6 兩種片語之一。 |
| D11 | 儀表板四態 `state` 不加第五態（後端註明四態封閉）；另加 `status.agent` 區塊，前端在 `agent.authorized === false` 且 `state` 為 `following` 或 `halted` 時把標籤顯示為「授權已到期」（U5 上線後，到期時 `state` 通常已是 `halted`）。 |
| D12 | 儀表板的到期資訊由 **API 即時查鏈上**（每帳號 300 秒行程內快取，續簽確認時清除），不讀心跳；心跳的 `agent` 區塊只給 `/api/ops/health` 與除錯用。 |
| D13 | U5 的平倉**重用 `killswitch.trip`**（`make_revocation_wind_down` 換 `reason`），不新造平倉邏輯——trip 的順序（先寫鎖→撤單→reduce-only 全平→覆寫鎖→告警）是既有紅線。新 reason 常數 `REASON_AGENT_EXPIRY = "agent_expiry"`，**不進** `_AUTO_REARM_REASONS`／`_MANUAL_REARM_REASONS`（冷靜期到了不解鎖、客戶的「立即恢復」也不解鎖——唯一的解法是續簽）。 |
| D14 | 觸發條件：使用中代理的已知到期時刻 `vu` 滿足 `0 < vu − now ≤ 900 秒`，且尚未熔斷。觸發前**先強制重查一次鏈上**：若換到新金鑰或到期日已延後 → 不平倉；若重查失敗（unknown）→ **照上一次成功讀到的 `vu` 執行**（到期時刻是該位址的鏈上常數，只會被「換新位址」取代，而那種情況下舊金鑰的平倉會被交易所拒絕、不造成傷害）。`vu − now ≤ 0`（已過期）不觸發——已無法下單。沒有倉位也照樣寫鎖：最後 15 分鐘不得再開新倉。 |
| D15 | 解鎖條件：鎖的 reason 是 `agent_expiry`，且本輪授權判定為 `authorized`、`vu − now > 900 秒`（即已續簽）→ 自動刪鎖、`notifier.info`，下一輪起照常跟單（會依 leader 現況重新建倉）。不清任何高水位（與回撤無關）。 |
| D16 | U5 有 env 關閉開關 `COPY_AGENT_EXPIRY_FLATTEN`（缺省＝開；設 `false` 關，沿 `COPY_MIRROR_TRIGGERS` 的寫法）。理由：這是新增的自動平倉，出問題時要能不重新部署就關掉。 |

## 4. 不做（範圍外，請勿順手改）

- 不改 `run_cycle`、`orders.py`、`positions.py`、成本熔斷的任何交易邏輯（D6）。kill switch 只做 Task 5A 列出的三件事（新 reason 常數、解鎖函式、觸發接線），**不得更動 `trip` 的步驟順序與既有 rearm 邏輯**。
- 不做「所有被拒訂單都告警」（scout 確認被拒單目前只進 `ActionRecord`）——另案；本 plan 只認 E6 兩種片語當加速觸發。
- 不給客戶發通知（email 等）；Telegram 是營運者通道。
- 不改 `/api/onboard/status` 的欄位與 `agent_approved` 語意；不改 settings 頁。
- 不自動刪 `agent.key.retired-*`；不做金鑰定期輪替。
- 不碰 `/Users/jim/projects/hl-copytrader`；不讀、不印任何 `.env*`；私鑰不得出現在 log／repr／例外訊息／回應／心跳。
- 不部署。部署是 T10 之後使用者另行同意的事。

## 5. 檔案結構

| 檔案 | 動作 | 責任 |
|---|---|---|
| `src/spark/agent_authz.py` | 新增 | 純函式：解析 `extraAgents`、效期計算、帶到期的名字、剩餘天數。引擎與 API 共用。 |
| `src/spark/exchange/base.py`、`hyperliquid.py`、`fakes.py` | 修改 | `query_agents`、`rebind_agent_signer`；`query_agent_addresses` 改為委派。 |
| `src/spark/publicapi/hl.py` | 修改 | `agents()`；`agent_addresses()` 改為委派。 |
| `src/spark/publicapi/approvals.py` | 修改 | `build_approve_agent` 的 `agent_name` 由呼叫端傳入已帶到期的字串（函式本身不變），新增測試釘住格式。 |
| `src/spark/keystore/envfile.py` | 修改 | 預備檔讀寫、轉正、金鑰檔簽名。 |
| `src/spark/keysvc/protocol.py`、`server.py`、`client.py` | 修改 | 新操作 `stage`／`staged_address`／`promote`。 |
| `src/spark/copytrade/agent_watch.py` | 新增 | 引擎的授權監看：純判定函式＋`AgentWatch`（依賴全注入）。 |
| `src/spark/copytrade/executor.py` | 修改 | `ActionExecutor.rebind_signer`。 |
| `src/spark/filet/engine_health.py` | 修改 | 心跳加 `agent` 頂層欄位。 |
| `scripts/run_copytrade.py` | 修改 | 建 `AgentWatch`、每輪 `tick`、心跳結果覆寫。 |
| `src/spark/publicapi/app.py` | 修改 | 續簽兩個端點、儀表板 `status.agent`、轉正與 DB 自癒、onboarding payload 帶到期。 |
| `web/src/lib/api.ts`、`copy.ts` | 修改 | 型別、兩個呼叫、雙語文案。 |
| `web/src/lib/useSignTypedData.ts` | 新增 | 從 `StepSign.tsx` 抽出的 `eth_signTypedData_v4` 包裝。 |
| `web/src/components/dashboard/AgentAuthRow.tsx` | 新增 | 到期日列＋續簽按鈕與流程。 |
| `web/src/components/dashboard/InfoHint.tsx` | 新增 | hover／focus／點擊才展開的說明提示（U6）。 |
| `src/spark/copytrade/killswitch.py`、`config.py` | 修改 | `agent_expiry` reason、續簽後解鎖、`COPY_AGENT_EXPIRY_FLATTEN`（Task 5A）。 |
| `web/src/components/dashboard/StatusCard.tsx`、`web/src/components/wizard/StepSign.tsx` | 修改 | 掛入新列與標籤覆寫；改用抽出的 hook。 |
| `tests/integration/test_agent_rotation_testnet.py` | 新增 | 測試網端到端（`integration` 標記，預設跳過）。 |
| `deploy/RUNBOOK.md`、`docs/architecture.md` | 修改 | 部署順序、手動救援、名詞。 |

## 6. Tasks

共同規則：TDD（先寫失敗測試）；每個 task 結束跑該 task 的驗收指令＋`uv run ruff check src tests scripts`，全綠才 commit（`feat:`／`test:`／`docs:` 一行）；內部一律 Decimal（本 plan 幾乎不涉及金額）；回報格式見檔尾。

### Task 1 `@inline`：`agent_authz.py` 與兩個讀取端

**Files:** Create `src/spark/agent_authz.py`、`tests/test_agent_authz.py`；Modify `src/spark/exchange/base.py`（`query_agent_addresses` 在 :187 附近）、`src/spark/exchange/hyperliquid.py:116-121`、`src/spark/exchange/fakes.py:91`、`src/spark/publicapi/hl.py:450-453`、`tests/publicapi_helpers.py:193`。

`src/spark/agent_authz.py` 的公開介面（照抄簽名）：

```python
DAY_MS = 86_400_000
AGENT_VALIDITY_MS = 180 * DAY_MS
AGENT_VALIDITY_MARGIN_MS = 3_600_000
ALERT_THRESHOLDS_DAYS = (14, 7, 3, 1)
RENEW_BUTTON_DAYS = 30

@dataclass(frozen=True)
class AgentApproval:
    address: str               # 小寫
    name: str                  # 鏈上登記名（不含 valid_until 後綴）；缺漏為 ""
    valid_until_ms: int | None

def parse_extra_agents(raw: object) -> list[AgentApproval]: ...
def find_agent(agents: list[AgentApproval], address: str) -> AgentApproval | None: ...
def approval_valid_until_ms(now_ms: int) -> int: ...          # now + 180d − 1h
def agent_name_with_expiry(name: str, valid_until_ms: int) -> str: ...   # f"{name} valid_until {ms}"
def days_left(valid_until_ms: int, now_ms: int) -> int: ...   # floor；已過期回負數
```

規則：`parse_extra_agents` 對非 list 輸入 `raise ValueError`（不得回空清單——空清單的意思是「沒有任何授權」）；list 內缺 `address` 的元素略過；`validUntil` 不是 int 時 `valid_until_ms=None`；`bool` 不算 int。`find_agent` 兩側都轉小寫比對。

讀取端：
- `ExchangeAdapter.query_agents(self, user: str) -> list[AgentApproval]`（Protocol＋`HyperliquidAdapter`＋fake）。`HyperliquidAdapter.query_agent_addresses` 改成 `[a.address for a in self.query_agents(user)]`。fake 以既有的位址清單組出 `AgentApproval`，並新增可設定 `valid_until_ms` 與 `name` 的欄位。
- `HLGateway.agents(self, user: str) -> list[AgentApproval]`；`agent_addresses` 同樣改為委派。`tests/publicapi_helpers.py` 的 fake 同步。

測試（`tests/test_agent_authz.py`，至少）：E2 的真實回應 `[{"name":"Filet","address":"0x8497c37334049b35166dba9d876c0efc6ae42a67","validUntil":1813604030960}]` 解析結果；空 list → `[]`；`None`／dict → `ValueError`；`approval_valid_until_ms(0) == 180*DAY_MS - 3_600_000`；`agent_name_with_expiry("filet", 1813604030960) == "filet valid_until 1813604030960"`；`days_left` 在剛好整數天、差 1ms、已過期三個邊界；`find_agent` 大小寫。

**驗收：** `uv run pytest tests/test_agent_authz.py tests/test_publicapi_hl.py tests/test_hyperliquid_adapter.py tests/test_base_types.py tests/test_onboarding.py -q` 全綠；`rg -n '"extraAgents"' src` 只剩 `hyperliquid.py` 與 `publicapi/hl.py` 各一處，且兩處都把回應交給 `parse_extra_agents`。

### Task 2 `@inline`：授權 payload 帶 180 天到期（onboarding）

**Files:** Modify `src/spark/publicapi/app.py:5143-5158`（`payload_approve_agent`）；Test `tests/test_api_payload.py`、`tests/test_publicapi_approvals.py`。

`payload_approve_agent` 改成：`agent_name=agent_name_with_expiry(cfg.agent_name, approval_valid_until_ms(int(now_fn() * 1000)))`（`now_fn` 是 `create_app` 既有的注入時鐘，`app.py:1395`）。回應多一個鍵 `"valid_until": <ISO8601 UTC 字串>`。`build_approve_agent` 簽名不變。

測試：以固定 `now_fn` 斷言 typed data 的 `message.agentName` 逐字等於 `"filet valid_until <預期 ms>"`；`tests/test_publicapi_approvals.py` 新增一個簽章往返測試，名字帶 `valid_until` 後綴時 recover 仍等於簽章者（釘住 SDK sign types 對含空白的字串無特例）。既有釘 `agentName == "filet"` 的斷言（`tests/test_api_payload.py:38` 附近）改為新格式；`cfg.agent_name == "filet"`（`tests/test_publicapi_config.py:59`）不動。前端 `web/src/lib/hl.test.ts:42` 的 `agentName: "filet"` 是 fixture，不需改。

**驗收：** `uv run pytest tests/test_api_payload.py tests/test_publicapi_approvals.py -q` 全綠。

### Task 3 `@inline`：金鑰庫與金鑰服務的預備金鑰／轉正

**Files:** Modify `src/spark/keystore/envfile.py`、`src/spark/keysvc/protocol.py`、`server.py`、`client.py`；Test 沿既有 keystore／keysvc 測試檔（先 `rg -l "EnvFileKeyStore|handle_generate" tests` 找到）。

`EnvFileKeyStore` 新增（預備檔路徑 `<root>/<account_id>/agent.next.key`，權限與既有 `agent.key` 相同：目錄 700、檔 600、讀取時同樣檢查權限）：

```python
def stage_agent_key(self, account_id: str, private_key: str) -> None      # O_EXCL，存在即 FileExistsError
def get_staged_agent_signer(self, account_id: str)                         # 無檔回 None；權限不安全照既有方式 raise
def touch_staged(self, account_id: str) -> None                            # os.utime；無檔 raise KeyError
def promote_staged(self, account_id: str, now_s: float) -> None            # 無預備檔 raise KeyError
def key_files_signature(self, account_id: str) -> tuple                    # ((ino, mtime_ns)|None, (ino, mtime_ns)|None)
def staged_mtime_s(self, account_id: str) -> float | None
```

`promote_staged` 的步驟順序是規格的一部分（D9）：若 `agent.key` 存在 → `os.link(agent.key, agent.key.retired-<int(now_s)>)`；然後 `os.replace(agent.next.key, agent.key)`。任何一步失敗都往外拋，且此時 `agent.key` 仍是舊檔。

金鑰服務新增三個操作（協定仍是一行 JSON；`Response` 不加欄位）：

| op | 行為 | 成功回應 | 失敗 code |
|---|---|---|---|
| `stage` | 無預備檔 → 生成並寫入；已有 → `touch_staged`。**不得**在已有預備檔時重生。 | `agent_address`＝預備位址 | `invalid`／`internal` |
| `staged_address` | 唯讀 | `agent_address`＝預備位址 | `missing`（無預備檔）／`invalid`／`internal` |
| `promote` | `promote_staged` | `agent_address`＝轉正後的正式位址 | `missing`／`invalid`／`internal` |

`protocol.py` 新增 `StageRequest`／`StagedAddressRequest`／`PromoteRequest`（各只有 `account_id`），`encode_request`／`decode_request` 改用「型別↔op 字串」的對照表（五個 op），未知 op 仍 `ValueError`。`server.py` 的分派改查表，移除「不是 generate 就當 address」的 else。`client.py` 新增 `stage(account_id) -> str`、`staged_address(account_id) -> str | None`（`missing` 回 `None`，其餘錯誤拋 `KeysvcError`）、`promote(account_id) -> str`。

測試（至少）：`stage` 兩次回同一位址且第二次 mtime 變新；`promote` 後 `get_agent_signer` 的位址＝原預備位址、預備檔不存在、`agent.key.retired-*` 存在且位址＝原正式位址；在 `os.replace` 被 monkeypatch 成拋例外時 `agent.key` 仍是舊金鑰；無預備檔 `promote` → `missing`；三個 handler 的回應與 `caplog` 全文不含私鑰 hex（沿既有 generate 測試的斷言寫法）；`decode_request` 對未知 op 拋錯；`account_id` 驗證（`validate_account_id`）對三個新 op 都生效。

**驗收：** 該 task 涉及的測試檔全綠；`rg -n "else:\s*$" -A2 src/spark/keysvc/server.py` 不再有「預設當 address」的分支。

### Task 4 `@inline`：`agent_watch.py`（引擎授權監看核心）

**Files:** Create `src/spark/copytrade/agent_watch.py`、`tests/test_agent_watch.py`。本 task 不碰 `run_copytrade.py`。

純函式（照抄簽名與規則）：

```python
CHECK_INTERVAL_S = 600
STAGED_FAST_POLL_S = 1800
UNAUTHORIZED_REALERT_S = 86_400
UNKNOWN_WARN_AFTER = 6
AGENT_REJECT_PHRASES = ("does not exist", "Must deposit before performing actions")   # E6

@dataclass(frozen=True)
class AgentView:
    status: str                    # "authorized" | "unauthorized" | "unknown"
    address: str | None            # 判定後應使用的代理位址（小寫）
    valid_until_ms: int | None
    switch_to: str | None          # None | "active_file" | "staged_file"

def decide(*, agents: list[AgentApproval] | None, in_use: str,
           active_file: str | None, staged_file: str | None) -> AgentView
def due_alert(*, valid_until_ms: int, now_ms: int, sent: frozenset[int]) -> int | None
def should_check(*, now_s: float, last_check_s: float | None, force: bool,
                 signature_changed: bool, staged_mtime_s: float | None,
                 known_valid_until_ms: int | None) -> bool
def is_agent_rejection(error_text: str | None) -> bool
def in_flatten_window(*, valid_until_ms: int | None, now_ms: int) -> bool   # D14：0 < vu − now <= EXPIRY_FLATTEN_LEAD_S*1000
```

另加常數 `EXPIRY_FLATTEN_LEAD_S = 900`。

- `decide`：`agents is None` → `unknown`（`address=in_use`、不換）。`in_use` 在清單 → `authorized`、不換。否則 `active_file`（且 ≠ `in_use`）在清單 → `authorized`、`switch_to="active_file"`。否則 `staged_file` 在清單 → `authorized`、`switch_to="staged_file"`。否則 `unauthorized`（`address=in_use`、`valid_until_ms=None`）。
- `due_alert`：回「剩餘毫秒 ≤ T×DAY_MS 且 T 不在 `sent`」的**最小** T；沒有回 `None`。呼叫端把所有 ≥ 該 T 的門檻一併記為已發（引擎在剩 2 天時啟動只發一則「3 天」，不補發 14、7）。已過期（剩餘 ≤ 0）回 `None`——那是 `unauthorized` 的事。
- `should_check`：任一成立即 True——`last_check_s is None`；`force`；`signature_changed`；`staged_mtime_s` 不為 None 且 `now_s - staged_mtime_s <= STAGED_FAST_POLL_S`；`known_valid_until_ms` 不為 None 且 `now_s*1000 >= known_valid_until_ms - EXPIRY_FLATTEN_LEAD_S*1000`（進入平倉視窗後每輪都查）；`now_s - last_check_s >= CHECK_INTERVAL_S`。

`AgentWatch`（依賴全注入，**`tick` 絕不 raise**）：

```python
class AgentWatch:
    def __init__(self, *, user_address: str, in_use_address: str,
                 query_agents: Callable[[], list[AgentApproval]],
                 load_active: Callable[[], object | None],     # 回 signer（有 .address）或 None
                 load_staged: Callable[[], object | None],
                 key_signature: Callable[[], tuple],
                 staged_mtime_s: Callable[[], float | None],
                 rebind: Callable[[object], None],
                 notifier: Notifier, state_path: Path,
                 now_s: Callable[[], float] = time.time): ...
    def tick(self, *, force: bool = False) -> AgentView: ...
    def snapshot(self) -> dict: ...   # {"known", "status", "address", "valid_until_ms", "checked_at_s"}
```

`tick` 流程：`should_check` 為 False → 回上次的 view。否則呼叫 `query_agents`（例外 → `agents=None`）；只有在 `in_use` 不在清單時才呼叫 `load_active`／`load_staged`（例外視為 `None`，`logger.warning` 不帶路徑以外的細節）；`decide`；`switch_to` 不為 None → `rebind(signer)`、更新 `in_use`、`notifier.info("agent", …)`。`rebind` 拋例外 → 視為未換、`notifier.critical("agent", …, dedup_key="agent_rebind_failed")`。

告警（狀態檔 `state_path`，JSON：`{"valid_until_ms": int|null, "sent": [int], "unauthorized_alerted_at_s": float|null, "unknown_streak": int}`；原子寫入；讀不到或格式壞 → 當成全新狀態，不 raise）：
- `authorized`：`valid_until_ms` 與狀態檔不同 → 重置 `sent`。`due_alert` 有值 → `notifier.warn("agent", text, dedup_key=f"agent_expiring_{T}")`，文字含 `user_address`、到期時刻（UTC ISO）、剩餘天數、「請錢包主人到儀表板『策略狀態』按重新授權」。`unauthorized_alerted_at_s` 清為 null。
- `unauthorized`：`unauthorized_alerted_at_s` 為 null 或距今 ≥ `UNAUTHORIZED_REALERT_S` → `notifier.critical("agent", text, dedup_key="agent_unauthorized")`，文字含 `user_address`、使用中的代理位址、「引擎無法下單，既有部位無人管理；請錢包主人到儀表板按重新授權」。
- `unknown`：`unknown_streak += 1`；等於 `UNKNOWN_WARN_AFTER` 時 `notifier.warn("agent", …, dedup_key="agent_check_unknown")` 一次；其餘不告警，**view 沿用上一次已知的 status**（D5；從未成功過則為 `unknown`）。成功查到就把 streak 歸零。

測試（`tests/test_agent_watch.py`，用 `RecordingNotifier` 與假時鐘；逐條列出的都要有）：
1. `decide` 五種情形（含 `active_file == in_use` 不算可換）。
2. `due_alert`：剩 20 天→None；13.9 天→14；剩 2 天且 `sent` 空→3；剩 2 天且 `sent={14,7,3}`→None；剩 0.5 天→1；已過期→None。
3. `should_check` 六個觸發條件各一＋全不成立。
4. `tick`：授權中→不呼叫 `load_*`、不 rebind。
5. `tick`：使用中不在清單、預備在 → rebind 被以預備 signer 呼叫恰一次、之後 `in_use` 是新位址、再 tick 不重複 rebind。
6. `tick`：使用中不在清單、預備檔已不存在、正式檔是新位址且在清單（D8 競態）→ rebind 正式檔 signer。
7. `tick`：都不在 → `unauthorized`、critical 一則；600 秒後再 tick 不重發；86,400 秒後重發。
8. `tick`：`query_agents` 拋例外 → 不告警、view 沿用上次；連續 6 次 → warn 一則。
9. 14 天門檻只發一次（跨多次 tick）；`valid_until_ms` 改變後重新從 14 開始。
10. 狀態檔損毀 → 不 raise、當全新。
11. `rebind` 拋例外 → critical、`in_use` 不變。
12. `is_agent_rejection`：E6 兩句真實字串為 True；`"Order must have minimum value of $10"`、`None` 為 False。
13. `in_flatten_window`：剩 901 秒 False、900 秒 True、1 秒 True、0 秒 False、已過期 False、`None` False；**單位錯置防呆**：`valid_until_ms` 誤傳成秒（例 `1813605880`）→ False。
14. 門檻告警文字（14／7／3／1 天）都含「到期前 15 分鐘會自動平倉並停止跟單」這句。

**變異證據（judgment.md §2）：** 回報需附三個手動變異各自被哪個測試抓到——(a) `decide` 裡 `in_use in` 改成 `not in`；(b) `due_alert` 改回最大 T；(c) 拿掉 `rebind` 呼叫。

**驗收：** `uv run pytest tests/test_agent_watch.py -q` 全綠；`rg -n "hyperliquid|requests|httpx|open\(" src/spark/copytrade/agent_watch.py` 除狀態檔讀寫外零命中（模組不得直接碰網路或金鑰檔）。

### Task 5 `@inline`：引擎接線、換簽章者、心跳

**Files:** Modify `scripts/run_copytrade.py`（signer 建構在 :704-712、`cycle()` 在 :753-845）、`src/spark/copytrade/executor.py:186`、`src/spark/exchange/hyperliquid.py`、`src/spark/exchange/base.py`、`src/spark/exchange/fakes.py`、`src/spark/filet/engine_health.py`（`HEARTBEAT_FIELDS` :91、`build_heartbeat` :164）、`src/spark/publicapi/ops.py`（`_apply_heartbeat` :396）；Test 沿既有 `run_copytrade`／`engine_health`／`ops` 測試檔。

1. `HyperliquidAdapter.rebind_agent_signer(self, signer) -> None`：~~`self._exchange.wallet = signer`~~（**plan 原文有誤，見 R5**：`self._exchange` 是 `ResilientExchange` 包裝物件，要設在內層 `_ex.wallet` 並讀回驗證）；`self._exchange is None`（shadow／dry）時 `raise RuntimeError`。Protocol 與 fake 同步（fake 記錄被 rebind 的 signer 位址）。先 `rg -n "\.wallet\b" .venv/lib/python3.11/site-packages/hyperliquid/exchange.py | head` 確認 SDK 每次簽章都讀 `self.wallet`（不是建構時快取到別處）；若有第二個持有者，回報主線程，不要自行解法。
2. `ActionExecutor.rebind_signer(self, signer) -> None`：設 `self._signer`。
3. `scripts/run_copytrade.py`：新增 `make_agent_watch(*, ks, account_id, user_addr, signer, adapter, ex, notifier, state_root) -> AgentWatch | None`。只在 `live` 且 keystore 是 `EnvFileKeyStore` 時建立（其餘回 `None`，行為與現在完全相同）。`rebind` 閉包依序呼叫 `adapter.rebind_agent_signer(s)`、`ex.rebind_signer(s)`。狀態檔 `state_root/"var"/"copytrade"/"agent_alerts.json"`。
4. `cycle()`：在 `try:` 內第一行 `agent_view = agent_watch.tick(force=agent_force[0]) if agent_watch else None`，隨即把 `agent_force[0] = False`。`run_cycle` 回來後掃 `ex.records[start:]`，任一筆的 payload `error` 讓 `is_agent_rejection` 為 True → `agent_force[0] = True`（下一輪立即查）。**不改 `run_cycle` 的呼叫與否**（D6）。
5. 心跳：`hb` 多帶 `agent` 快照（`agent_watch.snapshot()`，無 watch 時 `None`）。`run_cycle` 結束設完 `hb["result"]` 之後，若 `agent_view is not None and agent_view.status == "unauthorized"` → `hb["result"] = "agent_unauthorized"`、`hb["detail"] = "代理授權不在鏈上（已到期或被取代），寫入會被交易所拒絕"`。`tripped`／`revoked`／例外路徑不覆寫。
6. `engine_health.py`：`HEARTBEAT_FIELDS` 尾端加 `"agent"`；`build_heartbeat` 與 `make_heartbeat_publisher` 的 `_publish` 多一個關鍵字參數 `agent: dict | None = None`，payload 形狀 `{"known": bool, "status": str|None, "address": str|None, "valid_until_ms": int|None, "checked_at_s": float|None}`（`None` 輸入 → `{"known": False, ...其餘 None}`）。`read_heartbeat` 不動（它不驗欄位集，舊心跳沒有 `agent` 鍵仍可讀）。
7. `ops.py::_apply_heartbeat`：每列多帶 `agent_status`、`agent_valid_until_ms`（心跳無此欄位 → 兩者 `None`）。`app.py:697` 的 `_HEALTHY_CYCLE_RESULTS` 不動（`agent_unauthorized` 不在其中 ⇒ `signal_source_ok` 為 False，這是要的）。

測試（至少）：
- 以 fake adapter＋tmp keystore 跑 `cycle()`：使用中代理不在 fake 的 `extraAgents`、預備檔在 → 該輪之後 fake 記錄到的下單簽章者是預備位址（**斷言下單路徑真的被走到：`len(ex.records) > 0`**）。
- 都不在 → `run_cycle` 仍被呼叫（計數器 = 1）、心跳 `last_cycle.result == "agent_unauthorized"`、`agent.status == "unauthorized"`。
- 上一輪 record 帶 E6 字串 → 下一輪 `tick(force=True)`（以 spy 斷言）。
- shadow／dry → `make_agent_watch` 回 `None`、心跳 `agent.known is False`。
- `build_heartbeat` 的鍵集＝`HEARTBEAT_FIELDS`；心跳通過 `_reject_secret_material`（`agent` 區塊不含 FORBIDDEN_KEY_PARTS 的任何片段）。
- 舊心跳（無 `agent` 鍵）經 `ops._apply_heartbeat` 不拋錯。

**驗收：** `uv run pytest -q` 全套全綠（回報貼最後一行）；`rg -n "self\._signer\s*=" src/spark/copytrade/executor.py` 恰兩處（建構與 `rebind_signer`）。

### Task 5A `@inline`：到期前 15 分鐘自動平倉停跟（U5）

**Files:** Modify `src/spark/copytrade/killswitch.py`（reason 常數區 :165-187）、`src/spark/copytrade/config.py`（`_env_bool` 用法見 :281-290）、`scripts/run_copytrade.py`（`cycle()`；`make_revocation_wind_down` 在 :459-482）；Test 沿既有 killswitch／run_copytrade 測試檔，新增 `tests/test_agent_expiry_flatten.py`。前置：Task 4、Task 5 已完成。

動手前先讀完 `killswitch.py` 的 `trip`（:716 起）、`auto_rearm_if_cooled_down`（:474 起）與手動 rearm（:568 附近），理解「鎖檔（ARM）」的寫入與刪除方式；**不得更動 `trip` 的步驟順序與既有兩條 rearm 路徑的行為**。

1. `killswitch.py`：
   - 新常數 `REASON_AGENT_EXPIRY = "agent_expiry"`，放在既有 reason 常數旁並寫明恢復語意（D13）。**不加進** `_AUTO_REARM_REASONS`／`_MANUAL_REARM_REASONS`。
   - 新函式 `rearm_after_agent_renewal(root: Path, notifier: Notifier) -> bool`：鎖檔存在、可解析、`reason == REASON_AGENT_EXPIRY` → 以與既有 rearm **相同的刪鎖方式**刪除鎖檔、`notifier.info("killswitch", "代理授權已更新，解除到期鎖定、恢復跟單")`、回 True；其餘情形（無鎖、reason 不同、鎖檔內容壞掉、刪檔失敗）一律回 False 且不動任何檔（fail-closed；刪檔失敗另發 `critical`）。不清任何高水位。
2. `config.py`：`CopySettings` 新增 `agent_expiry_flatten: bool = True`，env `COPY_AGENT_EXPIRY_FLATTEN`（寫法照 `mirror_triggers`：缺省＝開，`false` 關）。
3. `run_copytrade.py`：
   - `expiry_wind_down = make_revocation_wind_down(adapter, ex, notifier, state_root, reason=REASON_AGENT_EXPIRY)`（與 `owner_close_wind_down` 並列建立）。
   - `cycle()` 內，緊接在 Task 5 的 `agent_view = agent_watch.tick(...)` 之後、`watch.refresh()` 之前，依序做兩件事（`agent_watch is None` 或 `copy_settings.agent_expiry_flatten` 為 False 時整段略過）：
     a. **解鎖**：`agent_view.status == "authorized"` 且 `agent_view.valid_until_ms` 不為 None 且**不在**平倉視窗內 → 呼叫 `rearm_after_agent_renewal(state_root, notifier)`（它自己判斷鎖的 reason；不是 `agent_expiry` 就什麼都不做）。
     b. **觸發**：`in_flatten_window(valid_until_ms=agent_view.valid_until_ms, now_ms=…)` 為 True 且 `not is_tripped(state_root)` → `expiry_wind_down()`。`status == "unknown"` 但 view 帶有上次成功讀到的 `valid_until_ms` 時同樣適用（D14）；`status == "unauthorized"` 不觸發。`expiry_wind_down()` 拋例外不得讓 `cycle()` 中斷後不留痕跡——沿 `close_all_applier`／`LeaderWatch.on_revoked` 既有的例外處理方式（先讀那兩處怎麼做，照做）。
   - 觸發之後不 return：下面 `run_cycle` 開頭的 `is_tripped` 短路會自然接手（與 owner_close 同一個設計理由，見 `cycle()` 既有註解）；殘留部位的重試也走既有的已熔斷路徑。
4. `AgentWatch.tick` 已因 Task 4 的 `should_check` 修改而在視窗內每輪重查（D14 的「觸發前先強制重查」由此滿足，不需另寫）。

測試（`tests/test_agent_expiry_flatten.py`，fake adapter＋假時鐘；每一條都要斷言 fake 上實際記錄到的動作，不能只斷言函式被呼叫）：
1. 剩 901 秒：不寫鎖、不平倉。
2. 剩 900 秒、有一個倉位與兩張掛單：該輪之後鎖檔存在且 `reason == "agent_expiry"`、fake 記錄到兩筆撤單與一筆 reduce-only 平倉、`run_cycle` 走已熔斷路徑（`report.tripped` 為 True）。
3. 剩 600 秒、無倉位無掛單：仍寫鎖（最後 15 分鐘不開新倉）。
4. 已熔斷後的下一輪：不再重複呼叫 `expiry_wind_down`（計數器恆為 1）。
5. 視窗內 `query_agents` 拋例外（unknown）但 view 帶著上次的到期時刻：仍觸發。
6. 視窗內重查發現已換到新金鑰（預備檔已授權、到期在 180 天後）：不觸發；fake 記錄到的平倉數為 0。
7. 已因 `agent_expiry` 上鎖，之後授權變成 180 天後到期：下一輪鎖檔被刪、`info` 一則、`run_cycle` 不再回 tripped。
8. 鎖的 reason 是 `drawdown`（別的原因）而授權正常：`rearm_after_agent_renewal` 回 False、鎖檔原封不動（逐位元組比對）。
9. `COPY_AGENT_EXPIRY_FLATTEN=false`：剩 600 秒也不觸發。
10. `status == "unauthorized"`（已過期）：不觸發。
11. `rearm_allowed_for("agent_expiry")` 與 `rearm_allowed_for("agent_expiry", manual=True)` 皆為 False；`auto_rearm_if_cooled_down` 對 `agent_expiry` 的鎖在冷靜期過後仍維持鎖定。

**變異證據：** 回報需附三個手動變異各自被哪個測試抓到——(a) `in_flatten_window` 的上界改成 `<` 9000 秒；(b) 拿掉「不在視窗內才解鎖」的條件；(c) `rearm_after_agent_renewal` 不檢查 reason。

**驗收：** `uv run pytest tests/test_agent_expiry_flatten.py -q` 與 `uv run pytest -q` 全套全綠；`git diff main -- src/spark/copytrade/killswitch.py` 中 `def trip` 函式本體零改動（回報貼 `git diff main --stat` 與該檔 diff 的 hunk 標頭）。

### Task 6 `@inline`：API——續簽端點、儀表板 `status.agent`、轉正與自癒

**Files:** Modify `src/spark/publicapi/app.py`（`_dashboard_status` :719-759、`me_dashboard` :4534-4611；新端點放在 `me_*` 群組）、`tests/publicapi_helpers.py`（keysvc fake 加三個方法）；Test 新增 `tests/test_api_agent_renewal.py`，並補既有 dashboard 測試。

內部函式（`create_app` 閉包內）：

```python
def _agent_authz(address: str, account_id: str, *, fresh: bool = False) -> dict:
    """回 {"known": bool, "authorized": bool|None, "valid_until": str|None,
           "days_left": int|None, "renewable": bool}。300 秒行程內快取（鍵＝account_id）；fresh=True 略過並覆寫快取。"""
```

實作上拆成兩層：`_resolve_agent(account_id, agents: list[AgentApproval]) -> dict`（下列四步，吃一份已取得的清單）與包住它的 `_agent_authz`（負責呼叫 `hl.agents`、快取、D5）。續簽 payload 端點自己呼叫一次 `hl.agents`，把同一份清單同時交給 `_resolve_agent` 與 D3 的取名——不得為了取名再查第二次。

解析順序（D4、D9；每一步都以同一次 `hl.agents(address)` 的結果判斷）：
1. `store.get_agent_address(account_id)` 在清單 → authorized。
2. 否則 `keysvc.address(account_id)` 在清單且 ≠ DB 值 → `store.set_agent_address`（DB 自癒；`logger.warning` 只帶位址）→ authorized。
3. 否則 `keysvc.staged_address(account_id)` 不為 None 且在清單 → `keysvc.promote(account_id)` → `store.set_agent_address(新位址)` → authorized。
4. 否則 `authorized=False`、`valid_until=None`、`days_left=None`。

`hl.agents` 拋例外 → `{"known": False, "authorized": None, "valid_until": None, "days_left": None, "renewable": False}`，**不快取**、不讓整個 dashboard 502（D5）。keysvc 不可達（`KeysvcError`／`OSError`）在步驟 2、3 → 視同該步驟不成立並 `logger.error`，不拋。`renewable = known and (authorized is False or (days_left is not None and days_left <= RENEW_BUTTON_DAYS))`。DB 無 `agent_address`（未 onboarding）→ 回 `None`（整個區塊為 null）。

端點：
- `POST /api/me/agent/renewal/payload`（body＝既有 `ChainIdBody`，`Depends(_require_session)`）：DB 無 agent → 409 `{"code":"no_agent"}`；`chain_id <= 0` → 400。先 `_agent_authz(..., fresh=True)`（把已上鏈未轉正的預備金鑰先轉正）；`new_addr = normalize_address(keysvc.stage(account_id))`；名字＝`find_agent(agents, 目前 DB 位址).name`，為空或查不到用 `cfg.agent_name`（D3）；`vu = approval_valid_until_ms(now_ms)`；`build_approve_agent(agent_address=new_addr, agent_name=agent_name_with_expiry(name, vu), wallet_chain_id=body.chain_id, is_mainnet=cfg.is_mainnet)`。回 `{"typed_data", "agent_address": new_addr, "valid_until": ISO}`。`hl.agents` 失敗 → 502；keysvc 失敗 → 502「金鑰服務暫時不可用」（沿 `onboard_agent` 的寫法）。
- `POST /api/me/agent/renewal/confirm`：`r = _agent_authz(..., fresh=True)`；若預備檔仍存在（`keysvc.staged_address` 不為 None）→ 409 `{"code":"not_yet_onchain"}`；否則回 `r`。
- `me_dashboard`：`status` 區塊多一個鍵 `"agent"`＝`_agent_authz(address, account_id)`（`mine is None` → `None`）。`_dashboard_status` 加參數 `agent: dict | None` 並原樣放進回傳 dict；四態 `state` 邏輯不動（D11）。

測試（`tests/test_api_agent_renewal.py`，用既有 `publicapi_helpers` 的 app 工廠與 fake）：
1. payload：typed data 的 `agentAddress` ＝ fake keysvc 的預備位址、`agentName` ＝ `"Filet valid_until <ms>"`（fake `extraAgents` 把目前代理登記為 `Filet`）；目前代理不在清單 → 用 `"filet valid_until <ms>"`。
2. payload 連按兩次 → 同一個 `agent_address`（`stage` 冪等）。
3. confirm：預備位址尚未在清單 → 409 `not_yet_onchain`，keysvc `promote` 未被呼叫；在清單 → `promote` 恰一次、DB 位址更新、回應 `authorized True`、`days_left == 179`。
4. 自癒：DB 是舊位址、keysvc 正式檔是新位址且在清單 → DB 被更新、`promote` 未被呼叫。
5. dashboard：`status.agent` 五個鍵；`days_left` 30 → `renewable True`、31 → False；`hl.agents` 拋例外 → `known False`、HTTP 200、其餘區塊照常。
6. 快取：300 秒內第二次 dashboard 不再呼叫 `hl.agents`；confirm 之後立刻查到新值。
7. 別人的帳號：session A 無法對 B 的 account 觸發 stage（端點沒有 account 參數——斷言 fake keysvc 只收到 A 的 account_id）。
8. 任何回應與 `caplog` 不含 fake 私鑰字串。

**驗收：** `uv run pytest tests/test_api_agent_renewal.py -q` 與 `uv run pytest -q` 全綠。

### Task 7 `@inline`：前端——到期日列與一鍵續簽

**Files:** Create `web/src/lib/useSignTypedData.ts`、`web/src/components/dashboard/AgentAuthRow.tsx`、`AgentAuthRow.test.tsx`；Modify `web/src/lib/api.ts`（`DashboardStatus` :1444）、`web/src/lib/copy.ts`（ZH `dashboard.status` :1131 起；EN 對應 :2860 起）、`web/src/components/dashboard/StatusCard.tsx`、`web/src/components/wizard/StepSign.tsx:71-78`、樣式檔（`rg -n "dash-status-sub" web/src` 找到定義處）。

1. `api.ts`：
   ```ts
   export interface DashboardAgentAuthz {
     known: boolean; authorized: boolean | null;
     valid_until: string | null; days_left: number | null; renewable: boolean;
   }
   // DashboardStatus 加：agent?: DashboardAgentAuthz | null;
   export function postAgentRenewalPayload(chainId: number): Promise<{ typed_data: HlTypedData; agent_address: string; valid_until: string }>
   export function postAgentRenewalConfirm(): Promise<DashboardAgentAuthz>
   ```
2. `useSignTypedData.ts`：把 `StepSign.tsx:71-78` 的 `signRaw`（raw `eth_signTypedData_v4`，typed data 原文不經 viem 重組）連同它取得 `client`／`address`／`chainId` 的方式抽成 hook，回 `{ signRaw, chainId, ready }`。`StepSign` 改用它，**行為不變**（`StepSign.test.tsx` 不改任何斷言就要全綠）。
3. `AgentAuthRow`（props：`agent: DashboardAgentAuthz | null | undefined`、`loginAddress: string`）：
   - `agent` 為 null／undefined → 不渲染。
   - `known === false` → 標籤＋「—」，無按鈕。
   - `authorized === true` → 「授權到期日 YYYY-MM-DD（剩 N 天）」。數字顏色：`days_left <= 3` → `data-level="danger"`；`<= 14` → `"warn"`；其餘 `"ok"`（顏色沿儀表板可用保證金數字既有的黃／紅色變數，不加外框、不加背景）。
   - `authorized === false` → 值顯示「已到期」（`data-level="danger"`）。
   - `renewable === true` 才渲染按鈕「重新授權」；`authorized === false` 時按鈕用主要樣式，其餘用次要樣式。`chainId` 缺失時 disabled。
   - 點擊：`runApprovalFlow({ fetchPayload: () => postAgentRenewalPayload(chainId).then(r => r.typed_data), signTypedData: signRaw, recover: recoverSigner, submit: submitToHl }, { expectedSigner: loginAddress })`（`recoverSigner`／`submitToHl` 沿 `StepSign` 既有的 import）。`ok` → 呼叫 `postAgentRenewalConfirm()`，遇 409 每 2 秒重試、最多 5 次 → `queryClient.invalidateQueries({ queryKey: ["me-dashboard"] })`。各種失敗結果的文案沿用精靈簽署卡既有的對照（先讀 `SignCard` 怎麼把 `ApprovalResult.kind` 對成文案，重用同一組 copy key，不新造）；confirm 五次仍 409 → 顯示中性提示「已送出，鏈上確認中，稍後會自動更新」。
4. `StatusCard`：在標題區與護欄區之間掛 `<AgentAuthRow agent={status?.agent} loginAddress={…}/>`（`loginAddress` 來源沿 `dashboard/page.tsx` 既有的登入位址；必要時由 page 傳入新 prop）。標籤覆寫：`status?.agent?.authorized === false && (state === "following" || state === "halted")` → 文字用 `c.stateAuthExpired`、`data-state="auth-expired"`（樣式用既有 `paused` 的中性色，不用紅）。
5. **U6 說明提示**：`AgentAuthRow` 的標籤旁放一個小型資訊圖示按鈕（`<button type="button" aria-describedby=…>`，圖示用純文字 `ⓘ` 或既有圖示寫法，不引入新套件）；滑鼠移入、鍵盤 focus、或點擊（觸控裝置）時顯示一段浮動說明，移出／失焦／再點一次／按 Esc 收起。說明文字＝`c.authExpiryHint`。平常不佔版面（不顯示時不得撐開列高）。repo 內沒有現成的 tooltip 元件（已 grep 確認），在 `web/src/components/dashboard/InfoHint.tsx` 新建一個最小元件（props：`text: string`、`label: string`（aria-label）），樣式放在儀表板既有樣式檔。`known === false` 與已到期時同樣顯示這個圖示。
6. `copy.ts`（ZH／EN 結構對稱，元件一律經 `useCopy()`）：`dashboard.status` 新增 `authExpiryLabel`「授權到期日」／"Authorization expires"、`authDaysLeftPrefix`「（剩 」、`authDaysLeftSuffix`「 天）」、`authExpired`「已到期」／"Expired"、`authUnknown`「—」、`renewBtn`「重新授權」／"Renew authorization"、`renewBusy`「簽署中…」、`renewConfirming`「已送出，鏈上確認中，稍後會自動更新」、`renewDone`「已更新授權」、`stateAuthExpired`「授權已到期」／"Authorization expired"、`authExpiryHintLabel`「授權到期說明」／"About authorization expiry"、`authExpiryHint`「授權每次最長 180 天。到期前 15 分鐘，系統會自動平掉所有倉位並停止跟單，避免授權失效後部位無人管理；重新授權後會自動恢復跟單。」／"Authorization lasts up to 180 days. Fifteen minutes before it expires, all positions are closed and copying stops, so nothing is left unmanaged once the authorization lapses. Copying resumes automatically after you renew."。文案不得出現「請儘速」「嚴重」「立即」等急迫用語。

測試（vitest）：`AgentAuthRow.test.tsx`——null 不渲染；`days_left` 180／14／3 的 `data-level`；`renewable false` 無按鈕、`true` 有按鈕；已到期顯示與主要樣式；資訊圖示預設不顯示說明、hover／focus／點擊後顯示 `authExpiryHint`、Esc 收起；點擊成功路徑呼叫順序（payload → sign → submit → confirm → invalidate）；confirm 409 兩次後成功；錢包拒簽不呼叫 confirm。`StatusCard` 既有測試補一條標籤覆寫。copy 對稱測試（既有）要綠。

**驗收：** `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test && npm run typecheck` 全綠；`rg -n "[\u4e00-\u9fff]" web/src/components/dashboard/AgentAuthRow.tsx web/src/components/dashboard/InfoHint.tsx` 除註解外零命中。

### Task 7B `@inline`：到期停跟時的畫面一致性（主線程畫面實看後追加，裁決 R11）

**背景（主線程 2026-12-24 用 production build＋Playwright 實看 `/dashboard` 量到的三個問題）：**

- F1：390px 寬時說明浮層 `.dash-hint-pop` 超出螢幕右緣（中文 right=392、英文 right=455，視窗 390），英文版後半段被切掉讀不到。
- F2：U5 自動平倉後 kill switch 上鎖 → 儀表板 `state="halted"` → `StatusCard` 無條件顯示既有的「已完成平倉並撤銷」指引卡（`closeAllDone`：「不會自動恢復…請至 Hyperliquid 官方介面移除 API wallet」）。這張卡是為客戶自己按「平倉並撤銷」寫的，與「重新授權後會自動恢復」正面矛盾，還會引導客戶去 HL 把授權移掉。
- F3：同一個鎖在設定頁風控區（`HaltedNotice`）會被畫成紅色告警框：「你的跟單已被風控停止／風控門檻被觸發」＋依冷靜期算出的「預計自動恢復」時間＋「你跟隨的 leader 已被我們下架…請改選另一位 leader」。三句都不是事實。後端 `_halt_note` 對這個 reason 也會回「無法由你自助恢復…請聯絡我們」。

**不變的事（不得更動）：** 其他 reason 的熔斷（`drawdown`／`total_drawdown`／`cost_breach`／`leader_revoked`／`owner_close`／空字串）在儀表板與設定頁的呈現**逐字不變**；`state` 仍是四態（D11）；心跳格式不動——熔斷原因早已在心跳 `risk.halt.reason`（引擎 `killswitch.halt_status` 產出，`scripts/run_copytrade.py` 的心跳發布器帶上）。

**Files:** Modify `src/spark/publicapi/app.py`、`web/src/lib/api.ts`、`web/src/lib/copy.ts`（ZH／EN 對稱）、`web/src/components/dashboard/StatusCard.tsx`、`web/src/app/settings/page.tsx`、`web/src/styles/globals.css`；測試加在 `tests/test_api_agent_renewal.py`（或既有的 dashboard／risk API 測試檔，擇一）、`web/src/components/dashboard/StatusCard.agentExpiry.test.tsx`、設定頁既有的測試檔。

後端：
1. `_dashboard_status` 回傳多一個鍵 `halt_reason`（兩個 return 都要有；`mine is None` 時為 `None`）。值只有兩種：`"agent_expiry"` 或 `None`。判定：`hb.fresh` 且 `tripped is True` 且 `hb.data["risk"]["halt"]["reason"] == "agent_expiry"`（`risk`／`halt` 不是 dict、缺鍵一律當 `None`，不得 raise）。其他 reason 一律回 `None`——本欄位只為這一個分岔服務，不把其他原因外露成新的前端契約。常數取 `spark.copytrade.killswitch.REASON_AGENT_EXPIRY`（`app.py` 若已有從該模組 import 的慣例就沿用；沒有就在 `app.py` 內比對同一個常數，不得手寫第二份字串字面值）。
2. `/api/me/risk` 的 `_halt_note`：在泛用的 `if reason:` 之前加 `reason == "agent_expiry"` 分支，回：`你的跟單因代理授權到期而停止交易（系統已在到期前自動平倉），不是風控門檻被觸發。到儀表板的「策略狀態」重新授權後會自動恢復，不需要在本頁簽署。`
3. 同一端點 `halted` 區塊：reason 為 `agent_expiry` 時 `resume_at` 一律 `None`（這個鎖不看冷靜期，D13／D15），其餘欄位照舊（`resumable` 本來就會是 `False`）。

前端：
4. `api.ts`：`DashboardStatus` 加選填 `halt_reason?: "agent_expiry" | null`（選填理由同 `close_request`）。
5. `StatusCard.tsx`：`const expiryHalt = state === "halted" && status?.halt_reason === "agent_expiry"`。`closeAllDone` 指引卡的條件改為 `state === "halted" && !expiryHalt`。`expiryHalt` 時在 `AgentAuthRow` 之後渲染一行中性說明 `<p className="dash-agent-note" role="status">{c.authExpiryHaltNote}</p>`（由 `StatusCard` 自己渲染，不依賴 `status.agent` 是否為 null）。徽章標籤邏輯不動（到期前 15 分鐘內是「已停止」，到期後由既有 `authExpired` 改成「授權已到期」）。
6. `copy.ts` `dashboard.status` 新增 `authExpiryHaltNote`——ZH：`授權到期前，系統已自動平倉並停止跟單；重新授權後會自動恢復。` EN：`Ahead of the authorization's expiry, positions were closed and copying stopped. Copying resumes automatically after you renew.`
7. `settings/page.tsx` `HaltedNotice`：`halted.tripped && halted.reason === "agent_expiry"` 時**提前 return** 一段中性提示（`<p className="hint" role="status">`，**不是** `ops-alert`、不是 `role="alert"`）：文字 `c.halted.agentExpiryNote`＋一個 `next/link` 到 `/dashboard`（文字 `c.halted.agentExpiryLink`）。不顯示觸發原因／冷靜期／預計自動恢復／恢復按鈕／`leaderRevokedNote`。`copy.ts` `settings.risk.halted` 新增——ZH：`agentExpiryNote: "跟單目前因授權到期而停止（系統已在到期前自動平倉），不是風控門檻被觸發。重新授權後會自動恢復。"`、`agentExpiryLink: "前往儀表板重新授權"`；EN：`"Copying is currently stopped because the authorization expired (positions were closed beforehand), not because a risk threshold was tripped. It resumes automatically after you renew."`、`"Go to the dashboard to renew"`。
8. `globals.css`：說明浮層在窄螢幕不得超出視窗。做法自選（建議：定位基準改成 `.dash-agent-line`，浮層 `left:0`、`max-width:min(280px,100%)`；`InfoHint` 元件本身的 DOM 與行為不變）。不得用 JS 量測定位。

**新文案紅線（2026-09-29 裁決）：** 不得出現「請儘速／立即／馬上／urgent／immediately／as soon as possible」等急迫用語，不加紅框或底色。

測試（必須有）：
- pytest：(a) 心跳新鮮＋`killswitch_tripped True`＋`risk.halt.reason="agent_expiry"` → `status.state=="halted"` 且 `status.halt_reason=="agent_expiry"`；(b) reason 為 `drawdown` → `halt_reason is None`、state 仍 `halted`；(c) `tripped False`、心跳過期、`risk` 缺席或不是 dict、`halt` 為 None → `halt_reason is None` 且不 raise；(d) 未活化帳號 `status.halt_reason is None`（鍵存在）；(e) `/api/me/risk`：reason `agent_expiry` → `halted.note` 含「重新授權」、不含「請聯絡我們」，`halted.resume_at is None`、`halted.resumable is False`；(f) reason `leader_revoked` 與 `drawdown` 的 `note`／`resume_at` 與改動前相同（釘住不變式）。
- vitest：(g) `expiryHalt` → 找不到 `closeAllDone.title`、找得到 `authExpiryHaltNote`；(h) `halted` 但沒有 `halt_reason` → 指引卡照舊出現、沒有 `authExpiryHaltNote`；(i) `state="following"` 卻帶 `halt_reason="agent_expiry"`（不一致輸入）→ 沒有說明行；(j) 設定頁 reason `agent_expiry` → 沒有 `role="alert"`、沒有 `leaderRevokedNote`、沒有恢復按鈕、有指向 `/dashboard` 的連結；(k) 設定頁 reason `leader_revoked` 的既有呈現不變；(l) 新文案不含急迫用語（ZH／EN）。

**驗收（主線程親跑）：** `uv run pytest -q` 全綠；`uv run ruff check src tests scripts` 無錯；`cd web && npm test` 全綠、`npm run typecheck` 無錯；`git diff main...HEAD --stat -- src/spark/copytrade src/spark/filet scripts` 相對 Task 7 完成時零新增改動（本 task 不碰引擎與心跳）；主線程重跑畫面量測腳本：390px 中英文浮層 `left >= 0 && right <= innerWidth`、開合前後卡片高度差 0、無橫向捲動；`expiryHalt` 情境截圖上沒有「已完成平倉並撤銷」卡。

### Task 8 `@inline`：測試網端到端

**Files:** Create `tests/integration/test_agent_rotation_testnet.py`（`@pytest.mark.integration`，預設跳過；只用 `tests/integration/harness.py` 既有的 `new_wallet`／`faucet_wallet`／`fund`／`sweep`／`TESTNET_URL`，不得新增任何主網路徑）。

注意：`harness.fund` 對新錢包會因 1 USDC 開戶費而逾時（送 12 到 11）——測試內 `except TimeoutError` 後以 `info.user_state` 確認餘額 > 5 再繼續；不要改 harness。

一個測試函式，步驟與斷言：
1. 新錢包 W 入金；`EnvFileKeyStore(tmp_path)` 生成正式金鑰 X；以 `build_approve_agent`＋`agent_name_with_expiry("filet", approval_valid_until_ms(now))` 簽署並送出 → `ok`；`HyperliquidAdapter.query_agents(W)` 查到 X、`days_left` ∈ {179, 180}。
2. X 掛一張遠離市價的 BTC 限價單（價格＝mid×0.8 四捨五入到百位、名目約 12 USDC）→ resting。
3. 再簽一次 X（同名、帶新 `valid_until`）→ 回應含 `Extra agent already used`（釘住 E4）。
4. keystore `stage` 生成 Y；簽 Y（同名）→ `ok`。
5. 建 `AgentWatch`（`in_use=X`、真 adapter 的 `query_agents`、真 keystore、`rebind` 換 SDK `Exchange.wallet`）→ `tick(force=True)` → `view.switch_to == "staged_file"`。
6. 用同一個 `Exchange` 物件撤掉步驟 2 的掛單 → `success`（證明換簽章者後真的能寫入，且 E8 成立）。
7. `promote_staged` → 再 `tick(force=True)` → `status == "authorized"`、`switch_to is None`。
8. `finally`：`sweep(W, faucet)`。

**驗收（主線程親跑，需 Keychain 內的測試網水龍頭）：** `uv run pytest tests/integration/test_agent_rotation_testnet.py -m integration -q` → 1 passed。builder 沒有水龍頭時回報「未實跑」，不得宣稱通過。

### Task 9 `@inline`：RUNBOOK 與架構文件

**Files:** Modify `deploy/RUNBOOK.md`、`docs/architecture.md`。

RUNBOOK 新增一節「代理授權到期與續簽」：(1) 白話定義——代理（agent）＝客戶授權給引擎代為下單的子金鑰，不能提領；預備金鑰＝續簽時先生成、等客戶簽完才生效的新子金鑰；轉正＝預備變正式。(2) §1 的 E1–E10 摘要表。(3) 查法：`extraAgents` 的 curl、`/api/ops/health` 的 `agent_status`／`agent_valid_until_ms`、`state/<id>/var/copytrade/agent_alerts.json`。(4) 部署順序與理由：`filet-keysvc` → `filet-api` → 逐一 `filet-follower@*` → 前端；舊 API 讀新心跳、新 API 讀舊心跳都相容；**引擎重啟第一輪會重算倍率，有倉位先評估**。(5) 手動救援：客戶已簽新位址但引擎沒換（看心跳 `agent.address`）、轉正失敗（`agent.key.retired-*` 還原步驟）、`User has pending agent removal`（E7，稍後重試）。(6) `agent.key.retired-*` 不自動清，清理前先確認該位址不在 `extraAgents`。(7) 到期前 15 分鐘自動平倉（U5）：觸發與解鎖條件（D14、D15）、鎖檔 reason `agent_expiry`、關閉方式 `COPY_AGENT_EXPIRY_FLATTEN=false`（改 env 後要重啟該 follower）、誤觸後的人工處置（確認授權有效後刪鎖檔的指令沿既有 kill switch 段落）。專案根 `CLAUDE.md` 紅線 5 之下補一行：引擎在代理授權到期前 15 分鐘會自動 reduce-only 全平（2026-12-24 使用者裁決）。`docs/architecture.md` 在金鑰服務與引擎兩段各補一段對應說明。(8)（R11／Task 7B 追加）RUNBOOK 同一節補一小段「客戶會看到什麼」：到期前 15 分鐘起儀表板徽章為「已停止」、到期後為「授權已到期」，策略狀態卡多一行「授權到期前，系統已自動平倉並停止跟單；重新授權後會自動恢復。」，不顯示「已完成平倉並撤銷」指引卡；設定頁風控區顯示中性提示並導回儀表板；判定來源是心跳 `risk.halt.reason == "agent_expiry"`（`/api/me/dashboard` 的 `status.halt_reason`）。

**驗收：** `rg -n "agent.next.key|retired-|valid_until" deploy/RUNBOOK.md` 三者皆有命中；文件中的路徑以 `ls`／`rg` 實查存在。

### Task 10：審核（主線程派 `reviewer`）

輸入：`git diff main...HEAD`、本檔、全套測試輸出。除一般正確性外必盯：
1. 私鑰外洩面：log、例外訊息、回應、心跳、`repr`、測試輸出。
2. D5 是否處處成立（任何一處把「讀不到」當成「未授權」或「空清單」都是 Critical）。
3. 轉正的原子性與 D8 競態（API 先轉正、引擎後 tick）。
4. `stage` 是否可能被呼叫成「覆寫既有預備金鑰」或「替別人的帳號生成」。
5. `rebind` 之後是否還有任何路徑持有舊 signer。
6. Task 5 的測試是否真的走到下單路徑（計數器 > 0），Task 4 的三個變異是否真的被抓到——reviewer 親自重做變異，不採信 builder 的回報。
7. 對照 §4「不做」逐條確認沒有越界。
8. Task 5A：`trip` 本體零改動；任何會讓平倉在**授權還很久才到期**時觸發的路徑都是 Critical（單位錯置、`valid_until_ms` 來源不是使用中的那把位址、續簽後沿用舊到期時刻）；解鎖函式對其他 reason 的鎖零影響；視窗內續簽成功時不得平倉。reviewer 親自重做 Task 5A 的三個變異。

持續修到 0 Critical／0 Warning（2026-10-11 裁決）。之後主線程向使用者回報並**等使用者明確同意才部署**。

### Task 10-fix1 `@inline`：第一輪審核的修正（裁決 R13–R15）

第一輪審核報告全文：`docs/superpowers/research/2026-12-24-agent-expiry-review-round1.md`（1 Critical／5 Warning／4 Suggestion）。主線程已親跑審核者的兩支重現腳本，C1 與 W1 都重現。以下每一項都要做。

**不變的事：** `src/spark/copytrade/loop.py`、`orders.py`、`positions.py`、`killswitch.py` 零改動；不改 `deploy/reload_follower.sh`；其他熔斷原因的既有行為不變。

**F1（C1，R13）`src/spark/publicapi/app.py` `_resolve_agent`：金鑰服務讀不到時不得判成「已到期」。**
- 在一次解析內記錄「金鑰服務是否有任何一次讀取失敗」（`keysvc.address` 拋例外、或 `keysvc.staged_address` 拋例外）。
- 走到步驟 4（鏈上沒有任何一把我方已辨識的金鑰）時：若**有讀取失敗且鏈上清單非空** → 回 `dict(_AGENT_UNKNOWN)`（`known False`）；鏈上清單為空 → 照舊 `authorized False`（清單空＝確定沒有授權，與金鑰服務無關）；沒有讀取失敗 → 照舊 `authorized False`。
- 步驟 3 的 `promote` 失敗路徑（R9）不變。
- `_agent_cache_put` 成為唯一把關點：`result.get("known") is not True` 的結果**不寫入快取**（兩個呼叫點都因此不快取 unknown）。
- `POST /api/me/agent/renewal/payload`：`_resolve_agent` 回 `known False` 時回 502 `"金鑰服務暫時不可用"`，**不呼叫** `keysvc.stage`（不在看不清現況時叫客戶簽東西——預備金鑰若其實已上鏈，再簽同一把會被 HL 拒，E4）。
- 測試（`tests/test_api_agent_renewal.py`）：(a) DB 位址 X 不在鏈上、預備位址 Y 已在鏈上、`keysvc.address` 與 `staged_address` 都失敗 → `/api/me/dashboard` 的 `status.agent.known is False`；金鑰服務恢復、時鐘只前進 120 秒（仍在 300 秒內）→ 再查為 `authorized True`、`promote` 恰一次（證明 unknown 沒被快取）；(b) 只有 `staged_address` 失敗、`address` 正常且等於 DB 位址、鏈上清單非空 → `known False`；(c) 金鑰服務失敗但鏈上清單為空 → `authorized False`（既有行為，釘住）；(d) 金鑰服務正常、鏈上只有一把不認得的別人代理 → `authorized False`（不退化成 unknown）；(e) payload 端點在 (a) 的情境 → 502、`stage` 未被呼叫。

**F2（W1，R14）`scripts/run_copytrade.py` `cycle()`：`run_cycle` 之後再判一次到期視窗。**
- 現況：`handle_agent_expiry` 只在 cycle 開頭跑；此時若帳號帶著別種原因的鎖（回撤／成本熔斷），觸發被略過，之後 `risk_applier.consume_unlock_request` 或 `run_cycle` 內的 `auto_rearm_if_cooled_down` 可能在同一輪把鎖解開並照常跟單——最後 15 分鐘內開了新倉，最壞情況（解鎖落在到期前最後一輪）新倉在授權失效後無人管理。
- 修法：`report = run_cycle(...)` 之後（shadow 落檔與 `agent_force` 那兩段之後、`hb["result"]` 判定之前）**再呼叫一次** `handle_agent_expiry`，參數與開頭那次相同（同一個 `agent_view`、`now_ms` 重新取 `_now_s()`）。函式本身已冪等：已上鎖不重複平倉、視窗外不動作。不加任何新旗標、不動 `run_cycle`。寫清楚註解（為什麼要兩次）。
- 殘留（接受，寫進 §7）：`run_cycle` 執行期間剛好跨過到期時刻時，第二次判定已不在視窗內。
- 測試（`tests/test_agent_expiry_flatten.py`，沿用 `_World`）：(a) 剩 600 秒、帶一個冷靜期早已屆滿的 `drawdown` 鎖 → **第一輪結束時**鎖存在且 reason 為 `agent_expiry`、收尾（`wind_down`）恰一次；第二輪不重複收尾；(b) 視窗內、鎖的 reason 是 `leader_revoked`（不可自動恢復）→ 一輪後鎖檔內容逐位元組不變、沒有收尾；(c) 視窗外的一般 cycle → 兩次判定都不發任何 `killswitch` critical、不上鎖；(d) 一般視窗內觸發（開頭就觸發）→ 整輪收尾恰一次，不因第二次判定而兩次；(e) `flatten_enabled=False` 的 (a) 情境 → 不上 `agent_expiry` 鎖。
- 變異證據：拿掉第二次呼叫 → (a) 失敗。

**F3（W2）補測試：到期時刻必須取自使用中那把位址。**
- 引擎（`tests/test_agent_watch.py` 或 `tests/test_agent_expiry_flatten.py`）：`extraAgents` 放兩把——第一把是不認得的別人代理、600 秒後到期；第二把是我方使用中、180 天後到期 → `view.valid_until_ms` 等於我方那把、不平倉。順序對調再測一次。
- API（`tests/test_api_agent_renewal.py`）：同樣兩把 → `status.agent.authorized True`、`days_left` 取自我方那把。
- 變異證據：`agent_watch.py` 的 `decide` 把 `hit.valid_until_ms` 改成 `agents[0].valid_until_ms` → 新測試失敗。

**F4（W5）補測試：** `StatusCard.agentExpiry.test.tsx`——`agent={known:false, authorized:null, …}` 且 `state` 為 `following`、`halted` 各一 → 徽章文字是既有的「跟單中」／「已停止」、`data-state` 不是 `auth-expired`。變異證據：`StatusCard.tsx` 的 `authExpired` 改成 `status?.agent != null && status.agent.authorized !== true` → 新測試失敗。

**F5（Suggestion 1）補測試：** `tests/test_run_copytrade_agent_watch.py`——本輪 `report.tripped` 且授權 `unauthorized` → 心跳 `last_cycle.result` 維持 `tripped`（不被覆寫成 `agent_unauthorized`）。變異證據：拿掉 `and hb["result"] != "tripped"` → 失敗。

**F6（Suggestion 4）補測試：** `web/src/app/settings/page.test.tsx` 的 (k) 加 `owner_close`、`cost_breach`、`total_drawdown` 參數（既有呈現不變、不出現 `agentExpiryNote`）。變異證據：提前 return 條件加上 `|| halted.reason === "owner_close"` → 失敗。

**F7 文件（`deploy/RUNBOOK.md` §5.8m；W3、W4、Suggestion 2、3，R15）：**
1. 第 6 節(甲)3 的「輕量催促」指令改成 `sudo -u filet-engine touch -c /etc/filet/keys/<account_id>/agent.next.key`，並寫明：`-c`＝檔案不存在時**什麼都不做**；**不要拿掉 `-c`**——沒有 `-c` 會建出一個空的、權限不對的預備檔，之後續簽與確認一律 502，要人工刪掉那個空檔才恢復。
2. 第 5 節步驟 3 之後補「要跳過某一顆」的做法（R15）：(i) 逐一重啟、排除單顆的指令：
   ```bash
   SKIP='filet-follower@<要跳過的 account_id>.service'
   for u in $(systemctl list-units 'filet-follower@*' --no-legend --plain | awk '{print $1}'); do
     [ "$u" = "$SKIP" ] && { echo "skip $u"; continue; }
     echo "restarting $u ..."; sudo systemctl restart "$u" || echo "  FAILED: $u"; sleep 3
   done
   ```
   (ii) 寫明：程式已經換新，被跳過的那一顆**之後只要因任何原因重啟**（崩潰後自動重啟、主機重開）就會跑新版——「不重啟」本身不是保證；要保證它不在到期前自動平倉，另在它的 env 先加一行 `COPY_AGENT_EXPIRY_FLATTEN=false`（下次啟動才生效；只關觸發，R7），錢包主人重簽後移除該行並重啟。(iii) 把「`0x6b3e7…c232c` 要不要在 2026-12-27 14:45 UTC 之前升級」明寫成**部署前要先由使用者決定的事**，兩個選項與各自後果並列（升級＝14:30 UTC 自動平倉停跟、或錢包主人在到期前用儀表板續簽則不中斷；跳過＝維持舊行為，到期後部位無人管理直到手動重簽）。
3. 第 8 節補一段「鎖定期間 Telegram 會看到的兩則既有訊息」：`agent_expiry` 鎖存在時，引擎既有的熔斷路徑仍會發 (a) warn「維持鎖定：觸發原因為 `agent_expiry`，不屬於可自動恢復的風險事件（…只能人工處理）」與 (b) critical「kill switch 已 tripped…re-arm＝人工刪除該檔」（實際字串以 `src/spark/copytrade/killswitch.py` 與 `loop.py` 為準，引用前先 Grep）。這兩句對 `agent_expiry` **不適用**：正確的恢復方式是客戶續簽，引擎會自動解鎖；**不要照訊息去刪鎖檔**（視窗內刪了下一輪會再平倉一次，到期後刪了引擎的單也只會被拒）。註明這兩則訊息的文字本次刻意不改（plan §4 不動 `loop.py`）。
4. 第 6 節(丁) 關於恢復時間的那句改成事實：未授權期間引擎**每 600 秒**查一次鏈上（判成未授權後不再保留到期時刻），所以官網重簽後**最慢約 10 分鐘**恢復，與引擎有沒有重啟過無關。先讀 `agent_watch.py` 的 `decide`／`should_check` 確認再寫。
5. 第 4 節(b) 心跳 `agent.status` 的說明改準：先讀 `AgentWatch.snapshot` 與 `_on_unknown`，照實寫「讀取失敗時 status 沿用上次已知值，要看 `checked_at_s` 判斷這個狀態有多新」；若 `known=true` 時 status 確實不會是 `unknown` 就把它從可能值移除。
6. 第 3 節補兩句：金鑰服務讀不到時儀表板顯示「—」而不是「已到期」（R13）；每輪結束前會再判一次到期視窗（R14）。

**驗收（主線程親跑）：** `uv run pytest -q` 全綠；`uv run ruff check src tests scripts`；`cd web && npm test && npm run typecheck`；`git diff 70c9981 --stat -- src/spark/copytrade deploy/reload_follower.sh` 為空；主線程重跑審核者的兩支重現腳本（`probe_keysvc_down.py` 第一次查應為 `known False`、第二次為 `authorized True`；`test_probe_rearm_in_window.py` 第一輪結束即為 `agent_expiry` 鎖）；F2–F6 的變異由主線程重做。

### Task 10-fix2 `@inline`：第二輪審核的修正（裁決 R17–R19）

第二輪審核報告全文：`docs/superpowers/research/2026-12-24-agent-expiry-review-round2.md`（0 Critical／2 Warning／4 Suggestion；第一輪各條皆確認已修）。主線程已親跑審核者的兩支重現腳本（`probe_confirm_unknown_stale_cache.py`、`probe_first_read_fail.py`），W-A 與 S-2 都重現。以下 G1–G8 每一項都要做。

**不變的事：** `src/spark/copytrade/loop.py`、`orders.py`、`positions.py`、`killswitch.py`、`deploy/reload_follower.sh` 零改動；D10 的其餘查核時機不變；其他熔斷原因的既有行為不變。

**G1（W-A 後端，R17）`src/spark/publicapi/app.py`：續簽進行中／看不清時，不得留著續簽前的快取。**
現況：payload 端點把「續簽前狀態」寫進 300 秒快取；之後 confirm 若碰到讀取失敗（unknown／502）或 409，舊快取留著，客戶剛簽完卻看到「已到期」或「剩 4 天」最多 300 秒。修法三條，都經同一個小函式（例如 `_agent_cache_drop(account_id)`）刪除該帳號的快取項目：
1. `_agent_authz`：結果不是 `known True`（`hl.agents` 拋例外，或 `_resolve_agent` 回 unknown）→ **刪掉**該帳號既有的快取項目（不只是「不寫」）。
2. `POST /api/me/agent/renewal/payload`：解析完成後**一律刪掉**快取、不再寫入（客戶正要改變鏈上狀態，這一刻的狀態不值得記 300 秒）。
3. `POST /api/me/agent/renewal/confirm`：回 409 `not_yet_onchain` 或 502 之前先刪掉快取（`_agent_authz(fresh=True)` 可能剛把「尚未上鏈」的舊狀態寫進去）。
`_agent_cache_put` 維持「只收 `known True`」的把關。
- 測試（`tests/test_api_agent_renewal.py`，**不得**用把時鐘推過 300 秒的方式繞開）：(a) 已到期 → payload → 新位址上鏈 → confirm 時金鑰服務失敗（502）→ 金鑰服務恢復、時鐘 +5 秒 → dashboard `authorized True`、`days_left 179`；(b) 同 (a) 但續簽前是「剩 5 天」；(c) payload 之後、confirm 之前新位址還沒上鏈 → confirm 409 → 新位址上鏈、+5 秒 → dashboard（非 fresh）`authorized True`（由 dashboard 路徑轉正）；(d) payload 不寫快取：payload 之後直接改鏈上清單、+5 秒 dashboard 反映新清單；(e) 既有的「300 秒內第二次 dashboard 不再呼叫 `hl.agents`」在**沒有續簽動作**時仍成立。
- 殘留（接受，寫進 §7）：confirm 一直 409、前端慢速輪詢也放棄之後，若期間有一次一般的 dashboard 讀取把舊狀態寫進快取，畫面最多再舊 300 秒，之後下一次讀取自行轉正。

**G2（W-A 前端，R17）`web/src/components/dashboard/AgentAuthRow.tsx`：「稍後會自動更新」要成真。**
- 現況：confirm 快速重試（5 次、間隔 2 秒）用完或遇到其他錯誤就顯示「已送出，鏈上確認中，稍後會自動更新」並只 invalidate 一次；儀表板不輪詢，所以不會自動更新。
- 修法：進入「確認中」後開始**慢速輪詢 confirm**：每 10 秒一次、最多 12 次（約 2 分鐘）。任何錯誤（409 `not_yet_onchain`、502、網路錯誤）或 200 但不是 `known && authorized` → 繼續等下一次；成功（`known === true && authorized === true`）→ 顯示 `renewDone` 並 invalidate `["me-dashboard"]`；409 `no_agent` → 立即停止。12 次用完仍未成功 → 新 phase `pending`，顯示新文案 `renewPending`，再 invalidate 一次。
- 元件卸載時必須停止輪詢（卸載後不得再呼叫 confirm、不得 setState）。
- 「確認中」（含慢速輪詢期間）**重新授權按鈕 disabled**（再按一次會備出新金鑰，撞 E7）；`pending`／`done`／`error` 時恢復可按。
- 測試用 props：既有 `retryDelayMs` 之外加 `slowRetryDelayMs`（預設 10000）；次數用具名常數。把註解「儀表板輪詢會自行更新」改成事實。
- `web/src/lib/copy.ts` `dashboard.status` 新增 `renewPending`——ZH：`鏈上尚未確認。請稍後重新整理頁面查看。` EN：`Not confirmed on-chain yet. Please refresh this page in a little while.`（不得有急迫用語；`renewConfirming` 原文不變）。
- 測試（`AgentAuthRow.test.tsx`）：(f) 快速階段 5 次 409 後，慢速第 2 次成功 → `renewDone`、confirm 共 7 次、最後有 invalidate；(g) 快速階段 502 → 進慢速、第 1 次成功 → `renewDone`；(h) 慢速 12 次全 409 → `renewPending`、不顯示 `renewDone`、confirm 共 17 次、按鈕可按；(i) 慢速期間按鈕 disabled；(j) 慢速期間卸載 → 之後 confirm 呼叫數不再增加；(k) 慢速遇 409 `no_agent` → 立即停止、`renewPending`；(l) 200 但 `known=false` → 繼續輪詢（不顯示成功）；(m) 新文案不含急迫用語。既有測試中與「5 次後即停」相關的斷言照新行為調整，並在回報列出改了哪幾條、為什麼。

**G3（W-B，R18）`deploy/RUNBOOK.md` §5.8m 第 5 節「跳過它」選項補上交互風險。**
寫明：前端上線後，被跳過那位客戶的儀表板**會出現「重新授權」按鈕**（剩 ≤30 天）。他一按並簽完，新金鑰同名取代舊金鑰（E5），而被跳過的那顆引擎還在跑舊程式、記憶體裡拿著舊金鑰、沒有授權監看 → 所有單被拒、心跳照報 ok、沒有告警（＝2026-12-21 事故的形態，而且發生在原本到期日**之前**）。處置二擇一並列：(a) 先告知該錢包主人「到期後到 HL 官網重簽，不要用儀表板的重新授權」；(b) 一旦發現他在儀表板續簽了（`extraAgents` 的位址變了／`agent.next.key` 出現或 `agent.key` 位址改變，§4(a)(e)），立刻重啟該 follower（新程式啟動會讀到轉正後的 `agent.key`）。再補一句後續：若他之後又到 HL 官網重簽**舊**位址，會把新金鑰擠掉、金鑰檔與鏈上再次不一致（處置見第 6 節）。最後明寫結論句：「跳過」不是零風險的保守選項，兩個選項的風險並列交使用者決定。

**G4（S-1）`scripts/run_copytrade.py`：第二次到期判定要在 `run_cycle` 拋例外時也執行。** 用 `try/finally` 包住 `run_cycle` 那一段（`handle_agent_expiry` 本身絕不 raise），不改變例外往外傳的行為、不影響外層 `finally` 的心跳。測試：`run_cycle` 替身先刪掉別種鎖（模擬 auto_rearm）再拋例外 → 該輪結束時鎖為 `agent_expiry`；例外照樣傳到原本的處理路徑（沿用既有測試對例外路徑的斷言方式）。

**G5（S-2，R19）`src/spark/copytrade/agent_watch.py`：從未成功讀到鏈上之前，讀取失敗不得讓下一次查核等 600 秒。**
- 現況：`_tick` 在查詢前就寫 `self._last_check_s = now_s`，讀取失敗也算一次；引擎重啟後第一次讀取失敗就要等 600 秒，若重啟落在到期前約 10 分鐘內會完全錯過 U5。
- 修法：`_known is None`（本進程從未成功判定過）且本次讀取失敗 → 把 `_last_check_s` 還原成呼叫前的值（`None`），使下一輪必查。成功過一次之後，失敗照舊走 600 秒（D10 不變）。`unknown_streak` 與「連續 6 次」warn 行為不變。
- 測試：(n) `tests/test_agent_watch.py`——啟動後連續 3 次讀取失敗 → 3 次 tick 各查一次（共 3 次查詢）；第 4 次成功後再失敗 → 回到 600 秒節奏；(o) `tests/test_agent_expiry_flatten.py`——在 `vu − 9 分鐘` 啟動、第一次讀取失敗、第二輪（+60 秒）成功 → 第二輪即平倉上 `agent_expiry` 鎖。
- 變異證據：還原成現況 → (n)(o) 失敗。

**G6（S-3）`src/spark/keystore/envfile.py` `_write_new_key`：寫入失敗時刪掉剛建立的空檔再把例外往外拋**（只刪本次 `O_EXCL` 建出來的那個檔；`os.open` 本身失敗時不刪任何東西）。測試：`os.write` 替身拋 `OSError` → 例外傳出、檔案不存在、之後再 `stage_agent_key` 成功。既有的 `import_agent_key` 若不是走這個 helper 就不動。

**G7（S-4）補測試：** `promote` 失敗、隨後 `keysvc.address` 也失敗 → DB 的 `agent_address` 不變、回 `authorized True`。變異證據：`if new_addr != staged` 改成 `if new_addr is not None and new_addr != staged` → 新測試失敗。

**G8 文件（`deploy/RUNBOOK.md` §5.8m）：** (1) 第 3 節關於 API 快取的兩句依 G1 改寫成事實（何時快取、何時刪除；前端確認中會輪詢約 2 分鐘）；(2) 第 3 節查核時機補「引擎啟動後、第一次成功讀到鏈上之前，每輪都查」；(3) 第 8 節觸發條件補一句「每輪開頭與結束前各判一次（R14）；結束前那次在 `run_cycle` 拋例外時也會執行」。

**驗收（主線程親跑）：** `uv run pytest -q` 全綠；ruff；`cd web && npm test && npm run typecheck`；`git diff 0f406d6 --stat -- src/spark/copytrade/loop.py src/spark/copytrade/orders.py src/spark/copytrade/positions.py src/spark/copytrade/killswitch.py deploy/reload_follower.sh` 為空；兩支重現腳本翻轉（`probe_confirm_unknown_stale_cache.py` 的 `dashboard#1 +5s` 兩個情境都是 `authorized True`／`days_left 179`；`probe_first_read_fail.py` 的 `vu-9min` 情境出現 in-window view）；變異由主線程重做。

### Task 10-fix4 `@inline`：錢包未連接時「重新授權」不能是一顆沒有說明的反灰按鈕（裁決 R20）

**來源**：主線程 2026-12-24 做 T10-fix2／fix3 的版面檢查時發現（三輪審核都沒提到）。模擬頁面沒有接錢包，`AgentAuthRow.tsx` 的按鈕因
`disabled={!chainId || !loginAddress || lockButton}` 一直反灰、沒有任何說明。真實情境：**登入（server session）仍有效、但瀏覽器錢包上鎖或未連接**
（重開瀏覽器後很常見；onboarding 已有同一情境的處理：`web/src/components/wizard/ReconnectGate.tsx`）。授權到期的客戶回來看到一顆按不下去的按鈕，
違背 U3／「一鍵重新簽」的目的。

**範圍**：只改 `web/src/components/dashboard/AgentAuthRow.tsx`、`web/src/components/dashboard/AgentAuthRow.test.tsx`、`web/src/lib/copy.ts`（ZH／EN 各加一個鍵）；
其他測試檔若因新 hook 而壞，只准補 mock，不改斷言的意思。**不改** `useWalletLogin.ts`、`useSignTypedData.ts`、`WalletPicker.tsx`、`ReconnectGate.tsx`、`globals.css`、任何後端檔。

**先讀**：`web/src/components/wizard/ReconnectGate.tsx`（要照抄的寫法：`useWalletLogin({ connectOnly: true })`＋`<WalletPicker>`）、`web/src/lib/useWalletLogin.ts` 檔頭、
`web/src/components/dashboard/AgentAuthRow.tsx` 全檔、`AgentAuthRow.test.tsx` 開頭的 mock 區。

- [ ] **H1 行為**（`showButton` 為真時才有任何按鈕；`showButton` 為假時本 task 不得多出任何東西）
  - 錢包狀態取 wagmi `useAccount()` 的 `status`。「可簽」＝簽名 hook 的 `ready` 為真且 `chainId` 有值。
  - 可簽：行為與現在完全相同。
  - 不可簽且 `status === "disconnected"`：按鈕**文字改為 `c.reconnectBtn`、可按**（`lockButton` 或 `!loginAddress` 時仍 disabled；樣式 class 不變）。
    按下只做一件事：`login.start()`（`useWalletLogin({ connectOnly: true })`）——**不得**呼叫 `postAgentRenewalPayload`、不得接著自動簽名
    （連上之後按鈕變回「重新授權」，客戶再按一次才簽；每按一次只發生一件事，錢包視窗不會無預警跳出）。
    `login.phase !== "idle"` 時按鈕 disabled；`login.pickerOpen` 時照 ReconnectGate 渲染 `<WalletPicker>`；`login.error` 用既有的 `dash-agent-note`（`role="status"`）顯示。
  - 不可簽且 `status` 為 `connecting`／`reconnecting`（頁面剛載入、wagmi 正在還原連線）或 `connected`（client 還沒就緒的瞬間）：維持現狀——「重新授權」disabled、不顯示任何提示（避免載入時文字閃一下）。
  - `phase` 為 `busy`／`confirming` 時一切照舊（按鈕 disabled、文字不變）：慢速輪詢不需要錢包，錢包中途斷線不影響。
  - 錯誤狀態裡的「重試」（`retrySubmit`，重送已簽好的內容）不需要錢包，不動。
  - 不加紅框、不加急迫用語、不加新的說明句（2026-09-29 裁決）；版面高度不得因此改變（只有按鈕文字不同）。
- [ ] **H2 文案**：`copy.ts` 在 `renewBtn` 所在的同一個物件加 `reconnectBtn`：ZH「重新連接錢包」、EN「Reconnect wallet」（與 `wizard.reconnectButton` 同字，不跨命名空間借用）。ZH／EN 結構對稱。
- [ ] **H3 測試**（`AgentAuthRow.test.tsx`；既有 41 條不得改斷言的意思，需要時只調 mock 預設為「已連線、可簽」）
  - (a) disconnected＋renewable：按鈕名稱是 `reconnectBtn`、enabled；按下 → `login.start` 呼叫 1 次、`postAgentRenewalPayload` 0 次、`signRaw` 0 次。
  - (b) reconnecting（與 connecting 各一）：按鈕名稱是 `renewBtn`、disabled；找不到 `reconnectBtn`。
  - (c) disconnected → 之後 mock 變成已連線並 rerender：按鈕變回 `renewBtn`、enabled；此時按下才走原本的續簽流程（payload 1 次）。
  - (d) `login.pickerOpen` → 畫面上有 WalletPicker（可 mock 該元件，斷言帶入的 `candidates` 與 `onPick`→`login.choose`、`onCancel`→`login.cancelPicker`）。
  - (e) `login.error` 有值 → 以 `role="status"` 顯示該字串。
  - (f) `login.phase !== "idle"` → `reconnectBtn` disabled。
  - (g) disconnected 但 `renewable: false`（或 `known: false`）→ 沒有任何按鈕。
  - (h) disconnected＋`phase` 為確認中（走完簽名進入慢速輪詢後把 mock 切成 disconnected 並 rerender）→ 按鈕仍 disabled、輪詢照常打 confirm。
- [ ] **H4 驗收**：`export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test`（全綠，貼末尾）、`npm run typecheck`（無錯）；
  `git diff --stat bb5268b -- src tests scripts deploy` 為空（後端零改動）；自做至少 4 個變異並列出哪條測試抓到
  （disconnected 時仍 disabled、按 reconnect 時誤呼叫 payload、reconnecting 時誤顯示 reconnectBtn、`renewable:false` 時誤顯示按鈕）。**不得跑 `npm run build`、不得啟動 dev server。**
- [ ] **H5 commit**：`fix:` 一行敘述＋`Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`；不 push。

### Task 10-fix5 `@inline`：第四輪審核的修正（裁決 R21）

**來源**：`docs/superpowers/research/2026-12-24-agent-expiry-review-round4.md`（0 Critical／1 Warning／3 Suggestion；主線程親跑 `probes4/run_probe4.sh`，W-1 重現）。

**W-1 的機制**（已實跑確認）：`web/src/lib/wagmi.ts` 只設定 arbitrum、mainnet 兩條鏈。錢包停在別的鏈（HyperEVM 999、Base 8453…）時，wagmi 的
`useConnectorClient()` 丟 `ConnectorChainMismatchError`；全站 `QueryClient` 是 `retry: false`＋`staleTime: Infinity`（`web/src/app/providers.tsx`），錯誤狀態永遠留著，
客戶自己在錢包切回 Arbitrum 也不重抓（query key 沒變）。此時 `useAccount().status === "connected"`、`chainId` 有值、`useSignTypedData().ready === false`
→ fix4 的邏輯落到「重新授權」disabled、沒有任何說明。

**範圍**：只改 `web/src/components/dashboard/AgentAuthRow.tsx`、`web/src/components/dashboard/AgentAuthRow.test.tsx`、`web/src/lib/copy.ts`（ZH／EN 各加三個鍵）；
其他測試檔若因新 hook 而壞，只准補 mock，不改斷言的意思。**不改** `useSignTypedData.ts`、`wagmi.ts`、`useWalletLogin.ts`、`providers.tsx`、`StepSign.tsx`、`globals.css`、任何後端檔
（onboarding 的 `StepSign` 有同一個根因，屬既有行為，不在本 plan 範圍——只記入 §7）。

**先讀**：`AgentAuthRow.tsx` 全檔、`AgentAuthRow.test.tsx` 開頭 mock 區與「錢包未連接時的重新連接」那個 describe、`web/src/lib/useSignTypedData.ts`、`web/src/lib/wagmi.ts`、
`/private/tmp/claude-501/s/080011051729/scratchpad/probes4/AgentAuthRow.probe4.test.tsx`（用真 wagmi＋假錢包的寫法，可參考）。

- [ ] **J1 行為：網路不對時給一顆「切換到 Arbitrum」**
  - `AgentAuthRow` 內自己呼叫 wagmi `useConnectorClient()`（與 `useSignTypedData` 內那個是同一筆 query，不會多發請求），取 `isError` 與 `refetch`；另用 `useSwitchChain()` 取 `switchChainAsync`。
  - `chainBlocked` ＝ `walletStatus === "connected"` 且不可簽（`!signable`）且 connector client 那筆 query `isError` 且 `!lockButton`。
  - 按鈕四種狀態的優先序（由上而下，第一個成立的生效）：
    1. `lockButton`（`busy`／`confirming`）：照舊（disabled；`busy` 顯示 `renewBusy`，否則 `renewBtn`）。
    2. `needReconnect`（`disconnected`）：fix4 的「重新連接錢包」，不變。
    3. `chainBlocked`：文字 `c.switchChainBtn`、**可按**（`!loginAddress` 或切換進行中時 disabled；class 不變）。按下只做一件事：
       `await switchChainAsync({ chainId: arbitrum.id })`（`arbitrum` 從 `"wagmi/chains"` 取，與 `wagmi.ts` 相同）→ 成功後 `await refetch()`。
       **不得**呼叫 `postAgentRenewalPayload`、不得簽名、不得自動接著續簽。成功後按鈕自然變回「重新授權」（客戶再按一次才簽）。
       `switchChainAsync` 或 `refetch` 拋錯／refetch 後仍 `isError` → 以 `dash-agent-note`（`role="status"`）顯示 `c.switchChainFailed`；下一次按下時先清掉、變成可簽時也清掉。
    4. 其餘：現狀（可簽 → 「重新授權」可按；`connected` 但 client 還在載入、`connecting`／`reconnecting` → 「重新授權」disabled、不顯示任何提示）。
  - **客戶自己在錢包切鏈也要恢復**：`useEffect` 監看 `useAccount().chainId`——值改變且 connector client query 處於 `isError` 時呼叫一次 `refetch()`（不必重新整理頁面）。不得造成無限重抓（只在 `chainId` 變動時觸發）。
  - 不加紅框、不加急迫用語；`chainBlocked` 且未失敗時**不顯示任何說明句**（只有按鈕文字不同）。
- [ ] **J2 重新連接失敗的文案**（第四輪 S-1）：`login.error` 有值時，若等於 `COPY.login.noWallet` 照原字串顯示（「未偵測到瀏覽器錢包…」有用），**其餘一律顯示 `c.reconnectFailed`**
  （不再出現「登入失敗」「取消了簽署」「連接錢包」這些與儀表板情境對不上的字）。不改 `useWalletLogin.ts`。
- [ ] **J3 文案**（`copy.ts`，加在 `reconnectBtn` 旁，ZH／EN 對稱）：
  - `switchChainBtn`：ZH「切換到 Arbitrum」／EN「Switch to Arbitrum」
  - `switchChainFailed`：ZH「未能切換網路。請在錢包中手動切換到 Arbitrum，本頁會自動更新。」／EN「Couldn't switch networks. Please switch to Arbitrum in your wallet; this page will update automatically.」
  - `reconnectFailed`：ZH「錢包尚未連接。準備好後再點一次「重新連接錢包」即可。」／EN「Wallet not connected yet. When you're ready, click “Reconnect wallet” again.」
- [ ] **J4 測試**（`AgentAuthRow.test.tsx`；既有測試不得刪、不得改斷言的意思，mock 預設＝已連線、可簽、client query 非錯誤）
  - (a) connected＋`ready=false`＋client `isError=true`＋renewable：按鈕名稱 `switchChainBtn`、enabled、沒有任何 note；按下 → `switchChainAsync` 以 `{ chainId: 42161 }` 呼叫 1 次、之後 `refetch` 1 次、`postAgentRenewalPayload` 0 次、`signRaw` 0 次。
  - (b) (a) 之後把 mock 切成可簽並 rerender：按鈕變回 `renewBtn`、enabled；此時按下才走續簽（payload 1 次）。
  - (c) `switchChainAsync` reject → 顯示 `switchChainFailed`（`role="status"`）、按鈕仍是 `switchChainBtn` 可按；再按一次時提示先消失。
  - (d) 切換進行中（`switchChainAsync` 未 resolve）→ 按鈕 disabled。
  - (e) connected＋`ready=false`＋`isError=false`（載入瞬間）→ `renewBtn` disabled、沒有 `switchChainBtn`、沒有 note（既有 (b2) 的情境，補上「沒有 switchChainBtn」）。
  - (f) `chainId` 從 999 變成 42161 並 rerender、client 仍 `isError` → `refetch` 被呼叫 1 次；`chainId` 不變的 rerender 不呼叫。
  - (g) `chainBlocked` 條件成立但 `phase` 為確認中（走完簽名進慢速輪詢後把 mock 切成 `ready=false`＋`isError=true`）→ 按鈕仍是 `renewBtn` disabled。
  - (h) `chainBlocked` 但 `renewable: false` → 沒有任何按鈕。
  - (i) J2：`login.error` 為 `COPY.login.noWallet` → 原字串；為 `COPY.login.rejected`／`COPY.login.loginFailed` → 顯示 `reconnectFailed`，畫面上找不到原字串。
  - (j) 第四輪 S-2：`busy`（payload 還沒回來）期間把 mock 切成 disconnected 並 rerender → 按鈕仍 disabled、文字 `renewBusy`、`login.start` 0 次。
  - (k) 第四輪 S-3：快速階段 409 `no_agent` → `qc.invalidateQueries` 有被呼叫（斷言次數 ≥1 且發生在 confirm 之後）。
- [ ] **J5 驗收**：`export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test`（全綠，貼末尾兩行）、`npm run typecheck`（無錯）；
  `git diff --stat a2e185d -- src tests scripts deploy` 為空（後端零改動）；自做至少 6 個變異並列出哪條測試抓到
  （chainBlocked 時仍 disabled、按切換時誤呼叫 payload、切換成功後不 refetch、`isError=false` 時誤顯示 switchChainBtn、確認中誤顯示 switchChainBtn、`chainId` 變動時不 refetch）。**不得跑 `npm run build`、不得啟動 dev server。**
- [ ] **J6 commit**：`fix:` 一行敘述＋`Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`；不 push。

### Task 11（@inline）：到期鎖定期間的 Telegram 訊息——合成一則、每天一次、最多三則（U8）

**背景**：`agent_expiry` 鎖存在時，既有熔斷路徑每 15 分鐘重發兩則講「一般熔斷怎麼恢復」的訊息，對這種鎖是錯的指引
（正確的恢復方式是錢包主人重新授權，引擎會自動解鎖；照訊息去刪鎖檔反而會再平倉一次）：

- warn：`killswitch.auto_rearm_if_cooled_down` →「維持鎖定：觸發原因為 `agent_expiry`，不屬於可自動恢復的風險事件（…只能人工處理）」
- critical：`loop.run_cycle` 已熔斷短路 →「kill switch 已 tripped（…），本輪跳過所有交易動作；re-arm＝人工刪除該檔」

另外 `killswitch.trip` 的總結告警結尾寫「（re-arm＝人工刪此檔）」，`killswitch.manual_rearm` 的拒絕訊息也寫「只能人工處理」。

**使用者裁決（U8）**：合成一則、每天一次、只出現三天，之後不再出現。

**設計（主線程裁決 R22，實作不得更動；有疑義回報）**：

「那一則」＝既有的 `agent_unauthorized` 告警（`agent_watch._on_unauthorized`，本來就是到期後第一次發現立即發、之後每 86,400 秒重發）。
到期鎖定期間的時間線變成：到期前 15 分鐘 `agent_expiry_flatten` 預告＋`trip` 總結（各一次，既有）→ 到期當下第 1 則 → +24h 第 2 則 → +48h 第 3 則 → 之後不再發。
**「最多三則」只在 `agent_expiry` 鎖存在時生效**：沒有這個鎖而授權不在鏈上（`COPY_AGENT_EXPIRY_FLATTEN=false`、引擎在最後 15 分鐘沒在跑、授權被客戶在別處取代）
＝部位可能真的無人管理，維持既有行為（每 86,400 秒重發、不設上限、文字不變）。

**改動清單（只准動這些；`orders.py`、`positions.py`、`sizing.py`、`scale_latch.py` 零改動）**：

1. `src/spark/copytrade/killswitch.py`
   - 新增公開函式 `agent_expiry_lock(root: Path) -> dict | None`：`halt_status(root)` 的結果其 `reason == REASON_AGENT_EXPIRY` 時回該 dict，否則 `None`
     （沒鎖、別種鎖、payload 讀不到 → 一律 `None`；payload 讀不到時 `halt_status` 的 `reason` 是 `None`，自然走既有的一般訊息＝fail 到「大聲」那一側）。
   - `auto_rearm_if_cooled_down`：解析 payload 之後、`rearm_allowed_for` 判定之前，`reason == REASON_AGENT_EXPIRY` → **直接 `return False`、不發任何通知**。其他 reason 的行為與文字逐字不變。
   - `manual_rearm`：`reason == REASON_AGENT_EXPIRY` 時 `_stay` 的文字改為
     「觸發原因為 `agent_expiry`（代理授權到期前自動平倉）：這種鎖定無法以『立即恢復跟單』解除；錢包主人重新授權後會自動解除，不需人工處理」，
     `dedup_key` 維持 `manual_rearm_blocked:agent_expiry`。其他 reason 逐字不變。
   - `trip` 的總結告警：`reason == REASON_AGENT_EXPIRY` 時結尾的「（re-arm＝人工刪此檔）」改為「（錢包主人重新授權後自動解除，請勿手動刪檔）」。
     其他 reason 逐字不變。**`trip` 的動作順序（寫鎖→撤單→平倉→覆寫鎖→告警）一行都不准動**，只改這段字串的組法。
   - 不改 `_AUTO_REARM_REASONS`／`_MANUAL_REARM_REASONS`／`rearm_allowed_for`／`rearm_after_agent_renewal`／`halt_status`。
2. `src/spark/copytrade/loop.py`：`run_cycle` 的已熔斷短路，在 `owner_close_terminal` 分支之後、既有 `notifier.critical(... dedup_key="tripped")` 之前加：
   `agent_expiry_lock(root) is not None` → **不發通知**，直接 `return tripped_report()`。其他 reason 走原路徑、文字逐字不變。`loop.py` 只准有這一處改動（外加 import）。
3. `src/spark/copytrade/agent_watch.py`
   - 新常數 `EXPIRY_LOCK_ALERT_MAX = 3`。
   - `_State` 新欄位 `unauthorized_alert_count: int = 0`，`to_json` 一併輸出。
   - `_load_state`：**舊檔沒有這個鍵 → 當 0，其餘欄位照常保留**（用 `raw.get("unauthorized_alert_count", 0)`；正式機現有的狀態檔沒有這個鍵，
     若因缺鍵落到「全新狀態」會把 `sent` 清掉、重發到期提醒）。有這個鍵但不是非負整數（含 bool）→ 沿用既有慣例 raise → 全新狀態。
   - `AgentWatch.__init__` 新增 keyword 參數 `expiry_lock: Callable[[], dict | None] = lambda: None`。
   - `_on_authorized`：`unauthorized_alert_count` 歸零（與 `unauthorized_alerted_at_s = None` 同處）。
   - `_on_unauthorized`：
     1. `lock = self._call(self._expiry_lock, "expiry_lock", None)`（絕不 raise；讀取拋例外 → 當作沒有鎖＝走既有不設上限的路徑）；
     2. `lock is not None` 且 `unauthorized_alert_count >= EXPIRY_LOCK_ALERT_MAX` → `return`（不發、不動狀態）；
     3. 既有的 86,400 秒間隔判斷不變；
     4. 文字：`lock is None` → 既有文字逐字不變；`lock is not None` →
        `f"代理授權已到期：錢包 {self._user}，使用中的代理 {view.address}。到期前已自動平倉並停止跟單；"`
        `"錢包主人到儀表板按重新授權後會自動恢復，不需人工處理（請勿手動刪除鎖定檔）。"`
        ＋（`lock.get("residual_exposure")` 為真時）`"⚠️ 自動平倉時有殘留暴險（部位未平乾淨或掛單未撤），請確認帳戶。"`
        ＋`f"（第 {n}／{EXPIRY_LOCK_ALERT_MAX} 則，每天一則）"`，`n` ＝這一則送出後的計數；
        等級 `critical`、`dedup_key` `agent_unauthorized` 不變；
     5. 送達（`delivered` 為真）才 `unauthorized_alerted_at_s = now_s` 且 `unauthorized_alert_count += 1`（兩種文字都累加；上限只在有鎖時生效）。
4. `scripts/run_copytrade.py`：建 `AgentWatch` 的地方多傳 `expiry_lock=lambda: agent_expiry_lock(state_root)`。只准有這一處改動（外加 import）。

**測試（全離線；新測試放既有對應測試檔）**：

- `killswitch`：(a) `agent_expiry` 鎖下 `auto_rearm_if_cooled_down` 回 False 且 notifier **零筆**記錄（含冷靜期已過的時間點）；(b) `leader_revoked` 鎖下仍發原本那則 warn（文字含「只能人工處理」、key `rearm_blocked:leader_revoked`）；
  (c) `manual_rearm` 在 `agent_expiry` 鎖下的文字含「重新授權後會自動解除」、不含「只能人工處理」，鎖仍在；(d) `trip(reason=agent_expiry)` 總結含「重新授權後自動解除」、不含「人工刪此檔」；其他 reason 的總結仍含「re-arm＝人工刪此檔」；
  (e) `agent_expiry_lock`：無鎖／別種鎖／payload 壞掉 → None；`agent_expiry` 鎖 → dict 且帶 `residual_exposure`。
- `loop`：(f) `agent_expiry` 鎖下 `run_cycle` 回 tripped、交易所零寫入、notifier 沒有 `dedup_key == "tripped"` 的記錄；(g) `drawdown` 鎖下那則 critical 仍在、文字含「re-arm＝人工刪除該檔」。
- `agent_watch`：(h) 有鎖：t0、t0+24h、t0+48h 各發一則（文字含「已自動平倉」「第 1／3 則」…「第 3／3 則」、不含「無人管理」），t0+72h、t0+96h 不發；
  (i) 計數跨重啟保留（用同一個 `state_path` 新建 `AgentWatch`，第 4 則仍不發）；(j) 授權回來（`_on_authorized`）後計數歸零，下一次到期鎖重新從第 1 則開始；
  (k) 沒有鎖：第 4、5 則照發、文字是既有的「既有部位無人管理」（逐字不變）；(l) 舊格式狀態檔（沒有新鍵、`sent` 有值）載入後 `sent` 保留、計數 0；
  (m) 發送失敗不累加計數、不更新時鐘；(n) `expiry_lock` 拋例外 → 當作沒有鎖、`tick` 不 raise；(o) `residual_exposure` 為真時文字含「殘留暴險」。
- `run_copytrade` 接線：(p) 真的經 `build` 出來的 `AgentWatch` 在狀態根有 `agent_expiry` 鎖、鏈上未授權時，發的是「已自動平倉」那一則；整輪沒有 `dedup_key == "tripped"` 與 `rearm_blocked:agent_expiry` 的記錄。

**驗收（逐條附輸出）**：
1. `uv run pytest -q` 全綠（基線 4205 passed, 43 deselected；只會增加）。
2. `uv run ruff check src tests scripts` 乾淨。
3. `git diff --stat main -- src/spark/copytrade/orders.py src/spark/copytrade/positions.py src/spark/copytrade/sizing.py src/spark/copytrade/scale_latch.py` 為空。
4. `git diff main -- src/spark/copytrade/loop.py` 只有 import 與已熔斷短路那一處。
5. 每一條新測試都要能抓到對應的錯：回報時列出你實際做過的變異（至少：拿掉 loop 的靜音、拿掉 auto_rearm 的靜音、上限改成不判鎖、計數不持久化、舊狀態檔缺鍵改成 raise）與各自轉紅的測試名。

**文件（主線程自己做，builder 不動）**：RUNBOOK §5.8m 第 3、4(d)、8 節與附錄 B；本檔 §9。

### Task 11-fix1（@inline）：第一輪審核 C1、W1–W3、S1（報告 `docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round1.md`）

**C1（主線程已重現）**：`agent_expiry_lock` 只看 `reason`、不看鎖檔的 `phase`。到期前自動平倉做到一半進程被終止（重啟、OOM、崩潰）→ 鎖檔停在
`phase == "flatten_in_progress"`、沒有失敗清單 → 被當成「已平倉、無殘留」：既有的大聲訊息全被靜音、平倉不會重試，到期後發三則「已自動平倉…不需人工處理」然後永久沉默，而部位其實還在。

**裁決 R24（實作不得更動）**——靜音與三則上限只適用於「確定已平倉完成」的到期鎖：

1. `killswitch.agent_expiry_lock(root)`：除了 `reason == REASON_AGENT_EXPIRY`，**還要鎖檔的 `phase == "complete"`** 才回 dict；`phase` 是別的值、缺這個鍵、
   或鎖檔讀不到／不是 dict → 回 `None`（沿用同檔 `owner_close_terminal` 的 fail-closed 先例；`phase` 另外讀一次鎖檔 JSON 即可，**不要**改 `halt_status` 的回傳形狀——它會進心跳）。
   回 `None` 的後果＝全部走改動前的路徑：`loop` 每 15 分鐘的 critical、`agent_unauthorized` 每天一則不設上限、文字是「既有部位無人管理」。這正是這種狀態該有的音量。
2. `killswitch.auto_rearm_if_cooled_down` 的靜音條件改成 **`agent_expiry_lock(root) is not None`**（不再只比對 `reason`）：`agent_expiry` 但 `phase` 未完成時，照舊發原本那則 warn。
   `manual_rearm` 的換字、`trip` 總結的換字仍只看 `reason`（它們是一次性的文字，不是靜音）。
3. `agent_watch._on_unauthorized`：**有殘留暴險時不設上限**——上限條件改為
   `lock is not None and not lock.get("residual_exposure") and st.unauthorized_alert_count >= EXPIRY_LOCK_ALERT_MAX`。
   文字：`lock is not None` 時仍用「代理授權已到期…」那一則；`residual_exposure` 為真時帶「⚠️ 自動平倉時有殘留暴險…」那句、**不帶**「（第 n／3 則，每天一則）」結尾
   （它不會在三則後停）；無殘留時照舊帶結尾。理由：殘留暴險＝部位沒平乾淨、到期後無人管理，屬於「關鍵動作失敗要大聲」；使用者的「三天就好」針對的是已平倉、只等續簽的正常鎖定期。
4. `loop.py`、`scripts/run_copytrade.py` 不需要再改（它們只呼叫 `agent_expiry_lock`）。

**補測試**：
- (q) `agent_expiry` 鎖但 `phase == "flatten_in_progress"`（用 `trip` 中途例外或直接寫鎖檔造出來）：`agent_expiry_lock` 回 None；`run_cycle` 發原本的 `tripped` critical；
  `auto_rearm_if_cooled_down` 發原本的 `rearm_blocked:agent_expiry` warn；經真實接線的 `AgentWatch` 在未授權時發的是「既有部位無人管理」且第 4、5 天照發。鎖檔缺 `phase` 鍵同上。
- (r) 殘留暴險（`phase == "complete"`、`failures` 非空）：第 1–5 天每天一則都發、每則含「殘留暴險」、不含「第」「／3 則」；`loop` 與 `auto_rearm` 仍靜音。
- (s)＝W1／W3：對 `leader_revoked`、`cost_breach`、`total_drawdown`、`drawdown`、空字串 reason、未完成的 `owner_close`（`phase != "complete"`）、reason 非字串、鎖檔內容壞掉
  逐一參數化：`run_cycle` 仍發 `dedup_key == "tripped"` 的 critical；`auto_rearm_if_cooled_down` 的通知與改動前逐字相同（可恢復的原因在冷靜期內不發、不可恢復的發原 warn）；`agent_expiry_lock` 回 None。
- (t)＝W2：經真實接線（`make_agent_watch`）且狀態根是**別種鎖**（例如 `leader_revoked`、`drawdown`）＋鏈上未授權：告警文字是「既有部位無人管理」，第 4、5 天照發（不套三則上限）。
- (u)＝S1：授權回來但 `valid_until_ms` 與先前相同時計數也歸零（同位址到期後原位址重簽的情境不一定改變到期時刻以外的任何東西——直接用同一個 `valid_until_ms` 造）。

**驗收**：
1. `uv run pytest -q` 全綠（基線 4230 passed, 43 deselected；只會增加）。
2. `uv run ruff check src tests scripts` 乾淨。
3. `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/repro_f1.py` 的輸出翻轉：`run_cycle` 與 `auto_rearm` 都有通知、`agent_unauthorized` 6 天內 >3 則、第 1 則不含「已自動平倉」。
4. 審核報告的存活變異 M1、M2、M3、M11、M11b、M40、M41、M44（`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/mutate.py <id>`）現在都被抓到；逐一列出轉紅的測試名。
   該腳本若因為產品碼改動而套不上某個變異，改成手動做等價變異並說明。
5. `git diff main -- src/spark/copytrade/loop.py scripts/run_copytrade.py` 與 `747262a` 當時相同（這兩檔本輪零改動）；`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 相對 main 零改動。

### Task 11-fix2（@inline）：第二輪審核 C1——靜音必須建立在交易所讀到的事實上（報告 `docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round2.md`）

**第二輪 C1（主線程已重現 `probes-t11r2/p1_cancel_fail.py cancel_false`／`partial_fill`）**：鎖檔 `phase == "complete"` 且沒有殘留旗標，不代表帳戶真的沒部位——
單張撤單失敗（`trip` 只發 critical、不寫旗標）、IOC 平倉只成交一部分（仍記為平倉成功）、部位快照之後才成交的掛單（產生的新部位沒被平）三種情況，鎖檔都長得像「乾淨完成」，
於是全部靜音、三則「不需人工處理」後沉默，而部位或掛單還在、授權失效後無人管理。

**這是第一輪 C1 的同一類錯第二次出現**（把「鎖檔怎麼寫」當成「帳戶現在是什麼」）。不再逐點補旗標，改成結構性修法。

**裁決 R25（實作不得更動；取代 R24 第 3 點）**——鎖檔是「我們做過什麼」的記錄，不是帳戶現況；**靜音與三則上限只在引擎親自向交易所讀到「無部位且無掛單」之後才生效**：

1. `src/spark/copytrade/killswitch.py`
   - 新常數 `EXPIRY_FLAT_MARK_RELPATH = Path("var/copytrade/agent_expiry_flat.json")`（「已確認帳戶清空」標記檔；內容 `{"tripped_at": <該鎖的 tripped_at 原字串>, "confirmed_at": <ISO UTC>}`）。
   - 新函式 `expiry_flat_check_pending(root: Path) -> bool`：鎖存在、`reason == REASON_AGENT_EXPIRY`、`phase == "complete"`、且**沒有**與該鎖 `tripped_at` 相符的標記檔 → True；其餘（沒鎖、別種鎖、未完成、鎖檔讀不到、已有相符標記）→ False。絕不 raise。
   - 新函式 `mark_expiry_lock_flat(root: Path) -> bool`：只在 `expiry_flat_check_pending(root)` 為真時寫標記檔（原子寫：tmp＋`os.replace`），成功回 True；非 pending 或寫檔失敗（OSError）回 False＋`logger.warning`，絕不 raise。**不改寫鎖檔本身。**
   - `agent_expiry_lock(root)`：條件再加一條——**標記檔存在且其 `tripped_at` 等於鎖檔的 `tripped_at`** 才回 dict。標記檔讀不到／不是 dict／`tripped_at` 不符（上一把鎖留下的舊標記）→ None。
     其餘既有條件（reason、`phase == "complete"`）不變。`halt_status` 回傳形狀不變。
   - `rearm_after_agent_renewal`、`trip`、`auto_rearm_if_cooled_down`、`manual_rearm` 不需要再改（舊標記靠 `tripped_at` 不符自然失效，不必刪）。
2. `scripts/run_copytrade.py`
   - 新函式 `confirm_expiry_lock_flat(adapter, ex, state_root: Path) -> None`（絕不 raise）：
     `expiry_flat_check_pending(state_root)` 為假 → 直接 return（**不做任何交易所讀取**）；
     為真 → 讀部位與掛單，**用與收尾相同的兩個讀取**（`adapter.get_positions(ex.my_address)`——`make_revocation_wind_down` 取快照用的那一個；掛單用 `killswitch.trip` 內取掛單的同一個呼叫），不另找端點；
     任一讀取拋例外 → `logger.warning` 後 return（**讀不到 ≠ 沒部位**）；有任何數量不為 0 的部位、或有任何掛單 → return（不寫標記）；兩者皆空 → `mark_expiry_lock_flat(state_root)`。
   - 呼叫點：`cycle()` 內**開頭那次** `handle_agent_expiry(...)` 之後緊接著呼叫一次（同一個 `if agent_watch is not None:` 區塊內）。`finally` 裡那次 `handle_agent_expiry` 之後**不**呼叫（下一輪開頭會做）。
   - `pending` 期間每輪都會再讀一次，直到確認清空為止（例如客戶自己把殘留平掉之後）；確認之後不再讀——之後客戶自己手動開的倉不會把訊息再吵起來（那不是引擎留下的）。
3. `src/spark/copytrade/agent_watch.py`：**拿掉 R24 第 3 點的殘留暴險特例**——`lock is not None` 就套三則上限、文字帶「（第 n／3 則，每天一則）」、不再有「⚠️ 自動平倉時有殘留暴險」那句
   （有東西沒清掉的情況現在根本拿不到 `lock`，走的是「既有部位無人管理」不設上限那條）。
   「已自動平倉」那則的文字改為：
   `f"代理授權已到期：錢包 {self._user}，使用中的代理 {view.address}。到期前已自動平倉並停止跟單（已確認帳戶無部位、無掛單）；"`
   `"錢包主人到儀表板按重新授權後會自動恢復，不需人工處理（請勿手動刪除鎖定檔）。"` ＋ `f"（第 {n}／{EXPIRY_LOCK_ALERT_MAX} 則，每天一則）"`。
4. `src/spark/copytrade/loop.py`：零改動。

**結果**：正常情況（平倉乾淨）→ 同一輪就確認清空 → 靜音、三則、之後不再出現（U8）。任何「還有部位或掛單」「交易所讀不到」「標記寫不進去」→ 拿不到 `lock` → 全部走改動前的路徑
（每 15 分鐘 `tripped` critical、`rearm_blocked` warn、每天一則不設上限的「既有部位無人管理」）。

**補測試／調整測試**（`u8_o`、`u8_r*` 等因 R25 而必須改寫或刪除的 `u8_` 測試可以動，回報列出；非 `u8_` 的既有測試不得改，改不過就停下來回報）：
- (v) 真實流程（經 `rc.main` 建出的 world）：平倉乾淨 → 同一輪寫出標記檔 → 之後靜音、到期後三則（文字含「已確認帳戶無部位、無掛單」「第 n／3 則」）、第 4、5 天不發。測試 world 的假交易所必須在平倉後真的回報無部位（若現有 world 不會更新部位，調整 world 而不是在測試裡手寫標記檔）。
- (w) 單張撤單失敗（回 False 與拋例外各一）、(x) IOC 只成交一部分、(y) 快照之後才出現的部位：都**不寫標記**；`run_cycle` 每輪發 `tripped` critical、`auto_rearm` 發 `rearm_blocked:agent_expiry` warn、到期後 `agent_unauthorized` 第 4、5 天照發且文字是「既有部位無人管理」。
- (z) 讀取拋例外（部位、掛單各一）→ 不寫標記、`cycle()` 不 raise；之後某輪讀到清空 → 寫標記 → 從那一輪起靜音。
- (aa) 上一把鎖留下的舊標記（`tripped_at` 不同）→ `agent_expiry_lock` 回 None、`expiry_flat_check_pending` 為 True；重新確認後才靜音。標記檔內容壞掉／不是 dict 同上。
- (ab) 標記檔寫入失敗（OSError）→ `mark_expiry_lock_flat` 回 False、不 raise、維持大聲。
- (ac) 沒有鎖、別種鎖（`drawdown`、`leader_revoked`、未完成的 `agent_expiry`）：`confirm_expiry_lock_flat` **零次**交易所讀取（用計數器斷言）、不寫標記。
- (ad) 已確認清空之後帳戶又出現部位（客戶手動開倉）→ 維持靜音、不再讀（計數器斷言）。
- (ae) `agent_watch`：`lock` 的 `residual_exposure` 為真也照樣三則上限、帶「第 n／3 則」。

**驗收**：
1. `uv run pytest -q` 全綠（基線 4265 passed, 43 deselected）。前景跑完。
2. `uv run ruff check src tests scripts` 乾淨。
3. `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p1_cancel_fail.py <cancel_false|cancel_raise|partial_fill>` 三種模式的輸出都翻轉（`run_cycle` 與 `auto_rearm` 有通知、`agent_unauthorized` 6 天內多於 3 則、第 1 則不含「不需人工處理」）。腳本若因介面變動跑不起來，複製一份只做最小修改並說明。
4. 變異（改產品碼→跑相關測試→**把原內容寫回**，不要用 `git checkout`）：至少做 (i) `agent_expiry_lock` 不看標記、(ii) 標記不比對 `tripped_at`、(iii) `confirm_expiry_lock_flat` 有部位也寫標記、(iv) 有掛單也寫標記、(v) 讀取例外當成清空、(vi) 非 pending 也讀交易所、(vii) `finally` 那次之後也呼叫（應由 (ad)／讀取計數抓到或說明為等價）；列出各自轉紅的測試名。
5. `git diff 5356af9 -- src/spark/copytrade/loop.py` 為空；`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 相對 main 零改動；`killswitch.trip` 函式本體零改動（`git diff 5356af9 -- src/spark/copytrade/killswitch.py` 不得碰到 `trip`）。
6. 回報 `get_open_orders`（`trip` 用的那一個）是否涵蓋觸發單（止盈／止損／條件單）——只需讀程式碼回答並附 `檔案:行號`，不要為此改程式。

### Task 11-fix3（@inline）：第三輪審核 C1、W1、S1——「確認清空」要有格式正確的正面證據（報告 `docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round3.md`）

**第三輪 C1（主線程已重現 `probes-t11r3/p1_malformed_200.py malformed`）**：交易所回 2xx 但內容不是正常資料（HTML、空 body、`{}`、`{"error": …}`）時，SDK 不拋例外，
`HyperliquidAdapter.get_positions` 以 `state.get("assetPositions", [])` 回 `[]`；`confirm_expiry_lock_flat` 把它當成「無部位」寫下標記，之後永久靜音並發出「已確認帳戶無部位」。
「把讀不到當成沒有」第三次出現（前兩次是把鎖檔當成帳戶現況）。

**裁決 R27（實作不得更動）**——確認清空必須建立在**格式經過驗證的完整回應**上，缺任何一個預期欄位就是「讀不到」：

1. `src/spark/exchange/hyperliquid.py`：`HyperliquidAdapter` 新增**唯讀**方法 `account_is_flat(self, address: str) -> bool`，嚴格解析、任何不合預期一律 `raise ValueError`（訊息不含回應全文，只寫哪個欄位不對）：
   - `state = self._info.user_state(address)`：必須是 `dict`；`"assetPositions"` 鍵**存在**且是 `list`；`"marginSummary"` 鍵存在、是 `dict`、且含 `"accountValue"`（這是「這真的是一份帳戶狀態」的正面證據）；
     `assetPositions` 每一項必須是 `dict`、含 `dict` 型別的 `"position"`、其 `"szi"` 可轉成 `Decimal`。
   - `raw = self._info.frontend_open_orders(address)`：必須是 `list`；每一項必須是 `dict` 且含 `"oid"`。
   - 回傳 `True` 若且唯若**所有** `szi == 0`（或 `assetPositions` 為空）**且**掛單清單為空；否則 `False`。多單、空單、任一個部位不為 0、任何一張掛單（含觸發單、reduce-only、母單未成交的子單）都算「還有東西」。
   - 兩個讀取用的端點與既有 `get_positions`／`get_open_orders` 相同（同一個 dex 範圍）。**既有的 `get_positions`、`get_open_orders` 一個字都不准改**（它們在交易路徑上，改動要另案）。
2. `src/spark/exchange/base.py`、`src/spark/exchange/fakes.py`：`ExchangeAdapter` 介面與 `FakeAdapter` 各補上 `account_is_flat`（`FakeAdapter` 依其內部的部位與掛單狀態回答）。只准加這一個方法；`tests/test_base_types.py` 的結構性斷言（不含 withdraw／transfer）若列舉方法集合，照實補上這個唯讀方法即可。
3. `scripts/run_copytrade.py` 的 `confirm_expiry_lock_flat`：改成只呼叫 `adapter.account_is_flat(ex.my_address)`——拋任何例外 → `logger.warning`、不寫標記；回 `False` → 不寫標記；回 `True` → `mark_expiry_lock_flat`。
   不再呼叫 `adapter.get_positions`／`ex.get_open_orders`。其餘（pending 閘門、絕不 raise、呼叫點）不變。
4. `src/spark/copytrade/killswitch.py` 的 `mark_expiry_lock_flat`：寫入成功時 `logger.warning` 一行（刻意用 warning：本 repo 的 root logger 停在 WARNING，info 進不了 journald），
   內容含鎖的 `tripped_at` 與「已向交易所確認無永續部位、無掛單，此後到期鎖定改為每日提醒、最多三則」。不寫 `alerts.log`（那會動到心跳的告警計數）。
5. `src/spark/copytrade/agent_watch.py`：「已自動平倉」那則的括號文字由「（已確認帳戶無部位、無掛單）」改為「（已向交易所確認無永續部位、無掛單）」（確認範圍是預設永續帳本與掛單，不含客戶自己的現貨／其他 dex 持倉，不把話說過頭）。
6. `src/spark/copytrade/loop.py` 零改動；`killswitch.trip` 本體、`rearm_after_agent_renewal`、`halt_status` 不動；`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 不動。

**補測試／調整測試**（`u8_` 測試與 `tests/test_agent_expiry_flatten.py` 的 world 可依 R27 調整，回報列出；其他既有測試不得改，改不過就停下來回報）：
- (af) **用真的 `HyperliquidAdapter`＋假的 `_info`**（沿 `tests/test_hyperliquid_reads.py` 既有作法）逐一餵這些 `user_state` 回應，`account_is_flat` 都必須 **raise**：`{"error": "Could not parse JSON: <html>"}`、`{}`、`None`、`[]`、字串、
  缺 `marginSummary`、`marginSummary` 不是 dict、缺 `accountValue`、`assetPositions` 缺鍵、`assetPositions` 是 dict／None、項目不是 dict、缺 `position`、`szi` 不是數字。
  `frontend_open_orders` 回 `{}`、`{"error": …}`、`None`、字串、項目不是 dict、項目缺 `oid` → 都必須 raise。
- (ag) 同上用真的 adapter：正常空帳戶（`assetPositions: []`、合法 `marginSummary`、掛單 `[]`）→ True；只有 `szi == "0.0"` 的項目 → True；
  一個多單、一個**空單**（`szi` 為負）、兩個部位中**第二個**不為 0、**只有一張**掛單、只有一張**觸發單**（`isTrigger: true`）、只有一張 reduce-only 單 → 各自 False。
- (ah) 端到端（經 `rc.main` 建出的 world）：有殘留部位的完成鎖＋某一輪 `account_is_flat` 所依賴的讀取回「格式不對的 2xx」（world 以真實解析路徑或等價的 raise 模擬皆可，但 (af) 必須走真的 adapter）→ 不寫標記、維持大聲；之後也不會因為這種回應而靜音。
- (ai) `mark_expiry_lock_flat` 成功時有一筆 warning log（`caplog`），失敗與非 pending 時沒有。
- (aj) `confirm_expiry_lock_flat` 不再呼叫 `get_positions`／`get_open_orders`（world 的呼叫計數）；非 pending 時 `account_is_flat` 零次呼叫。
- 既有 (v)–(ae) 與 `test_04` 等若因讀取方式改變（計數的對象由 `get_positions` 變成 `account_is_flat`）而需調整，依 R26 的通則最小調整並逐條列出。

**驗收**：
1. `uv run pytest -q` 全綠（基線 4303 passed, 43 deselected）。前景跑完。
2. `uv run ruff check src tests scripts` 乾淨。
3. `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/p1_malformed_200.py malformed`（及 `empty_body`）輸出翻轉：標記不存在、`run_cycle` 與 `auto_rearm` 有通知、6 天內 `agent_unauthorized` 多於 3 則；`ok` 模式（部位還在）維持大聲。腳本若因介面變動跑不起來，複製到 `/private/tmp/claude-501/s/080011051729/scratchpad/fix3-work/` 做最小修改並說明。
4. 第三輪存活的四個變異的等價版（空單當清空、只剩一張掛單當清空、觸發單不算掛單、只看第一個部位——現在位置在 `account_is_flat`）全部被抓到；另做：(i) `assetPositions` 缺鍵改回預設 `[]`、(ii) 拿掉 `marginSummary` 檢查、(iii) 掛單不是 list 時當成空、(iv) `confirm_expiry_lock_flat` 把例外當成清空、(v) 拿掉成功時的 log。列出各自轉紅的測試名（還原用寫回原內容，不用 `git checkout`）。
5. `git diff ff56eb0 -- src/spark/copytrade/loop.py` 為空；`git diff main -- src/spark/exchange/hyperliquid.py` 只有新增的方法（既有 `get_positions`／`get_open_orders` 零改動）；`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 相對 main 零改動；沒有新增任何交易所寫入。

### Task 11-fix4（@inline）：第四輪審核 C1——「確認清空」不能建立在單一時間點的兩次分開讀取上（報告 `docs/superpowers/research/2026-12-26-agent-expiry-lock-alerts-review-round4.md`）

**第四輪 C1（主線程已重現 `probes-t11r4/p1_read_order_race.py race`）**：`account_is_flat` 先讀部位、後讀掛單。自動平倉時若有一張掛單撤單失敗，之後某一輪確認時這張單剛好在兩次讀取之間成交，
部位讀取看到「無部位」、掛單讀取看到「無掛單」，帳戶被判成清空 → 寫標記 → 永久靜音並發出不實的「已向交易所確認無永續部位、無掛單」。
「一次觀察就當成事實」這一類錯第四次出現（鎖檔內容 → 鎖檔 phase → 格式不對的回應 → 兩次讀取不同時間點），本輪改成結構性條件：**永久靜音必須建立在跨輪次、連續多次的正面讀取上**。

**裁決 R28（實作不得更動）**：

1. **讀取順序對調**（`src/spark/exchange/hyperliquid.py` 的 `account_is_flat`）：先 `self._info.frontend_open_orders(address)`、後 `self._info.user_state(address)`。
   理由寫進 docstring：先確認「沒有掛單」之後，既有掛單就不可能再變出部位；後讀的部位看得到在那之前成交的一切。兩個回應都必須**完整驗證格式**後才回傳（掛單非空時仍要讀並驗證帳戶狀態；任何一邊格式不對一律 `ValueError`）。
   判定條件、錯誤訊息、驗證項目一律不變。docstring 的範圍說明改正：`frontendOpenOrders` 不帶 dex 時**包含客戶自己的現貨掛單**，有現貨掛單時回 False（方向是維持大聲，刻意接受）。
   `get_positions`／`get_open_orders` 仍然一個字不准改。
2. **跨輪次連續確認**（`scripts/run_copytrade.py`；常數放 `src/spark/copytrade/killswitch.py`）：
   - 常數：`EXPIRY_FLAT_CONFIRM_READS = 3`、`EXPIRY_FLAT_CONFIRM_MIN_GAP_S = 30`、`EXPIRY_FLAT_GRACE_S = 300`。
   - `killswitch.py` 新增 `expiry_flat_pending_tripped_at(root: Path) -> str | None`：pending（定義同現有 `expiry_flat_check_pending`）時回該鎖的 `tripped_at` 字串，否則 None；絕不 raise。`expiry_flat_check_pending(root)` 改為 `expiry_flat_pending_tripped_at(root) is not None`（行為不變）。
   - `scripts/run_copytrade.py`：把 `confirm_expiry_lock_flat` 改成一個**帶記憶體狀態的小類別**（名稱自訂，例如 `ExpiryFlatConfirmer(adapter, ex, state_root, *, monotonic_fn=time.monotonic)`，`__call__()` 或 `.run()` 每輪呼叫一次；
     `main` 裡建一個、`cycle()` 在原呼叫點呼叫）。狀態只有兩個欄位：目前追蹤的 `tripped_at`、連續次數 `streak`（外加上一次計入的單調時鐘時刻）。規則：
     a. 不 pending → `streak = 0`、不讀交易所。
     b. pending 但 `tripped_at` 與追蹤中的不同 → 先 `streak = 0`、改追蹤新的。
     c. `streak > 0` 且距上一次**計入**的讀取不到 `EXPIRY_FLAT_CONFIRM_MIN_GAP_S` 秒 → 本輪不讀、不加、不歸零（防輪距被設得很短時三次讀取擠在同一瞬間）。
     d. 讀一次 `adapter.account_is_flat(ex.my_address)`（**每輪最多一次**）：拋任何例外 → `logger.warning`、`streak = 0`；回傳值 `is not True` → `streak = 0`；`is True` → `streak += 1`、記下時刻。
     e. `streak >= EXPIRY_FLAT_CONFIRM_READS` → 呼叫 `mark_expiry_lock_flat(state_root)`。它回 False（寫檔失敗）時 `streak` 不動，下一輪照規則再讀一次、再試寫。
     f. 整個呼叫絕不 raise（最外層 `except Exception: logger.exception(...)`）。狀態只在記憶體：程序重啟＝從 0 重來（方向安全）。
   - `mark_expiry_lock_flat` 成功時的 warning log 文字補上「連續 3 次」字樣（例如「…已連續 3 輪向交易所確認無永續部位、無掛單…」；數字取自常數）。
3. **確認期間的短暫安靜期**（否則正常情況會在平倉後那一兩輪先發一次使用者要求拿掉的兩則訊息）：
   - `killswitch.py` 新增 `expiry_lock_quiet(root: Path, *, now_s: float | None = None) -> bool`，回 True 若且唯若下列任一成立；任何例外回 False（＝大聲）：
     (i) `agent_expiry_lock(root) is not None`（已確認清空，沿用現有函式，**該函式本身不改**）；
     (ii) 鎖是 `agent_expiry`、`phase == "complete"`、`halt_status(root)["residual_exposure"] is False`（必須恰為 False；True 或 None 都不算）、鎖的 `tripped_at` 能解析成帶時區的時間，
          且 `0 <= now_s − tripped_at 的 epoch 秒 <= EXPIRY_FLAT_GRACE_S`（`now_s` 預設 `time.time()`；`tripped_at` 在未來＝負值 → 不算）。
   - `auto_rearm_if_cooled_down` 與 `loop.py` 的 `run_cycle` 已熔斷短路：把現有的 `agent_expiry_lock(root) is not None` 判斷換成 `expiry_lock_quiet(root, ...)`（`auto_rearm_if_cooled_down` 傳它自己的 `now_s`；`run_cycle` 沒有現成時鐘就用預設）。`loop.py` 只准動 import 與這一個判斷式（含註解）。
   - **`agent_watch` 的接線不變**：`make_agent_watch(... expiry_lock=lambda: agent_expiry_lock(state_root))`——三則上限與「已向交易所確認…」文字**只**在標記檔寫入（連續三次確認）後生效；安靜期內發的 `agent_unauthorized` 仍是「既有部位無人管理」、不設上限。
   - 已知並接受：鎖檔沒有殘留旗標、但帳戶其實沒清空時，每 15 分鐘的兩則訊息會晚最多 300 秒才開始（平倉當下的 `trip` 總結訊息已照常發出）。
4. 告警文字、`trip()` 本體與動作順序、`rearm_after_agent_renewal`、`halt_status` 的回傳形狀、`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py`、`get_positions`／`get_open_orders` 一律不動。沒有新增任何交易所寫入。

**補測試／調整測試**（`u8_` 測試、`tests/test_hyperliquid_account_is_flat.py` 與 `tests/test_agent_expiry_flatten.py` 的 world 可依 R28 調整，回報逐條列出；非 `u8_` 的既有測試只准因「確認改成跨三輪」造成的讀取次數／輪數變化做最小調整（R26 通則），其他原因變紅就停下來回報）：
- (ak) 真的 `HyperliquidAdapter`＋假 `_info`：呼叫順序是先 `frontend_open_orders` 後 `user_state`；假 `_info` 模擬「第一個被呼叫的讀取之後、第二個之前，唯一一張掛單成交變成部位」→ `account_is_flat` 回 False（把 `probes-t11r4/p1_read_order_race.py race` 的情境收成測試）；
  掛單非空＋帳戶狀態格式不對 → raise；帳戶有部位＋掛單格式不對 → raise。
- (al) 確認器單元測試（假 adapter＋可控單調時鐘）：1 次、2 次清空 → 無標記；連續 3 次（各隔 ≥30 秒）→ 第 3 次寫標記；「清空、清空、非清空、清空、清空」→ 無標記，再一次清空才寫；例外同樣歸零；
  `tripped_at` 換了歸零；30 秒內的第二次呼叫不讀交易所也不改變次數；不 pending 時零讀取且次數歸零；標記寫入後零讀取；寫檔失敗下一輪重試；回傳非 bool 的 truthy 值歸零；任何情況不 raise；每次呼叫最多讀一次。
- (am) 端到端（經 `rc.main` 的 world）：正常平倉 → 第 1、2 輪無標記、`agent_expiry_lock` 為 None，但**沒有** `tripped`／`rearm_blocked:agent_expiry` 通知（安靜期）；第 3 輪寫標記；之後靜音、三則上限、文字含「已向交易所確認」。
  第四輪 C1 情境（撤單失敗的掛單在某一輪兩次讀取之間成交）→ 永遠不寫標記；過了 300 秒後 `tripped`／`rearm_blocked:agent_expiry` 照發；`agent_unauthorized` 不設上限、文字是「無人管理」。
  world 增加一個**空單**殘留的情境（第四輪觀察 O2：測試替身把空單當清空的變異要被抓到）。
- (an) `expiry_lock_quiet`：年齡 0／300 → True、301／負值 → False；`residual_exposure` 為 True／None → False；`phase` 非 complete、別種 reason、沒鎖、`tripped_at` 解析不出來、鎖檔壞掉 → False；已有相符標記 → 不論年齡都 True；內部例外 → False。
- (ao) 安靜期內（無標記）`agent_watch` 發的那一則是「無人管理」版本、不計入上限行為（連發超過 3 天仍照發）。
- 既有守門測試（其他 reason 的鎖逐字不變、`trip` 不平第二次、不寫入）不得放寬。

**驗收**：
1. `uv run pytest -q` 全綠（基線 4373 passed, 43 deselected）。前景跑完。
2. `uv run ruff check src tests scripts` 乾淨。
3. 重現腳本（介面變了就複製到 `/private/tmp/claude-501/s/080011051729/scratchpad/fix4-work/` 做最小修改並說明改了什麼；時鐘要推到安靜期之後再看通知）：
   `probes-t11r4/p1_read_order_race.py race` 的等價版輸出翻轉——標記不存在、`run_cycle` 與 `auto_rearm` 有通知、6 天內 `agent_unauthorized` 多於 3 則且不含「已向交易所確認」；
   `probes-t11r3/p1_malformed_200.py` 的 `malformed`／`empty_body`／`ok` 等價版仍然大聲。
4. 變異（還原一律寫回原內容，不用 `git checkout`；列出各自轉紅的測試名）：讀取順序改回先部位後掛單；`EXPIRY_FLAT_CONFIRM_READS` 改 1、改 2；非清空不歸零；例外不歸零；`tripped_at` 換了不歸零；拿掉最小間隔；
   安靜期上界拿掉；安靜期不看 `residual_exposure`；不看 `phase`；接受負年齡；`agent_watch` 接線改用 `expiry_lock_quiet`；`loop.py` 改回只看 `agent_expiry_lock`；`auto_rearm_if_cooled_down` 改回只看 `agent_expiry_lock`。
5. `git diff main -- src/spark/exchange/hyperliquid.py` 只有新增的 `account_is_flat`（既有方法零改動）；`git diff 10fa085 -- src/spark/copytrade/loop.py` 只有 import 與那一個判斷式；`orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 相對 main 零改動；`trip()` 本體相對 `10fa085` 零改動。

## 7. 殘留風險（上線後仍存在，已知並接受或待觀察）

- 客戶簽完到引擎換金鑰之間最多一輪（約 60 秒）寫入會被拒；掛單不受影響（E8），下一輪對帳補上。
- E7 的 pending removal 持續時間未量；連續續簽兩次的第二次會被 HL 拒絕，前端顯示 HL 的錯誤。
- 客戶若有其他三個具名代理占滿名額，且我方代理已到期（名字查不到）→ 新增會被 HL 拒絕；前端顯示 HL 的錯誤，需客戶自行移除一個。
- 引擎查 `extraAgents` 的 HL 權重未量測；基準頻率每 follower 每 600 秒一次，續簽視窗內每輪一次（上限 30 分鐘）。部署後看 `journalctl -u 'filet-follower@*'` 有無 429。
- U5 上線後，到期時部位已被平掉；仍會留下無人管理部位的情形只剩：引擎在到期前 15 分鐘那段時間沒在跑、平倉單被交易所拒絕或部分成交未完（走既有殘留暴險告警）、`COPY_AGENT_EXPIRY_FLATTEN=false`、或授權不是自然到期而是被客戶在別處取代／移除（沒有預告，無從提前平倉）。
- U5 的代價：客戶若拖到最後 15 分鐘才續簽，部位會先被平掉（實現損益、付手續費），續簽後再依 leader 現況重新建倉。到期前 14／7／3／1 天的提醒文字會寫明這件事。

- （第一輪審核觀察 O1）新舊兩把代理同時在鏈上（續簽時取名回落到 `cfg.agent_name` 而與鏈上名不同、或舊代理是無名代理）：引擎只要使用中那把還在鏈上就不換，會在舊金鑰的視窗內多平倉一次，舊金鑰過期後換到新金鑰並自動解鎖。會自行恢復；改成「預備檔也在鏈上且到期更晚時優先換用」是設計變更，未做。
- （O2）系統時鐘往回跳超過剩餘視窗：`agent_expiry` 鎖會被解開，時鐘追上後再平倉一次。NTP 以 slew 調整，風險低。
- （O3）多分頁同時送 payload 與 confirm：可能備出第三把金鑰，之後續簽被 HL 以 E4 拒絕直到舊的過期。需要兩個請求剛好交錯。
- （O4）`agent_expiry` 鎖期間客戶送「平倉並撤銷」：被既有的已熔斷短路略過（部位本來就已平），續簽解鎖後該請求多半已逾時被丟棄並發 critical。回撤鎖下也是同樣的既有行為。
- （R14 殘留）`run_cycle` 執行期間剛好跨過到期時刻：第二次視窗判定已不成立，該輪若開了新倉不會被平。
- `agent_expiry` 鎖期間，既有熔斷路徑會發「只能人工處理」「re-arm＝人工刪除該檔」兩則訊息，對這個原因不適用；本次不改 `loop.py`／`killswitch.py` 的既有文字，只在 RUNBOOK 註明。要改文字需使用者同意動核心迴圈。

- （第五輪觀察 2，既有行為、本 plan 未改變）頁面載入時錢包在 arbitrum／mainnet（wagmi 已拿到 client），之後錢包才移到別的鏈（例如 999）：按鈕仍是可按的「重新授權」，會直接以該鏈的 chainId 簽名送出（不會出現「切換到 Arbitrum」）。後端是刻意取錢包當下的鏈當 `signatureChainId`（`src/spark/publicapi/approvals.py`），SDK 註解寫任何鏈皆可，但**沒有主網實證**；若 HL 拒收，客戶會看到 HL 回的錯誤訊息（不碰錢，切回 Arbitrum 再按即可）。R21「不在未經實證的鏈上簽」只涵蓋「載入時就在錯的鏈」那一半。
- （第四輪 W-1 的同根因，既有行為、不在本 plan 範圍）onboarding 的 `StepSign` 在錢包停在 arbitrum／mainnet 以外的鏈時同樣簽不了（`useConnectorClient` 報 `ConnectorChainMismatchError`）；本 plan 只處理儀表板續簽列（R21）。
- （R17 殘留；第三輪審核 S-B 更正觸發條件）前端慢速輪詢（約 2 分鐘）用完、顯示「鏈上尚未確認」時，元件自己那次重新整理儀表板就會把續簽前的狀態寫進快取（不需要另有一次一般的儀表板讀取）；新位址若在這之後才上鏈，畫面最多再舊 300 秒，之後下一次讀取會自行轉正。
- （第二輪觀察）金鑰服務長期壞掉、鏈上清單非空、我方代理已到期：儀表板顯示「—」而非「已到期」，也沒有按鈕（金鑰服務壞著本來就無法續簽）；引擎有自己的讀取路徑，照樣發 `agent_unauthorized`。
- （第二輪觀察）到期日顯示的是 UTC 日期、沒有標時區，UTC+8 的客戶在部分時段會看到差一天（剩餘天數不受影響）。
- （第二輪觀察）`/api/ops/health` 的列沒有投影 `agent_checked_at_s`；HL 連續多天讀不到時面板仍顯示上次狀態，只在連續 6 次失敗時發一則 warn。新鮮度要看心跳檔（RUNBOOK §5.8m 4(b)）。
- （第二輪觀察）follower 已升級、前端還沒上線的部署窗口內若有帳號觸發 `agent_expiry`，舊前端會顯示「已完成平倉並撤銷」指引卡。部署前「先確認沒有 ≤15 分鐘到期的帳號」可避開。

- **（2026-12-25 第三輪審核帶出，既有問題、本次不處理）** `HyperliquidAdapter.get_positions` 以 `state.get("assetPositions", [])` 解析：交易所回 2xx 但內容不是帳戶狀態時（SDK 對非 JSON 回 `{"error": …}` 而不拋例外）會回空清單。這個方法在**交易路徑**上（讀 follower 與 leader 的部位），假空可能被當成「沒有部位」。實際多常發生未量測。本次只在新增的確認路徑用嚴格解析（R27），沒有動交易路徑；要改需另開 plan 並重新審核。
- **（2026-12-26 第四輪審核帶出，R28 已知並接受）** 「確認清空」是連續 3 輪（約兩分鐘）向交易所讀到無部位無掛單。交易所的查詢節點若連續落後超過這段時間、且剛好有殘留掛單在這段期間成交，仍可能誤判成清空（推測，未觀測過）。另外，鎖檔沒有殘留旗標但帳戶其實未清空時，每 15 分鐘的兩則訊息最多晚 300 秒才開始（平倉當下的總結訊息照常即時發）。客戶自己在同一個錢包留有現貨掛單時，永遠判為未清空，三則上限不會生效（維持大聲）。

## 8. 回報格式（每個 task）

(a) 一段話：做了什麼、關鍵取捨；(b) 改動檔案清單（路徑:行號範圍）；(c) 每條驗收的指令與輸出末尾；(d) plan 沒涵蓋而你需要主線程裁決的事（沒有就寫「無」）。未滿足的驗收要明說。不要貼大段原始碼。你必須親自執行全部步驟，不得使用 Agent 工具再委派。

## 9. 進度（主線程維護）

| Task | 狀態 | commit | 主線程親跑的驗收 |
|---|---|---|---|
| 1 | 完成 | `1ea7b27` | 全套 3945 passed／ruff 乾淨／`extraAgents` 兩處皆經 `parse_extra_agents`／介面與 plan 一致 |
| 2 | 完成 | `3b9ac44` | 全套 3981 passed／ruff 乾淨／payload handler 已讀 |
| 3 | 完成 | `34b51a3` | 全套 3981 passed／`promote_staged` 順序已讀（link→replace）／分派改查表 |
| 4 | 完成（T4-fix1 併入 T5） | `a101dd7` | `tests/test_agent_watch.py` 68 passed／ruff 乾淨／主線程親做六個變異全數被抓到（decide 反向、due_alert 取最大、不 rebind、平倉視窗上界 ×10、unknown 當 unauthorized、已過期算在視窗內） |
| 5 | 完成（含 T4-fix1 `1868d68`） | `283cd0a` | 全套 4073 passed／ruff 乾淨／`loop.py`、`killswitch.py`、`orders.py`、`positions.py` 零改動／主線程親做三個變異全被抓到（對包裝物件 setattr、executor signer 不換、心跳覆寫用錯狀態） |
| 5A | 完成（含主線程小修 R7） | `50f80d1`＋R7 修正 | 全套 4104 passed／ruff 乾淨／`killswitch.py` 對 main 只有新增 47 行、零刪除，`trip` 與既有 rearm 零改動／`loop.py`、`orders.py`、`positions.py` 零改動／主線程親做七個變異全被抓到（無遠期到期即解鎖、拿掉 is_tripped、收尾用錯 reason、忽略開關、unauthorized 也觸發、now 以秒傳入、rearm 不看 reason） |
| 6 | 完成 | `66ff38e` | 全套 4143 passed／ruff 乾淨／`_resolve_agent`、`_agent_authz`、兩個端點已讀／主線程親做四個變異全被抓到（未上鏈就轉正、讀取失敗被快取、續簽忽略鏈上名字、續簽 payload 用了現有位址） |
| 7 | 完成（含主線程補測試） | `dfa11cd`＋補測試 | `npm test` 86 檔 902 passed（基線 863）／`npm run typecheck` 無錯／元件與 diff 已讀／新增 CSS 無紅框無底色（`--neg` 只用在文字）／主線程親做八個變異：七個被抓到（拿掉 renewable 閘門、`known=false` 當成功、409 不重試、說明常開、標籤覆寫不看狀態、已到期不標 danger、expectedSigner 寫錯），一個存活（任何錯誤都重試）→ 補兩條測試後被抓到。**未做畫面實看**（截圖檢查排在 Task 9 之後） |
| 7B | 完成 | `71f044f` | 全套 4165 passed, 43 deselected（主線程親跑）／ruff 乾淨／`npm test` 86 檔 914 passed／typecheck 無錯／diff 已讀／`src/spark/copytrade`、`src/spark/filet`、`scripts` 相對 `5fb544e` 零改動／主線程親做八個變異：七個被抓到（忽略 tripped、agent_expiry 仍給 resume_at、拿掉 note 分支、expiryHalt 不看 state、說明行對任何 halted 都出現、設定頁用 role=alert、設定頁改用 resumable 判斷），一個存活（`_dashboard_halt_reason` 拿掉 `hb.fresh`）——等價變異：呼叫端在心跳過期時 `tripped` 已是 None，接受。**畫面量測（production build＋Playwright，API 全 mock）**：390px 中英文浮層 left 39／right 319（視窗 390）、1280px left 145／right 425；開合前後卡片高度差 0；無橫向捲動；觸控點一下開、再點收、點外部收；`halt_reason=agent_expiry` 的兩個情境（到期前視窗內、已到期）都沒有「已完成平倉並撤銷」卡、有一行中性說明；沒有 `halt_reason` 的 halted 仍顯示該卡（既有行為不變）。設定頁只有單元測試、未截圖 |
| 8 | 完成 | `2755ee9` | 主線程親跑測試網：`uv run pytest tests/integration/test_agent_rotation_testnet.py -m integration -q` → 1 passed（76 秒）／測試檔已讀（8 步驟齊、只用測試網、`finally` 有 sweep）／主線程親做一個變異（`rebind_agent_signer` 改成不換＋拿掉 wallet 斷言）→ 在步驟 6 失敗「換簽章者後撤單未被交易所接受」，證明步驟 6 是真的寫入證據、E5 在測試網成立。builder 取捨（主線程認可）：步驟 2 用 SDK `Exchange.order` 直接掛單、不帶 builder（測試網未核准 builder 費率；只在測試檔內）；步驟 3 用 httpx 直送以讀到被拒字串。`AgentWatch` 建構子實際參數名是 `in_use_address`（plan 寫 `in_use`） |
| 9 | 完成（含主線程兩處小修） | `991bb02`＋小修 | RUNBOOK §5.8m 全文已讀（277 行）／`architecture.md` §6a 與 `CLAUDE.md` 紅線 5 新增行已讀（CLAUDE.md 1 增 0 刪）／主線程抽核：引用的章節（§3.2、§4.2、§5.5.4、§5.8l、§9.2）與腳本（`deploy/reload_follower.sh`、`deploy/ops/web_build_swap.sh`）存在；`key_files_signature`＝(inode, mtime_ns)（touch 會觸發重查）、`should_check` 的查核時機、`_resolve_agent` 的 DB 自癒三步與文件敘述一致。主線程小修：`config.py` 的 `agent_expiry_flatten` 註解對齊 R7（builder 發現）；RUNBOOK 第 6 節(丁)「下一輪」改寫準。**RUNBOOK 的指令未在正式機實跑**（文件已註明哪些是讀程式推論） |
| 10 | 第一輪：1 Critical／5 Warning／4 Suggestion（reviewer 親跑全套 4165 passed、前端 914 passed、自做 19 個變異存活 4 個）；主線程親跑兩支重現腳本，C1、W1 皆重現 → 修正中（Task 10-fix1） | | 報告：`docs/superpowers/research/2026-12-24-agent-expiry-review-round1.md` |
| 10-fix1 | 完成（含主線程裁決 R16 改一條既有測試） | 見 git log（fix＋docs 兩個 commit） | 全套 4182 passed, 43 deselected／ruff 乾淨／`npm test` 86 檔 919 passed／typecheck 無錯／`src/spark/copytrade`、`reload_follower.sh`、前端非測試檔相對 `7583d5e` 零改動／**兩支重現腳本翻轉**：`probe_keysvc_down.py` 第一次 `known False`、金鑰服務恢復 +120 秒 `authorized True`＋`promote` 一筆；`test_probe_rearm_in_window.py` 第一輪結束即為 `agent_expiry` 鎖（平倉 1、撤單 2）／產品程式 diff 與 RUNBOOK diff 已讀／主線程親做七個變異全被抓到（清單為空也回 unknown、不計 staged 讀取失敗、不計 address 讀取失敗、金鑰服務正常也回 unknown、第二次判定寫死關閉、第二次判定移到 run_cycle 之前、第二次判定無視開關） |
| 10 第二輪 | 0 Critical／2 Warning／4 Suggestion；第一輪各條確認已修（reviewer 親跑全套 4182 passed、前端 919 passed；第一輪存活的四個變異現皆被抓到；另做 17 個變異存活 3 個，其中 2 個實務上走不到）；主線程親跑兩支重現腳本，W-A、S-2 皆重現 → 修正中（Task 10-fix2） | | 報告：`docs/superpowers/research/2026-12-24-agent-expiry-review-round2.md` |
| 10-fix2 | 完成（主線程驗收時補兩條測試） | `d86f958`（fix）、`f7ea526`（docs）、`fd93d2e`／`aa39298`（主線程補測） | 全套 4204 passed, 43 deselected（補測前；補測後該檔 84 passed）／ruff 乾淨／`npm test` 86 檔 928 passed／typecheck 無錯／`loop.py`、`orders.py`、`positions.py`、`killswitch.py`、`config.py`、`reload_follower.sh` 相對 `05068d7` 零改動／**兩支重現腳本翻轉**：`probe_confirm_unknown_stale_cache.py` confirm 502 後 +5 秒儀表板即 `authorized True`、`days_left 179`（兩個情境）；`probe_first_read_fail.py` 重啟於到期前 20／12／9 分鐘且第一次讀取失敗，皆進得了平倉視窗／產品程式 diff 與 RUNBOOK diff 已讀／主線程親做變異：前端 6 個抓到 5 個，存活的「慢速確認成功後不刷新儀表板」補測 `fd93d2e` 後被抓到；後端 9 個抓到 8 個（讀取失敗不清快取、unknown 不清、payload 不清、confirm 502 不清、confirm 409 不清、首次讀取失敗不還原計時、寫檔失敗不刪空檔、第二次判定移出 finally），存活的「payload 回 502（金鑰服務讀不到）那條路不清快取」補測 `aa39298` 後被抓到。**未做**：這一輪的前端改動沒有重做截圖檢查（只有單元測試） |
| 10 第三輪 | **0 Critical／0 Warning／3 Suggestion**；第二輪 W-A、W-B、S-1～S-4 逐條確認已修（reviewer 親跑全套 4205 passed、前端 928 passed；做 29 個變異存活 3 個：2 個等價、1 個是既有測試缺口 S-C）；主線程親跑三支探針，S-A、S-B、S-C 皆重現 | | 報告：`docs/superpowers/research/2026-12-24-agent-expiry-review-round3.md` |
| 10-fix3 | 完成（主線程自行小修，未再送審） | 見 git log（fix＋test＋docs） | S-A：`AgentAuthRow.tsx` 快速階段遇 409 `no_agent` 直接 `pending`、不進慢速輪詢（+6 行），既有測試改用慢速間隔 1ms 並斷言 confirm 只打 1 次——拿掉修正該測試失敗／S-B：RUNBOOK §5.8m 與 §7 的 R17 殘留改寫觸發條件（`pending` 那次重新整理本身就會寫入快取）／S-C：兩條 G4 測試加心跳斷言（`result=error`、鎖狀態）——「例外時不發心跳」變異現被抓到（2 failed）／`tests/test_agent_expiry_flatten.py` 41 passed、ruff 乾淨、`npm test` 86 檔 928 passed、typecheck 無錯 |
| 10-fix4 | 完成（主線程驗收時補一條測試） | `b26c352`（fix）、`6feef34`（主線程補測） | `npm test` 86 檔 944 passed／typecheck 無錯／後端零改動（commit 只動四個 web 檔；`StatusCard.agentExpiry.test.tsx` 只補 mock）／產品 diff 已讀（`useWalletLogin` 的 `connectOnly` 路徑不簽 SIWE、不清 query 快取、mount 時無副作用）／主線程親做 8 個變異：6 個被抓到，1 個等價（按重連時多呼叫 `handleRenew`——未連線時 `chainId` 為空，函式開頭即返回），1 個存活（可簽判定不看 `ready`）補測 `6feef34` 後被抓到／**真實頁面實看**（本機正式 build、API 模擬、無錢包的 headless Chromium，中英文 × 1280／390 × 剩 2 天／已到期共 8 組）：按鈕顯示「重新連接錢包」且可按、按下後出現中性灰字「未偵測到瀏覽器錢包…」、沒有任何 POST、無橫向捲動；原 `shot.mjs` 全部案例重跑 `BAD: []`。**未驗**：真的有錢包擴充套件時的連線→變回「重新授權」→簽名整段（只有單元測試） |
| 10 第四輪 | 0 Critical／**1 Warning**／3 Suggestion（範圍 `db010f5..a2e185d`；第三輪 S-A／S-B／S-C 確認已修；reviewer 用真 wagmi＋假錢包實跑 9 支探針、做 34 個變異存活 6 個＝4 等價＋2 測試缺口）；主線程親跑 `probes4/run_probe4.sh`，W-1 重現（錢包在 999／8453 鏈時按鈕永遠 disabled、切回 42161 也不恢復） → 修正中（Task 10-fix5）。另：主線程以假錢包在真實頁面實走續簽三情境（很快確認／慢速輪詢後確認／一直未確認），畫面與送出內容皆符合預期（`scratchpad/agent-row/shot4.mjs`） | | 報告：`docs/superpowers/research/2026-12-24-agent-expiry-review-round4.md` |
| 10-fix5 | 完成 | `574fba5` | `npm test` 86 檔 964 passed／typecheck 無錯／後端零改動（`git diff --stat a2e185d -- src tests scripts deploy` 為空）／產品 diff 已讀／主線程親做 12 個變異：11 個被抓到，1 個等價（重連與切換網路兩個標籤的判斷順序——兩者條件互斥）／第四輪探針重跑：錢包在 999／8453 鏈時按鈕現為「切換到 Arbitrum」可按、錢包切回 42161 後自動變回可按的「重新授權」／**真實頁面實走**（本機正式 build、真 wagmi、假錢包起始於 999 鏈、API 與 HL 全模擬、無對外請求）：(A) 按「切換到 Arbitrum」→「重新授權」→ 簽 1 次 → 已更新授權；(B) 在錢包端自行切鏈 → 按鈕自動變回「重新授權」（`wallet_switchEthereumChain` 0 次）；(C) 切換被拒 → 出現中性提示、按鈕仍可按 → 再按成功後提示消失；三情境切換階段皆無 payload／簽名呼叫，送出的 approveAgent 內容與簽章核對無誤／回歸：`shot4.mjs`（Arbitrum 錢包三情境）、`shot3.mjs`、`shot.mjs` 全部同前（`BAD: []`） |
| 10 第五輪 | **0 Critical／0 Warning／1 Suggestion**（範圍 `a2e185d..74eac63`；第四輪 W-1、S-1、S-2、S-3 確認已修；reviewer 用真 wagmi＋假錢包實跑 13 支探針、做 32 個變異存活 4 個＝3 等價＋1 個實務上走不到的測試缺口）；主線程親跑 `probes5/run_probe5.sh`，S-1（R11）重現 | | 報告：`docs/superpowers/research/2026-12-24-agent-expiry-review-round5.md` |
| 10-fix6 | 完成（主線程自行小修一行，未再送審） | 見 git log（fix） | 第五輪 S-1：`login.error` 的提示只在仍需重新連接（`needReconnect`）時顯示——拿掉修正新測試 (i2) 失敗；`probes5` R11 重跑：錢包從別的路徑連上後提示消失、續簽完成後只剩「已更新授權」／`npm test` 86 檔 965 passed／typecheck 無錯。第五輪觀察 2 記入 §7 |
| 部署 | 完成（2026-12-24 13:37–13:45 UTC，`DEPLOYED_VERSION`＝`daa9f74`） | `daa9f74`（main＝origin/main） | 主線程親跑：部署前三查＋`diff -rq`（執行期差異全在預期清單）／有倉位下的倍率偏離評估（+1.6%、−6.0%，皆 <8%）／keysvc→API→逐顆 follower（各看三輪，皆 `no_action`、倉位與掛單不變、心跳 `agent` 與鏈上一致）→前端 `web_build_swap.sh` 結束碼 0／`filet_regression_check --http --ssh` 67/67／未驗證：真實錢包擴充套件與主網實際續簽。完整記錄：RUNBOOK 附錄 B |
| 11 | 完成（含主線程裁決 R23 改一條既有測試的鍵集合） | `747262a` | 全套 4230 passed, 43 deselected（主線程親跑）／ruff 乾淨／產品 diff 已讀／`orders.py` 等四檔零改動／主線程親做 16 個變異全被抓到 |
| 11 第一輪審核 | **1 Critical／3 Warning／2 Suggestion**（reviewer 親跑全套 4230 passed；做 13 個變異存活 9 個）；主線程親跑 `repro_f1.py`，C1 重現（鎖檔停在 `flatten_in_progress` 時三則「已自動平倉」後沉默）→ 修正中（Task 11-fix1，裁決 R24） | | 報告：`docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round1.md` |
| 11-fix1 | 完成 | `5356af9` | 全套 4265 passed, 43 deselected（主線程親跑）／ruff 乾淨／產品 diff 已讀／`repro_f1_after.py` 輸出翻轉（主線程親跑）／`loop.py`、`run_copytrade.py` 本輪零改動 |
| 11 第二輪審核 | **1 Critical／0 Warning／1 Suggestion**；第一輪 C1、W1–W3、S1、S2 逐條確認已修（reviewer 親跑全套 4265 passed；23 個變異 20 個被抓到）；新 C1：鎖檔 complete 且無殘留旗標不代表帳戶清空（撤單失敗／部分成交／成交競態）；主線程親跑 `p1_cancel_fail.py` 兩種模式皆重現 → 修正中（Task 11-fix2，裁決 R25：改以交易所讀取為準） | | 報告：`docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round2.md` |
| 11-fix2 | 完成（R26 改一條既有測試的讀取次數斷言） | `ff56eb0` | 全套 4303 passed, 43 deselected（主線程親跑）／ruff 乾淨／產品 diff 已讀（只新增讀取、無新增寫入）／第二輪三種重現模式皆翻轉（主線程親跑）／主線程親做 12 個變異全被抓到／`loop.py` 本輪零改動 |
| 11 第三輪審核 | **1 Critical／1 Warning／1 Suggestion**；第二輪 C1 確認已修（reviewer 親跑全套 4303 passed；新做 13 個變異）；新 C1：交易所回格式不對的 2xx 時 `get_positions` 回空清單，被當成已清空；主線程親跑 `p1_malformed_200.py malformed` 重現 → 修正中（Task 11-fix3，裁決 R27：確認路徑改用嚴格解析） | | 報告：`docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round3.md` |
| 11-fix3 | 完成 | `10fa085` | 全套 4373 passed, 43 deselected（主線程親跑）／ruff 乾淨／產品 diff 已讀（`hyperliquid.py` 對 main 只增 45 行、0 刪除；`get_positions`／`get_open_orders` 未動）／第三輪三種重現模式（`malformed`／`empty_body`／`ok`）皆不寫標記檔、維持大聲（主線程親跑）／主線程親做 12 個變異：11 個被抓到，1 個存活屬等價變異（「回應不是 dict 時改當成空 dict」——下一道檢查因缺 `assetPositions` 照樣拋錯，行為不變）／`loop.py` 本輪零改動／主網真實回應形狀核對（唯讀公開端點）：兩個 follower 與 leader 皆回「非清空」、未用過的位址回「清空」，欄位假設成立 |
| 11 第四輪審核 | **1 Critical／0 Warning／0 Suggestion**；前三輪 Critical／Warning 逐條確認已修（reviewer 親跑全套 4373 passed；32 個變異 29 個被抓到、2 個等價、1 個只在測試替身存活）；新 C1：`account_is_flat` 先讀部位後讀掛單，殘留掛單在兩次讀取之間成交會被判成清空；主線程親跑 `p1_read_order_race.py race` 重現、`reordered` 對照組成立 → 修正中（Task 11-fix4，裁決 R28：對調讀取順序＋跨三輪連續確認＋確認期間 300 秒安靜期） | | 報告：`docs/superpowers/research/2026-12-26-agent-expiry-lock-alerts-review-round4.md` |
| 11-fix4 | 完成（R26 通則：`test_04` 的 `account_is_flat` 次數改為 2 並加「尚無標記」斷言） | `f27a877` | 全套 4439 passed, 43 deselected（主線程親跑）／ruff 乾淨／產品 diff 已讀（`hyperliquid.py` 對 main 只增 53 行、0 刪除；`loop.py` 只動 import 與一個判斷式；`agent_watch.py` 本輪零改動）／第四輪重現情境翻轉：不寫標記、過安靜期後 `tripped`／`rearm_blocked` 照發、6 天 6 則且不含「已向交易所確認」；第三輪三種模式仍大聲（主線程親跑 `fix4-work/` 兩支腳本）／主線程親做 18 個變異全被抓到（`mut_task11_fix4.py`）／工作樹乾淨 |
| 11 第五輪審核 | **0 Critical／0 Warning／2 Suggestion**——收斂。前四輪 Critical／Warning 逐條確認已修（reviewer 親跑全套 4439 passed；32 個變異 29 個被抓到、1 個等價、2 個存活即 S1／S2；另以 3000 組隨機序列檢查「標記只在同一把鎖連續 3 次、相隔 ≥30 秒讀到清空後寫入」無違規）；S1（安靜期 300 秒沒被字面值釘住）、S2（第 2、3 次讀取之間的最小間隔沒測）由主線程各補一條測試，兩個存活變異重跑後皆被抓到；觀察 O1–O6 不改（O4：確認進度不對外、讀到非清空不寫日誌——已寫進 RUNBOOK §5.8m） | `d59b4f8`（測試） | 報告：`docs/superpowers/research/2026-12-26-agent-expiry-lock-alerts-review-round5.md`；最終版全套 4440 passed, 43 deselected、ruff 乾淨（主線程親跑） |
| 11 部署 | 完成（2026-12-26 14:30–14:38 UTC，`DEPLOYED_VERSION`＝`dbacc52`，七檔熱修 over `daa9f74`） | `dbacc52`（main＝origin/main） | 主線程親跑：部署前三查／正式機七檔 md5 與 `daa9f74` 一致／備份／安裝後 md5 與 import 驗算／倍率偏離 +1.5%、−6.4%（<8%）／逐顆重啟各看四輪（皆 `no_action`、部位與掛單不變、心跳 `agent` 與鏈上一致、journal 無 warning）／`filet_regression_check --http --ssh` 67/67／API、keysvc、前端未重啟。未驗證：主網端到端的標記檔與三則上限（首例預期 `f6b3e7…` 2026-12-27 14:30 UTC）、Telegram 實際送達。完整記錄：RUNBOOK 附錄 B |

### 主線程裁決記錄

- **R1（T1 回報，2026-12-24）**：`tests/publicapi_helpers.py` 的 `FakeHL.agents` 維持 dict 子類 `_AgentsByUser`（同時支援 `hl.agents[k] = [...]` 與 `hl.agents(user)`），**不改**既有四個測試。登記名與到期時刻用 `FakeHL.agent_names`／`FakeHL.agent_valid_until_ms`（鍵＝小寫位址）。Task 6 需要「`hl.agents` 拋例外」時，在 `FakeHL` 加一個屬性 `agents_error: Exception | None = None`，`agents(user)` 被呼叫時若不為 None 就拋它——只加這一個注入點。
- **R2（T1 回報）**：`extraAgents` 回應不是 list 時，兩個讀取端現在都拋 `ValueError`（原本是 `TypeError`／`AttributeError`）。Task 5、6 處理讀取失敗時一律 `except Exception`（D5：任何讀取失敗都是 unknown），不得只接特定型別。
- **R3（T3 回報，主線程認可）**：`promote_staged` 轉正前先檢查預備檔權限（不安全 → `PermissionError`）；同一秒重試時 retired 檔已存在且與 `agent.key` 同 inode 視為已連好；`handle_promote` 在 `os.replace` 成功後讀新正式檔失敗會回 `internal`（實際已轉正）——Task 6 的解析順序步驟 2（比對 `keysvc.address`）負責接住這種情形，**Task 6 的測試要涵蓋它**（`promote` 回錯誤但 `keysvc.address` 已是新位址 → DB 仍被更新）。
- **R4（T4 回報，主線程認可）**：`rebind` 拋例外 → 該輪 view 為 `unauthorized`、`valid_until_ms=None`（不拿新金鑰的到期日去觸發平倉）；`snapshot()["checked_at_s"]`＝最後一次成功讀到鏈上的時間；`AgentView.address` 一律小寫；時鐘倒退時重發未授權告警；`is_agent_rejection` 片語偏寬只會多查一次鏈上，接受。
- **T4-fix1（主線程裁決，併入 Task 5 執行）**：門檻告警與未授權告警目前是「先記為已發、再呼叫 notifier」，發送失敗就永久漏掉。改成：`AgentWatch._notify` 回傳 notifier 的回傳值；`_on_authorized` 只有在回傳值**不是 `False`** 時才把門檻併入 `sent`；`_on_unauthorized` 只有在回傳值不是 `False` 時才更新 `unauthorized_alerted_at_s`。notifier 拋例外視同 `False`。新增測試：notifier 第一次回 `False`、600 秒後下一次查核回 `True` → 同一個門檻被重送一次且之後不再送；未授權告警同理。`Notifier` 介面回傳值語意見 `src/spark/copytrade/notifier.py:8-28`。
- **R5（T5 回報，主線程認可；plan 原文錯誤）**：`HyperliquidAdapter._exchange` 是 `ResilientExchange`（`src/spark/resilience.py:104-109`，只有 `__getattr__`）。對它 `setattr` 只會在包裝物件上長出影子屬性、內層 SDK 的 `wallet` 沒換，而讀回來卻是新值。實作改為設在內層 `_ex.wallet`，設完驗證讀回的就是新 signer，否則 raise。
- **R6（T5 回報，主線程認可）**：`ActionRecord` 只有 `place` 帶 `error` 欄位，所以 E6 加速重查只對掛單被拒有效；續簽情境由「預備檔 mtime 在 1800 秒內每輪都查」涵蓋，不改 `executor`。`rebind_agent_signer` 列為 `ExchangeAdapter` 抽象方法。notifier 回 `False`（含被 dedup 吞掉）時下一次查核重送，接受。
- **R7（T5A 驗收，主線程裁決並自行修正）**：`COPY_AGENT_EXPIRY_FLATTEN=false` **只關「觸發平倉」，不關「續簽後解鎖」**（推翻 Task 5A 第 3 點「整段略過」的原文）。理由：開關的用途是誤觸時止血；若連解鎖一起關，關掉開關後 `agent_expiry` 的鎖反而永遠解不開。`handle_agent_expiry` 多一個參數 `flatten_enabled`。
- **R8（T5A 回報，主線程認可）**：解鎖判準用「`authorized` 且剩餘 > 900 秒」而非「不在視窗內」（已過期的到期時刻不在視窗內，卻不是續簽的證據）；觸發只接受 `authorized`／`unknown`；`rearm_after_agent_renewal` 與既有兩條 rearm 一樣不檢查 ARM 的 `phase`；引擎的牆鐘集中在 `scripts/run_copytrade._now_s()`。觸發前另發一則 critical 預告。
- **R9（T6 回報，主線程認可）**：預備位址已在鏈上但 `keysvc.promote` 失敗且確實沒轉正 → 回 `authorized: true`（到期資訊取自預備位址的鏈上登記）、DB 不動、下一次請求再試轉正——以鏈上為準（D4），引擎本來就能用預備檔（D8）；判成「已到期」會誤導客戶。`promote` 回錯誤後立刻重讀 `keysvc.address`，已等於預備位址就更新 DB。confirm 在 DB 無 agent 時回 409 `no_agent`。`status.agent` 鍵永遠存在（inactive 時為 null）。
- **R10（T7 回報，主線程認可）**：(a) `api.test.ts` 的手寫函式數 32→34（新增兩個續簽函式）。(b)「授權已到期」徽章用中性灰（`--text-dim`／`--inset`），不用琥珀或紅——到期的嚴重度由到期日那一列的文字顏色表達（2026-09-29 不放嚇人警示裁決）。(c) `StatusCard` 只在 `status.agent != null` 時掛 `AgentAuthRow`（舊後端、未啟用的帳號整列不出現）。(d) `loginAddress` 為空時按鈕 disabled。(e) confirm 的「5 次」＝含第一次共 5 次、間隔 2 秒；只有 409 `not_yet_onchain` 重試，其餘錯誤（502、409 `no_agent`）不重試、直接顯示中性的「確認中」（主線程補測試釘住）。(f) `retryDelayMs` 為測試用 prop。(g) 說明提示：滑鼠 hover、鍵盤 focus、點擊（觸控）三種開啟，Esc／移出／失焦／再點／點外部收起；說明元素 `position:absolute`＋`hidden`，不撐開版面。
- **R11（主線程畫面實看，2026-12-24；plan 原本的缺口）**：D11 只處理了徽章標籤，沒有盤點「kill switch 上鎖後畫面上還有哪些東西會跟著出現」。實看發現 U5 平倉後儀表板會顯示「已完成平倉並撤銷…不會自動恢復…去 HL 移除 API wallet」、設定頁會顯示「被風控停止＋leader 已被下架」，都與事實相反；另外說明浮層在手機寬度超出螢幕。裁決：追加 Task 7B。熔斷原因取自心跳既有的 `risk.halt.reason`（不改心跳）；儀表板 `status` 多一個只有 `"agent_expiry"`／`None` 兩值的 `halt_reason`；此原因下不顯示指引卡、改顯示一行中性說明；設定頁改為中性提示＋導回儀表板。新增的一行說明只在「因授權到期而停跟」的狀態下出現，平常不佔版面（U6 的 hover 說明不變）。其他 reason 的既有呈現一律不動（含「回撤熔斷也顯示平倉並撤銷指引卡」這個既有現象——不在本 plan 範圍，回報使用者）。
- **R12（T9 回報，主線程認可並提請使用者注意）**：部署時機與 `0x6b3e7…c232c`（2026-12-27 14:45:09 UTC 到期，U4 裁決到期後手動重簽）有交互作用——若在它到期前把該顆引擎升級到新版，引擎會在 14:30 UTC 依 U5 自動平倉停跟，錢包主人重簽後才自動恢復；另一方面新版上線後他也可以在到期前用儀表板「重新授權」（換新金鑰）直接續簽、不中斷。兩條路都符合已核可的設計，選哪一條是部署時的使用者決定，不由主線程決定。RUNBOOK §5.8m 第 5 節已寫明。retired 金鑰「至少 7 天觀察期」是建議值，非硬規則。
- **R13（第一輪審核 C1，主線程裁決）**：Task 6 原文「keysvc 不可達 → 視同該步驟不成立」與 D5 衝突，**以 D5 為準**：金鑰服務讀取失敗且鏈上清單非空時，API 回 `known False`（畫面顯示「—」）、不快取；清單為空才判未授權。續簽 payload 在這種狀態下回 502，不備金鑰、不叫客戶簽。
- **R14（第一輪審核 W1，主線程裁決）**：不改 `run_cycle`（§4）。在 `cycle()` 的 `run_cycle` 之後再判一次到期視窗：同一輪內若有別種鎖被解開並開了倉，當輪就收掉並上 `agent_expiry` 鎖。代價是極少數情況下多一次來回的手續費；換到的是「最後 15 分鐘開的倉不會留到授權失效之後」。沒有選「視窗內暫緩解鎖」：`auto_rearm` 在 `run_cycle` 內部，擋不到。
- **R15（第一輪審核 W4，主線程裁決）**：RUNBOOK 提供排除單顆的重啟指令，並寫明「不重啟」不是保證（之後任何重啟都會跑新版），要保證得在該顆 env 加 `COPY_AGENT_EXPIRY_FLATTEN=false`。`0x6b3e7…c232c` 是否在到期前升級仍由使用者在部署時決定（R12）。不改 `reload_follower.sh`。
- **R16（T10-fix1 回報，主線程裁決並自行修改測試）**：R14 的第二次判定使「收尾在寫下鎖之前就失敗」的情況同一輪會再試一次（既有測試 `test_wind_down_exception_is_loud_and_retried` 原本斷言每輪一次）。裁決：**接受同輪重試**，測試改為每輪兩次。理由：收尾＝撤單＋reduce-only 平倉，重試安全（工程原則 2）；收尾失敗時當輪 `run_cycle` 是在未上鎖下跑的，可能已在視窗內開倉，再試一次正是 R14 要的；每次失敗都發 critical（正式環境 `dedup_key` 去重）。不為此加旗標。
- **R17（第二輪審核 W-A，主線程裁決）**：API 快取規則改成「只記確定且不在續簽動作中的狀態」——unknown 刪快取、payload 一律刪快取不寫、confirm 回 409／502 前刪快取。前端「確認中」改為慢速輪詢 confirm（每 10 秒、最多 12 次），期間按鈕 disabled；用完顯示新的中性文案 `renewPending`。不做「偵測預備檔存在就全面不快取」：那會讓「按了續簽卻沒簽」的帳號每次開儀表板都打 HL，而殘留只是畫面最多舊 300 秒、會自行恢復。
- **R18（第二輪審核 W-B，主線程裁決）**：RUNBOOK 寫明「跳過某顆 follower」的額外風險（前端上線後客戶可自行續簽，舊引擎會靜默失去授權）。這讓「跳過」不再是保守選項；主線程給使用者的部署建議是**全部一起升級**，但是否升級 `0x6b3e7…c232c` 仍由使用者決定（R12）。
- **R19（第二輪審核 S-2，主線程裁決，升為必修）**：引擎從未成功讀到鏈上之前，讀取失敗不推進查核時鐘（每輪重試）。理由：崩潰後自動重啟若落在到期前 10 分鐘內，一次暫時性讀取失敗就會讓 U5 完全失效——這不屬於 §7 已接受的「引擎沒在跑」。S-1（例外路徑也要做第二次判定）、S-3（寫檔失敗留下空檔）、S-4（補測試）一併修。

### Task 7 用的 API 介面（T6 實作結果，主線程已讀過程式核對）

- `POST /api/me/agent/renewal/payload`，body `{"chain_id": int}`，需 session。
  - 200：`{"typed_data": <HlTypedData>, "agent_address": "0x…", "valid_until": "YYYY-MM-DDTHH:MM:SSZ"}`。
  - 409 `{"detail": {"code": "no_agent", "message": …}}`；400（`chain_id <= 0`，`detail` 為字串）；502（`detail` 為字串：`"鏈上授權狀態暫時無法讀取"` 或 `"金鑰服務暫時不可用"`）；401 未登入。
- `POST /api/me/agent/renewal/confirm`，無 body，需 session。
  - 200：`{known, authorized, valid_until, days_left, renewable}`。**200 但 `known === false`（鏈上讀不到）不算續簽成功**，前端當成「確認中」處理。
  - 409 `{"detail": {"code": "not_yet_onchain", …}}`（預備金鑰還沒在鏈上或轉正未完成 → 重試）；409 `no_agent`；502 `"金鑰服務暫時不可用"`。
- `GET /api/me/dashboard` 的 `status.agent`：`null | {known: boolean, authorized: boolean|null, valid_until: string|null, days_left: number|null, renewable: boolean}`。
  - `null`：尚未開通或沒有代理。
  - 讀不到鏈上：`{known:false, authorized:null, valid_until:null, days_left:null, renewable:false}`。
  - 已到期：`{known:true, authorized:false, valid_until:null, days_left:null, renewable:true}`。
  - 只有 `authorized === false` 才顯示「已到期」。
- **R20（主線程版面檢查發現，2026-12-24）**：登入有效但瀏覽器錢包未連接時，「重新授權」按鈕原本只是反灰、沒有說明。裁決：`status === "disconnected"` 時按鈕改為「重新連接錢包」（沿用 onboarding `ReconnectGate` 的 `useWalletLogin({ connectOnly: true })`＋`WalletPicker`），連上後變回「重新授權」，不自動接著簽；頁面載入還原連線期間維持 disabled、不閃字。不加說明句、不加警示樣式。理由：授權到期的客戶最可能就是隔很久才回來、錢包上鎖的人；按不下去又沒說明等於一鍵續簽不存在。屬 plan 未涵蓋的 UI 細節、可逆，主線程裁決後於回報中交代（Task 10-fix4）。既有的其他儀表板簽名動作（設定頁、全部平倉）在同一情境的行為不在本 plan 範圍。
- **R21（第四輪 W-1，2026-12-24）**：錢包連在 wagmi 未設定的鏈時，續簽列的按鈕改為「切換到 Arbitrum」（`useSwitchChain`），切換成功後重抓 connector client、按鈕變回「重新授權」；客戶自己在錢包切鏈也會自動恢復（監看 `chainId` 變動時重抓）。不採「繞過 wagmi client、直接在任意鏈上簽」：那條路依賴「HL 接受任意 `signatureChainId`」且與 onboarding 既有簽名路徑不同，沒有主網實證；切到 Arbitrum 再簽走的是正式機一直在用的路徑。不改 `useSignTypedData.ts`／`wagmi.ts`（onboarding 共用，超出本 plan）。同時收掉第四輪 S-1（重連失敗文案）、S-2、S-3（補測試）。
- **R22（U8，2026-12-25）**：「合成一則」的載體選既有的 `agent_unauthorized` 告警（本來就是到期當下發、每 24 小時重發），到期鎖定期間把既有熔斷路徑的兩則重複訊息靜音，而不是另外新增第三種訊息與第二套節奏。三則上限只在 `agent_expiry` 鎖存在時生效；沒有鎖而授權不在鏈上代表部位可能真的無人管理，維持不設上限的每日重發（這不是使用者這次要改的訊息，且屬於「關鍵動作失敗要大聲」那一類）。`trip` 總結與 `manual_rearm` 拒絕訊息裡同樣的錯誤指引一併改字，動作順序與清單不動。讀不到鎖內容時一律走原本的一般訊息。
- **R23（Task 11 驗收，2026-12-25）**：既有測試 `test_corrupt_state_file_treated_as_fresh` 斷言狀態檔鍵集合恰為四個舊鍵；Task 11 新增 `unauthorized_alert_count` 後必然不符。裁決：鍵集合補上新鍵（只改那一行），其餘斷言不動。
- **R24（第一輪審核 C1 與觀察 O1，2026-12-25）**：靜音與三則上限只適用於「確定已平倉完成」的到期鎖。(1) `agent_expiry_lock` 加判 `phase == "complete"`，未完成／讀不到一律回 None＝全部走改動前的大聲路徑；(2) `auto_rearm_if_cooled_down` 的靜音改用同一個述詞；(3) 平倉完成但有殘留暴險時，`agent_unauthorized` 仍每天一則、**不設三則上限**、不帶「第 n／3 則」結尾。第 (3) 點比使用者的字面指示（「只出現三天」）窄：主線程的判斷是那句話針對的是已平倉、只等續簽的正常鎖定期；部位沒平乾淨而授權已失效屬於無人管理的暴險，持續提醒。**此點為主線程判斷，交付時向使用者明說，使用者可要求改回一律三則。**
- **R25（第二輪審核 C1，2026-12-25；取代 R24 第 3 點）**：同一類錯（把鎖檔內容當成帳戶現況）在兩輪審核各出現一次，改成結構性修法——靜音與三則上限只在引擎親自向交易所讀到「無部位且無掛單」之後才生效（標記檔 `agent_expiry_flat.json`，以鎖的 `tripped_at` 綁定）；讀不到、還有東西、標記寫不進去，一律走改動前的大聲路徑。確認清空之後不再重讀：之後出現的部位是客戶自己手動開的，不是引擎留下的。R24 第 3 點（殘留旗標為真時不設上限）隨之移除：有東西沒清掉時根本不會進入靜音狀態；已確認清空時一律三則後停止，回到使用者 U8 的字面指示。已知限制：確認用的讀取與收尾用的是同一組（同一個 dex 範圍），收尾看不到的桶，確認也看不到。
- **R26（Task 11-fix2 實作中回報，2026-12-25）**：既有測試 `tests/test_agent_expiry_flatten.py::test_04_already_tripped_never_flattens_twice` 斷言 `get_positions` 只被讀 1 次（收尾快照），與 R25 第 2 點（平倉後再讀一次確認清空）直接矛盾。裁決：(1) 測試 world 的假交易所改成平倉後真的回報無部位（Task 11-fix2 (v) 本來就要求）；(2) 該斷言改為 `== 2`，註解改成「收尾快照 1 次＋確認清空 1 次，確認後不再讀」——它同時成為「確認後不再讀」的證據。(3) 通則：`tests/test_agent_expiry_flatten.py` 內非 `u8_` 的既有測試，若斷言改變**只**因為「`confirm_expiry_lock_flat` 多出來的平倉後讀取次數」或「world 平倉後回報無部位」，可做最小調整，回報逐條列出改前改後；因其他原因變紅的一律停下來回報。「不平第二次」「不寫入」「鎖的內容」等斷言不得放寬。
- **R27（第三輪審核 C1／W1／S1，2026-12-26）**：「確認清空」要有正面證據——新增唯讀的 `HyperliquidAdapter.account_is_flat`，對原始回應做形狀驗證（必須是含 `assetPositions` 清單與 `marginSummary.accountValue` 的帳戶狀態、掛單必須是清單），缺任何預期欄位就拋例外＝讀不到。判定（多空皆算、任一部位、任一張掛單含觸發單）集中在這一個方法，由真的 adapter＋假回應測試守住。既有 `get_positions`／`get_open_orders` 在交易路徑上，本次一個字不改；它們同樣的寬鬆解析記入 §7 另案。告警文字改為「已向交易所確認無永續部位、無掛單」（不宣稱涵蓋客戶自己的現貨或其他 dex 持倉）。寫下標記時留一行 warning log。第三輪觀察 O1（先大聲數天才確認清空時不會有「已清空」的收尾訊息）接受不改。
- **R28（第四輪審核 C1，2026-12-26）**：「一次觀察就當成事實」第四次出現，改成結構性條件——(1) `account_is_flat` 先讀掛單、後讀部位（既有掛單確認不存在之後就變不出新部位）；(2) 永久靜音（標記檔）要**連續 3 輪、每次相隔至少 30 秒**都讀到清空才寫，任何一次非清空／讀不到／換了一把鎖就從 0 重來，次數只放記憶體（重啟重來）——單次的時間差、API 節點短暫落後都會在下一輪被推翻；(3) 為了不讓正常情況在確認的那兩分鐘先冒出使用者要求拿掉的兩則每 15 分鐘訊息，鎖檔無殘留旗標的 `agent_expiry` 完成鎖在觸發後 300 秒內先不發那兩則（`expiry_lock_quiet`）；三則上限與「已向交易所確認」文字仍只在標記寫入後生效。已知並接受：無殘留旗標但實際未清空時，那兩則訊息最多晚 300 秒才開始（`trip` 總結訊息照常即時發）；API 節點若連續落後超過約兩分鐘，三次讀取仍可能全部過期（記入 §7）。第四輪觀察 O1（客戶自己留有現貨掛單時永遠判為未清空＝永遠大聲）接受不改，只修 docstring；O2 補一個空單殘留的 world 情境；O3 不變；O4 的舊 probe 作廢。
