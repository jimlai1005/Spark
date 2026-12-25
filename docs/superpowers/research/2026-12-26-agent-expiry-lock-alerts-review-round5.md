# Task 11-fix4（R28）第五輪審核報告

- 對象：`/Users/jim/projects/spark` 分支 `fix/agent-expiry-lock-alerts`，HEAD `39aa612`；完整範圍 `git diff dde647d..f27a877 -- src scripts tests`，重點 `git diff 10fa085..f27a877 -- src scripts tests`。
- 基線（本輪親跑）：`uv run pytest -q` → **4439 passed, 43 deselected**（334 s，輸出 `probes-t11r5/full_suite.txt`）；`uv run ruff check src tests scripts` → All checks passed；六個相關測試檔 501 passed。
- 工作樹：變異全部以「寫回原位元組＋sha256 斷言」還原；最後 `shasum -a 256 -c probes-t11r5/sha256_baseline.txt` 六檔 OK，`git status --short` 只剩四個既有的 `docs/superpowers/research/2026-10-*` 未追蹤項目。

## 範圍對照（plan Task 11-fix4／R28）

| plan 項目 | 狀態 | 依據 |
|---|---|---|
| R28-1 讀取順序對調（先 `frontend_open_orders` 後 `user_state`）、兩邊都完整驗證、判定與錯誤訊息不變、docstring 改正現貨掛單範圍 | 完成 | hyperliquid.py:238-268、226-236；`git diff main -- hyperliquid.py` 只有 53 行新增、0 刪除；`get_positions`／`get_open_orders` 與 main 逐行相同 |
| R28-2 常數 3／30／300 放 killswitch | 完成 | killswitch.py:275-277 |
| R28-2 `expiry_flat_pending_tripped_at`；`expiry_flat_check_pending` 改為其 `is not None` | 完成 | killswitch.py:305-321 |
| R28-2 帶記憶體狀態的確認器（a–f 規則、`monotonic_fn` 注入、`main` 建一個、`cycle()` 原呼叫點） | 完成 | run_copytrade.py:430-498、950、975；fuzz 3000 種子 0 違規 |
| R28-2 成功 log 補「連續 3 輪」（取自常數） | 完成 | killswitch.py:354-356 |
| R28-3 `expiry_lock_quiet`（(i) 已確認；(ii) agent_expiry＋complete＋residual 恰為 False＋帶時區＋0≤age≤300） | 完成 | killswitch.py:385-415 |
| R28-3 `auto_rearm_if_cooled_down` 傳自己的 `now_s`；`loop.py` 只動 import 與判斷式 | 完成 | killswitch.py:681；loop.py:42、129-130（`git diff 10fa085 -- loop.py` 只有這兩處） |
| R28-3 `agent_watch` 接線不變 | 完成 | `git diff 10fa085..f27a877 -- agent_watch.py` 為空；run_copytrade 仍傳 `agent_expiry_lock` |
| R28-4 `trip()` 本體與順序、`halt_status`、`rearm_after_agent_renewal`、orders/positions/sizing/scale_latch 不動；無新增交易所寫入 | 完成 | `trip()` 對 10fa085 逐行相同（對 dde647d 只差總結字串）；四檔對 main 零差異；diff 內無任何新增寫入呼叫 |
| 測試 (ak)(al)(am 含空單殘留)(an)(ao) | 完成（兩處覆蓋缺口見 Suggestion） | 見下方變異表 |
| 非 `u8_` 既有測試的調整 | 只有 `test_04`（讀取次數 1→2＋「尚無標記」斷言），符合 R26 通則 | tests/test_agent_expiry_flatten.py:405-415 |
| 超出範圍 | 無 | fix4 commit 只動 plan 列出的 4 個產品檔＋5 個測試檔 |

## Critical（必修）

未發現。

## Warning（該修）

未發現。

## Suggestion（可選）

