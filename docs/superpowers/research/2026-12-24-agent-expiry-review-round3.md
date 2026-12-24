# 第三輪審查：feat/agent-expiry-renewal（HEAD db010f5）

範圍：全量 `git diff main...HEAD`；重點 `git diff 05068d7..HEAD`（d86f958 fix、f7ea526 RUNBOOK、fd93d2e／aa39298 補測）。
輸入：plan `docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`、第一／二輪報告、`/Users/jim/projects/spark/CLAUDE.md`、
`~/.claude/rules/engineering-principles.md`。plan §9 與前兩輪的「已驗證」一律未採信；寫「實跑」者都附可重跑指令，寫「推論」者是讀程式得出。
探針與變異腳本全部在 `/private/tmp/claude-501/s/080011051729/scratchpad/probes3/`（下稱 `P3/`）。

---

## 結論

**0 Critical／0 Warning／3 Suggestion。** 第二輪 W-A、W-B、S-1、S-2、S-3、S-4 全部已修；修正本身沒有引入新的 Critical／Warning。
全量 diff 這一輪沒有找到前兩輪漏掉的 Critical／Warning。三條 Suggestion 都不碰錢：前端快速階段遇 `no_agent` 沒有「立即停止」
（多等 10 秒、多打一次 confirm）；RUNBOOK §3 一句「畫面最多落後約 2 分鐘」寫得比實際樂觀；G4 那條以「心跳」命名的測試沒有斷言心跳
（「例外路徑照發心跳」這個既有行為全套沒有任何測試守護，變異 H1 存活；行為本身我已用探針實跑確認正確）。

---

## A. 第二輪各條結論

| # | 結論 | 證據 |
|---|---|---|
| W-A 後端（G1） | **已修** | 見 A-1 |
| W-A 前端（G2） | **已修**（一處與 plan 文字小落差，列 Suggestion S-A） | 見 A-2 |
| W-B（G3） | **已修**：RUNBOOK §5.8m 第 5 節「跳過它」下補了按鈕交互、兩個處置、後續風險、「跳過不是零風險」結論句，內容與 plan G3 逐項一致 | `deploy/RUNBOOK.md:3579-3589` |
| S-1（G4） | **已修** | 見 A-3 |
| S-2（G5／R19） | **已修** | 見 A-4 |
| S-3（G6） | **已修** | 見 A-5 |
| S-4（G7） | **已修** | 變異 A8 被 `test_g7_promote_fails_then_keysvc_address_fails_keeps_db_address` 抓到 |

### A-1　W-A 後端（`src/spark/publicapi/app.py:4669-4708, 4814-4860`）
- 實跑第二輪重現腳本 `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes2/probe_confirm_unknown_stale_cache.py`：
  兩個情境（已到期、剩 5 天）在 confirm 502 之後 `dashboard#1 +5s` 都是 `authorized True, days_left 179, renewable False`，已翻轉。
- 逐條對 G1：
  - `_agent_authz`：`hl.agents` 例外 → `_agent_cache_drop`（:4700）；`_resolve_agent` 回 unknown → drop（:4707）。
  - payload：resolve 為 unknown → drop 後 502（:4819）；resolve 完一律 drop、不再 put（:4823）。
  - confirm：keysvc 502 前 drop（:4854）；409 `not_yet_onchain` 前 drop（:4857）；200 時 `_agent_authz(fresh=True)` 已用新結果覆寫。
  - `_agent_cache_put` 的 `known` 關卡保留（:4672）。
- 反方向（會不會每次都打 HL）：只有 unknown／續簽動作才刪；一般 dashboard 在 TTL 內仍命中快取。變異 A9（永不寫快取）被
  `test_cache_second_dashboard_within_ttl_skips_chain` 抓到；A11（confirm 成功也刪）被 `test_cache_confirm_refreshes_immediately` 抓到。
