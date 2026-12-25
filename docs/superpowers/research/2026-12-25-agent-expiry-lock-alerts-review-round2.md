# Review — Task 11 第二輪（修正 commit 5356af9／Task 11-fix1／R24）

審查範圍：`git diff dde647d..5356af9 -- src scripts tests`（重點 `git diff 747262a..5356af9`）
對照：plan `docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md` §2 U8、§6 Task 11／Task 11-fix1、檔尾 R22／R23／R24；
第一輪報告 `docs/superpowers/research/2026-12-25-agent-expiry-lock-alerts-review-round1.md`。HEAD = 5356af9。

## 範圍對照

| plan 項目 | 狀態 |
|---|---|
| R24(1) `agent_expiry_lock` 加判 `phase == "complete"`，讀不到／非 dict／缺鍵 → None；不動 `halt_status` 形狀 | 完成（killswitch.py:265-284；`halt_status` 未改） |
| R24(2) `auto_rearm_if_cooled_down` 靜音改用 `agent_expiry_lock(root) is not None`；manual_rearm／trip 換字仍只看 reason | 完成（killswitch.py:549-550；629-633、909-910 未動） |
| R24(3) 殘留暴險不設上限、不帶「第 n／3 則」 | 完成（agent_watch.py:406-424） |
| R24(4) `loop.py`、`run_copytrade.py` 本輪零改動 | 符合（`git diff --stat 747262a..5356af9 -- src/spark/copytrade/loop.py scripts/run_copytrade.py` 為空） |
| 測試 (q)(r)(s)(t)(u) | 全部有對應測試（test_copy_killswitch.py:1370-1469、test_copy_loop.py:236-305、test_agent_watch.py:1006-1059、test_agent_expiry_flatten.py:796-860） |
| `orders.py`／`positions.py`／`sizing.py`／`scale_latch.py` 相對 main 零改動 | 符合（`git diff --stat main -- <四檔>` 為空） |
| `loop.py` 相對 main 只有 import＋已熔斷短路一處 | 符合 |
| 超出範圍 | 無 |

驗收指令（本輪實跑）：
- `cd /Users/jim/projects/spark && uv run pytest -q -p no:randomly` → `4265 passed, 43 deselected, 1 warning in 357.95s`（基線 4230＋35）
- `uv run ruff check src tests scripts` → `All checks passed!`
- 四個相關測試檔：`uv run pytest -q -p no:randomly tests/test_copy_killswitch.py tests/test_copy_loop.py tests/test_agent_watch.py tests/test_agent_expiry_flatten.py` → `327 passed`

## 第一輪各條確認（全部實跑）

| 項 | 結果 | 證據 |
|---|---|---|
| C1 | 已修 | `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/repro_f1_after.py` → `agent_expiry_lock: None`；run_cycle 發 `tripped` critical＋`rearm_blocked:agent_expiry` warn；auto_rearm（10 天後）發 warn；`agent_unauthorized` 6 天 6 則、第 1 則不含「已自動平倉」。（原 `repro_f1.py` 在第 37 行對 None 取下標而 TypeError，正是修正生效的結果） |
| W1 | 已修 | 變異 M1／M40／M41／M44 全被抓到（見變異表） |
| W2 | 已修 | 變異 M2 被 `test_u8_q_wiring_unfinished_expiry_lock_stays_loud` 抓到 |
| W3 | 已修 | 變異 M11（放寬到 `""`）／M11b（放寬到 owner_close）／M11d 被 `test_u8_s_other_locks_are_never_silenced[...]` 抓到 |
| S1 | 已修 | 變異 M3 被 `test_u8_u_authorized_with_same_valid_until_also_resets_count` 抓到 |
| S2 | 已修 | plan:855 已有 R23 |

第一輪 `mutate.py` 的 M1／M40／M41／M11／M11b 以舊程式碼字串為錨，對 5356af9 套不上（且它用 `git checkout --` 還原），本輪改用等價變異重做，見下表。

---

## Critical（必修）

