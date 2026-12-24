# 第二輪審查：feat/agent-expiry-renewal vs main（含 Task 10-fix1：67b3fa3、cb7dca4、0f406d6）

審查方式：讀 `git diff main...HEAD` 與 `git diff 7583d5e..HEAD`；plan 全文；第一輪報告。plan §9 與第一輪報告中的「已驗證」一律未採信，本報告凡寫「實跑」都附指令與輸出末尾，寫「推論」的是讀程式得出。
探針與變異腳本：`/private/tmp/claude-501/s/080011051729/scratchpad/probes2/`（`mut.py` 變異執行器、`m/` 變異片段、三支 `probe_*.py`）。

---

## A. 第一輪 finding 逐條結論

| # | 結論 | 證據 |
|---|---|---|
| C1 | **儀表板路徑已修；續簽確認那一刻仍會顯示續簽前的舊狀態（最多 300 秒），見 B 段 W-A** | 見下 |
| W1 | 已修，沒有引入新的誤平倉路徑 | 見下 |
| W2 | 已修（引擎與 API 兩側都有回歸保護） | 變異 R1、R1b 皆被抓到 |
| W3 | 已修 | RUNBOOK.md:3592-3596 |
| W4 | **部分修好**：排除單顆的指令、flatten 開關、交使用者決定都寫了；但「跳過它」這個選項漏了一個會出事的交互，見 B 段 W-B | RUNBOOK.md:3562-3579 |
| W5 | 已修 | 變異 R2 被抓到 |
| S1 | 已修 | 變異 R3 被抓到 |
| S2 | 已修，引用字串與 dedup_key 都與程式一致 | killswitch.py:525-527、loop.py:126-134 |
| S3 | (丁) 與 4(b) 已修且正確；第三點（ops 列投影 `checked_at_s`）plan F7.5 決定不做，只寫 RUNBOOK，列為觀察 | RUNBOOK.md:3508-3511、3620-3625 |
| S4 | 已修 | 變異 R4 被抓到 |

### C1 細節
- **實跑** `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes/probe_keysvc_down.py`（第一輪的重現腳本）：
  ```
  dashboard#1 status.agent = {'known': False, 'authorized': None, 'valid_until': None, 'days_left': None, 'renewable': False}
  dashboard#2 (keysvc back, +120s) status.agent = {'known': True, 'authorized': True, 'valid_until': '2027-07-14T07:00:00Z', 'days_left': 179, 'renewable': False}
  promote_calls = ['faabc22ac386465a63bed936fe333a7a0c49c5551']
  ```
  結果已翻轉。
- 快取把關點 `_agent_cache_put`（app.py:4669-4675）：拿掉這道關卡（變異 N1）會被 `test_f1_a` 抓到。payload 在 unknown 時回 502、不呼叫 stage：拿掉這道關卡（變異 N2）會被 `test_f1_e`／`test_f1_payload_unknown_result_is_not_cached` 抓到。
- 「確定未授權卻永遠顯示—」：這種情形存在，條件是金鑰服務長期壞掉、鏈上清單非空（客戶自己有別的代理），而且我方代理已到期。這時畫面顯示「—」、沒有按鈕。但金鑰服務壞著，續簽本來就做不了（`stage` 要靠它）；引擎有自己的讀取路徑，照樣會發 `agent_unauthorized` critical。所以「—」是誠實的答案，列為觀察。
- confirm 在 unknown 時的行為：
  - 金鑰服務也讀不到 → 502。
  - 金鑰服務讀得到、預備檔還在 → 409 `not_yet_onchain`，前端會重試（N13 變異被 `test_confirm_chain_unreadable_with_staged_is_409_not_200` 抓到）。
  - 預備檔不在 → 200 `known:false`，前端顯示「確認中」。
  - 這三種行為本身都對。**問題在快取**：`fresh=True` 碰到 unknown 時不寫快取，但**也不清掉舊快取**。payload 端點（app.py:4808）剛在幾十秒前寫進去的「續簽前狀態」因此留在 TTL 內。前端 confirm 失敗後 invalidate，讀到的就是那份舊值，見 W-A（實跑）。
  - 新測試 `_renewed_but_unpromoted` 先把時鐘推 301 秒、讓 payload 寫的快取過期（tests/test_api_agent_renewal.py:674），剛好繞過了這個情境。
