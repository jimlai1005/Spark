# Task 11 第三輪審核（fix/agent-expiry-lock-alerts，重點 5356af9..ff56eb0）

審查範圍：`git diff dde647d..ff56eb0 -- src scripts tests`（main == dde647d），重點 `git diff 5356af9..ff56eb0`。
對照 plan：`docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md` Task 11／11-fix1／11-fix2、§2 U8、裁決 R22–R26。
本輪親跑：`uv run pytest -q` → **4303 passed, 43 deselected**（6:01）；`uv run ruff check src tests scripts` → All checks passed。
重現腳本全部在 `/private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/`（全離線：HTTP session 為替身、socket.connect 被禁）。

## 範圍對照

| plan 項目 | 結果 |
|---|---|
| R25-1 `EXPIRY_FLAT_MARK_RELPATH`、`expiry_flat_check_pending`、`mark_expiry_lock_flat`（tmp＋os.replace、絕不 raise、不改鎖檔） | 完成（killswitch.py:266-340） |
| R25-1 `agent_expiry_lock` 加「標記 tripped_at 相符」條件、`halt_status` 形狀不變 | 完成（killswitch.py:343-362；halt_status 零改動） |
| R25-1 `rearm_after_agent_renewal`／`trip`／`auto_rearm`／`manual_rearm` 本輪不改 | 完成（5356af9..ff56eb0 對 killswitch.py 只有 2 個 hunk：import os、L263 起新增段） |
| R25-2 `confirm_expiry_lock_flat`：非 pending 零讀取、讀取同收尾兩個呼叫、例外不寫標記、皆空才寫 | 完成（run_copytrade.py:428-453）——但見 C1：「讀取失敗」有一條路徑不拋例外而回空清單 |
| R25-2 呼叫點：開頭 `handle_agent_expiry` 之後、同一 `if agent_watch` 區塊；`finally` 不呼叫 | 完成（run_copytrade.py:928） |
| R25-3 agent_watch 拿掉殘留特例、新文字 | 完成（agent_watch.py:408、419-422；無鎖文字逐字不變） |
| R25-4 loop.py 零改動 | 完成（`git diff 5356af9..ff56eb0 -- src/spark/copytrade/loop.py` 空） |
| 驗收 5：orders／positions／sizing／scale_latch／src/spark/exchange 相對 main 零改動 | 完成（`git diff --stat main -- …` 空） |
| 測試 (v)–(ae)、R26 調整 | 完成（test_agent_expiry_flatten.py:960-1165、test_copy_killswitch.py、test_copy_loop.py、test_agent_watch.py） |
| 超出範圍 | 未發現（無新增交易所寫入；新增的兩個交易所呼叫都是讀取） |

## Critical（必修）

### C1 — scripts/run_copytrade.py:444＋src/spark/exchange/hyperliquid.py:196＋SDK `hyperliquid/api.py:25-28`：一次「格式不對的 2xx 回應」會被當成「已確認無部位」，之後永久靜音

- **問題**：R25 說「讀不到 ≠ 沒部位」，但有一條讀取失敗路徑不會拋例外：SDK `API.post` 在 HTTP 狀態 <400、body 不是 JSON（HTML 維護頁、空 body、204）時**不 raise**，回 `{"error": "Could not parse JSON: …"}`；
  `HyperliquidAdapter.get_positions` 用 `state.get("assetPositions", [])` → **回 `[]`**。`confirm_expiry_lock_flat` 把它當成「無部位」，只要同一輪 `frontendOpenOrders` 正常回 `[]` 就寫標記。
  JSON `{}` 對兩個讀取都回 `[]`（兩邊都假空）。
- **觸發情境**：到期前自動平倉留下殘留（例如 ETH 平倉失敗，鎖檔 `failures=["ETH"]`）→ 等待確認的狀態下每輪都會重讀（每天約 1,440 次）→ 其中**任一輪** clearinghouseState 回了 2xx 非 JSON／空 body，而掛單讀取正常 →
  標記寫入、這個結果之後不會再改（確認後不再讀）→ loop 的 `tripped` critical、auto_rearm 的 warn 全部靜音；`agent_unauthorized` 改發三則「**已確認帳戶無部位、無掛單**…不需人工處理」後永久沉默；ETH 部位還在、授權已失效、無人管理。
  注意 `agent_expiry_lock` 回的 dict 還帶著 `residual_exposure: True`——鎖檔自己記著有東西沒平乾淨，卻被一次假空讀取蓋過。
