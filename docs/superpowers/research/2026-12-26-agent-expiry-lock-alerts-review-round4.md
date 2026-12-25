# Task 11 第四輪審核（fix/agent-expiry-lock-alerts，重點 ff56eb0..10fa085＝Task 11-fix3／R27）

審查範圍：`git diff dde647d..10fa085 -- src scripts tests`（main == dde647d），重點 `git diff ff56eb0..10fa085`。
對照 plan：`docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md` Task 11-fix3、裁決 R27（並回查 R22–R26）。
本輪親跑：`uv run pytest -q` → **4373 passed, 43 deselected**（6:18，輸出 `probes-t11r4/full_suite.out`）；
`uv run ruff check src tests scripts` → All checks passed。
重現腳本全在 `/private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r4/`（全離線：socket.connect 被禁、HTTP session 為替身）。
變異全部以 try/finally 寫回原內容並以 sha256 逐檔比對；跑完 `git status --short` 只剩原本 4 個未追蹤 docs 項目、`git diff --stat` 空。

## 範圍對照

| plan 項目（R27／Task 11-fix3） | 結果 |
|---|---|
| 1 `HyperliquidAdapter.account_is_flat` 唯讀、嚴格解析、錯誤訊息不含回應全文 | 完成（hyperliquid.py:217-260）——但見 C1：兩次讀取的**先後順序**讓「讀取之間成交」被判成清空 |
| 1 既有 `get_positions`／`get_open_orders` 零改動 | 完成（`git diff dde647d..10fa085 -- src/spark/exchange/hyperliquid.py` 0 行刪除，只有新增方法） |
| 2 `base.py`／`fakes.py` 各補一個方法 | 完成（base.py:231-238 非 abstract、預設 raise；fakes.py:181-183）；`tests/test_base_types.py` 不列舉方法集合，不需改 |
| 3 `confirm_expiry_lock_flat` 只呼叫 `account_is_flat`；例外／False 不寫；True 才寫；pending 閘門與呼叫點不變 | 完成（run_copytrade.py:440-452、呼叫點 927） |
| 4 寫入成功 `logger.warning` 一行（含 tripped_at）、不寫 alerts.log | 完成（killswitch.py:337-341） |
| 5 告警括號文字改「已向交易所確認無永續部位、無掛單」 | 完成（agent_watch.py:420） |
| 6 loop.py／trip 本體／rearm_after_agent_renewal／halt_status／四個交易檔零改動 | 完成（`git diff ff56eb0..10fa085 -- loop.py` 空；四檔相對 main 空；trip 在全範圍只有 747262a 的總結字串那一處） |
| 測試 (af)(ag)(ah)(ai)(aj)、R26 式調整（test_04、u8_v、u8_ac、u8_ad 計數對象） | 完成（tests/test_hyperliquid_account_is_flat.py 全檔；test_agent_expiry_flatten.py:1199-1348；test_copy_killswitch.py:1621-1652） |
| 驗收 3：第三輪三種重現翻轉 | 已親跑翻轉（見下表「第三輪 C1」） |
| 超出範圍 | 未發現；全範圍 diff 無新增任何交易所寫入（place／cancel／close／modify／update_leverage 零命中） |

## Critical（必修）

### C1 — src/spark/exchange/hyperliquid.py:230 ＋ :254（`account_is_flat` 先讀 `clearinghouseState`、後讀 `frontendOpenOrders`）× scripts/run_copytrade.py:444-450：最後一張殘留掛單若在兩次讀取之間成交，帳戶會被判成「已清空」，之後永久靜音

- **問題**：兩個讀取不是同一份快照。順序是「先部位、後掛單」，所以「讀完部位之後、讀掛單之前」成交的掛單：
  部位讀取看不到它產生的新部位（還沒成交），掛單讀取也看不到它（已經成交、離開掛單簿）→ 兩邊都空 → 回 `True` →
  `mark_expiry_lock_flat` 寫標記 → R25 的設計是確認之後不再讀 → 結果與第三輪 C1 一樣：`tripped` critical 與 `rearm_blocked` warn 全部靜音、
  `agent_unauthorized` 發三則「**已向交易所確認無永續部位、無掛單**…不需人工處理」之後沉默，而這筆部位是引擎自己掛的單成交出來的
  （R25 接受「確認之後才出現的部位是客戶自己開的」這個前提，這裡不成立）。
