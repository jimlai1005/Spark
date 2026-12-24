# 第四輪審查：feat/agent-expiry-renewal（HEAD a2e185d）

範圍：`git diff db010f5..HEAD`（bb5268b fix、5cfc581 test、698ee9a docs、b26c352 fix、6feef34 test，其餘為 plan／報告）。
輸入：plan `docs/superpowers/plans/2026-12-24-agent-expiry-renewal.md`（Task 10-fix4 H1–H5、R17、R20、§9、U3／U6、§4）、
第三輪報告 `docs/superpowers/research/2026-12-24-agent-expiry-review-round3.md`、`/Users/jim/projects/spark/CLAUDE.md`。
plan §9 寫的「已驗證」我都沒有直接採信。寫「實跑」的都附了可重跑的指令；寫「推論」的是讀程式得出的。
探針與變異腳本都在 `/private/tmp/claude-501/s/080011051729/scratchpad/probes4/`（下稱 `P4/`）。

---

## 結論

**0 Critical／1 Warning／3 Suggestion。**

- 第三輪 S-A、S-B、S-C 三條都修好了，也都驗過。
- fix4 的連線／續簽分流在所有能走到的組合下都對（真的 wagmi 探針 P1／P2／P6／P7／P8 都實跑過）。
- 唯一的 Warning 是 fix4 新加的「可簽＝`ready && chainId`」判定。plan H1 假設「已連線但 `ready` 為假」只是一瞬間，
  實際上不是：錢包停在 wagmi 設定以外的鏈（例：HyperEVM 999、Base 8453）時，`ready` 會**永遠**為假。
  「重新授權」因此一直反灰、沒有任何說明；客戶把錢包切回 Arbitrum 之後，按鈕也不會恢復。
  這正是 R20 要消除的「按不下去又沒說明」。
- 對照修改前：同一情境的舊版按鈕可以按，但按下去立刻顯示「簽署被拒絕——請在錢包中重試」，同樣續簽不成，只是至少有一句（誤導的）說明。
  根因在 `useSignTypedData` 與 wagmi 設定，onboarding 的 `StepSign` 也有同一個根因（以舊的失敗方式出現）。
- 三條 Suggestion 都不碰錢：重連失敗的文案沿用登入文案、說的是「簽署／連接錢包」；兩個測試缺口（變異 N3、A2 存活）。

---

## 範圍對照

| plan 項目 | 結論 |
|---|---|
| 10-fix3 S-A（`AgentAuthRow.tsx` 快速階段 409 `no_agent` → `pending`） | 完成 |
| 10-fix3 S-B（RUNBOOK §5.8m、plan §7 的 R17 殘留改寫） | 完成 |
| 10-fix3 S-C（兩條 G4 測試加心跳斷言） | 完成 |
| 10-fix4 H1 行為 | 完成（子項逐條見下表；其中一條的前提不成立 → W-1） |
| 10-fix4 H2 文案 | 完成：`copy.ts:1153`／`:2902` 與 `renewBtn` 在同一個物件；ZH「重新連接錢包」、EN「Reconnect wallet」；`COPY_EN: DeepString<typeof COPY_ZH>`，tsc 通過 |
| 10-fix4 H3 測試 (a)–(h) | 完成（另多 (b2)(d2)(e2)(f2) 與一條文案測試） |
| 10-fix4 H4 驗收 | 完成。plan 寫的指令 `git diff --stat bb5268b -- src tests scripts deploy` 實際**不是空的**（含 5cfc581、698ee9a），但 fix4 兩個 commit 確實只動 4 個 web 檔（`git show --stat b26c352 6feef34`）。見觀察 5 |
| 10-fix4 H5 commit | 完成：`fix:`／`test:` 一行加 `Co-Authored-By: Claude Fable 5.2`；分支沒有 remote，沒有 push |
| 超出範圍 | 沒有。`git diff --stat db010f5..HEAD -- src scripts` 為空；fix4 沒動 `useWalletLogin.ts`、`useSignTypedData.ts`、`WalletPicker.tsx`、`ReconnectGate.tsx`、`globals.css` |

### 第三輪三條 Suggestion