- **證據（實跑）**：
  - `cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/p1_malformed_200.py malformed`
    → `adapter.get_positions 回傳: []`｜`標記檔存在: True`｜`agent_expiry_lock: {'reason': 'agent_expiry', 'residual_exposure': True}`｜`run_cycle notifications: []`｜`auto_rearm notifications: []`｜`agent_unauthorized 則數（6 天）: 3`｜`第 1 則含『已確認帳戶無部位、無掛單』: True`
  - 同指令 `empty_body` → 同上；`ok`（正常 JSON、ETH 還在）→ 標記不寫、`['rearm_blocked:agent_expiry', 'tripped']`、6 天 6 則（對照組）。
  - 各種回應形狀：`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/p2_read_shapes.py`
    → 200 HTML／200 空／204 空／200 `{"error":"x"}`：`get_positions=[]`、`get_open_orders=RAISE`；200 `{}`：**兩者皆 `[]`**；429／502：兩者皆 raise。
- **為什麼測試抓不到**：測試 world 把整個 `HyperliquidAdapter` 換成 `FakeAdapter` 子類（tests/test_agent_expiry_flatten.py:165-173），`get_positions` 的真實解析（含 `.get(..., [])` 預設值）在確認路徑上從未被執行；(z) 只模擬了「拋例外」這一種讀取失敗。
- **嚴重度說明**：觸發需要「先有殘留」＋「上游回一次格式不對的 2xx」，比第二輪 C1 少見；HL 實際多常回這種回應我無法離線驗證（SDK 寫了這個回退分支，代表上游可能這樣回——**推測**）。
  定為 Critical 的理由：(1) 正是 R25 明文要擋的「讀不到 ≠ 沒部位」、也是工程原則 #1 事故 #4「讀不到錢 ≠ 錢虧光」的同一型；(2) 一次讀錯就永久生效，等待確認的期間越長，觸發機會越多；(3) 靜音之外還會送出明確錯誤的「已確認無部位」。
  這是「把讀取失敗當成空」第三次出現（前兩輪是把鎖檔當成帳戶現況），改法交給實作階段（例如確認路徑對原始回應做形狀驗證、或不用帶預設值的解析）。

## Warning（該修）

### W1 — tests/test_agent_expiry_flatten.py:960-1140（(v)–(ad)）：確認述詞 `run_copytrade.py:449` 只用「一個多單＋兩張一般限價單」測過，四個合理的回歸都測不出來

- **問題**：world 的部位永遠是多單（`_long_eth`、SOL 也是多），掛單永遠是兩張非觸發單、撤單失敗時兩張一起留。以下變異四個測試檔 365 筆全綠：
  `p.szi != 0` → `p.szi > 0`（空單殘留當成清空）；`len(orders) > 0` → `> 1`（只剩一張掛單當成清空）；觸發單（止盈／止損）不算掛單；只看第一個部位。