### S1 — tests/test_expiry_flat_confirmer.py:83-84 ＋ tests/test_copy_killswitch.py:1673 ＋ src/spark/copytrade/killswitch.py:277：安靜期 300 秒沒有被任何測試釘住
- 問題：`test_constants_are_the_plan_values` 只斷言 `(READS, GAP) == (3, 30)`；(an) 的邊界測試用 `EXPIRY_FLAT_GRACE_S`／`EXPIRY_FLAT_GRACE_S + 1` 參數化、world 的 `past_grace()` 用 `GRACE + 60`，常數一改測試就跟著改。plan (an) 寫的是字面「300 → True、301 → False」。
- 觸發情境：有人把常數調大（例如為了配合較長的 `COPY_INTERVAL_S`）→ 無殘留旗標但沒清空的到期鎖（撤單失敗、IOC 部分成交）每 15 分鐘的兩則訊息被延後更久，CI 仍綠。後果有上限：`trip` 總結、單張撤單失敗的 critical、到期當下的 `agent_unauthorized`（無人管理版、不設上限）都不受安靜期影響，也不會造成永久靜音，所以只列 Suggestion。
- 重現：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r5/mut_r5.py Q7_grace_off_by_10x_const` → `SURVIVED`（GRACE=3000）。另以 3500 實測相關六檔 `501 passed`；要到 86400 才有 3 條轉紅（`test_u8_t_wiring…[drawdown]`、`test_u8_an_default_clock_is_the_wall_clock`、`test_copy_loop::test_u8_aa…`，因為它們用了 1 小時前的鎖）。

### S2 — scripts/run_copytrade.py:481-483、495-496 ＋ tests/test_expiry_flat_confirmer.py:140-161：「每次計入的讀取相隔 ≥30 秒」只測了第 1→2 次
- 問題：變異 C6（最小間隔只從**第一次**計入的讀取起算，第 2→3 次不受限）讓全部相關測試通過。現有測試都以剛好 30 秒的等距推進，或只測第一次讀取之後的 29／30 秒。
- 觸發情境：這個回歸只在 `COPY_INTERVAL_S` < 30 時才改變行為（第 2、3 次讀取可擠在幾秒內），等於把 R28 的「跨輪次」容忍度從 ≥60 秒降到 ≥30 秒；預設 60 秒時不影響。
- 重現：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r5/p4_c6_fuzz_detail.py` → `VIOLATION I2 seed=0 step=7: … ref_reads=[1194.9991, 1225.9991, 1230.9991]`（第 2、3 次相隔 5 秒就寫標記），測試面見 `mut_r5.py C6_gap_from_first_read` → `SURVIVED`。

## 觀察（說不出「部位還在卻永久靜音」的觸發情境，或屬 plan 已登記的限制；不列 finding）

- O1（等價變異）：Q3（`residual_exposure is not False` → `is True`，讓 None 也算安靜）存活，但屬實質等價：residual 為 None 只發生在 `_read_arm_payload` 失敗；在 (ii) 走到這裡時 `_complete_expiry_lock_tripped_at` 已讀到非空字串，唯一的失敗方式是 `fromisoformat` 失敗，而同一個字串在 killswitch.py:407 也會失敗 → except → False。只有「兩次讀檔之間鎖檔被換成壞內容」的 TOCTOU 能分出差別，鎖檔只有引擎自己寫。附帶：`test_u8_an_residual_none_is_never_quiet`（tests/test_copy_killswitch.py:1690）因此實際上隔離不出 residual=None 這個條件。
- O2（plan §7 O2 同類）：牆鐘往回跳 X 秒（X 小於當時年齡）會讓安靜期的實際長度多 X 秒；每一段連續安靜期以牆鐘計仍 ≤300 秒。NTP 以 slew 調整，風險低。
- O3（只影響非預設設定、方向偏大聲）：三次讀取的時間跨度＝`max(30, interval)×2`。預設 60 秒時 ≈120 秒，與 §7「約兩分鐘」一致；若 `COPY_INTERVAL_S` ≤30 只有 ≥60 秒。另外 interval >300 秒（或首讀失敗且 interval >150 秒）時，正常平倉也會先發一輪兩則訊息。全 repo 沒有設定 `COPY_INTERVAL_S`，正式機用預設 60。
- O4（工程原則 #6）：確認器的進度（streak、上一次讀到非清空）只在記憶體、不進心跳；`flat is not True` 這條路徑沒有任何 log（例外有 warning、寫標記有 warning＋標記檔帶 `confirmed_at`）。長期確認不成（例如客戶自己的現貨掛單，R28 已接受）時，對外的證據只有持續的大聲告警，查不到「為什麼一直沒確認」。不影響安全方向。
- O5：`mark_expiry_lock_flat` 寫入時用的是「當下鎖檔」的 `tripped_at`，不是確認器追蹤的那一個。要觸發需要另一個寫者在約 1 秒的讀取期間換上一把新的 `agent_expiry` complete 鎖；只有引擎進程會以這個 reason 呼叫 `trip`（publicapi 只讀 reason），單執行緒，故無觸發情境。
- O6（§7 已登記的極限，確認不比 plan 寫的更嚴重）：`p2_e2e_race_lag.py lag_long`（部位讀取的節點落後 600 秒）會在第 4 輪寫標記並永久靜音；`lag_short`（落後 90 秒）只騙到 2 次就被第 4 輪推翻。預設輪距下需要連續落後 >約 120 秒，與 §7 文字一致。