| # | 結論 | 證據 |
|---|---|---|
| S-A | **已修** | `AgentAuthRow.tsx:135-140`。快速迴圈遇非 `not_yet` 就 break，`no_agent` 直接 `pending`＋`refresh`。其他錯誤碼（502、200 但未授權）照舊進慢速輪詢（變異 A4 被 5 條測試抓到）。拿掉修正（A1）會被 `AgentAuthRow.test.tsx:307` 抓到：該測試把慢速間隔改成 1ms 並斷言 confirm 只打 1 次。 |
| S-B | **已修** | `deploy/RUNBOOK.md:3466-3469`、plan §7 `:610`。`src/` 沒改。實跑第三輪探針 `PYTHONPATH=/Users/jim/projects/spark uv run pytest -q -s -p no:cacheprovider --rootdir=/Users/jim/projects/spark /private/tmp/claude-501/s/080011051729/scratchpad/probes3/test_probe_pending_refresh_caches_stale.py` 得到 `pending_read (True,4,True) … +301s (True,179,False)`，和新文字一致：`pending` 那次重新整理會把舊狀態寫進快取、最多 300 秒、之後自行轉正。「新授權在約 2 分鐘內上鏈就會自己更新」對應 confirm 200 時 `_agent_authz(fresh=True)` 用新結果覆寫（`app.py:4845`）。 |
| S-C | **已修** | `tests/test_agent_expiry_flatten.py:713-717, 738-740`。`world.start()` 不跑任何一輪，所以心跳檔只可能是例外那一輪寫的。第三輪存活的 H1 現在 2 條都抓到；另加 H3、H4 兩個變異也都抓到（見變異表）。 |

### Task 10-fix4 H1 子項

| H1 子項 | 結論 | 依據 |
|---|---|---|
| 狀態取 `useAccount().status`；可簽＝`ready && chainId` | 符合（字面） | `AgentAuthRow.tsx:79, 209`；變異 S1、S2 都抓到 |
| 可簽時行為與原本完全相同 | 符合 | `signable` 為真時 `needReconnect` 為假，disabled 式簡化成 `!loginAddress \|\| lockButton`，與舊版在 `chainId` 有值時相同；onClick／文字也相同 |
| 不可簽＋`disconnected`：文字 `reconnectBtn`、可按；`lockButton`／`!loginAddress` 時 disabled；class 不變 | 符合 | `:212, 223-231`；變異 D1–D4、T1 抓到。`lockButton` 時 `needReconnect` 為假，落到續簽分支的 disabled，等價於 plan 的要求 |
| 按下只做 `login.start()`，不呼叫 payload、不自動接著簽 | 符合 | 實跑 P1（真的 wagmi）：連線期間 provider 收到的 method 裡沒有任何簽名類、payload 0 次；連上後按鈕變回「重新授權」，要再按一次才 payload 1 次、`eth_signTypedData_v4` 1 次。變異 C1、C4 抓到；C2 等價 |
| `login.phase !== "idle"` disabled；`pickerOpen` 渲染 `WalletPicker`；`login.error` 用 `dash-agent-note`＋`role="status"` | 符合 | 變異 D2、P2–P4、E1、E2 抓到；P8 用真的 `WalletPicker`＋兩個錢包實跑：選單出現 → 選第二個 → 只連線、payload 0 |
| `connecting`／`reconnecting`／`connected` 但未就緒：維持 disabled、不提示 | 符合字面，**但「connected 未就緒＝一瞬間」的前提不成立 → W-1** | 變異 N1、N5、T3 抓到；P3、P9 |
| `busy`／`confirming` 照舊 | 符合 | P6（真的 wagmi，確認中鎖錢包）：按鈕維持「重新授權\|disabled」，confirm 照打 13 次，`pending` 之後才變成「重新連接錢包\|enabled」。`busy` 的一半沒有測試 → S-2 |
| `retrySubmit` 不動 | 符合 | diff 沒碰 `handleRetrySubmit` 與重試鈕 |
| 不加紅框、急迫用語、說明句；版面高度不變 | 符合（程式層面） | 預設狀態沒有新元素；新 note 只在 `login.error` 有值時出現（H1 允許）。390px 寬下的實際高度我沒有驗（禁止 build／dev server），見觀察 6 |
| `showButton` 為假時不多出任何東西 | 符合（預設狀態） | 變異 G1 抓到。`login.error`／picker 不受 `showButton` 管，但只有互動之後才會有值，見觀察 2 |

---