- 請求放大：unknown 不快取，所以 unknown 期間每次 dashboard 請求都會打一次 `hl.agents`，最多再加兩次金鑰服務呼叫。金鑰服務若是卡住而不是斷線，每次最多等 2×10 秒（client 逾時 10 秒，client.py:9）。
  - 只有「DB 位址不在鏈上」的帳號會走到金鑰服務。
  - 儀表板不輪詢：`refetchInterval` 只在 awaitingHalt 時開啟（dashboard/page.tsx:84），而且全域 `refetchOnWindowFocus: false`（providers.tsx:10）。所以請求次數受限於使用者自己的操作。列為觀察（推論）。
- `_agent_authz` 在 unknown 時，會不會把舊的已到期／已授權結果繼續回給客戶：
  - 非 fresh 路徑：只在 TTL 內才回快取，這是設計（D12）。
  - fresh 路徑：見上，會殘留，這就是 W-A。

### W1 細節
- **實跑** 第一輪的重現：`PYTHONPATH=/Users/jim/projects/spark uv run pytest -q -s -p no:cacheprovider --rootdir=/Users/jim/projects/spark /private/tmp/claude-501/s/080011051729/scratchpad/probes/o3/test_probe_rearm_in_window.py`
  ```
  PROBE ('after cycle 1', True, 'agent_expiry', 1, 2, False)
  PROBE ('after cycle 2', True, 'agent_expiry', 1, 2, True)
  1 passed in 0.58s
  ```
  第一輪結束時已是 `agent_expiry` 鎖（平倉 1、撤單 2）。
- 第二次判定（run_copytrade.py:975-979）有沒有可能在不該平倉時觸發（推論，逐案）：
  - 同一輪開頭剛解鎖 `agent_expiry`：解鎖要求 `vu−now>900s`，觸發要求 `≤900s`，而且是同一個 `agent_view`（同一個 vu）。所以只有在 `run_cycle` 期間正好跨過 900 秒邊界時才會再觸發，而能解鎖就代表 vu 在遠期，不可能。
  - 續簽成功的同一輪：tick 已經換用新金鑰，view 帶的是新的 vu → 不觸發。
  - `agent_view` 是 None 或 unauthorized：在 `handle_agent_expiry` 開頭就會 return，或觸發條件只接受 authorized／unknown（run_copytrade.py:395-404）。
  - `run_cycle` 拋例外：會直接跳過第二次判定。`finally` 的心跳照發，`handle_agent_expiry` 本身絕不 raise。「跳過」這一點見 Suggestion S-1。
  - 只有兩種情形會讓第二次判定觸發、第一次卻沒有：(i) 開頭帶著別種鎖、這輪中途被解開（這正是修法的目的）；(ii) `run_cycle` 期間跨進視窗。兩者用的都是同一份 vu，**不會**產生「授權還很久才到期就平倉」的新路徑。
- R16 同輪重試是安全的：`trip` 是先寫鎖再動作。失敗只可能落在兩個位置。
  - 失敗在寫鎖前（`get_positions` 或 trip 第一步）：還沒有任何交易動作，重試安全。
  - 失敗在寫鎖後：第二次判定看到 `is_tripped` 就不再試。
  - `test_wind_down_exception_is_loud_and_retried` 已改為每輪兩次。
- 拿掉第二次呼叫時，`test_f2_a` 會失敗（主線程已做過這個變異，我沒有重做，改做了其他變異，見變異表）。

---

## B. 獨立審查 findings（按嚴重度）

### Critical
未發現。