- 我找不到其他還會把續簽前狀態留在快取的路徑。payload 在 `hl.agents` 讀不到時（:4808-4812）沒有 drop——那條路還沒備金鑰、客戶也還沒簽，
  快取裡的狀態仍是事實，屬 plan「解析完成後才刪」的字面範圍，不算 finding。
- 唯一的殘留就是 plan §7 的 R17 殘留，實跑探針見觀察 1。

### A-2　W-A 前端（`web/src/components/dashboard/AgentAuthRow.tsx:22-147, 193-217`）
- 逐條對 G2：快速 5 次（只有 409 `not_yet_onchain` 重試）→ 慢速每 10 秒、最多 12 次；ok 才算成功並 invalidate；`no_agent` 在慢速階段立即停止；
  12 次用完 → `pending`＋`renewPending`＋再 invalidate；卸載後清 timer、每個 await 後檢查 `aliveRef`；`confirming` 期間按鈕 disabled；
  `pending`／`done`／`error` 可按。`slowRetryDelayMs` prop、具名常數、註解改成事實、copy ZH／EN 逐字符合 plan。
- 輪詢會不會被自己的 `refresh()` 殺掉（推論）：`dashboard/page.tsx:112` 只在 `dash.isLoading`（首次、無資料）時換成載入畫面；
  invalidate 後重抓期間 `isLoading` 為 false，`StatusCard:169` 的 `AgentAuthRow` 位置在 following／halted 兩種狀態都相同，不會被重掛。
- 重複點擊：busy 與 confirming 都 disabled；只有 error 相位有「重試」鈕，此時沒有輪詢在跑；pending／done 時舊迴圈已結束。不會有兩條迴圈並行。
- 12 次用完後：`pending` 會再 invalidate 一次（plan 規定），按鈕恢復可按（測試 (h) 釘住）。
- 與 plan 的小落差 → Suggestion S-A。

### A-3　S-1（`scripts/run_copytrade.py:961-985`）
- `run_cycle` 與兩個後處理包在 `try`，第二次判定在 `finally`。`handle_agent_expiry` 本體全包在 `except Exception`（:397-421），
  所以不會蓋掉原例外。
- 實跑 `PYTHONPATH=/Users/jim/projects/spark uv run pytest -q -s -p no:cacheprovider --rootdir=/Users/jim/projects/spark /private/tmp/claude-501/s/080011051729/scratchpad/probes3/test_probe_g4_heartbeat.py`：
  ```
  PROBE False {'result': 'error', 'tripped': True, 'halt_reason': 'agent_expiry', 'agent_status': 'authorized', 'closes': 1, 'cancels': 2, 'flatten_precritical': 1}
  PROBE True {'result': 'error', 'tripped': True, 'halt_reason': 'agent_expiry', 'agent_status': 'authorized', 'closes': 1, 'cancels': 2, 'flatten_precritical': 1}
  2 passed
  ```
  兩種情境（無鎖、別種鎖在 `run_cycle` 內被解開）都是：例外照樣離開 `cycle()`，心跳仍發布、`result=error`，
  而且心跳已看到第二次判定剛寫的 `agent_expiry` 鎖（內層 finally 先於外層 finally）。同一輪只平倉 1 次、預告 critical 只 1 則。
- 例外若發生在 `run_cycle` 之前（`consume_unlock_request` 之後），`run_cycle` 沒跑就不會開新倉，下一輪開頭的判定接手——只包 `run_cycle` 已足夠（推論）。

### A-4　S-2／R19（`src/spark/copytrade/agent_watch.py:292-315`）
- 實跑 `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes2/probe_first_read_fail.py`：
  ```
  restart at vu-20min, first read fails: queries=18 first in-window view at vu-900.0s
  restart at vu-12min, first read fails: queries=13 first in-window view at vu-660.0s
  restart at vu-9min, first read fails: queries=10 first in-window view at vu-480.0s
  ```
  第二輪是 `vu-9min … NEVER in window`，已翻轉。