## Critical
未發現。我檢查過：
- fix4 沒有任何路徑會呼叫 payload 或簽名而客戶沒有按「重新授權」（P1、P8；變異 C1、C3、C4）。
- 確認中鎖錢包不會讓按鈕變成可按、也不會另備新金鑰（P6、(h)、變異 N2）。
- 連到與登入不同的帳號：本地 recover 預驗會擋下，不送 HL（P7：`signerMismatch` 文案，submit 0、confirm 0）。
  那一次 payload 呼叫走 keysvc stage，依 `app.py:4796` docstring 是冪等的，不會累積金鑰。
- 後端程式碼零改動（`src`、`scripts` diff 為空），引擎平倉與金鑰路徑不受影響。

## Warning

**W-1　錢包停在 wagmi 設定以外的鏈時，「重新授權」永遠反灰且沒有任何說明；切回 Arbitrum 也不恢復，要重新整理頁面**
- 位置：`web/src/components/dashboard/AgentAuthRow.tsx:209`（`signable = ready && Boolean(chainId)`）、`:227`（disabled 式）。
  根因：`web/src/lib/useSignTypedData.ts:17, 30`（`ready` 來自 `useConnectorClient()`）× `web/src/lib/wagmi.ts:24-31`（只設定 arbitrum、mainnet）。
  測試 `AgentAuthRow.test.tsx:538` (b2) 把「connected＋ready=false → disabled、不提示」釘成規格。
- 觸發情境：已登入的客戶開儀表板時，錢包連在 Arbitrum／Ethereum 以外的鏈（HyperEVM 999、Base 8453 等），而且授權剩 ≤30 天或已到期（按鈕出現）。
- 機制（讀 wagmi 2.19.5 原始碼，再實跑確認）：
  - `useConnectorClient` 用 `useChainId()`（`config.state.chainId`）。wagmi 不會把它切到沒設定的鏈，所以它停在 42161。
  - `getConnectorClient` 的 `assertChainId` 比對錢包實際鏈 999，不一致，丟 `ConnectorChainMismatchError`。
  - 全站 `QueryClient` 設 `retry: false`（`web/src/app/providers.tsx:10`），加上 `staleTime: Infinity`，錯誤狀態會一直留著。
  - 客戶切回 42161 時 query key 沒變，不會重抓。
  - 同時 `useAccount().status === "connected"`、`chainId === 999`，所以 `needReconnect` 為假，落到 disabled 的「重新授權」。
- 實跑：`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes4/run_probe4.sh`。它用真的 wagmi `injected` connector 加假的 EIP-1193 provider，
  渲染真的 `AgentAuthRow`／`useSignTypedData`／`useWalletLogin`，只 mock 後端 API 與 HL 送單；輸出存在 `P4/probe4_output.txt`。
  ```
  PROBE P3-new 0x3e7 {"status":"connected","cfgChainId":42161,"connChainId":999,"button":"重新授權|disabled","notes":[],"seen":["重新授權|disabled"]}
  PROBE P3-new 0x2105 {... "connChainId":8453,"button":"重新授權|disabled","notes":[] ...}
  PROBE P4 {"before":"重新授權|disabled","after":"重新授權|disabled"}        ← 錢包切回 0xa4b1（chainChanged）之後仍 disabled
  PROBE P9 {"peek":"error|ConnectorChainMismatchError|1"}                     ← 失敗 1 次、不重試
  PROBE P3-old 0x3e7 {"before":"重新授權|enabled","notes":["簽署被拒絕——請在錢包中重試。…"],"payloadCalls":1,"signTypedDataCalls":0}
  ```
  （P3-old 用 `git show db010f5:` 取出修改前的元件來對照：舊版同一情境可按，但一按就失敗、錢包沒有跳窗，文案還說「被拒絕」。）
- 為什麼是 Warning：
  - 不碰錢：U5 到期平倉照常、HL 官網手動續簽仍可行、營運有 TG 告警。
  - 但對這群客戶，「一鍵續簽」不存在，畫面上也沒有任何線索告訴他「切到 Arbitrum 並重新整理」。
  - plan H1 與程式註解都把這個狀態當成「client 還沒就緒的瞬間」，實際上是永久的。
  - 這不是本分支新造的根因（修改前也續簽不成），但 fix4 把失敗方式從「誤導的錯誤訊息」換成了 R20 想消滅的「沉默的反灰按鈕」。