我特別找過下面幾條會動到錢的路徑：
- 授權還很久才到期就平倉：vu 一律來自使用中位址的 `find_agent`；rebind 失敗時 vu 為 None；單位錯置有防呆；第二次判定共用同一個 vu。
- 把未上鏈的金鑰轉正，或換用未上鏈的金鑰：`decide` 與 `_resolve_agent` 都要求 `find_agent` 命中。
- 覆寫既有的預備金鑰：O_EXCL 是結構性保證。順帶一提，把 handle_stage 改成「一律重生」的變異其實是等價的，因為 O_EXCL 會擋下。
- 私鑰外洩：
  - **實跑** `probe_from_key_msgs.py`：壞金鑰檔觸發的 `Account.from_key` 例外訊息不會回顯輸入。
  - keysvc 只回位址；AgentWatch 只 log 例外的型別名稱。

### Warning

**W-A　續簽確認失敗後，畫面停在續簽前的狀態（「已到期」或「剩 4 天」＋重新授權按鈕）最多 300 秒；「稍後會自動更新」這句文案不成立**
- 位置：
  - `src/spark/publicapi/app.py:4669-4675`：`_agent_cache_put` 在 unknown 時直接 return，舊項目不清。
  - `src/spark/publicapi/app.py:4808`：payload 寫入續簽前的狀態。
  - `src/spark/publicapi/app.py:4830`：confirm 以 `fresh=True` 呼叫。
  - `web/src/components/dashboard/AgentAuthRow.tsx:90-92`：只 invalidate 一次，註解寫「儀表板輪詢會自行更新」，但儀表板不輪詢。
  - `web/src/lib/copy.ts:1154/2901`：`renewConfirming`。
  - `deploy/RUNBOOK.md:3455`（「續簽確認時清除」）、`:3457`（「金鑰服務恢復後下一次請求就能判定」）：兩句都與程式不符。
- 觸發情境：客戶按重新授權 → payload 寫入快取（續簽前狀態）→ 簽完送 HL → confirm 那一刻金鑰服務暫時讀不到（或 HL info 讀不到）→ confirm 回 502 或 `known:false` → 前端顯示「已送出，鏈上確認中，稍後會自動更新」並 invalidate 一次 → dashboard 讀到 payload 寫的舊快取。
  - 另一條較輕的觸發：HL 超過約 8 秒才反映，confirm 連續 5 次 409。這時 confirm 自己寫入的「尚未上鏈」狀態留在快取 300 秒，前端也沒有後續刷新。
- **實跑** `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes2/probe_confirm_unknown_stale_cache.py`（金鑰服務在 confirm 後 5 秒就恢復）：
  ```
  --- expired-before-renew
   confirm          : 502 {'detail': '金鑰服務暫時不可用'}
   dashboard#1 +5s  : {'known': True, 'authorized': False, 'valid_until': None, 'days_left': None, 'renewable': True}
   dashboard#2 +205s: {'known': True, 'authorized': False, 'valid_until': None, 'days_left': None, 'renewable': True}
   dashboard#3 +305s: {'known': True, 'authorized': True, 'valid_until': '2027-07-14T07:00:00Z', 'days_left': 179, 'renewable': False}
  --- 5-days-left
   dashboard#1 +5s  : {... 'authorized': True, 'days_left': 4, 'renewable': True}
   dashboard#2 +205s: {... 'authorized': True, 'days_left': 4, 'renewable': True}
   dashboard#3 +305s: {... 'days_left': 179, 'renewable': False}
  ```
- 後果：
  - 客戶剛續簽成功（引擎其實已經換用新金鑰），畫面卻是紅字「已到期」加主要樣式的「重新授權」；following／halted 時徽章還會顯示「授權已到期」。
  - 前端不輪詢、也不在視窗重新取得焦點時重抓（providers.tsx:10、dashboard/page.tsx:84），所以「稍後會自動更新」只有在客戶手動重新整理、而且快取已過期時才成立。
  - 客戶照畫面再按一次：payload 會先把 Y 轉正，再備出 Z、要客戶簽 Z。這通常會撞上 E7 `pending agent removal`，或多換一次金鑰。
  - 這正是第一輪 C1 描述的「客戶剛續簽完看到已到期、再按一次撞 E7」，只是觸發窄化成「confirm 那一刻」。
  - 會自行恢復，也不動到錢 → Warning。