- **觸發情境**：到期前自動平倉時有**恰好一張**非 reduce-only 的跟單限價單沒撤掉（`trip` 單張撤單 raise 或回 False——killswitch.py:936-946，只發 critical、不寫殘留旗標；
  或取掛單失敗走 `orders_not_cancelled`、而當時只有一張單——killswitch.py:928-935）→ 鎖 complete、等待確認期間每輪都會讀（每 60 秒一次）
  且每輪都正確判成「還有掛單」→ 某一輪，這張單剛好在兩次 HTTP 讀取之間全部成交。
  （有兩張以上殘單時，先成交的那張會留下部位、下一輪讀得到，不會觸發；所以關鍵是「最後一張」。）
- **機率（推測，未量測）**：兩次讀取的間隔約一次 HTTP 往返（推測 50–250 ms），每輪 60 秒 → 每一次「最後一張殘單成交」約 0.1%–0.4% 落在窗內；
  前提（收尾時撤單失敗）本身也少見。整體機率低，但後果正是本次改動定義的 Critical 結局（部位無人管理＋告警沉默＋送出錯誤的「已確認無部位」），
  而且一旦發生就永久生效。與第三輪 C1（也是低機率、同樣定 Critical）同一型：「讀到的不是同一時刻的帳戶」被當成「帳戶是空的」。
- **證據（實跑）**：
  - `cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r4/p1_read_order_race.py race`
    （真的 `HyperliquidAdapter.account_is_flat`＋真的 `confirm_expiry_lock_flat`；假 `_info` 模擬單一一致的交易所狀態，掛單在 `user_state` 回應之後成交）→
    `輪 1 account_is_flat: False | pending: True`｜`輪 2 讀取順序: ['clearinghouseState', 'frontendOpenOrders']`｜`交易所真實狀態：部位 szi = 1.0 | 掛單數 = 0`｜
    `標記檔存在: True`｜`agent_expiry_lock: {... 'reason': 'agent_expiry', 'residual_exposure': False ...}`｜`run_cycle notifications: []`｜
    `auto_rearm notifications: []`｜`agent_unauthorized 則數（6 天）: 3 | 第 1 則含『已向交易所確認無永續部位、無掛單』: True`
  - 對照 `… p1_read_order_race.py reordered`（同一個成交時刻，只把讀取順序對調成先掛單、後部位；probe 內直接讀，不呼叫 confirm）→
    `掛單數: 1 | 部位: ['1.0']`＝至少一邊非空，flat 必為 False。
- **為什麼測試抓不到**：(af)(ag) 的假 `_info` 兩次讀取回固定值，沒有「兩次讀取之間狀態改變」的情境；world 的 `FakeAdapter.account_is_flat`
  是一次讀內部狀態（原子），不會有這個窗。沒有任何測試釘住讀取順序或「同一份快照」的性質（把順序對調，全部測試仍會過——它是修法、不是回歸，所以也沒有變異能證明這件事被守住）。
- **plan 未涵蓋**：R27 第 1 點把兩個讀取依「先 user_state、後 frontend_open_orders」列出，沒有規定順序或一致性；實作照 plan 的列法寫。
  改法需主線程裁決後寫回 plan。供參考的事實：單一節點一致的前提下，「先掛單、後部位」可關掉這個窗（掛單讀取看到單＝False；看不到＝已成交，後面的部位讀取看得到部位）；
  但 HL 的 info API 若由多個進度不同的節點回應（**推測**，無法離線驗證），單純對調順序仍可能被「後讀的那個比較舊」打穿，
  這種情況要靠「跨輪次再確認」之類的條件才擋得住。選哪一種是設計判斷。

## Warning（該修）

未發現。

## Suggestion（可選）

未發現（不湊）。

## 觀察（說不出「部位還在卻靜音」的觸發情境，或屬測試替身；不列 finding）

- O1（範圍偏大聲，docstring 小誤）：`frontendOpenOrders` 不帶 dex 時包含**現貨掛單**（HL 文件：現貨掛單只隨第一個 perp dex 回傳）。
  引擎從不掛現貨單（orders.py:323、positions.py:199/327 過濾現貨與非主 dex），但客戶自己留有現貨掛單時 `account_is_flat` 永遠回 False →
  永遠拿不到確認、每 15 分鐘 `tripped` critical＋每天一則不設上限、文字是「既有部位無人管理」（實際上沒有永續部位）。方向是大聲，符合本次的不對稱要求，
  但 U8 對這類客戶不會生效。hyperliquid.py:228 docstring 說範圍是「預設 dex 的永續帳本與掛單」，實際還含現貨掛單。
  重現：`uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r4/p2_real_sdk_shapes.py` → `customer_spot_order_only account_is_flat=False 標記=False 靜音=False`。