- 限流：從未成功前，HL 持續失敗時每輪（約 60 秒）查一次，這是 R19 的設計；成功一次後回到 600 秒（變異 W2 被 `test_g5_n` 抓到）。
- 告警計數：`unknown_streak` 每次失敗仍 +1、等於 6 才 warn（變異 W3「從未成功時不計 streak」被 `test_tick_query_failure_warns_once_at_sixth` 抓到）。
  差別只在時間：從未成功時約 6 分鐘就 warn，成功過後約 60 分鐘。plan 只要求次數語意不變，成立。
- 沒有新增「授權還很久才平倉」的路徑：`_known is None` 時 view 不帶 vu，`in_flatten_window` 對 None 回 False。

### A-5　S-3（`src/spark/keystore/envfile.py:50-71`）
- 只在 `os.open(O_EXCL)` 成功之後才進 `try`；`os.open` 自己失敗（含 `FileExistsError`）不刪任何東西（變異 K2 把 `os.open` 移進 try →
  `test_import_agent_key_refuses_overwrite` 失敗，既有檔被刪，證明這個邊界有守護）。
- 會不會刪到別人建的檔（推論）：O_EXCL 保證檔是本次建的；open 與 unlink 之間只有 `promote_staged` 能動到同一路徑，而 keysvc 逐一處理連線
  （`server.py` serve_forever），且空預備檔讀不出位址、API 不會對它 promote。`import_agent_key` 走同一個 helper，行為改善（寫一半失敗不再留空的 `agent.key`）。
- 例外訊息不含金鑰（`test_stage_write_failure_exception_has_no_key_material`）。

---

## B. Findings

### Critical
未發現。檢查過的面向：
- 授權還很久才平倉：vu 只來自使用中位址的 `find_agent`（`agent_watch.py:66-77`）；R19 從未成功時 vu 為 None；第二次判定（含新的 finally 路徑）用同一個 view；
  rebind 失敗不帶 vu。
- 不平倉：R19 修好重啟後首讀失敗；finally 修好例外路徑。
- 金鑰外洩：新增程式碼沒有任何把 signer／私鑰格式化進訊息的地方（`git diff main...HEAD -- src scripts` 逐行 grep `signer}`／`!r`／`%r`）；
  寫檔失敗的例外是 OSError 字串。
- 資料毀損：envfile 清檔只動本次 O_EXCL 建的檔。

### Warning
未發現。檢查過：快取在每一條 payload／confirm／dashboard 分支的寫入與刪除（A-1）；前端輪詢的卸載、重複點擊、重抓、12 次用完（A-2）；
D5 在 `_agent_authz`、payload、confirm、`AgentWatch._tick`、`client.staged_address` 五處皆成立；RUNBOOK 與 code 的對照（C 段）。

### Suggestion

**S-A　前端快速階段遇 409 `no_agent` 不會「立即停止」：先進「確認中」、按鈕 disabled 10 秒、再打一次 confirm 才進 `pending`**
- 位置：`web/src/components/dashboard/AgentAuthRow.tsx:117-123`（快速迴圈遇非 `not_yet` 一律 break 進慢速）、`:133-144`（只有慢速迴圈認 `no_agent`）。
- 觸發情境：客戶簽完、confirm 第一次就回 409 `no_agent`（DB 的 `agent_address` 在 payload 之後被清掉——實務上幾乎走不到）。
- plan G2 寫「409 `no_agent` → 立即停止」。既有測試「confirm 回 409 no_agent → 不重試」能過，是因為 `renderRow` 的慢速間隔預設 1 小時，測試期間慢速那一次還沒到。
- 實跑：`/private/tmp/claude-501/s/080011051729/scratchpad/probes3/run_vitest_probe.sh`（暫時把 `P3/AgentAuthRow.probe3.test.tsx` 複製進
  `web/src/components/dashboard/`，跑完由 trap 刪除）→ `PROBE P1 {"confirmCalls":2,"disabledWhileConfirming":true}`。
- 後果：多一次請求、多 10 秒的「確認中」，最後仍停在 `pending`。不碰錢、不誤導（文案中性）。方向：快速迴圈遇 `no_agent` 直接 `pending`；補一條慢速間隔設小值的測試。