### C1 — killswitch.py:282（`agent_expiry_lock` 的述詞）× killswitch.py:227-228（`residual` 的定義）× killswitch.py:853-863／868-882（`trip` 撤單與平倉的記帳）× agent_watch.py:406-424
**問題**：R24 要的是「確定已平倉完成才靜音」，實作的述詞是 `phase == "complete"` 且 `residual_exposure`（＝`failures` 或 `orders_not_cancelled`）為假。這個述詞比「部位已平、掛單已撤」寬：
`trip` 的**單張撤單失敗**（`cancel` 回 False 或拋例外）只發一則 critical，**不寫進 payload 任何旗標**；
IOC 平倉**部分成交**（`ok=True`、`filled_size < size`）記為 `closed`；`_wind_down` 先讀部位快照（run_copytrade.py:587）再撤單，
快照之後才成交的掛單產生的部位不在平倉清單。三種情況都留下 `phase=complete, failures=[], orders_not_cancelled=False`
→ 新程式碼把它當成「已平倉、無殘留」：loop 每 15 分鐘的 critical 與 auto_rearm 的 warn 全靜音，
agent_watch 發三則「到期前已自動平倉並停止跟單…不需人工處理（請勿手動刪除鎖定檔）」（不帶殘留警語）後永久沉默。

**觸發情境（具體步驟）**：follower 有部位且有跟單掛的非 reduce-only 掛單 → 到期前 15 分鐘 `trip(reason=agent_expiry)` →
其中一張撤單碰上暫時性錯誤（HL 頂層 `status:"err"`、429、連線重置；`ActionExecutor.cancel` 不經 resilience 邊界、不重試），
或該掛單在部位快照之後、撤單之前成交（撤單回「already canceled, or filled」＝False，而新部位不在快照裡）→ 掛單仍在簿上／新部位沒平 →
鎖寫成 complete、無殘留旗標 → 到授權失效前這 15 分鐘引擎已熔斷不管；授權失效後無人管理 → 營運者只收到三則「不需人工處理」然後什麼都沒有。
改動前同一情境：loop 每 15 分鐘 critical 不停，`agent_unauthorized` 每天一則、不設上限、文字「既有部位無人管理」。

**實跑重現**（不改 repo）：
```
cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p1_cancel_fail.py cancel_false
cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p1_cancel_fail.py cancel_raise
cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p1_cancel_fail.py partial_fill
```
`cancel_false` 輸出：
```
trip 期間 critical 則數: 2 | 內容含撤單失敗: True
ARM phase: complete | failures: [] | orders_not_cancelled: False | closed: ['ETH']
agent_expiry_lock: {'reason': 'agent_expiry', 'residual_exposure': False}
run_cycle tripped: True | notifications: []
auto_rearm notifications (10 天後): []
agent_unauthorized 則數（6 天）: 3
第 1 則含『不需人工處理』: True | 含『殘留暴險』: False
```
`cancel_raise`、`partial_fill` 兩種的後五行完全相同。

**plan 未涵蓋**：R24 的文字（「⚠️ 自動平倉時有殘留暴險（部位未平乾淨或**掛單未撤**）」）顯示設計者以為 `orders_not_cancelled` 涵蓋撤單失敗，
其實它只代表「掛單清單讀不到」。改法（例如 trip 把單張撤單失敗記進 payload 並納入殘留判定——不動動作順序；或把這類情況明確列為接受的風險並告知使用者）
需要主線程裁決後寫回 plan。同檔 `owner_close_terminal` 用同一個殘留定義，是既有先例，但那條路徑沒有「不需人工處理」的安撫字句，也沒有三則後沉默。
機率不高（要撞上撤單暫時性失敗或幾秒內的成交競態），後果與第一輪 C1 同一類：部位無人管理、訊息說不用處理、之後沉默。

---

## Warning（該修）

未發現。

---

## Suggestion（可選）