- O2（測試替身忠實度）：變異 F2（`FakeAdapter.account_is_flat` 把空單當清空）存活——world 從不製造空單殘留。真的 adapter 的空單判定由
  `test_u8_ag_any_nonzero_position_is_not_flat[short|second_short]` 守住（變異 A1 被抓），FakeAdapter 只在測試使用，故只列觀察。
- O3（第三輪 O1，主線程已接受）：大聲期也累加計數，確認前大聲 N 天後確認，之後只剩 3−N 則。行為未變。
- O4：第二輪 builder 的 `fix2-work/p1_with_confirm.py` 在 fix3 之後已失去驗證意義（它的 `_Ad` 沒有 `account_is_flat`，AttributeError 被吞掉＝恆大聲），
  所以第二輪 C1 的確認改用本輪 `p2_real_sdk_shapes.py`（真 SDK 路徑）＋測試 (w)(x)(y)。

## 前三輪 Critical／Warning（及 Suggestion）逐條確認

| 輪次／條目 | 狀態 | 依據 |
|---|---|---|
| R1 C1（`phase` 未完成的鎖被靜音） | 已修 | 變異 K3（不看 phase）被 `test_u8_q_unfinished_or_phaseless_expiry_lock_is_not_silenced[×5]`、`test_u8_ac_pending_false…[unfinished|phaseless]`、`test_u8_aj_confirm_function_zero_account_is_flat_calls_when_not_pending` 抓到 |
| R1 W1（別種鎖被一起靜音沒有守門） | 已修 | 變異 L1（loop 對任何鎖都靜音）被 38 條抓到（含 `test_u8_q_wiring…`、`test_u8_w…`、`test_u8_x…`） |
| R1 W2（接線換成較寬的函式） | 已修 | 變異 C5（`expiry_lock=lambda: halt_status(...)`）被 `test_u8_t_wiring_other_lock_does_not_cap_or_rewrite_unauthorized_alert[leader_revoked|drawdown]` 等 19 條抓到 |
| R1 W3（auto_rearm 對營運端緊急停機也靜音） | 已修 | 變異 K7（`or reason == ""`）被 `test_u8_s_other_locks_are_never_silenced[]` 抓到 |
| R1 S1（同 vu 回到 authorized 不歸零） | 已修 | 變異 W3（歸零移進 vu 變更區塊）被 `test_u8_u_authorized_with_same_valid_until_also_resets_count` 抓到 |
| R1 S2（R23 不在 plan） | 已修 | plan:954 有 R23 |
| R2 C1（撤單失敗／部分成交／快照後成交被當成乾淨完成） | 已修 | `p2_real_sdk_shapes.py`：`r2_cancel_failed_order_left`／`r2_partial_fill_long_left`／`r2_snapshot_then_fill_short` 皆 `account_is_flat=False 標記=False 靜音=False`；變異 F1（fake 忽略掛單）被 `test_u8_w…[cancel_false|cancel_raise]` 抓到、K2（不看標記）被 33 條抓到 |
| R2 S1（殘留不設上限只驗到第 5 則） | 因 R25 失效 | 殘留特例已移除；`test_u8_ae…` 守住「有 lock 一律三則」 |
| R3 C1（格式不對的 2xx 被當成無部位） | 已修 | `probes-t11r3/p1_malformed_200.py malformed|empty_body|ok` 三模式皆 `標記檔存在: False`、`run_cycle notifications: ['rearm_blocked:agent_expiry', 'tripped']`、`auto_rearm notifications: ['rearm_blocked:agent_expiry']`、6 天 6 則；`p2_real_sdk_shapes.py` 的 HTML 200／空 200／204／`{}`／掛單 HTML 皆 `raise ValueError 標記=False`；變異 A3／A4／A5／C2 被抓 |
| R3 W1（空單、只剩一張單、觸發單、只看第一個部位） | 已修 | 變異 A1、A14、A15、A9 分別被 `test_u8_ag_any_nonzero_position_is_not_flat[short…]`、`test_u8_ag_any_single_open_order_is_not_flat[×4]`、`[trigger]`、`[second_nonzero|third_nonzero]` 抓到 |
| R3 S1（寫標記沒有外部紀錄） | 已修 | killswitch.py:337-341 warning；變異 K4 被 `test_u8_ai…` 抓到 |