- 修法方向：
  - `fresh=True` 且結果不是 known 時，刪掉該帳號的快取項目（D12 的「續簽確認時清除」）；或 payload 不寫快取。
  - 前端進入「確認中」後，在有限時間內輪詢 dashboard（例如每 10 秒、最多 2 分鐘）；做不到就把文案改成不承諾自動更新。
  - RUNBOOK 3455/3457 依實作改寫。
  - 補一條測試：payload → 上鏈 → confirm 時金鑰服務失敗 → 金鑰服務恢復、+5 秒 → dashboard 必須是 `authorized True`（不推時鐘 301 秒）。

**W-B　RUNBOOK「跳過它」選項漏寫：被跳過、仍跑舊程式的那顆，只要錢包主人在新儀表板按「重新授權」，舊引擎會立刻、靜默地失去授權（就是 12-21 的事故形態）**
- 位置：`deploy/RUNBOOK.md:3565`（「跳過它：維持舊行為——到期後部位無人管理，直到有人到 HL 官網手動重簽」）與 `:3577-3579`。
- 觸發情境（推論，依程式逐步推導）：
  1. 使用者依第 5 節選「跳過 `0x6b3e7…`」，前端照第 4 步上線。
  2. 該帳號剩 3 天，新 API 判 `renewable:true`，儀表板顯示「重新授權」按鈕（app.py:4588-4589、AgentAuthRow.tsx:140）。
  3. 錢包主人按下按鈕 → 備出 Y → 簽 Y → Y 同名取代 X（E5），X 立刻失效 → confirm 把 Y 轉正，`agent.key` 變成 Y。
  4. 被跳過的舊引擎在記憶體裡仍拿 X 簽章，而且舊程式沒有 AgentWatch：寫入全被拒、心跳照報 ok、沒有告警，部位**在原本的到期日之前**就已無人管理，直到有人重啟它（重啟後讀到 `agent.key`＝Y 才恢復）。
  5. 若錢包主人之後又照 U4 到 HL 官網重簽 X（同名），X 會再取代 Y。舊引擎恢復，但 `agent.key`／DB 是 Y：儀表板會判成「已到期」，下一次重啟也會拿到失效的 Y。
- 後果：照 RUNBOOK 的選項做，再加上客戶按了畫面上本來就會出現的按鈕，就重演 12-21 的事故，而且比「維持舊行為」更早發生。會動到錢（部位無人管理），但可以靠重啟恢復，而且需要「選了跳過」這個前提，所以列 Warning。
- 修法方向：
  - 在「跳過它」選項下寫明這個交互，二擇一：(a) 告知錢包主人不要在儀表板按重新授權，只走 U4 的官網重簽；(b) 一旦他在儀表板續簽，營運者要立刻重啟該 follower（新程式啟動時會讀到轉正後的 `agent.key`，或在預備檔上鏈時換用）。
  - 或把「跳過它」的後果改寫為「到期日前也可能因客戶續簽而提前失效」，交使用者決定。

### Suggestion

**S-1　`run_cycle` 拋例外時會跳過第二次到期判定**　`scripts/run_copytrade.py:961-979`
- 觸發情境：帶著回撤鎖進入視窗 → `run_cycle` 內的 `auto_rearm` 解鎖並下了單 → 之後在同一輪拋例外 → 第二次判定沒跑。下一輪開頭才會補上；若這輪剛好是到期前最後一輪，新倉就會無人管理。需要「解鎖、下單、例外」三件事疊在同一輪（推論）。
- 方向：把第二次判定移進 `finally`（`handle_agent_expiry` 絕不 raise）；或包成 `try/finally`。