**S-B　RUNBOOK §3「所以畫面最多落後約 2 分鐘，而不是 300 秒」比實際樂觀；R17 殘留的觸發寫成「若期間有一次一般的儀表板讀取」，其實元件自己進 `pending` 時那次 invalidate 就是這次讀取**
- 位置：`deploy/RUNBOOK.md:3466-3467`；plan §7 `:571` 同一句。
- 觸發情境：新位址在慢速輪詢（約 2 分鐘）用完後才上鏈，而這段期間 HL 與金鑰服務都讀得到。
- 實跑：`PYTHONPATH=/Users/jim/projects/spark uv run pytest -q -s -p no:cacheprovider --rootdir=/Users/jim/projects/spark /private/tmp/claude-501/s/080011051729/scratchpad/probes3/test_probe_pending_refresh_caches_stale.py`
  ```
  PROBE {'pending_read': (True, 4, True), '+30s': (True, 4, True), '+120s': (True, 4, True), '+250s': (True, 4, True), '+301s': (True, 179, False)}
  ```
  `pending` 那次讀取把「剩 4 天、可續簽」寫進快取；新位址隨後上鏈，客戶照 `renewPending` 文案重新整理，300 秒內仍看到舊狀態與按鈕。
- 後果與 plan 已接受的「畫面最多再舊 300 秒」相同，沒有更嚴重；只是文件的觸發條件與「最多 2 分鐘」寫得不準，營運看到這種客訴時會先往錯的方向查。
  需要「HL 已收單但 2 分鐘內鏈上還讀不到」才會發生，實務少見。方向：把兩句改成「慢速輪詢用完後，畫面最多可能再舊 300 秒（`pending` 那次重新整理本身會寫入快取）」。

**S-C　「`run_cycle` 拋例外時心跳照發、`result=error`」沒有任何測試守護；G4 那條以心跳命名的測試沒有斷言心跳**
- 位置：`tests/test_agent_expiry_flatten.py:714`（`test_g4_run_cycle_exception_still_publishes_error_heartbeat_path` 只斷言例外與「沒有動作」）；
  被守護的行為在 `scripts/run_copytrade.py:999-1004`（外層 `finally`，main 上就已存在：`git show main:scripts/run_copytrade.py` 第 760、842 行）。
- 觸發情境：有人之後改動 `cycle()` 的例外路徑（例如在外層 `finally` 加條件、或把本輪新加的內層 `finally` 改寫成會 return），
  `run_cycle` 炸掉的那一輪就不再發心跳——面板看到的是「上一輪的 ok」直到心跳過期，正是工程原則 6 要防的「程序活著≠在工作」。
- 實跑：變異 H1（外層 finally 改成 `if publish_hb is not None and hb["result"] != "error":`）對
  `tests/test_agent_watch.py tests/test_agent_expiry_flatten.py tests/test_agent_rebind_signer.py tests/test_engine_health.py tests/test_run_copytrade_*.py` → `205 passed`，**存活**。
- 現在的程式是對的（A-3 探針實跑：例外那一輪心跳 `result=error` 且看得到新寫的 `agent_expiry` 鎖）。不是本分支引入的缺口，所以列 Suggestion。
  方向：把 `P3/test_probe_g4_heartbeat.py` 的斷言併進那條 G4 測試（讀心跳檔、斷言 `last_cycle.result == "error"` 與 `killswitch_tripped is True`）。

---

## C. 文件對 code 驗證（`deploy/RUNBOOK.md` §5.8m、`docs/architecture.md` §6a）