### S1 — tests/test_agent_watch.py:1008（`test_u8_r_residual_exposure_alerts_daily_with_no_cap_and_no_nth_of_three`）、tests/test_agent_expiry_flatten.py:836
「殘留暴險不設上限」只驗到第 5 則；把上限改成 `>= (5 if residual else 3)`（變異 N10）四個測試檔 327 筆全綠。
觸發情境：日後有人把殘留路徑也套一個 ≥5 的上限（例如「統一上限」），測試不會轉紅。可補一個狀態檔預置 `unauthorized_alert_count` 為大數（如 50）、殘留鎖下仍會發的案例。

---

## 觀察（說不出可達的觸發情境，或屬第一輪已列、plan 未處理；不列 finding）

- O1（兩次讀鎖檔）：`agent_expiry_lock` 的 `status`（含 residual）來自第一次讀、`phase` 來自第二次讀，第二次讀不重驗 `reason`。
  實測：兩讀之間檔被刪 → None、被寫壞 → None、被改成 `flatten_in_progress` → None（都不拋例外、都落在大聲側）；被改成**別種 reason 的 complete 鎖** → 回舊的 agent_expiry 狀態（錯誤靜音一輪）。
  重現：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p2_double_read_race.py`
  → `delete -> None｜rewrite_leader_revoked_complete -> agent_expiry｜rewrite_garbage -> None｜rewrite_expiry_in_progress -> None`。
  實際不可達：呼叫端（agent_watch.tick、run_cycle、auto_rearm）與唯一會改鎖的 `trip`／`rearm_after_agent_renewal` 在同一條 cycle 執行緒，
  跨進程的 `trip`（panic.py）一定先寫 `flatten_in_progress` 再經過網路呼叫才寫 complete，塞不進兩次相鄰檔案讀取之間；下一次呼叫自我修正。
  `isinstance(payload, dict)` 分支因 `halt_status` 已先擋掉非 dict 而不可達（變異 N9「第二讀失敗改回 status」存活即此故）。
- O2（第一輪 O2，未處理）：`agent_watch` 為 None（dry／shadow／非 EnvFileKeyStore）而狀態根上留著 complete 的 agent_expiry 鎖 → loop、auto_rearm 都靜音，也沒有 agent_watch 發訊息。正式機 live 接線到不了。
- O3：變異 N14（殘留路徑不累加計數）存活，屬等價：殘留旗標由 ARM 決定，同一顆鎖內不會翻轉；要換鎖必經續簽（`_on_authorized` 歸零）或 trip 覆寫成別種 reason（走大聲路徑）。
- `auto_rearm_if_cooled_down` 改用 `agent_expiry_lock` 後，對非 agent_expiry 的 reason 回 None、流程與改動前逐字相同（test_u8_s 參數化 8 種已守住）；多出的兩次讀檔只會在讀不到時回 None，落到原本的 `rearm_allowed_for` warn。
- `trip` 各結束路徑：正常完成 → complete（test_u8_p 用真實 trip 驗到；變異 N12 改 phase 字串被抓）；平倉失敗／掛單清單讀不到 → complete＋殘留 → 每天一則不設上限；
  第二次 `_write_arm` 失敗 → 檔維持 `flatten_in_progress` 或被截斷成壞 JSON → None → 大聲＋`agent_expiry_wind_down_failed` critical；進程在兩次寫入之間被殺 → `flatten_in_progress` → 大聲。只有上面 C1 那三種會「部位還在卻靜音」。
- agent_watch 計數交互：殘留路徑計數會超過 3 但不影響（殘留鎖不設上限）；殘留旗標在同一顆鎖內不會出現或消失（見 O3）；無鎖期間的大聲告警會累加同一個計數，但只有在之後出現 complete 鎖時才有影響，而 complete 鎖只能在授權為 authorized／unknown 時由 trip 寫出，授權回到 authorized 已先歸零。

## 已確認沒問題的面向

- C1 修正正確：`phase` 未完成、缺鍵、空字串、大小寫不同、非字串一律 None（test_u8_q 參數化）；loop、auto_rearm、agent_watch 三處都回到改動前的大聲路徑。
- `halt_status` 回傳形狀未變（diff 未觸及該函式）。
- 交易行為零改動：`trip` 只動總結字串（747262a）；本輪未觸及任何下單、撤單、鎖寫入／解除條件；`rearm_after_agent_renewal`、`manual_rearm` 判定未動。
- 解耦：agent_watch 仍只收注入的 callable、不 import killswitch。
- 紅線：未讀 `.env*`、未碰 hl-copytrader、未動 ExchangeAdapter／builder 參數／live_trading。

## 變異測試紀錄

腳本：`/private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/mut_r2.py`（套變異 → 跑四個相關測試檔 → 一律寫回原檔內容，不用 git checkout）
重跑：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/mut_r2.py [id ...]`
完整輸出：`/private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/mut_r2.out`

