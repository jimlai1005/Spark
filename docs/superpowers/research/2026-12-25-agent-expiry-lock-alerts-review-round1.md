# Review — Task 11（U8／R22）：到期鎖定期間的 TG 訊息合成一則、每天一則、最多三則

審查範圍：`git diff dde647d..747262a -- src scripts tests`（產品碼 4 檔、測試 4 檔）
對照：`docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md` §2 U8、§6 Task 11、檔尾 R22
HEAD = 747262a（分支 fix/agent-expiry-lock-alerts）

## 範圍對照

| plan 項目 | 狀態 |
|---|---|
| 1. killswitch `agent_expiry_lock(root)` | 完成（killswitch.py:265-274） |
| 1. `auto_rearm_if_cooled_down` agent_expiry → return False、零通知 | 完成（killswitch.py:539-540） |
| 1. `manual_rearm` agent_expiry 文字、dedup_key 不變 | 完成（killswitch.py:619-623） |
| 1. `trip` 總結字串依 reason；動作順序零改動 | 完成（killswitch.py:898-900；diff 只動字串組法） |
| 1. 不改 `_AUTO/_MANUAL_REARM_REASONS`／`rearm_allowed_for`／`rearm_after_agent_renewal`／`halt_status` | 符合（diff 未觸及） |
| 2. loop：owner_close 分支後、critical 前加靜音 return；只此一處＋import | 完成（loop.py:129-130；`git diff main -- loop.py` 只有 import 與此處） |
| 3. agent_watch：常數、`_State` 欄位、`to_json`、`_load_state` 缺鍵當 0、`expiry_lock` 參數、`_on_authorized` 歸零、`_on_unauthorized` 五步 | 完成（agent_watch.py:41,132,140,170-175,214,377,399-426），與 plan 逐字一致 |
| 4. run_copytrade：多傳 `expiry_lock`；只此一處＋import | 完成（run_copytrade.py:107,355） |
| 測試 (a)–(p) | 全部有對應測試（test_copy_killswitch.py:1244-1350、test_copy_loop.py:195-235、test_agent_watch.py:868-1003、test_agent_expiry_flatten.py:766） |
| `orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 零改動 | 符合（`git diff --stat main -- <四檔>` 為空） |
| 超出範圍 | 無產品碼越界。test_agent_watch.py:585-586 改了既有測試的鍵集合斷言（新增鍵的必然結果，非越界），但註解引用的「主線程裁決 R23」在 plan 檔不存在（見 S2） |

驗收指令（本次實跑）：
- `cd /Users/jim/projects/spark && uv run pytest -q -x -p no:randomly tests` → `4230 passed, 43 deselected, 1 warning in 370.80s`（基線 4205＋25 新測試）
- `uv run ruff check src tests scripts` → `All checks passed!`
- `git diff --stat main -- src/spark/copytrade/orders.py src/spark/copytrade/positions.py src/spark/copytrade/sizing.py src/spark/copytrade/scale_latch.py` → 空

---

## Critical（必修）

### C1 — killswitch.py:265-274（`agent_expiry_lock`）× loop.py:129-130 × killswitch.py:539-540 × agent_watch.py:414-421
**問題**：`agent_expiry_lock` 不看 `phase`。`trip()` 在平倉途中中斷時，ARM 停在 preliminary
payload（`phase="flatten_in_progress"`，**沒有** `failures`／`orders_not_cancelled` 鍵，killswitch.py:830），
`_read_arm_payload` 因此算出 `residual=False`（killswitch.py:227-228）。新程式碼把這顆「平倉未完成」的鎖
當成正常的到期鎖：loop 的 tripped critical 靜音、auto_rearm 的 warn 靜音、agent_watch 改發
「到期前已自動平倉並停止跟單…不需人工處理（請勿手動刪除鎖定檔）」且**不帶殘留暴險警語**，三則後永久靜音。
部位實際上仍在、授權到期後無人管理。

**觸發情境（具體步驟）**：
1. 授權剩 ≤15 分鐘、follower 有持倉 → `handle_agent_expiry` 發「將在 15 分鐘內到期…自動平倉」預告並呼叫 `trip(reason="agent_expiry")`；
2. `trip` 寫完 preliminary ARM 後、覆寫 complete 之前，進程結束——`systemctl restart`（部署）送 SIGTERM（引擎沒有 SIGTERM handler，
   Python 預設直接終止）、OOM、崩潰；或 `trip` 在第二次 `_write_arm`（OSError）拋例外；
3. 重啟後：`is_tripped` → run_cycle 走 `agent_expiry_lock(root) is not None` → 零通知；auto_rearm → 零通知；
   `handle_agent_expiry` 因 `is_tripped` 不再重試平倉（run_copytrade.py:404-406）；
4. 到期後 agent_watch 發 3 則「已自動平倉」（無「殘留暴險」），之後完全沉默。

改動前同一情境：loop 每 15 分鐘（critical dedup TTL 900s）重發「kill switch 已 tripped」，加上 agent_unauthorized
每天一則、不設上限、文字是「既有部位無人管理」——也就是本次改動把「大聲且大致正確」換成「靜音且錯誤的安心訊息」。
這正是工程原則 #3（關鍵動作失敗要大聲）與 R22 自己的方向（「讀不到鎖內容時一律走原本的一般訊息」）要擋的事；
同檔 `owner_close_terminal`（killswitch.py:313）已有「`phase != "complete"` 不宣稱終態」的先例，`agent_expiry_lock` 沒沿用。

**實跑重現**（不改 repo，模擬進程在平倉途中結束）：
```
cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/repro_f1.py
```
輸出：
```
ARM phase: flatten_in_progress | has failures key: False
agent_expiry_lock residual_exposure: False
run_cycle tripped: True | notifications: []
auto_rearm notifications (10 天後): []
agent_unauthorized 則數（6 天）: 3
第 1 則含『已自動平倉』: True | 含『殘留暴險』: False
```
**plan 未涵蓋**：R22／Task 11 沒有處理 `phase`，改法（例如 phase 非 complete 時 `agent_expiry_lock` 回 None 走大聲路徑，
或視為殘留暴險且不設上限）需主線程裁決後寫回 plan。

---

## Warning（該修）

### W1 — tests/test_copy_killswitch.py:1330（test_u8_e）、tests/test_copy_loop.py:212-235（test_u8_g）
**問題**：「靜音只限 agent_expiry」沒有反向測試守住 `leader_revoked`／`cost_breach`／`total_drawdown`／
`owner_close`（phase 非 complete）這幾種鎖。把 `agent_expiry_lock` 的判斷放寬成「非 drawdown、非空、非 None 一律算」
或「agent_expiry 或 leader_revoked／cost_breach」，30 個相關測試檔 1343 筆全綠（變異 M1／M40／M41／M44）。
**觸發情境**：日後任何人改動這個判斷式（或 loop 的靜音條件）而誤把 leader 撤銷、成本熔斷、絕對底線、未完成的
owner_close 鎖一起靜音——每 15 分鐘的「kill switch 已 tripped」消失、agent_watch 對這些鎖也套上三則上限，
測試不會轉紅。目前程式碼本身是對的（嚴格 `==`），缺的是守門測試。

### W2 — tests/test_agent_expiry_flatten.py:766（test_u8_p）、scripts/run_copytrade.py:355
**問題**：接線測試只驗「agent_expiry 鎖 → 三則」，沒驗「別種鎖（或無鎖）＋鏈上未授權 → 不設上限、原文字」。
把接線換成 `expiry_lock=lambda: halt_status(state_root)`（任何鎖、連壞檔都算有鎖）全綠（變異 M2）。
**觸發情境**：接線被改成回 `halt_status` 或其他較寬的函式時，drawdown／leader_revoked 鎖下授權失效的
「既有部位無人管理」告警被三則上限截斷、文字變成「已自動平倉…不需人工處理」，無測試察覺。

### W3 — tests/test_copy_killswitch.py:1261（test_u8_b）、killswitch.py:539
**問題**：auto_rearm 的靜音只反向測了 `leader_revoked`；空字串（`scripts/panic.py` 營運端緊急停機）與 `owner_close`
的 `rearm_blocked:` warn 沒有任何測試斷言。把條件改成 `reason in (REASON_AGENT_EXPIRY, "")` 或
`(REASON_AGENT_EXPIRY, REASON_OWNER_CLOSE)` 全綠（變異 M11／M11b）。
**觸發情境**：日後條件被放寬時，營運端緊急停機的「只能人工處理」warn 靜默消失，測試不會轉紅。

---

## Suggestion（可選）

### S1 — tests/test_agent_watch.py:912（test_u8_j）
「授權回來就歸零」只在 `valid_until_ms` 改變的續簽情境下測；把歸零搬進 `if st.valid_until_ms != vu:` 區塊內全綠（變異 M3）。
可補一個「同一把授權短暫判成 unauthorized（例如 rebind 失敗或清單暫缺）→ 回到 authorized（vu 相同）→ 計數歸零」的案例。
觸發情境：那種變異下，短暫失效後再真正到期時，第一則會變成「第 2／3 則」、只發兩則。

### S2 — tests/test_agent_watch.py:586
註解寫「主線程裁決 R23」，plan 檔（`grep -n R23 docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md` 為空）沒有 R23。
要嘛把裁決寫回 plan，要嘛改註解，保持可追溯。

---

## 觀察（說得出觸發但屬 plan 已接受、或正式機接線不可達；不列為 finding）

- O1（plan R22／U8 已接受）：`residual_exposure=True`（平倉失敗或掛單未撤）時，殘留部位在第 3 則之後同樣完全沉默；
  改動前 loop 的 tripped critical 會持續重發。實作與 plan 逐字一致，但建議主線程向使用者確認「三則上限」也涵蓋殘留暴險這種情況
  （判斷題，非實作錯）。
- O2：`agent_watch` 為 None（dry／shadow／非 EnvFileKeyStore）而狀態根上留著 `agent_expiry` 鎖（例如換執行模式重啟到同一個狀態根）時，
  loop 與 auto_rearm 都靜音、也沒有 agent_watch 發訊息或續簽解鎖 → 完全沉默地停著。正常情況下這種鎖只會由 agent_watch 路徑產生，觸發需要改設定。
- O3：`expiry_lock` 若回傳非 dict 的真值（例如字串），`lock.get(...)`（agent_watch.py:420）拋 AttributeError，被 `tick` 吞掉，
  但 `_tick` 在更新 `_known`／持久化之前就中斷 → 告警永遠不發、view 永遠是 unknown。正式機接線 `agent_expiry_lock` 只回 dict|None，到不了。
  重現：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/repro_o3.py` → `view: unknown | notifications: 0 | snapshot known: False`。