| 敘述 | 對照 | 結論 |
|---|---|---|
| §3「啟動後、第一次成功讀到鏈上之前每輪都查，下一輪（約 60 秒後）」 | `agent_watch.py:309-314`；`config.py:99` `interval_s=60` | 一致 |
| §3 快取規則四條 | `app.py:4669-4708, 4814-4860` | 一致；「payload 一律刪」在 `hl.agents` 讀不到的 502 不刪（見 A-1，字面小差，不列 finding） |
| §3「先每 2 秒打 confirm（最多 5 次）」 | `AgentAuthRow.tsx:117-123` | 只有 409 `not_yet_onchain` 走 2 秒重試，其他錯誤直接進慢速；文件小簡化，不列 finding |
| §3「最多落後約 2 分鐘」 | 探針 | 不準 → S-B |
| §3／§8「結束前那次在 `finally`，例外照樣往外傳、心跳照發」 | `run_copytrade.py:961-1004`；探針 A-3 | 一致 |
| §5 W-B 段 | plan G3 | 一致 |
| §6(丁)「官網重簽後最慢約 10 分鐘恢復」 | `decide` 對 unauthorized 不帶 vu；`should_check` 只剩 600 秒 | 一致（R19 不影響此句：判成 unauthorized 時 `_known` 已非 None） |
| §8 觸發條件與解鎖條件 | `handle_agent_expiry`（`run_copytrade.py:370-421`）、`rearm_after_agent_renewal`（`killswitch.py:648-684`） | 一致 |
| architecture §6a | 本輪未改；「平常約每 10 分鐘、續簽中／金鑰檔變動／接近到期每輪」 | 一致（沒提 R19 的啟動行為，非錯誤） |

---

## D. 觀察（說不出會出問題的觸發情境，或屬 plan 已接受）

1. R17 殘留實跑如 S-B 探針，後果等於 plan 所寫（最多再舊 300 秒、之後自行轉正）。
2. 簽署中（busy）卸載：錢包簽完後，已卸載的元件仍會打**一次** confirm（`AgentAuthRow.tsx:118-119` 先打再檢查 `aliveRef`）；之後不再 setState、不再輪詢。
   實跑 `run_vitest_probe.sh` → `PROBE P2 {"confirmCallsAfterUnmount":1}`。那一次 confirm 冪等、反而會促成轉正，沒有壞處；
   plan G2「卸載後不得再呼叫 confirm」講的是輪詢，字面上這一次也算，記錄供參。
3. 輪詢期間若儀表板重抓回來的 `status.agent` 變成 null（`_safe_block` 吞了例外、或 `mine` 一時讀不到），`StatusCard:169` 會卸載這一列，輪詢隨之停止、提示消失。
   轉正仍會由儀表板路徑或引擎 D8 完成；需要一次暫時性後端失敗才會碰到。
4. 快取的「後寫贏」競態：dashboard 請求若在新位址上鏈前讀了 `hl.agents`、卻在 confirm 寫入新狀態之後才 put，會用舊狀態蓋掉新狀態。兩者要在毫秒級重疊
   （`hl.agents` 回來到 put 之間只有本機 keysvc 呼叫）。這是既有的快取形狀，不是本輪引入。
5. R19 讓「從未成功」的引擎在 HL 持續失敗時每輪查一次。部署時若所有 follower 同時遇到 HL 429，每顆約每分鐘重試一次（不是 600 秒退避）。
   這是 R19 的取捨；部署後照 RUNBOOK 看 429 即可。
6. 變異 A10（拿掉 `_agent_cache_put` 的 `known` 關卡）存活，是等價變異：唯一的呼叫點 `app.py:4704` 已先判 `known is True`，payload 不再 put。
   `:4670` 註解「唯一把關點」已不精確（呼叫點也擋），無行為影響。
7. 變異 F8（卸載時不 clearTimeout）存活，是等價變異：被每個 `await sleep` 之後的 `aliveRef` 檢查擋下，卸載後不會再呼叫 confirm，只是留一個最多 10 秒的計時器。
8. plan §7 O1（新舊兩把同時在鏈上）的前端面：confirm 會一直 409（預備檔還在、step 1 先命中舊位址）、最後 `pending`；客戶再按一次會被要求重簽同一把預備金鑰而被 HL 以 E4 拒。
   舊金鑰到期後自行恢復，與 O1 的「會自行恢復」一致；需要舊代理是無名代理，我方流程一律帶名字，實務上走不到。