## 其他確認過沒問題的面向

- **`account_is_flat` 形狀驗證**：對 SDK 實際可能回的形狀（HTML/空 body/204 → `{"error": …}`；`{}`；`None`；list；字串）都 raise；`szi` 為 None／dict／bool／NaN／Infinity／垃圾字串都 raise；
  bool 先擋（`isinstance(True, int)` 的陷阱有處理）；`szi` 為 int／float／"0.0" 正確處理。錯誤訊息只寫欄位名，不回顯回應內容（`test_u8_af_error_message_does_not_echo_response_body`）。
- **涵蓋的桶**：`clearinghouseState`／`frontendOpenOrders` 不帶 dex＝預設 perp dex（＋現貨掛單）。引擎的 `Info`／`Exchange` 都以預設 `perp_dexs` 建構（run_copytrade.py:829、847-849），
  非主 dex 與現貨在 positions.py:199/327、orders.py:323 被過濾，引擎不會在其他 dex 開倉或掛單；全 repo 無 TWAP 下單（grep `twap` 零命中）。
  觸發單在 `frontendOpenOrders` 內（hyperliquid.py:168 `isTrigger`），母單未成交的子單也在最上層。帳戶位址：`ex.my_address == user_addr`，與 `Exchange(account_address=user_addr)` 同一個帳戶（run_copytrade.py:849、857）。
- **`confirm_expiry_lock_flat`**：`flat is not True`（非 bool 的 truthy 值不寫，變異 C1 被抓）；例外一律不寫（C2 被抓）；非 pending 零讀取（C3 被 8 條抓到）；不呼叫 `get_positions`／`get_open_orders`（`test_u8_aj…` 以會炸的替身斷言）；
  外層 except 讓 cycle 不中斷；呼叫點只有 927 一處（`finally` 不呼叫）。
- **標記檔**：tmp＋`os.replace`；寫入失敗回 False、不留 tmp、不留成功 log；以鎖的 `tripped_at`（微秒 ISO）綁定，舊標記自然失效（K1 被 6 條抓到）；只有引擎進程會以 `agent_expiry` trip（publicapi 只讀 reason），
  pending 檢查到寫入之間不會有其他寫者換鎖。壞標記／壞鎖檔一律偏大聲（前輪已驗，K2／K3 本輪再驗）。
- **agent_watch**：上限 `>= 3`（W1 off-by-one 被 12 條抓到）；`_on_authorized` 歸零（W2 被抓）、同 vu 也歸零（W3 被抓）；無鎖文字逐字未變。
- **紅線**：`trip()` 動作順序未動；`ExchangeAdapter` 只多一個唯讀方法、無 withdraw／transfer；無新增寫入；測試全離線（autouse socket-ban 仍在）。

## 變異測試紀錄（腳本 `probes-t11r4/mut_r4.py`，輸出 `probes-t11r4/mut_r4.out`）