---

## 已確認沒問題的面向

- loop 新增的提早 return：`is_tripped` 之後、原本只做「owner_close 判定 → critical → return tripped_report()」，新分支只略過 critical，
  回傳同一個 `tripped_report()`（halt_engine=False），零交易動作、心跳仍為 tripped（test_u8_f、test_u8_p 驗到）。
- auto_rearm 新提早 return：回傳值與改動前相同（False），不刪 ARM、不清高水位；`rearm_after_agent_renewal` 是獨立函式、
  只由 `handle_agent_expiry` 呼叫，不受影響（既有續簽解鎖測試全綠）；其他 reason 路徑逐字不變。
- `agent_expiry_lock` 對無鎖／壞檔／缺 tripped_at／空字串／非字串 reason 都回 None（嚴格 `==`），走大聲路徑。
- `trip`：diff 只動總結字串組法，寫鎖→撤單→平倉→覆寫→清樣本→總結的順序不變。
- agent_watch：上限只在有鎖時生效；24h 間隔不變；計數持久化、跨重啟保留；授權回來歸零；送達失敗（含 TelegramNotifier 去重抑制回 False）
  不累加；舊格式狀態檔缺鍵不會落到全新狀態；`expiry_lock` 拋例外 → 走無鎖路徑；狀態檔壞掉／寫不進去 → 計數歸零（偏大聲那側）。
  回滾到舊版時，舊 `_load_state` 只讀四個鍵、不拒絕多出的鍵，相容。