---

## E. 變異表（全部親做；每個做完以 `git checkout --` 還原並 `git diff --quiet` 確認）

執行器：`uv run python P3/mut.py <id> <file> P3/m/<id>.old P3/m/<id>.new -- <測試指令>`（old 片段在目標檔必須恰好出現一次）。
片段由 `uv run python P3/mk_snippets.py` 產生（H1 為手寫）。批次：`P3/run_backend_muts.sh`、`P3/run_front_muts.sh`。
- API＝`tests/test_api_agent_renewal.py tests/test_publicapi_approvals.py tests/test_api_payload.py`
- AW＝`tests/test_agent_watch.py tests/test_agent_expiry_flatten.py tests/test_run_copytrade_agent_watch.py tests/test_agent_rebind_signer.py`
- KS＝`tests/test_envfile_keystore.py tests/test_keysvc_server.py tests/test_keysvc_client.py tests/test_keysvc_protocol.py tests/test_api_agent_renewal.py`
- FE＝`cd web && npx vitest run src/components/dashboard/AgentAuthRow.test.tsx src/components/dashboard/StatusCard.agentExpiry.test.tsx`

| # | 檔案:位置 | 變異 | 測試 | 結果 |
|---|---|---|---|---|
| A1 | app.py:4700 | `hl.agents` 例外不刪快取 | API | 抓到：`test_g1_unknown_result_drops_existing_cache` |
| A2 | app.py:4707 | resolve 為 unknown 不刪快取 | API | 抓到：`test_g1_resolve_unknown_drops_cache_even_when_confirm_returns_200` |
| A3 | app.py:4823 | payload 改回寫快取 | API | 抓到：`test_g1_d_payload_never_writes_cache` |
| A4 | app.py:4819 | payload unknown→502 不刪 | API | 抓到：`test_g1_payload_unknown_502_also_drops_existing_cache` |
| A5 | app.py:4854 | confirm 502 不刪 | API | 抓到：`test_g1_confirm_keysvc_staged_read_failure_502_leaves_no_cache` |
| A6 | app.py:4857 | confirm 409 不刪 | API | 抓到：`test_g1_c_confirm_409_not_yet_onchain_leaves_no_cache` |
| A7 | app.py:4682 | `_agent_cache_drop` 變成 no-op | API | 抓到：`test_g1_a_b_…[dashboard_read_in_between-expired]` |
| A8 | app.py:4652 | `new_addr != staged` → `new_addr is not None and …`（G7） | API | 抓到：`test_g7_promote_fails_then_keysvc_address_fails_keeps_db_address` |
| A9 | app.py:4704 | 永不寫快取（每次打 HL） | API | 抓到：`test_cache_second_dashboard_within_ttl_skips_chain` |
| A10 | app.py:4672 | 拿掉 `_agent_cache_put` 的 known 關卡 | API | **存活**：等價（觀察 6） |
| A11 | app.py:4861 | confirm 200 也刪快取 | API | 抓到：`test_cache_confirm_refreshes_immediately` |
| W1 | agent_watch.py:314 | 拿掉 R19 還原 | AW | 抓到：`test_g5_n_first_reads_failing_retry_every_tick_then_back_to_600s` |
| W2 | agent_watch.py:309 | 成功過後失敗也還原（D10 被破壞） | AW | 抓到：`test_g5_n…`（:816） |
| W3 | agent_watch.py:314 | 從未成功時失敗不計 streak | AW | 抓到：`test_tick_query_failure_warns_once_at_sixth` |
| R1 | run_copytrade.py:985 | finally 內 `return`（吞掉例外） | AW | 抓到：`test_01_901s_left_no_lock_no_flatten`（-x 先停在這條） |
| R2 | run_copytrade.py:967 | `finally` 改成 `except: raise`＋之後才判（例外路徑跳過） | AW | 抓到：`test_g4_second_judgement_runs_even_when_run_cycle_raises` |
| K1 | envfile.py:66-69 | 寫入失敗不刪空檔 | KS | 抓到：`test_stage_write_failure_removes_empty_file_and_allows_retry` |
| K2 | envfile.py:56 | `os.open` 移進 try（open 失敗也刪既有檔） | KS | 抓到：`test_import_agent_key_refuses_overwrite` |
| F1 | AgentAuthRow.tsx:195 | confirming 不鎖按鈕 | FE | 抓到：(i) |
| F2 | AgentAuthRow.tsx:29 | 慢速 12→11 次 | FE | 抓到：(h) 16≠17 |
| F3 | AgentAuthRow.tsx:143 | 拿掉 `no_agent` break | FE | 抓到：(k) 13≠2 |
| F4 | AgentAuthRow.tsx:47 | 只看 `known` 不看 `authorized` | FE | 抓到：(l) |
| F5 | AgentAuthRow.tsx:146 | pending 不 invalidate | FE | 抓到：(h) |
| F6 | AgentAuthRow.tsx:145 | 用完仍停在 confirming（按鈕永久 disabled） | FE | 抓到：(h)、(k) |
| F7 | AgentAuthRow.tsx:135-137 | 慢速迴圈拿掉兩個 aliveRef 檢查 | FE | 抓到：(j2)、(k) |
| F8 | AgentAuthRow.tsx:84-85 | 卸載不 clearTimeout | FE | **存活**：等價（觀察 7） |
| F9 | AgentAuthRow.tsx:83 | 卸載不設 `aliveRef=false` | FE | 抓到：(j2)、(k) |
| F10 | AgentAuthRow.tsx:132 | 進 confirming 不 invalidate | FE | 抓到：(f)、(h)、502 那條 |
| H1 | run_copytrade.py:1000 | 例外路徑不發心跳（外層 finally 加 `and hb["result"] != "error"`） | AW＋`tests/test_engine_health.py tests/test_run_copytrade_*.py` | **存活**（205 passed）→ S-C |