- **觸發情境**：日後有人改這一行（例如「只算非觸發單」「改成看多頭曝險」），follower 跟著 leader 做空時留下的空單殘留、或多張掛單裡只有一張撤單失敗，會被寫成已清空而靜音，測試不會轉紅。
- **證據**：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/mut_r3.py r3_short r3_one_order r3_trigger r3_first_pos` → 四個都 `0 failed; 365 passed`（腳本會把原內容寫回；跑完 `git diff --stat` 為空）。

## Suggestion（可選）

### S1 — scripts/run_copytrade.py:451／killswitch.py:309-340：寫入「已確認清空」標記時，log、alerts.log、心跳都沒留下任何紀錄
這個標記一寫，所有大聲路徑就關掉了，但寫入時沒有 info log、沒有 alerts.log 行，心跳也看不出「等待確認／已確認」。C1 這類誤寫發生時，事後只能從標記檔的 `confirmed_at` 反推。
建議（工程原則 #6）：寫入成功時留一行可查的紀錄（時間、讀到的部位數／掛單數），讓「從這一刻起靜音」這個狀態轉換可以從外部看到。

## 觀察（說不出可達的「部位還在卻靜音」觸發情境，不列 finding）

- O1（大聲版也累加計數，任務指定檢查）：鎖檔 complete、有殘留 → 大聲 4 天、計數到 4 → 客戶自己平掉 → 確認清空 → 之後 0 則。
  帳戶確實已清空，所以**不構成**「部位無人管理卻沉默」；代價是營運者最後收到的一則仍是「既有部位無人管理」，不會有「已清空」的收尾訊息。
  重現：`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/p4_count_before_confirm.py` → `確認前（4 天）則數: 4｜皆為大聲版: True`、`確認後（3 天）則數: 0｜狀態檔計數: 4`。
  計數也不會從前一段「無鎖的大聲期」帶過來：要拿到 agent_expiry 鎖必須先 authorized／unknown＋到期時刻在視窗內，而 unauthorized 之後的 view 沒有到期時刻，authorized 會先歸零。
- O2（同一輪內的順序）：`agent_watch.tick()`（含 `_on_unauthorized`）在 `confirm_expiry_lock_flat` 之前跑。收尾那一輪確認失敗（讀取延遲、暫時錯誤）且下一輪已過到期時刻時，到期後第一則是大聲版，之後才變成「第 2／3 則」。方向是偏大聲，不影響安全。
  （把確認搬到 `handle_agent_expiry` 之前的變異 `r3_before_trip_move` 被 test_u8_p／v／ad 抓到，證明現在的位置有被測試守住。）
- O3（讀到的資料落後於剛送出的平倉）：確認緊接在平倉之後讀。讀到的資料若是平倉前的舊狀態，看到的是「還有部位」→ 不寫標記 → 下一輪再讀；這一輪的 `run_cycle` 會多發一次舊的「re-arm＝人工刪除該檔」critical 與 rearm_blocked warn（有去重）。方向偏大聲。
  反方向（讀到的資料落後於**開倉**、所以看起來是空的）需要讀取落後超過一個 cycle 間隔：開頭收尾的那一輪距離上次 run_cycle 開倉已有一個間隔；`finally` 收尾的那一輪不確認、下一輪才確認。實務上不可達。
- O4（範圍，R25 已列為已知限制）：`frontendOpenOrders`／`clearinghouseState` 不帶 dex 參數＝只看預設 dex（現貨掛單有包含在內）。引擎本身不鏡射現貨與非預設 dex 的部位（positions.py:199、327），所以引擎留下的東西都看得到；但文字「已確認帳戶無部位」對客戶自己持有的 HIP-3／現貨部位是說過頭了。
- O5（變異 `r3_no_halt_status` 存活）：`agent_expiry_lock` 拿掉 `halt_status` 的 reason 判定後，若鎖檔 `tripped_at` 是非 ISO 的非空字串，有相符標記時會靜音（原碼回 None）。`trip` 永遠寫 ISO，實務上不可達。

## 第二輪各條確認

| 第二輪 | 結果 | 證據 |
|---|---|---|
| C1（撤單失敗／部分成交／快照後成交） | 已修 | `uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r2/p1_cancel_fail.py <cancel_false|cancel_raise|partial_fill>` 三種模式：`agent_expiry_lock: None`、run_cycle 發 `rearm_blocked:agent_expiry`＋`tripped`、auto_rearm（10 天後）發 warn、`agent_unauthorized` 6 天 6 則、第 1 則不含「不需人工處理」。builder 版 `/private/tmp/claude-501/s/080011051729/scratchpad/fix2-work/p1_with_confirm.py <同三種>` 確認之後 `標記檔存在: False`。「快照後成交」由 test_u8_y 以真實流程驗（假交易所真的長出 SOL 部位）。 |
| S1（殘留不設上限只驗到第 5 則） | 因 R25 失效 | 殘留特例已移除；改由 `test_u8_ae_residual_flag_true_with_large_preset_count_stays_silent`（計數預置 50）守住「有 lock 一律套上限」。 |
| O1（兩次讀鎖檔之間檔案改動） | 已改善 | 第二次讀現在會重驗 reason。`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/p3_double_read_race.py` → 刪鎖／改成 leader_revoked complete／寫壞／改成 in_progress／換成新的 agent_expiry complete／刪標記／標記寫壞 全部 `None`，無例外；只有沒動檔時回同一把鎖。 |
| O2（agent_watch 為 None 時靜音） | 仍在、不可達 | 標記只在 live＋agent_watch 存在時才寫；agent_watch 為 None 時不會產生新標記，鎖若沒有標記就是大聲。 |

## 其他確認過沒問題的面向

- `ex` 在 dry／shadow 下讀的是虛擬簿（executor.py:359-363），但這兩種模式的 `make_agent_watch` 回 None（run_copytrade.py:338），`confirm_expiry_lock_flat` 根本不會被呼叫；live 下 `ex.get_open_orders()` 走 `adapter.get_open_orders(my_address)`，與收尾的 `trip` 同一條呼叫，`frontendOpenOrders` 含觸發單（hyperliquid.py:156-191 `isTrigger`）。
- 429／5xx／連線錯誤都會 raise → 不寫標記（p2_read_shapes.py 輸出）。
- 標記檔：`tripped_at` 是 `datetime.now(timezone.utc).isoformat()`（微秒），解鎖後同一秒再上鎖也不會相同；`trip` 只在 `not is_tripped` 時由 `handle_agent_expiry` 觸發，同一把鎖不會被同 reason 重寫；寫入失敗（目錄佔住、tmp 寫入 OSError、os.replace OSError）都回 False、不留 tmp、維持大聲（tests (ab)、變異 r3_nonatomic 被抓）。
- `expiry_flat_check_pending` 對壞鎖檔／壞標記（`{not json`、`[1, 2]`、`null`、`123`、`{}`、`{"tripped_at": 5}`、空字串）的回傳都偏大聲（test_u8_aa_corrupt…、test_u8_ac_pending_false…）。
- `cycle()`：確認函式外層 `except Exception`、內層讀取例外各自吞掉，不會中斷 cycle、不會吃掉後面的 `watch.refresh()`／`run_cycle`／`finally`；沒鎖、別種鎖、未完成的鎖都是零交易所讀取（test_u8_ac 以呼叫計數器斷言，`_Boom` 直接呼叫版亦同）。
- 其他觸發原因：loop 的 tripped critical 文字、auto_rearm 的 warn 文字、manual_rearm 非 agent_expiry 的文字、trip 總結非 agent_expiry 的結尾逐字未變；agent_watch 無鎖文字逐字未變（`git diff dde647d..ff56eb0` 逐行讀過）。`trip` 本體只有 747262a 的總結字串那一處（plan 允許）；`halt_status`、`rearm_after_agent_renewal` 零改動。
- 新增的交易所呼叫只有 `get_positions`、`get_open_orders` 兩個讀取；全範圍 diff 沒有新增任何 place／cancel／close／modify／update_leverage。

## 變異測試紀錄（本輪新做，主線程 12 個以外；腳本 `/private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/mut_r3.py`，輸出 `…/mut_r3.out`）

指令：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r3/mut_r3.py <id>`（每個都 try/finally 寫回原內容；全部跑完 `git status --short` 只剩原本 4 個未追蹤檔、`git diff --stat` 空，另以 `cmp` 對照事前備份確認 4 個產品檔逐位元組相同）。

| id | 變異 | 結果 |
|---|---|---|
| r3_short | 確認述詞只把 szi>0 當部位（忽略空單） | **存活**（W1） |
| r3_one_order | 只剩一張掛單當清空（`> 1`） | **存活**（W1） |
| r3_trigger | 觸發單不算掛單 | **存活**（W1） |
| r3_first_pos | 只看第一個部位 | **存活**（W1） |
| r3_before_trip_move | 確認搬到 `handle_agent_expiry` 之前 | 抓到：test_u8_p、test_u8_v、test_u8_ad |
| r3_mark_no_pending | `mark_expiry_lock_flat` 不重查 pending | 抓到：test_u8_aa_mark_expiry_lock_flat_writes_mark_bound_to_tripped_at_then_silences |
| r3_nonatomic | 標記非原子寫入 | 抓到：test_u8_ab_wiring_mark_write_failure_keeps_loud_then_next_round_marks |
| r3_count_only_lock | 只有有鎖時才累加計數 | 抓到：test_u8_k_no_lock_keeps_unlimited_daily_realert_with_original_text |
| r3_pos_exc_empty | 部位讀取例外改成空清單 | 抓到：test_u8_z…[positions_read_error] |
| r3_no_halt_status | `agent_expiry_lock` 不看 halt_status | 存活（O5，實務不可達） |
| r3_empty_tripped_at | 接受空字串 tripped_at | 存活，等價（halt_status 對空字串解析失敗 → 仍回 None） |
| r3_pending_exc_true | pending 判定例外時回 True | 存活，等價（內部 helper 不會拋；即使拋，mark 端再判一次仍不寫） |
| r3_cap_after_interval | 上限判定移到 86,400 秒間隔之後 | 存活，等價（預期） |
| （第一次的 r3_before_trip） | 字串比對沒把原呼叫移掉＝多呼叫一次 | 等價，作廢，以 r3_before_trip_move 取代 |

## 結論

需修正後複審：**1 Critical／1 Warning／1 Suggestion**。第二輪 C1 已確實修好（三種重現都翻轉、「快照後成交」由真實流程測試守住），R25 的檔案層設計（標記以 tripped_at 綁定、原子寫入、壞檔偏大聲、讀檔中途改動）沒有發現洞；
剩下的洞在「交易所讀取」這一側：格式不對的 2xx 回應會被解析成空部位清單，讓一次讀錯就把殘留暴險永久靜音。