## 重現腳本（本輪新寫，全離線）

| 指令（cwd＝/Users/jim/projects/spark） | 結果 |
|---|---|
| `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r5/p1_confirmer_fuzz.py 3000 60`（隨機序列：讀取結果、例外、怪值、換鎖、別種鎖、未完成、刪鎖、壞鎖、刪標記、0–120 秒時間推進；參考判準 I1–I4） | `violations=0 marks_written(path coverage)=5633` |
| `… probes-t11r5/p2_e2e_race_lag.py race_between`（第四輪 C1：掛單在兩次讀取之間成交，真 adapter＋真確認器） | 8 輪全 `False`、`標記檔存在: False`、+301s `expiry_lock_quiet: False`、`auto_rearm: ['rearm_blocked:agent_expiry']`、`run_cycle: ['rearm_blocked:agent_expiry', 'tripped']`；讀取順序 `['frontendOpenOrders', 'clearinghouseState']` |
| `… p2_e2e_race_lag.py race_before`／`lag_short`／`lag_long`／`clean` | 不寫／不寫／**寫（§7 已接受）**／第 3 輪寫 |
| `… probes-t11r5/p3_malformed_rounds.py malformed_state`（及 `empty_state`、`malformed_orders`、`ok_position`）＝第三輪 C1 等價版 | 四模式皆 `標記檔存在=False`、`run_cycle: ['rearm_blocked:agent_expiry', 'tripped']`、6 天 6 則且不含「已向交易所確認」 |

## 前四輪 Critical／Warning 逐條確認

| 條目 | 狀態 | 依據（本輪親跑） |
|---|---|---|
| R1 C1（`phase` 未完成的鎖被靜音） | 已修 | 變異 R1_ignore_phase 被 `test_copy_loop::test_u8_q_unfinished_expiry_lock_still_sends_the_tripped_critical[*]`、`test_copy_killswitch::test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced[*]`、`test_expiry_flat_confirmer::test_never_reads_the_exchange_unless_pending[unfinished|no_phase]` 等 16 條抓到 |
| R1 W1（別種鎖被一起靜音沒有守門） | 已修 | Q5（安靜期不看 reason／phase）被 `test_u8_s_other_locks_still_send_the_tripped_critical[×7]`、`test_u8_an_other_reason_is_never_quiet[×5]`、`test_u8_an_unfinished_lock_is_never_quiet[×3]` 等 21 條抓到 |
| R1 W2（`agent_watch` 接線換成較寬的函式） | 已修 | W3（接線改用 `expiry_lock_quiet`）被 `test_u8_ao_unfinished_confirmation_window_unauthorized_is_unmanaged_text_and_uncapped` 抓到 |
| R1 W3（`auto_rearm` 對空字串 reason 也靜音） | 已修 | Q5 被 `test_u8_an_other_reason_is_never_quiet[]`、`test_u8_s_other_locks_still_send_the_tripped_critical[-complete]` 抓到 |
| R2 C1（撤單失敗／部分成交／快照後成交被當成乾淨完成） | 已修 | R2_lock_ignores_mark 被 50 條抓到（含 `test_u8_w…[cancel_false|cancel_raise]`、`test_u8_x…`、`test_u8_y…`）；Q1（安靜期沒上界）同樣被這三條抓到 |
| R3 C1（格式不對的 2xx 被當成無部位） | 已修 | `p3_malformed_rounds.py` 四模式；R3_lenient_positions 被 `test_u8_af_malformed_user_state_raises[no_assetPositions_key|assetPositions_dict|assetPositions_none]` 抓到 |
| R3 W1（空單、只剩一張單、觸發單、只看第一個部位） | 已修 | R3W1_short_as_flat 被 `test_u8_ag_any_nonzero_position_is_not_flat[short|second_short]` 抓到；world 新增空單殘留情境 `test_u8_am_residual_short_position_never_marks_and_stays_loud` |
| R4 C1（先部位後掛單，兩次讀取之間成交） | 已修 | `p2_e2e_race_lag.py race_between`；A1（改回先部位）被 `test_u8_ak_reads_open_orders_before_user_state`、`test_u8_ak_order_fills_between_the_two_reads_is_not_flat`、`test_u8_am_round4_c1…` 抓到 |