存活 3 個：A10、F8 為等價變異；H1 是既有的測試缺口（S-C）。

---

## F. 測試與 lint（親跑）

- `uv run pytest -q -p no:cacheprovider` → `4205 passed, 43 deselected, 1 warning in 400.30s (0:06:40)`，EXIT=0（在所有變異都已還原之後跑；輸出在 `P3/full_pytest.txt`）。
- 相關檔案基線：`uv run pytest -q -p no:cacheprovider tests/test_agent_watch.py tests/test_agent_expiry_flatten.py tests/test_run_copytrade_agent_watch.py tests/test_agent_rebind_signer.py tests/test_api_agent_renewal.py tests/test_envfile_keystore.py tests/test_keysvc_server.py tests/test_keysvc_client.py tests/test_keysvc_protocol.py tests/test_publicapi_approvals.py tests/test_api_payload.py tests/test_agent_authz.py` → `334 passed`。
- `uv run ruff check src tests scripts` → `All checks passed!`
- `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test` → `Test Files  86 passed (86)`／`Tests  928 passed (928)`。
- `npm run typecheck` → `tsc --noEmit` 無輸出，exit 0。
- 第二輪兩支重現腳本已翻轉（見 A-1、A-4 的實跑輸出）。

- 沒有跑 integration、沒有 `npm run build`、沒有起 server、沒有連網、沒有 ssh、沒有讀 `.env*`、沒有碰 `/Users/jim/projects/hl-copytrader`。
- 範圍：`git diff 0f406d6 --stat -- src/spark/copytrade/loop.py src/spark/copytrade/orders.py src/spark/copytrade/positions.py src/spark/copytrade/killswitch.py deploy/reload_follower.sh` 為空；
  `killswitch.py` 對 main `47 0`（只增不刪）。本輪 diff 只動 plan G1–G8 列出的檔案，沒有超出範圍的改動。

## G. git status（審查結束時）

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

PASS（0 Critical／0 Warning）。三條 Suggestion 可選，不擋部署判斷；部署仍須使用者明確同意（plan Task 10）。