**S-2　引擎啟動後第一次讀 `extraAgents` 失敗，下一次要等 600 秒；若在到期前約 10 分鐘內重啟（例如崩潰後 systemd 自動重啟），會完全錯過 U5 平倉**　`src/spark/copytrade/agent_watch.py:292`（讀取失敗也會更新 `_last_check_s`）、`:96-103`（`_known` 為 None 時沒有視窗條件可用）
- **實跑** `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes2/probe_first_read_fail.py`：
  ```
  restart at vu-20min, first read fails: queries=12 first in-window view at vu-600.0s
  restart at vu-12min, first read fails: queries=4 first in-window view at vu-120.0s
  restart at vu-9min, first read fails: queries=2 NEVER in window before expiry -> no flatten
  ```
- plan §7 只接受「最後 15 分鐘引擎沒在跑」，這裡是引擎在跑、只因為第一次讀取失敗就盲了 10 分鐘。
- 方向：`_known is None`（從未成功）時，讀取失敗不推進 `_last_check_s`，或改用較短的退避（例如 60 秒）。

**S-3　預備金鑰寫入中途失敗會留下空檔，之後續簽與確認一律 502，直到人工刪檔；營運端沒有 Telegram 告警**　`src/spark/keystore/envfile.py:49-58`（`_write_new_key`：O_CREAT 之後 `os.write` 失敗只關 fd，不 unlink）
- 觸發情境：磁碟滿／I/O 錯誤落在 stage 寫檔的那一刻。空的 `agent.next.key` 權限是 600，會通過權限檢查，接著 `Account.from_key("")` 拋 ValueError → `handle_stage`／`handle_staged_address` 回 `invalid` → API 回 502、儀表板顯示 unknown。引擎端 `load_staged` 安靜地回 None。
- 方向：寫入失敗時 unlink；或在 handle_stage 對讀不出來的預備檔發 critical。`import_agent_key` 是同一個既有寫法，可以一起改。

**S-4　測試缺口：「promote 失敗、而且隨後 `keysvc.address` 也失敗」這條路徑沒有回歸保護**　`src/spark/publicapi/app.py:4651-4655`
- 變異 N15（`if new_addr != staged` 改成 `if new_addr is not None and new_addr != staged`）存活，`tests/test_api_agent_renewal.py` 等 86 passed。
- 這個錯法在實盤的後果：DB 的 `agent_address` 會被寫成 None，之後 `_resolve_agent` 一開頭就回 None，沒有任何自癒路徑。儀表板整列消失、續簽回 409 `no_agent`，客戶無法自助，要人工修 DB。
- 現在的程式是對的。方向：補一條測試，斷言 DB 位址不變、回 `authorized True`。

---

## 觀察（說不出能穩定觸發的情境，或屬 plan 已接受、不算 finding）

1. 第二次判定用的是 cycle 開頭的 view。若視窗是在 `run_cycle` 期間才跨進來的，觸發前並沒有做 D14 的「先強制重查」。不過續簽進行中時，預備檔 mtime 在 1800 秒內，每一輪本來就會查。萬一舊金鑰已被取代，平倉單只會被拒，下一輪換用新金鑰後也會解鎖。代價是一則多餘的 critical 和一輪的鎖（推論）。
2. RUNBOOK §8 的「觸發條件 3：目前沒有任何鎖」沒有提到每輪結束前的第二次判定；§3 有寫。屬於文件小落差。
3. 變異 N7（拿掉 `samefile` 檢查）與 N17（stage 遇到 FileExistsError 改為拋錯）存活，但在實務上走不到：前者需要同一秒內兩次不同的轉正，後者需要另一個行程同時寫預備檔，而 keysvc 是逐一處理連線的（server.py:150-176）。
4. 工程原則 6：`/api/ops/health` 的列沒有 `agent_checked_at_s`。HL info 連續多天讀不到時，面板仍顯示 `authorized`，只在第 6 次失敗時發一則 warn。plan F7.5 決定只寫進 RUNBOOK（看心跳檔），這裡維持觀察。
5. 部署窗口：follower 已升級、前端還沒上線時，若有帳號觸發 `agent_expiry`，舊前端會顯示「已完成平倉並撤銷…去 HL 移除 API wallet」那張卡（就是 R11 的 F2）。RUNBOOK 部署前「先確認沒有 ≤15 分鐘的帳號」已足以涵蓋。
6. `tests/integration/test_agent_rotation_testnet.py`（只讀，未執行）：只用測試網常數；`finally` 會 sweep；私鑰不進輸出；步驟 2 用 SDK 直接掛單、沒帶 builder，repo 內已有先例（`tests/integration/test_adapter_testnet.py:137`）。步驟 6 是真的用換過簽章者的物件寫入，構成有效證據。我沒有發現問題。
7. AgentAuthRow：`runApprovalFlow` 裡的 `recover` 若拋例外（錢包回了格式不對的簽名），phase 會停在 busy，要重新整理頁面。這是與 StepSign 共用的既有寫法，不是本分支引入的。
8. 到期日顯示 `valid_until.slice(0,10)` 是 UTC 日期，沒有標時區；UTC+8 的客戶在部分時段會看到差一天。