- 解耦：agent_watch 只收注入的 callable，未 import killswitch；loop 本來就依賴 killswitch，沒有新的跨層依賴。
- 紅線：未讀 `.env*`、未碰 hl-copytrader、未動 ExchangeAdapter／builder 參數／live_trading。

---

## 變異測試紀錄（每次改一處 → 跑測試 → `git checkout -- <檔>` 還原）

腳本：`/private/tmp/claude-501/s/080011051729/scratchpad/mutate.py`
重跑：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/mutate.py <變異 id …>`
（目標＝`tests/test_*.py` 中提到 killswitch／run_cycle／agent_watch／AgentWatch／run_copytrade／auto_rearm／halt_status／ARM_FILE 的 30 個檔，1343 筆）

| id | 變異 | 結果 |
|---|---|---|
| M1 | `agent_expiry_lock`：`reason not in ("drawdown", "", None)` 就算有鎖 | **存活** |
| M40 | `agent_expiry_lock`：`reason in (agent_expiry, leader_revoked)` | **存活** |
| M41 | `agent_expiry_lock`：`reason in (agent_expiry, cost_breach)` | **存活** |
| M44 | loop 靜音條件改成 `halt_status(root).reason not in ("drawdown", None)` | **存活** |
| M2 | 接線改成 `expiry_lock=lambda: halt_status(state_root)` | **存活** |
| M11 | auto_rearm 靜音放寬到 `""`（panic 緊急停機） | **存活** |
| M11b | auto_rearm 靜音放寬到 `owner_close` | **存活** |
| M3 | `_on_authorized` 只在 vu 改變時歸零計數 | **存活** |
| M20 | `_on_unknown` 也把計數歸零（偏大聲、無害） | 存活（等價／無害，不列 finding） |
| M11c | auto_rearm 靜音放寬到 `leader_revoked` | 抓到：test_copy_killswitch.py::test_leader_revoked_never_auto_rearms |
| M42 | 只有有鎖時才累加計數 | 抓到：test_agent_watch.py::test_u8_k_… |
| M43 | manual_rearm agent_expiry 分支 dedup_key 改掉 | 抓到：test_copy_killswitch.py::test_u8_c_… |
| M47 | `expiry_lock` 拋例外時當作有鎖 | 抓到：test_agent_watch.py::test_u8_n_… |

做完後 `git status --short` 只剩原本未追蹤的 `docs/superpowers/research/` 四項；`git diff --stat` 為空。

## 結論
需修正後複審（C1 需主線程先裁決改法並寫回 plan；W1–W3 為守門測試缺口）。