- 實際會有多少客戶遇到：未知。MetaMask／Rabby 對每個網站記住各自的鏈，客戶當初在 onboarding 用的鏈能簽成功才會走到這裡，通常會停在 Arbitrum／mainnet；
  但客戶之後在本站手動切過鏈、或錢包用全域鏈設定時，就會走到。
- 修法要碰 `useSignTypedData.ts` 或 `wagmi.ts`，fix4 的範圍禁止，或改成在這個狀態給一個提示；屬於主線程要裁決的分岔。onboarding 的 `StepSign`（`web/src/components/wizard/StepSign.tsx:36`）有同一個根因。

## Suggestion

**S-1　重新連接失敗的提示沿用登入文案，說的是「簽署」與「連接錢包」，與畫面上的動作（重新連接）和按鈕名稱（「重新連接錢包」）對不上**
- 位置：`AgentAuthRow.tsx:235` 顯示 `useWalletLogin` 的 `COPY.login.rejected`／`loginFailed`（`web/src/lib/copy.ts:150-151`）。
- 觸發情境：客戶按「重新連接錢包」後在錢包裡取消連線，或連線請求已在等待中（-32002）。
- 實跑 P5：`{"notes":["你在錢包中取消了簽署。準備好後再點一次「連接錢包」即可。"],"button":"重新連接錢包|enabled","payload":0}`；
  一般失敗會顯示「登入失敗，請稍後再試。」，但客戶其實還在登入狀態。
- 後果：文案中性、不碰錢；onboarding `ReconnectGate` 在正式機上就是同樣的文案，是 plan H1 指定沿用的。只是第一次有客戶在「已登入的儀表板」看到「登入失敗」。

**S-2　H1「`busy` 時一切照舊」沒有測試守護（變異 N3 存活）**
- 位置：`AgentAuthRow.tsx:212`。把 `!lockButton` 改成只排除 `confirming`（N3），全部測試仍通過。
- 觸發情境：之後有人改這行。簽署中（等 payload 或等錢包簽）錢包剛好斷線，按鈕會變成「簽署中…」但可按，按下去會叫出連線請求。
- 現在的程式是對的；(h) 只覆蓋 `confirming`。方向：仿 (h) 做一條「payload 還沒回來時切成 disconnected」的測試。

**S-3　S-A 新路徑「快速階段 `no_agent` 後刷新儀表板」沒有測試守護（變異 A2 存活）**
- 位置：`AgentAuthRow.tsx:138`。拿掉 `void refresh()`，測試仍全綠：`:307` 那條沒有斷言 invalidate。
- 觸發情境：之後有人改這段。後果很輕：列不會立刻消失，仍顯示 `renewPending` 和可按的按鈕，客戶照提示重新整理就好；而且 `no_agent` 實務上幾乎走不到。

---

## 觀察（說不出會出問題的觸發情境，或是 plan 已接受的）

1. **載入時的文字切換**：錢包上鎖時，載入期間先是「重新授權\|disabled」（wagmi `connecting`），之後才變成「重新連接錢包\|enabled」（P1 `afterLoad`）。這是 H1 刻意的選擇。
   已連線的客戶不會閃出「重新連接錢包」（P2 `seen` 只有 disabled→enabled）。
   wagmi 沒開 `ssr`，`Hydrate` 在 render 當下就同步把 status 設成 `connecting`／`reconnecting`（`node_modules/wagmi/dist/esm/hydrate.js`、`@wagmi/core/.../reconnect.js:7-10`），
   所以不會有「第一幀是 disconnected」的閃字。正式環境儀表板資料多半比 `eth_accounts` 晚到，這段切換常常看不到（推論）。
2. `login.error` 與 picker 不受 `showButton` 管。只有按過按鈕之後才會有值；要在那之後儀表板重抓、而且 `renewable`／`known` 翻成假，
   才會出現「沒有按鈕卻有提示」。全站 `refetchOnWindowFocus: false`，儀表板只有 `awaitingHalt` 時才輪詢（`dashboard/page.tsx:84`），實務上很難走到。
3. 客戶不理錢包的連線視窗時，`login.phase` 一直是 `connecting`，按鈕「重新連接錢包」反灰、沒有說明。與 `ReconnectGate` 相同，錢包本身有待處理的請求，不列 finding。
4. `useWalletLogin({ connectOnly: true })` 掛載沒有副作用（`useConnect` 只訂閱 status 以 reset mutation；`useSignMessage`／`useState` 無 effect）；
   `connectOnly` 在 `finish` 開頭就 return，不簽 SIWE、不 `resetQueries`（`useWalletLogin.ts:63-67`）。P1、P8 實跑：provider 沒有收到 `personal_sign`。