---

## 變異表（全部親做；每個做完都 `git checkout --` 還原，並以 `git diff --quiet` 確認乾淨）

執行器：`python3 /private/tmp/claude-501/s/080011051729/scratchpad/probes2/mut.py <id> <file> <old> <new> -- <test cmd>`（只允許命中一處替換）。Python 端測試集：
- AW＝`tests/test_agent_watch.py tests/test_agent_expiry_flatten.py tests/test_run_copytrade_agent_watch.py tests/test_agent_rebind_signer.py`
- API＝`tests/test_api_agent_renewal.py tests/test_publicapi_approvals.py tests/test_api_payload.py`
- KS＝`tests/test_envfile_keystore.py tests/test_keysvc_server.py tests/test_keysvc_client.py tests/test_keysvc_protocol.py tests/test_api_agent_renewal.py`

前端用 `cd web && npx vitest run <dir>`。

| # | 變異內容 | 測試 | 結果 |
|---|---|---|---|
| R1（W2） | `agent_watch.py:68` `hit.valid_until_ms` → `agents[0].valid_until_ms` | AW | **抓到**：`test_f3_engine_expiry_comes_from_our_in_use_agent[True]`（1 failed, 130 passed） |
| R1b（W2 API 面） | `app.py:4609` `_ok(hit)` → `_ok(agents[0])` | API | **抓到**：`test_f3_api_days_left_comes_from_our_agent_not_a_strangers[True]` |
| R2（W5） | `StatusCard.tsx:95` 改成 `agent != null && authorized !== true` | vitest dashboard | **抓到**：known=false × following／halted 兩條（2 failed, 103 passed） |
| R3（S1） | `run_copytrade.py:988-989` 拿掉 `and hb["result"] != "tripped"` | AW | **抓到**：`test_tripped_report_with_unauthorized_keeps_result_tripped` |
| R4（S4） | `settings/page.tsx:273` 加 `|| halted.reason === "owner_close"` | vitest settings | **抓到**：`(k) reason=owner_close …`（1 failed, 28 passed） |
| N1 | `_agent_cache_put` 拿掉 known 關卡（unknown 也快取） | API | **抓到**：`test_f1_a_…not_cached` |
| N2 | payload 的 unknown→502 關卡失效（照樣 stage） | API | **抓到**：`test_f1_e_…never_stages`、`test_f1_payload_unknown_result_is_not_cached` |
| N13 | confirm 在 unknown 時直接回 200、不查預備檔 | API | **抓到**：`test_confirm_chain_unreadable_with_staged_is_409_not_200` |
| N15 | promote 失敗分支 `new_addr != staged` → `new_addr is not None and …`（address 也失敗時把 None 寫進 DB） | API | **存活**（86 passed）→ S-4 |
| N3 | `client.staged_address` 把所有 KeysvcError 當 missing（D5 跨邊界） | KS | **抓到**：`test_client_staged_address_other_errors_still_raise` |
| N4 | `server.handle_staged_address` 內部錯誤回 `missing`（D5 在伺服器端） | KS | **抓到**：`test_new_ops_internal_error_no_key_in_log_or_response` |
| N5 | `protocol._OP_BY_TYPE` 對調 stage／staged_address（唯讀與寫入互換） | KS | **抓到**：`test_new_ops_roundtrip_and_types_preserved`、`test_all_five_ops_decode_to_distinct_types` |
| N6 | `promote_staged` 先 replace 後 link（retired 變成新金鑰、舊金鑰遺失） | KS | **抓到**：5 個（`test_promote_staged_swaps_and_retires_old_key` 等） |
| N7 | `promote_staged` 拿掉 `samefile` 檢查 | KS | **存活**（143 passed）：實務上走不到，見觀察 3 |
| N8 | `promote_staged` 拿掉預備檔權限檢查 | KS | **抓到**：`test_promote_staged_unsafe_staged_permissions_refused_before_any_change` |
| N9 | `get_staged_agent_signer` 拿掉權限檢查 | KS | **抓到**：`test_get_staged_signer_unsafe_permissions_refused` |
| N17 | `handle_stage` 遇到 FileExistsError 改成 raise | KS | **存活**（143 passed）：keysvc 逐一處理連線，走不到，見觀察 3 |
| N10 | `AgentWatch._tick` 把非 list 回應當成 `[]`（讀不到被當成沒有授權） | AW | **抓到**：7 個（含 `test_05_unknown_in_window_uses_last_known_expiry`） |
| N11 | `_on_unauthorized` 拿掉 `last <= now_s`（時鐘倒退後未授權告警長期靜默） | AW | **抓到**：`test_unauthorized_realert_when_clock_went_backwards` |
| N20 | `_do_switch` 交出錯的 signer 物件（位址記成新的、實際簽章者是舊的） | AW | **抓到**：4 個（含 `test_unlisted_active_switches_to_staged_and_next_order_is_signed_by_staged`、`test_06_renewed_inside_window_does_not_flatten`） |
| N12 | `AgentAuthRow` 按鈕 busy 時不 disabled（連點） | vitest dashboard | **抓到**：「簽署中按鈕 disabled 並顯示簽署中文案（防連點）」 |
| N23 | `AgentAuthRow` confirm 非可重試錯誤時顯示「已更新授權」 | vitest dashboard | **抓到**：502、409 no_agent 兩條 |