指令：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes-t11r4/mut_r4.py <id|all>`
（跑 7 個相關測試檔 501 筆；每個變異 try/finally 寫回原位元組並以 sha256 斷言；跑完 `shasum -c sha_before.txt` 六檔 OK、`git status --short` 乾淨）。

| id | 變異 | 結果 |
|---|---|---|
| A1 | `szi != 0` → `szi > 0`（空單當清空） | 抓到：`test_u8_ag_any_nonzero_position_is_not_flat[short|second_short]` |
| A2 | 忽略掛單 | 抓到：`test_u8_ag_any_single_open_order_is_not_flat[×4]` |
| A3 | `assetPositions` 缺鍵給 `[]` | 抓到：`test_u8_af_malformed_user_state_raises[no_assetPositions_key]` |
| A4 | 拿掉 `marginSummary.accountValue` 檢查 | 抓到：`test_u8_af…[no_marginSummary|marginSummary_none|marginSummary_not_dict|no_accountValue]`、`test_u8_ah…[no_marginSummary]` |
| A5 | 掛單不是 list 時當空 | 抓到：11 條 `test_u8_af_malformed_open_orders_raises*` |
| A6 | 不檢查 `oid` | 抓到：`test_u8_af_malformed_open_orders_raises*[item_no_oid|second_item_no_oid]` |
| A7 | 壞項目 `continue` 而非 raise | 抓到：`test_u8_af…[item_not_dict|item_no_position|position_not_dict]` |
| A8 | 拿掉 `is_finite` | 抓到：`test_u8_af…[szi_nan]` |
| A9 | 只看第一個部位 | 抓到：`test_u8_ag_any_nonzero…[second_nonzero|second_short|third_nonzero]` |
| A10 | 垃圾 `szi` 當 0 | 抓到：`test_u8_af…[szi_garbage]` |
| A11 | 拿掉 `szi` 型別檢查 | 存活，**等價**：JSON 能產生的非 str/int/float 值（None、dict、list、bool）`Decimal(str(v))` 一律 InvalidOperation → 同樣 ValueError（已實跑確認） |
| A12 | 缺 `szi` 給 "0" | 抓到：`test_u8_af…[szi_missing]` |
| A13 | 放行 bool | 存活，**等價**：`Decimal("True")` InvalidOperation → 同樣 ValueError |
| A14 | 只剩一張掛單當清空（`<= 1`） | 抓到：`test_u8_ag_any_single_open_order_is_not_flat[×4]` |
| A15 | 觸發單不算掛單 | 抓到：`test_u8_ag_any_single_open_order_is_not_flat[trigger]` |
| C1 | `flat is not True` → `not flat` | 抓到：`test_u8_aj_confirm_function_uses_only_account_is_flat[truthy_non_bool]` |
| C2 | 例外當成清空 | 抓到：15 條（`test_u8_z…[positions_read_error|orders_read_error]`、`test_u8_ah…`） |
| C3 | 拿掉 pending 閘門 | 抓到：8 條（`test_04…`、`test_u8_ac…[×4]`、`test_u8_aj…not_pending`…） |
| C4 | cycle 不呼叫 confirm | 抓到：16 條（`test_u8_p…`、`test_u8_v…`…） |
| C5 | 接線改 `halt_status` | 抓到：19 條（`test_u8_t…[leader_revoked|drawdown]`…） |
| K1 | 標記不比對 `tripped_at` | 抓到：6 條（`test_u8_aa…stale_mark…`） |
| K2 | `agent_expiry_lock` 不看標記 | 抓到：33 條（`test_u8_w/x/y/z…`） |
| K3 | 不看 `phase` | 抓到：8 條（`test_u8_q…[×5]`…） |
| K4 | 拿掉成功 log | 抓到：`test_u8_ai…` |
| K5 | `mark_expiry_lock_flat` 不重查 pending | 抓到：`test_u8_aa_mark_expiry_lock_flat_writes_mark_bound_to_tripped_at_then_silences`、`test_u8_ai…` |
| K7 | auto_rearm 對空字串 reason 也靜音 | 抓到：`test_u8_s_other_locks_are_never_silenced[]` |
| L1 | loop 對任何鎖都靜音 | 抓到：38 條 |
| W1 | 上限 `>=` → `>` | 抓到：12 條 |
| W2 | authorized 不歸零 | 抓到：`test_u8_j…`、`test_u8_u…` |
| W3 | 只在 vu 改變時歸零 | 抓到：`test_u8_u…` |
| F1 | FakeAdapter 忽略掛單（替身忠實度） | 抓到：`test_u8_w…[cancel_false|cancel_raise]` |
| F2 | FakeAdapter 空單當清空（替身忠實度） | 存活（O2：world 無空單；真 adapter 已由 A1 守住） |

合計 32 個：29 抓到、2 個等價（A11、A13）、1 個測試替身存活（F2）。產品碼非等價變異 0 存活。
C1 的缺口（讀取之間成交）不是「回歸變異」能表達的東西——現有程式就是有洞的那一版——由 `p1_read_order_race.py` 直接重現。

## 結論

需修正後複審：**1 Critical／0 Warning／0 Suggestion**。R27 的嚴格解析本身扎實（對格式不對的回應沒有找到漏洞，32 個變異中產品碼非等價者全被抓到），
前三輪全部 Critical／Warning 確認已修；剩下的洞在「兩次讀取不是同一份快照」：最後一張殘單若在兩次讀取之間成交，會被判成已清空並永久靜音。
機率低（推測每次事件 0.1%–0.4%），但後果正是本次改動要擋的那一種，改法（讀取順序或跨輪次再確認）需主線程裁決。
