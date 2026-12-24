# Review round 1: feat/agent-expiry-renewal vs main

審查對象：`git diff main...HEAD`（25 commits，48 檔，+6321／−72）；plan `docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`。
plan §9 的驗收與變異紀錄我都沒有採信。下面凡是寫「實跑」的，都附了指令和輸出；寫「推論」的，是讀程式碼得出的結論。

---

## 範圍對照

| plan 項目 | 結論 |
|---|---|
| T1 agent_authz＋兩個讀取端 | 完成。`rg '"extraAgents"' src` 只剩 `exchange/hyperliquid.py:122`、`publicapi/hl.py:454`，兩處都交給 `parse_extra_agents` |
| T2 onboarding payload 帶 180 天 | 完成 |
| T3 keystore／keysvc 的 stage、staged_address、promote | 完成。分派改成查表，已沒有「其他一律當 address」的 else |
| T4 agent_watch | 完成。`agent_watch.py` 只有狀態檔一處 IO |
| T5 引擎接線、rebind、心跳 | 完成。`executor.py` 裡 `self._signer =` 剛好兩處（186、197） |
| T5A 到期前 15 分鐘平倉 | 完成。`killswitch.py` 對 main 只有兩個新增 hunk（@@ -172 常數、@@ -637 新函式），`trip` 和兩條既有 rearm 都沒動 |
| T6 API 端點、status.agent、轉正與自癒 | 完成。但有一處 D5 違反，見 C1 |
| T7 前端 | 完成 |
| T7B 停跟時的畫面一致性（R11） | 完成 |
| T8 測試網 e2e | 檔案在，有 `integration` 標記，預設跳過。我**沒有實跑**（審查不能連網） |
| T9 RUNBOOK §5.8m、architecture §6a、CLAUDE.md 一行 | 完成。有兩處照著做會出事，見 W3、W4 |
| 超出範圍 | 沒有。「不改 settings 頁」已被 R11／T7B 推翻，改動限於 T7B 列的那些 |

---

## Critical

### C1. API 在金鑰服務讀不到時回報「已到期」，而且快取 300 秒（違反 D5）
- 位置：`src/spark/publicapi/app.py:4611-4654`（`_resolve_agent` 步驟 2、3 的 keysvc 例外被當成「該步不成立」，直接落到步驟 4 `authorized=False`）。快取寫入在 `app.py:4678`（`_agent_authz`）和 `app.py:4787`（renewal payload）。
- 觸發情境：DB 記的代理位址已經不在鏈上，而鏈上有一把我方的金鑰（續簽剛簽完、預備金鑰還沒轉正，正是 confirm 那一刻），此時 keysvc 暫時讀不到（重啟、socket 逾時）。
  - `/api/me/dashboard` 回 `{"known": true, "authorized": false, …}`。
  - 前端這一列顯示紅字「已到期」；following／halted 時徽章變成「授權已到期」；按鈕變成主要樣式。
  - 這個結果會被快取 300 秒。keysvc 恢復後，這段期間內仍然顯示「已到期」。
  - 客戶剛續簽完，看到的卻是「已到期」。他再按一次續簽，就會撞到 E7。
- 實跑證據：`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes/probe_keysvc_down.py`
  ```
  keysvc address 失敗 account=…: socket gone
  keysvc staged_address 失敗 account=…: socket gone
  dashboard#1 status.agent = {'known': True, 'authorized': False, 'valid_until': None, 'days_left': None, 'renewable': True}
  dashboard#2 (keysvc back, +120s) status.agent = {'known': True, 'authorized': False, 'valid_until': None, 'days_left': None, 'renewable': True}
  promote_calls = []
  ```
- 為什麼列 Critical：這次的指示是「任何一處把讀取失敗當成未授權都是 Critical」。這裡的實際影響只在顯示與客戶操作，引擎有自己的讀取路徑，不受影響，也不會動到錢。
- 根源是 plan 本身矛盾：Task 6 原文寫「keysvc 不可達 → 視同該步驟不成立」，與 D5 衝突，需要主線程裁決。既有測試 `tests/test_api_agent_renewal.py:327` 只測了鏈上清單為空的情形（那時答 False 本來就對），所以沒有抓到。
- 修法方向：只要 keysvc 有任何一個讀取失敗，而且鏈上清單裡有無法辨識的位址，就回 `_AGENT_UNKNOWN` 並且不快取。只有兩個 keysvc 讀取都成功，或鏈上清單為空時，才判 `authorized=False`。payload 端點的 `_agent_cache_put` 套用同一條規則。