| id | 變異 | 結果（第一個轉紅的測試） |
|---|---|---|
| M1 | agent_expiry_lock：非 drawdown／空／None 都算 | 抓到：test_u8_s_other_locks_are_never_silenced[leader_revoked] |
| M40 | ＋leader_revoked | 抓到：test_u8_s_other_locks_are_never_silenced[leader_revoked] |
| M41 | ＋cost_breach | 抓到：test_u8_s_other_locks_are_never_silenced[cost_breach] |
| M44 | loop 靜音改成 reason 不是 drawdown／None | 抓到：test_copy_loop::test_u8_q_unfinished_expiry_lock_still_sends_the_tripped_critical[flatten_in_progress] |
| M2 | 接線改成 `halt_status(state_root)` | 抓到：test_u8_q_wiring_unfinished_expiry_lock_stays_loud[flatten_in_progress] |
| M11 | auto_rearm 靜音放寬到 `""` | 抓到：test_u8_s_other_locks_are_never_silenced[] |
| M11b | auto_rearm 靜音放寬到 owner_close | 抓到：test_u8_s_other_locks_are_never_silenced[owner_close_incomplete] |
| M11d | agent_expiry_lock 放寬到 `""` | 抓到：test_u8_s_other_locks_are_never_silenced[] |
| M3 | 只在 vu 改變時歸零計數 | 抓到：test_u8_u_authorized_with_same_valid_until_also_resets_count |
| N1 | 拿掉 phase 判斷（C1 回退） | 抓到：test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced[flatten_in_progress] |
| N2 | phase 也接受 flatten_in_progress | 抓到：同上 |
| N3 | 缺 phase 當 complete | 抓到：test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced[None] |
| N4 | auto_rearm 回退成只比 reason | 抓到：test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced[flatten_in_progress] |
| N5 | 上限不看殘留（R24(3) 回退） | 抓到：test_u8_r_residual_exposure_alerts_daily_with_no_cap_and_no_nth_of_three |
| N6 | 殘留時仍帶「第 n／3 則」 | 抓到：test_u8_o_residual_exposure_adds_warning_line |
| N7 | residual 恆 False | 抓到：test_u8_o_residual_exposure_adds_warning_line |
| N8 | residual 讀錯鍵 | 抓到：test_u8_o_residual_exposure_adds_warning_line |
| N9 | 第二讀失敗改回 status（fail-open） | **存活**（不可達分支，見 O1） |
| N10 | 殘留路徑上限 5 | **存活**（見 S1） |
| N11 | 殘留路徑略過 24h 間隔 | 抓到：test_u8_r_residual_exposure_alerts_daily_with_no_cap_and_no_nth_of_three |
| N12 | trip 寫 phase="done" | 抓到：test_arm_file_contains_timestamp_and_status_numbers |
| N13 | 拿掉殘留警語 | 抓到：test_u8_o_residual_exposure_adds_warning_line |
| N14 | 殘留路徑不累加計數 | **存活**（等價，見 O3） |

做完後 `git status --short` 只剩原本未追蹤的 `docs/superpowers/research/2026-10-*` 四項；`git diff --stat` 為空。

## 結論
需修正後複審：第一輪 C1／W1–W3／S1／S2 全部確認修好；新 Critical C1（殘留判定漏掉單張撤單失敗與部分成交，這種鎖被當成已平倉而靜音）需要主線程先裁決改法或接受風險並寫回 plan。