## 變異測試（腳本 `probes-t11r5/mut_r5.py`，輸出 `probes-t11r5/mut_r5.out`）

指令：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r5/mut_r5.py <id|all> [--fuzz] [--all]`；每個變異跑六個相關測試檔（501 筆），`--fuzz` 另跑 p1 fuzz 1500 種子。

| id | 變異 | 結果（代表性的轉紅測試） | fuzz |
|---|---|---|---|
| C1 | 門檻 3→2 | 抓到 21 條（`test_one_and_two_flat_reads_do_not_mark_third_does`…） | 抓到 |
| C2 | 非 True 不歸零 | 抓到（`test_flat_flat_notflat_flat_flat_does_not_mark_one_more_does`、`test_any_non_true_result_resets_the_streak[false|none|truthy_*]`） | 抓到 |
| C3 | 例外不歸零 | 抓到（`test_any_non_true_result_resets_the_streak[valueerror|connreset]`） | 抓到 |
| C4 | 換鎖不歸零 | 抓到（`test_tripped_at_change_resets_the_streak`） | 抓到 |
| C5 | 拿掉最小間隔 | 抓到（`test_second_call_inside_min_gap…`、`test_three_calls_squeezed…`、`test_04…`） | 抓到 |
| C6 | 最小間隔只從第一次計入起算 | **存活** → S2 | 抓到 |
| C7 | 不 pending 時不歸零 | 抓到（`test_not_pending_makes_zero_reads_and_zeroes_the_streak`、`test_after_the_mark_is_written…`） | 抓到 |
| C8 | `is not True` → `not flat` | 抓到（`test_any_non_true_result_resets_the_streak[truthy_str|truthy_int]`、`test_u8_aj…[truthy_non_bool]`） | 抓到 |
| C9 | 寫檔失敗時歸零（規則 e） | 抓到（`test_mark_write_failure_keeps_streak…`、`test_u8_ab…`） | —（偏大聲，不在 fuzz 不變式內） |
| C10 | 一次呼叫讀兩次 | 抓到 25 條（`test_at_most_one_read_per_call` 等） | 抓到 |
| W1 | 每輪新建確認器 | 抓到 12 條（`test_u8_v…`、`test_u8_am_clean…`、`test_u8_p…`、`test_04…`） | — |
| W2 | 確認移到 `run_cycle` 之後 | 抓到（`test_u8_z…[positions_read_error|orders_read_error]`） | — |
| W3 | `agent_watch` 接線改用 `expiry_lock_quiet` | 抓到（`test_u8_ao…`） | — |
| L1 | `loop.py` 改回只看 `agent_expiry_lock` | 抓到（`test_u8_am_clean…`、`test_u8_v…`、`test_u8_p…`、`test_u8_ad…`） | — |
| K1 | `auto_rearm` 改回只看 `agent_expiry_lock` | 抓到（`test_u8_an_auto_rearm_is_silent_inside_grace_and_warns_after` 等 5 條） | — |
| K2 | `auto_rearm` 不傳 `now_s` | 抓到（`test_u8_an_auto_rearm…`） | — |
| Q1 | 安靜期沒上界 | 抓到 27 條（`test_u8_w…`、`test_u8_x…`、`test_u8_y…`、`test_u8_am_round4_c1…`） | — |
| Q2 | 接受負年齡 | 抓到（`test_u8_an_quiet_window_bounds[future_1s|future_1h]`） | — |
| Q3 | residual None 也算安靜 | **存活（等價，見 O1）** | — |
| Q4 | 拿掉 residual 檢查 | 抓到（`test_u8_an_residual_true_is_never_quiet_without_mark[*]`、`test_copy_loop::test_u8_r…`） | — |
| Q5 | 安靜期不看 reason／phase | 抓到 21 條（見上表 R1 W1） | — |
| Q6 | 內部例外回 True | 抓到（`test_u8_an_internal_exception_is_loud`） | — |
| Q7 | GRACE 300→3000 | **存活** → S1 | — |
| Q8 | 接受無時區 `tripped_at` | 抓到（`test_u8_an_naive_tripped_at_is_not_quiet`） | — |
| A1 | 讀取順序改回先部位 | 抓到（`test_u8_ak_reads_open_orders_before_user_state`、`test_u8_ak_order_fills_between…`、`test_u8_am_round4_c1…`） | — |
| A2 | 掛單非空就直接回 False（不驗帳戶狀態） | 抓到（`test_u8_ak_nonempty_orders_with_malformed_state_raises[×4]`） | — |
| A3 | pending 判定不看標記 | 抓到（`test_u8_an_pending_tripped_at…`、`test_after_the_mark_is_written…`、`test_u8_ad…`） | — |
| R1_ignore_phase／R2_lock_ignores_mark／R3_lenient_positions／R3W1_short_as_flat／R3S1_no_log | 前輪 finding 回歸 | 全部抓到（見上表；R3S1 被 `test_u8_ai…` 抓到） | — |

合計 32 個變異：29 個被測試抓到、1 個等價（Q3）、2 個存活（C6、Q7，皆列 Suggestion）。另以 GRACE=3500 與 86400 補測 S1 的邊界。

## 其他確認過沒問題的面向

- 標記只有一個寫入點（`ExpiryFlatConfirmer._run` → `mark_expiry_lock_flat`，run_copytrade.py:498）；fuzz 3000 種子、5633 次寫標記，每次都對應同一把鎖連續 3 次 `is True`、相鄰 ≥30 秒；每次呼叫最多讀 1 次；不 pending 零讀取；從不 raise。
- 先掛單後部位：在「單一節點、讀取單調」的前提下，掛單讀取看得到單 → False；看不到 → 成交已發生 → 後讀的部位看得到；引擎不下 TWAP（repo 無 `twap`），也沒有其他會在掛單簿之外變出部位的路徑。
- 同源同範圍（原則 #1）：安靜期的 `now` 與 `tripped_at` 同為本進程牆鐘；標記以同一個鎖檔的 `tripped_at` 綁定；確認的掛單範圍（`frontendOpenOrders` 不帶 dex）與 `trip` 撤單用的 `get_open_orders` 同一端點；部位範圍與收尾快照的 `get_positions` 同一端點。
- 關鍵動作不靜默（原則 #3）：讀取失敗／格式不對／寫檔失敗都回到改動前的大聲路徑；安靜期最多延後兩則重複訊息 300 秒，`trip` 總結與單張撤單失敗的 critical 照常即時發。
- 紅線：`trip()` 順序未動；無新增交易所寫入；`ExchangeAdapter` 無 withdraw／transfer（`tests/test_base_types.py:26-29`）；測試全離線；未讀任何 `.env*`；未碰 hl-copytrader。

## 結論

**PASS**（0 Critical／0 Warning／2 Suggestion）。前四輪的 Critical／Warning 全部確認已修。R28 的三項都照 plan 做到，沒有超出範圍。兩條 Suggestion 都是測試覆蓋缺口（安靜期常數沒被釘住、最小間隔只測了第一段），目前的產品行為是正確的。