---

## Warning

### W1. 回撤、成本熔斷的鎖若在最後 15 分鐘內被解開，該輪會照常跟單；若剛好是到期前最後一輪，新開的部位會在到期後無人管理（違反 D14「最後 15 分鐘不得再開新倉」）
- 位置：`scripts/run_copytrade.py:890`（`handle_agent_expiry` 在 cycle 開頭執行，此時 `is_tripped` 為真，所以略過觸發）。之後 `run_copytrade.py:942`（`risk_applier.consume_unlock_request`）與 `run_copytrade.py:961`（`run_cycle` 內的 `auto_rearm_if_cooled_down`）可能刪掉 ARM，同一輪接著照常交易。
- 觸發情境：帳號帶著 drawdown／cost_breach 的鎖進入平倉視窗，冷靜期剛好在視窗內屆滿，或客戶在視窗內簽了「立即恢復」。
  - 一般情況：該輪照常跟單（可能開新倉），下一輪才被 expiry 平倉，代價是一次來回的手續費與滑價。
  - 最壞情況：解鎖發生在最後一輪（`vu − 60s < now < vu`）。下一輪已經過期，`in_flatten_window` 為 False、狀態是 `unauthorized`，不會觸發，新開的部位在授權失效後無人管理。這正是 U5 要防的情況。
- 實跑證據：`PYTHONPATH=/Users/jim/projects/spark uv run pytest -q -s -p no:cacheprovider --rootdir=/Users/jim/projects/spark /private/tmp/claude-501/s/080011051729/scratchpad/probes/o3/test_probe_rearm_in_window.py`（剩 600 秒，帶一個 30 天前的 drawdown 鎖）
  ```
  PROBE ('after cycle 1', False, None, 0, 0, False)          ← 鎖被冷靜期解掉、report.tripped False、本輪照常跑
  PROBE ('after cycle 2', True, 'agent_expiry', 1, 2, True)  ← 下一輪才平倉
  ```
  這是剩 600 秒的情境。「最後一輪才解鎖、到期後無人管理」是由此推論的，沒有另外實跑。
- 修法方向：在所有可能解鎖的路徑之後、真正下單之前，再判一次視窗。限制是 §4 規定不改 `run_cycle`，所以這可能需要主線程裁決做法。例如在 `run_cycle` 之前再呼叫一次觸發判定，代價是 `auto_rearm` 仍在 `run_cycle` 內部、同一輪仍會被解鎖；或者在視窗內讓解鎖路徑暫緩。

### W2. 測試缺口：沒有任何測試驗證「到期時刻取自使用中那把位址」（必盯點 8）
- 位置：`src/spark/copytrade/agent_watch.py:68`。
- 我把 `hit.valid_until_ms` 改成 `agents[0].valid_until_ms`，三個相關測試檔共 119 passed，變異存活。
- 這個錯法在實盤會造成什麼：客戶在 HL 上還有別的具名代理（例如自己的機器人金鑰），而且排在清單前面、15 分鐘內到期。引擎會在我方授權還有數月時把客戶全部部位平掉，並且鎖住。現在的程式是對的，但這條 Critical 等級的路徑沒有回歸保護。
- 修法方向：補一個測試。`extraAgents` 放兩把，第一把是別人的、到期在 600 秒後，第二把是我方的、到期在 180 天後；斷言不平倉，`view.valid_until_ms` 等於我方那把。API 的 `_resolve_agent` 也補同型測試。

### W3. RUNBOOK 的「輕量催促」指令在預備檔不存在時會建出空檔，之後續簽會一直 502
- 位置：`deploy/RUNBOOK.md:3567`，指令是 `sudo -u filet-engine touch /etc/filet/keys/<account_id>/agent.next.key`。
- 觸發情境：營運者在預備檔已轉正或從未存在時照做，`touch` 會建出一個空的 `agent.next.key`，權限依 umask，通常是 0644。之後：
  - keysvc `stage` 和 `staged_address` 會在權限檢查拋 PermissionError，回 `internal`，API 續簽端點 502「金鑰服務暫時不可用」。
  - confirm 一律 502，客戶無法續簽，要等人工刪檔。
  - 同時又觸發 C1：儀表板可能顯示「已到期」。
  - 引擎端每次查核都記一則 warning。
  - 推論依據：`keystore/envfile.py` 的 `_check_perms` 與 `handle_stage` 的例外分支。