存活 3 個：N15 列為 S-4；N7、N17 實務上走不到。

---

## 測試與 lint（親跑）

- `uv run pytest -q -p no:cacheprovider` → `4182 passed, 43 deselected, 1 warning in 358.98s (0:05:58)`，EXIT 0（變異開始前跑的）。
- `uv run ruff check src tests scripts` → `All checks passed!`
- `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test` → `Test Files  86 passed (86)`／`Tests  919 passed (919)`，EXIT 0
- `npm run typecheck` → `> tsc --noEmit`，沒有錯誤輸出，EXIT 0
- 沒有跑 integration、沒有 `npm run build`、沒有起 server、沒有連網、沒有 ssh、沒有讀 `.env*`。
- 範圍檢查：`git diff 7583d5e..HEAD --stat -- src/spark/copytrade deploy/reload_follower.sh` 為空；這一輪前端只動了兩個測試檔；`killswitch.py` 對 main 刪除行數為 0。

## git status（審查結束時）

```
$ git status --short
?? docs/superpowers/research/2026-10-22-churn-1021-vol-weight-review.md
?? docs/superpowers/research/2026-10-22-churn-review-tools/
?? docs/superpowers/research/2026-10-28-explore-300-pool.json
?? docs/superpowers/research/2026-10-28-explore-300-pool.md
$ git stash list
（空）
```

## 結論

需修正後複審：0 Critical、2 Warning（W-A、W-B）、4 Suggestion。依 2026-10-11 裁決，持續修到 0 Warning。