5. plan H4 寫的範圍指令 `git diff --stat bb5268b -- src tests scripts deploy` 起點寫錯（會帶進 5cfc581、698ee9a），實際範圍沒有問題（`git diff --stat 25541ea -- src tests scripts deploy` 為空）。只是文件記錄不準。
6. H1「版面高度不得改變」：EN「Reconnect wallet」比「Renew authorization」短，ZH 多 2 個字。390px 寬下會不會換行我沒驗（禁止 build／dev server），plan §9 記載主線程截圖檢查過。
7. `StatusCard.agentExpiry.test.tsx` 新加的 mock 給「已連線、可簽」，該檔沒有任何按鈕狀態的斷言（grep `toBeDisabled|getByRole("button"` 為空），原斷言的意思沒變。
   其他會渲染 `StatusCard` 的測試（`dashboard/page.test.tsx` 等）fixture 沒有 `agent`，`AgentAuthRow` 不渲染、不會呼叫新 hook。

---

## 變異表（全部親做；每個做完都還原，並以 `git diff --quiet` 確認）

前端：`cd /private/tmp/claude-501/s/080011051729/scratchpad/probes4 && python3 mut4.py [id …]`（目標 `AgentAuthRow.tsx`；
測試＝`npx vitest run src/components/dashboard/AgentAuthRow.test.tsx src/components/dashboard/StatusCard.agentExpiry.test.tsx`；結果在 `P4/mut4_results.jsonl`）。

| # | 位置 | 變異 | 結果 |
|---|---|---|---|
| N1 | :212 | 拿掉 `walletStatus === "disconnected"`（reconnecting 也顯示重連） | 抓到：(b)×2、(b2)、chainId 缺失 |
| N2 | :212 | 拿掉 `!lockButton` | 抓到：(h) |
| N3 | :212 | `!lockButton` → `phase.t !== "confirming"`（漏 busy） | **存活** → S-2 |
| N4 | :212 | 拿掉 `!signable` | 存活：等價（disconnected 時 address 為空，`ready` 必為假） |
| N5 | :212 | `=== "disconnected"` → `!== "connected"` | 抓到：(b)×2 |
| D1 | :226 | 重連鈕 disabled 恆 false | 抓到：(f)×2、(f2) |
| D2 | :226 | 不看 `login.phase` | 抓到：(f)×2 |
| D3 | :226 | 不看 `loginAddress` | 抓到：(f2) |
| D4 | :226 | 重連鈕恆 disabled（plan 指定變異 1） | 抓到：(a)、(c) |
| D5 | :227 | 續簽鈕不看 `signable` | 抓到：(b)×2、(b2)、chainId 缺失 |
| D6 | :227 | 回到舊版只看 `chainId` | 抓到：(b2) |
| S1 | :209 | 可簽不看 `ready` | 抓到：(b2) |
| S2 | :209 | 可簽不看 `chainId` | 抓到：(a)(b)(c)(f) 等 |
| C1 | :229 | 一律 `handleRenew` | 抓到：(a) |
| C2 | :229 | 重連時同時呼叫 `handleRenew` | 存活：等價（`handleRenew` 開頭 `!chainId` 就 return；真的 wagmi 斷線時 chainId 為 undefined） |
| C3 | :229 | 續簽時也呼叫 `login.start` | 抓到：(c)、(h) |
| C4 | :229 | 重連時誤呼叫 payload（plan 指定變異 2） | 抓到：(a) |
| T1 | :231 | 文字不切換 | 抓到：(a)(c)(f)(f2) |
| T2 | :231 | 文字優先序對調 | 存活：等價（`needReconnect` 已蘊含 `!busy`） |
| T3 | :231 | `!== "connected"` 就顯示 reconnectBtn（plan 指定變異 3） | 抓到：(b)×2、(h) |
| G1 | :220 | disconnected 時無視 `showButton`（plan 指定變異 4） | 抓到：(g)×2 |
| E1 | :235 | 不顯示 `login.error` | 抓到：(e) |
| E2 | :235 | 拿掉 `role="status"` | 抓到：(e) |
| P1 | :239 | WalletPicker `busy` 恆 false | 存活：等價（`choose()` 先關選單才進 connecting；選單開著時 `login.phase` 必為 idle，`useWalletLogin.ts:106-134`） |
| P2 | :240 | `onPick` 接成 `start` | 抓到：(d) |
| P3 | :241 | `onCancel` 不接 | 抓到：(d) |
| P4 | :236 | 不渲染 WalletPicker | 抓到：(d) |
| A1 | :135-140 | 拿掉 S-A 修正 | 抓到：:307 |
| A2 | :138 | 快速 `no_agent` 不 invalidate | **存活** → S-3 |
| A3 | :137 | 快速 `no_agent` 誤報 done | 抓到：:307 |
| A4 | :135 | `other`（502 等）也直接 pending | 抓到：(g) 快速 502、(h)×2、(i)、(j) 等 |