- 修法方向：改成 `touch -c`（不建檔），或先 `test -f` 再 touch，並寫明檔案不存在時千萬不要執行。

### W4. RUNBOOK 的部署步驟沒辦法避開 `0x6b3e7…`，照做就會在 12-27 14:30 UTC 自動平倉
- 位置：`deploy/RUNBOOK.md:3540`（步驟 3 `reload_follower.sh`，會重啟全部 follower）與 `:3553`（「要避開就等它重簽之後再重啟那一顆」）。
- 觸發情境：今天是 12-24。如果在 12-27 14:45 之前照第 5 節部署：
  - `deploy/reload_follower.sh` 用 `systemctl list-units 'filet-follower@*'` 一律重啟全部，沒有排除參數。照抄步驟 3，那一顆就會升級。
  - 升級後它會在 14:30 UTC 自動平倉停跟。這是 R12 說要由使用者決定的事，卻會在營運者沒有選擇的情況下發生。
  - 另外，部署後該顆若因任何原因重啟（崩潰、主機重開、`Restart=`），也會跑新版。所以「不重啟那一顆」本身無法保證。
- 修法方向：
  - 在步驟 3 旁附上排除單顆的逐一重啟指令。
  - 寫明部署後該顆只要被 systemd 重啟就會進入新行為，可替代的保護是在該顆 env 先寫 `COPY_AGENT_EXPIRY_FLATTEN=false`（R7 確認只關觸發）。
  - 或者把「部署日期在 12-27 之後」寫成部署前置條件，交使用者裁決。

### W5. 測試缺口：前端徽章在 `known=false` 時誤標「授權已到期」不會被抓到（D5 前端面）
- 位置：`web/src/components/dashboard/StatusCard.tsx:95`。
- 我把 `status?.agent?.authorized === false` 改成 `status?.agent != null && status.agent.authorized !== true`，`npx vitest run src/components/dashboard` 10 檔 103 passed，變異存活。
- 這個錯法在實盤會造成什麼：HL info API 讀不到時（`known:false`, `authorized:null`），所有跟單中的客戶徽章都會變成「授權已到期」。現在的程式是對的，但 `StatusCard.agentExpiry.test.tsx` 沒有 `known:false` 的徽章案例。
- 修法方向：補一條測試：`agent={known:false, authorized:null,…}` 且 `state="following"` 時，徽章仍是「跟單中」、`data-state` 不是 `auth-expired`。

---

## Suggestion

1. `scripts/run_copytrade.py:974-976`：心跳「`tripped` 不覆寫成 `agent_unauthorized`」這條沒有測試。拿掉 `and hb["result"] != "tripped"` 後 83 passed，變異存活。在實盤的影響：U5 平倉後授權過期，心跳 `last_cycle.result` 會從 `tripped` 變成 `agent_unauthorized`。`signal_source_ok` 兩者都是 False，所以客戶畫面不變，只有營運面板的判讀會混淆。可在 test_04 或 test_10 補一個斷言。
2. RUNBOOK §5.8m 第 8 節：
   - 熔斷中每輪的既有訊息，與 agent_expiry 鎖的實際恢復方式相反：
     - `auto_rearm_if_cooled_down`（`killswitch.py:524-527`）會對 `agent_expiry` 鎖發 warn「維持鎖定：…只能人工處理」。
     - `loop.py:126-128` 會發 critical「re-arm＝人工刪除該檔」。
   - 依 plan 這兩處不能改。建議在 RUNBOOK 寫明「agent_expiry 鎖期間會看到這兩則，忽略，不要刪鎖」，避免營運者在視窗內照訊息刪鎖。
3. RUNBOOK 有兩處敘述與程式不一致：
   - `RUNBOOK.md:3594` 寫「已知的到期時刻已過時每輪都查」。實際上第一次查到 unauthorized 後，`_known.valid_until_ms` 會變成 None（`agent_watch.py:81` 與 `_tick` 的 `self._known = …`），之後退回每 600 秒查一次，所以官網重簽後最慢約 10 分鐘才恢復，不論引擎有沒有重啟過。
   - `RUNBOOK.md:3503` 列出心跳 `agent.status` 可能是 `unknown`。實際上 `known=true` 時 status 只會是 authorized 或 unauthorized，讀取失敗時沿用上次狀態。
   - 另外，對照工程原則 6：`/api/ops/health` 的列沒有投影 `checked_at_s`。引擎連續多天讀不到鏈上時，面板仍顯示 `authorized`，只有第 6 次失敗時發一則 warn。可把 `agent_checked_at_s` 投影進 ops 列。
4. `web/src/app/settings/page.test.tsx`：其他原因「逐字不變」的測試只釘了 `leader_revoked`。把提前 return 的條件擴成 `|| halted.reason === "owner_close"` 後 2 檔 26 passed，變異存活。在實盤的影響：owner_close 的客戶會被告知「授權到期，重新授權會自動恢復」，與事實相反。可在 (k) 加一個 owner_close 參數。

---

## 觀察（說不出能穩定重現的觸發條件，或屬於設計已接受的行為；不算 finding）

- O1 `decide`（D8）：使用中那把只要還在鏈上，就不會改用預備檔。如果新舊兩把同時在鏈上（D3 取名回落到 `cfg.agent_name` 卻與鏈上名不同，或舊代理是無名代理），引擎會在舊金鑰的視窗內平倉，等舊金鑰過期才換到新金鑰並解鎖。這是多餘的一次平倉，之後會自行恢復。可以考慮在「預備檔也在鏈上、到期更晚」時優先換用，但這是設計變更。
- O2 時鐘往回跳超過剩餘視窗時：`agent_expiry` 鎖會因為 `vu − now > 900s` 被解開，時鐘追上後再平倉一次。NTP 小幅偏差是用 slew 調整的，風險很低。
- O3 payload 與 confirm 併發（多分頁）：payload 拿的是轉正前的鏈上清單，取名回落成 `cfg.agent_name`，又 stage 出新的 Z。客戶簽了 Z 之後，新舊兩把同名不同、同時在鏈上，Z 永遠不會被轉正。之後續簽每次都會拿到 Z，被 E4 拒絕，要等 Y 過期才解開。需要兩個請求剛好交錯。
- O4 `agent_expiry` 鎖期間客戶送出「平倉並撤銷」：`CloseAllApplier.consume` 因為 `is_tripped` 會略過。續簽解鎖後，這筆請求大概已經超過 600 秒時效，會被丟棄並發 critical，引擎照常跟單。drawdown 鎖下也是同樣行為（既有行為）。
- O5 轉正時 keysvc 是逐一處理連線的，所以兩個 API 請求同時轉正時，第二個會拿到 `missing`，再由 `_keysvc_address()` 補寫 DB。這部分是安全的（推論，`keysvc/server.py:150-176`）。

---

## 八個必盯點、7B、文件的結論

1. **私鑰外洩**：沒有發現外洩。
   - 已讀過的範圍：
     - keysvc 三個 handler 只回地址；例外訊息只有路徑或型別。
     - `AgentWatch` 的 log 與告警只帶 `type(e).__name__`；FakeAdapter 只記地址；心跳 `agent` 區塊只有五個非機密欄位。
     - API log 只帶 KeysvcError 字串，server 端那是靜態訊息。
     - RUNBOOK §4(e) 只印地址。
   - 全套測試的 secret 斷言也是綠的。（推論＋測試）
2. **D5**：
   - 引擎成立：`query_agents` 任何例外，或回應不是 list，都判 unknown 並沿用上次。
   - 前端成立：只有 `authorized === false` 才算到期。
   - **API 不成立，見 C1。**
   - 另外，前端徽章這條缺測試，見 W5。
3. **轉正原子性與 D8 競態**：成立。
   - `promote_staged` 先 link 再 replace，全程 `agent.key` 都在。
   - 引擎在記憶體中持有 signer，不依賴檔案。
   - API 先轉正、引擎後 tick 時，正式檔換成了新位址，引擎會換用它（有測試）。
   - 兩個 API 請求同時轉正：見 O5。
4. **stage**：不會覆寫既有預備金鑰（先檢查是否存在，寫入用 O_EXCL；併發時遇到 FileExistsError 就改用既有那把）。端點沒有 account 參數，帳號由 session 推導；有測試 `test_session_only_touches_own_account`。成立。
5. **rebind 後沒有殘留舊 signer**：
   - 實際簽章者只有兩個：SDK `Exchange.wallet`（設在 `ResilientExchange._ex` 內層並讀回驗證）與 `ActionExecutor._signer`。
   - `trip`、LeaderWatch、close_all、referral 都是透過 `ex` 或 `adapter` 間接呼叫，沒有自己持有 signer。
   - SDK 每次簽章都讀 `self.wallet`；`market_close` 用到的 `wallet.address` 會被 `account_address` 覆蓋。成立（推論）。