後端（S-C）：`cd /Users/jim/projects/spark && uv run python /private/tmp/claude-501/s/080011051729/scratchpad/probes4/mut4_backend.py`（目標 `scripts/run_copytrade.py`；測試＝`tests/test_agent_expiry_flatten.py`）

| # | 位置 | 變異 | 結果 |
|---|---|---|---|
| H1 | :1000 | 例外路徑不發心跳（第三輪存活的那個） | 抓到：兩條 G4（2 failed） |
| H3 | :880 | 心跳初值 `result` 改成 ok | 抓到：兩條 G4 |
| H4 | :458 | `killswitch_tripped` 恆 False | 抓到：`test_g4_second_judgement_runs_even_when_run_cycle_raises` |

一共 34 個變異，存活 6 個：4 個等價（N4、C2、T2、P1），2 個是測試缺口（N3、A2，列 S-2、S-3）。
plan H4 指定的 4 個變異（D4、C4、T3、G1）全部被抓到。

---

## 探針（真的 wagmi，`P4/AgentAuthRow.probe4.test.tsx`）

`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes4/run_probe4.sh` 會暫時把探針與 `git show db010f5:` 的舊版元件複製進
`web/src/components/dashboard/`，跑完由 trap 刪除。全部 11 條通過，輸出在 `P4/probe4_output.txt`。

| 探針 | 情境 | 結果 |
|---|---|---|
| P1 | 上鎖錢包（Arbitrum）→ 重連 → 續簽 | 只連線、不簽、payload 0；連上後要再按一次才續簽（payload 1、簽 1 次） |
| P2 | 已解鎖（Arbitrum）載入 | 沒有閃出「重新連接錢包」 |
| P3／P3-old／P4／P9 | 錢包在 999／8453 | 新版永久 disabled、沒有提示；切回 Arbitrum 不恢復；`ConnectorChainMismatchError`；舊版可按，但立刻顯示「簽署被拒絕」 → W-1 |
| P5 | 重連時拒絕 | 顯示登入文案 → S-1 |
| P6 | 確認中鎖錢包 | 按鈕維持 disabled、輪詢照常，`pending` 後才變重連 |
| P7 | 重連到別的帳號 | `signerMismatch`、submit 0 |
| P8 | 兩個錢包 → 真的 WalletPicker | 選單出現、選後關閉、只連線 |

## 測試與 lint（親跑）
- `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test` → `Test Files 86 passed (86)`／`Tests 944 passed (944)`
- `npx tsc --noEmit` → exit 0
- `uv run pytest -q -p no:cacheprovider tests/test_agent_expiry_flatten.py` → `41 passed`
- `uv run ruff check src tests scripts` → `All checks passed!`
- 全程沒有跑 integration、`npm run build`、dev server；沒有連網、ssh、讀 `.env*`，也沒碰 `/Users/jim/projects/hl-copytrader`。

## git status（審查結束時）
```
$ git status --short
?? docs/superpowers/research/2026-10-22-churn-1021-vol-weight-review.md
?? docs/superpowers/research/2026-10-22-churn-review-tools/
?? docs/superpowers/research/2026-10-28-explore-300-pool.json
?? docs/superpowers/research/2026-10-28-explore-300-pool.md
```

## 結論
**需修正後複審**（1 Warning）。W-1 的修法要動 fix4 範圍外的檔（`useSignTypedData.ts`／`wagmi.ts`），或者改成在這個狀態給提示，由主線程裁決。
三條 Suggestion 可選做。部署仍要使用者另外同意。