6. **Task 5 測試是否走到下單路徑**：有。`test_unlisted_active_switches_to_staged_…` 斷言 `len(records) > 0`，而且 SDK 層的簽章者等於預備位址；路徑是真的 adapter、真的 ResilientExchange 加假的 SDK。Task 4 我自己做的四個變異全部被抓到（見變異表）。
7. **§4「不做」**：沒有越界。`loop.py`、`orders.py`、`positions.py` 零改動；`killswitch.py` 只有新增，沒有刪除，`trip` 本體沒動；`approvals.py` 沒動；onboard status 沒動；hl-copytrader 沒有任何引用。
8. **Task 5A**：
   - 我找了會讓平倉在授權還很久才到期時觸發的路徑，沒有找到：
     - ms／s 單位錯置：有防呆，也有測試。
     - 到期時刻的來源：一律是使用中那把的 `find_agent` 結果；rebind 失敗時 vu 為 None。
     - 續簽後：拿到的是新金鑰的 vu。
     - 狀態檔：只用在告警去重，不影響平倉判定。
     - unknown：只沿用記憶體中上一次成功讀到的值。
   - 解鎖函式只認 `agent_expiry`；對 `drawdown`、`""`、`None`、壞檔都不動（我的變異被抓到）。
   - 視窗內續簽成功不平倉：test_06（M5a 變異也被它抓到）。
   - 平倉和解鎖不會來回震盪：解鎖要求 `vu − now > 900s`，觸發要求 `≤ 900s`，而 vu 只會因為成功讀取而改變（M5A-a 被 test_04 抓到）。
   - 但有兩個問題：W1（別種鎖在視窗內被解開，那一輪會照常跟單）與 W2（到期時刻來源缺測試）；時鐘倒退見 O2。
- **7B**：
  - `halt_reason` 只有在心跳新鮮、`tripped is True`、reason 為 `agent_expiry` 時才會外露。
  - 其他原因：`_halt_note` 只新增一個分支；`resume_at` 只對 `agent_expiry` 設為 None（我的變異被 test_7b_f 抓到）。
  - StatusCard 指引卡與設定頁的提前 return 都只針對 `agent_expiry`。設定頁只對 leader_revoked 釘了「逐字不變」，見 Suggestion 4。
  - confirm 回 200 但 `known=false` 不會顯示成功（變異 FE-2 被抓到）。
- **文件**：
  - 已實查存在的路徑：心跳 `/var/lib/filet-exchange/engine/health/<id>.json`、ARM 檔 `var/copytrade/killswitch.tripped`、`/etc/filet/keys/<id>/`、`deploy/reload_follower.sh`、`deploy/ops/web_build_swap.sh`。
  - 與程式一致的敘述：觸發與解鎖條件、R7、部署順序的理由。
  - 照做會出事：W3、W4。敘述不準：Suggestion 3。
  - (乙) 的還原指令（`cp -p` 再 `mv`）不會讓 `agent.key` 消失，也不會印出私鑰。

---

## 變異表（全部是我自己做的；每個做完都 `git checkout --` 還原）

| # | Task | 變異 | 跑的測試 | 結果 |
|---|---|---|---|---|
| M4a | 4 | `_do_switch` 的 rebind 失敗時，照樣回傳換用後的 view（authorized＋新 vu） | test_agent_watch／test_run_copytrade_agent_watch／test_agent_expiry_flatten | **抓到**：`test_rebind_failure_alerts_and_keeps_in_use` |
| M4b | 4 | `_on_unknown` 回傳空白的 unknown view（丟掉上次的 vu） | 同上 | **抓到**（4 個）：`test_tick_query_failure_keeps_last_known_view_and_stays_quiet`、`…after_unauthorized…`、`test_unknown_view_keeps_valid_until_for_flatten_decision`、`test_05_unknown_in_window_uses_last_known_expiry` |
| M4c | 4 | 拿掉 `should_check` 的「進入平倉視窗後每輪都查」條件 | 同上 | **抓到**（4 個）：`test_should_check_entering_flatten_window_or_expired`、`test_unknown_view_keeps_valid_until…`、`test_flatten_window_queries_every_tick`、`test_09_flag_off…` |
| M4d | 4 | 門檻告警只記本身那一個 T（不記所有 ≥T 的門檻） | test_agent_watch | **抓到**：`test_expiry_progression_skips_already_passed_thresholds` |
| M5a | 5 | `_rebind` 只換 executor，不換 SDK wallet | test_run_copytrade_agent_watch／flatten／rebind_signer | **抓到**：`test_unlisted_active_switches_to_staged_and_next_order_is_signed_by_staged`、`test_06_renewed_inside_window_does_not_flatten` |
| M5b | 5 | 心跳在 tripped 時也覆寫成 `agent_unauthorized` | test_run_copytrade_agent_watch／flatten／wiring | **存活**（83 passed）→ Suggestion 1 |
| M5c | 5 | `tick(force=False)` 寫死（E6 拒單不觸發強制重查） | test_run_copytrade_agent_watch | **抓到**（3 個）：`test_agent_rejection_in_records_forces_next_tick[…]`×2、`test_force_flag_is_consumed_after_one_tick` |
| M5A-a | 5A | 解鎖條件改成 `vu − now > 0`（視窗內也解鎖，會震盪） | flatten／agent_watch wiring | **抓到**：`test_04_already_tripped_never_flattens_twice` |
| M5A-b | 5A | `rearm_after_agent_renewal` 也解開 reason `""`（營運緊急停機）的鎖 | flatten／test_copy_killswitch／test_kill_switch | **抓到**：`test_08_other_reason_lock_is_untouched_direct[]`、`[None]` |
| M5A-c | 5A | 壞掉的 ARM 檔被當成 agent_expiry 處理（刪鎖） | 同上 | **抓到**：`test_08_unreadable_or_missing_lock_is_untouched` |
| M5A-d | 5A | 到期時刻取自 `agents[0]`，而不是使用中那把 | agent_watch／flatten／run_copytrade_agent_watch | **存活**（119 passed）→ W2 |
| M6a | 6 | `fresh=True` 時不覆寫快取 | test_api_agent_renewal | **抓到**：`test_cache_confirm_refreshes_immediately` |
| M6b | 6 | promote 回錯誤時，一律假設已經轉正並寫 DB | test_api_agent_renewal | **抓到**：`test_promote_fails_without_swap_keeps_db_and_does_not_crash` |
| FE-1a | 7 | StatusCard 改成 `!status?.agent?.authorized` | vitest src/components/dashboard | 抓到（`StatusCard.test.tsx` 既有的 badge 測試，只是順帶抓到） |
| FE-1b | 7 | StatusCard 改成 `agent != null && authorized !== true`（known=false 也算到期） | vitest src/components/dashboard | **存活**（103 passed）→ W5 |
| FE-2 | 7 | confirm 成功判定改成 `r.authorized !== false`（unknown 也算成功） | vitest src/components/dashboard | **抓到**：「confirm 回 200 但 known=false → 不顯示續簽成功…」 |
| M7B | 7B | 後端 `resume_at` 對 leader_revoked／owner_close／"" 也一律 None | test_api_agent_renewal／test_api_risk_settings | **抓到**：`test_7b_f_other_reasons_note_and_resume_at_unchanged` |
| FE-3a | 7B | 設定頁提前 return 的條件擴大到 owner_close | vitest src/app/settings | **存活**（26 passed）→ Suggestion 4 |
| FE-3b | 7B | 同上，改成 leader_revoked（對照組） | vitest src/app/settings | 抓到：`(k) reason=leader_revoked 既有呈現不變` |

變異用的腳本：`/private/tmp/claude-501/s/080011051729/scratchpad/probes/mut.sh`、`mutweb.sh`。腳本每次都要求只命中一處替換，跑完執行 `git checkout -- <file>`，並用 `git diff --quiet` 確認已還原（每次都印出 `restored <file>`）。

---

## 測試與 lint（親跑）

- `uv run pytest -q -p no:cacheprovider` → `4165 passed, 43 deselected, 1 warning in 382.37s (0:06:22)`（EXIT 0）
- `uv run ruff check src tests scripts` → `All checks passed!`
- `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test` → `Test Files  86 passed (86)`／`Tests  914 passed (914)`
- `npm run typecheck` → `> tsc --noEmit`，沒有任何錯誤輸出（exit 0）
- 沒有跑 integration、沒有跑 `npm run build`、沒有起任何 server、沒有連網。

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

需修正後複審（1 Critical、5 Warning）。
