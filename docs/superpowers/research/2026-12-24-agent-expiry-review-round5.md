# 第五輪審查：feat/agent-expiry-renewal（HEAD 74eac63）

範圍：`git diff a2e185d..HEAD`。程式改動只有 `574fba5`：`AgentAuthRow.tsx`、`AgentAuthRow.test.tsx`、`StatusCard.agentExpiry.test.tsx`、`copy.ts`。其餘是 plan 與第四輪報告（文件）。
輸入：plan Task 10-fix5（J1–J6）、10-fix4（H1）、R20、R21、§2 U3、§4、§7、§9；第四輪報告；`/Users/jim/projects/spark/CLAUDE.md`；wagmi 2.19.5 與 @wagmi/core 2.22.1 的原始碼
（`hooks/useConnectorClient.js`、`hooks/useSwitchChain.js`、`actions/switchChain.js`、`actions/getConnectorClient.js`、`connectors/injected.js:287-381`、`createConfig.js:205-320`）。
plan §9 寫的「已驗證」我沒有直接採信。標「實跑」的都附了可重跑的指令；標「推論」的是讀程式得出的。
腳本目錄：`/private/tmp/claude-501/s/080011051729/scratchpad/probes5/`（下稱 `P5/`）。

---

## 結論

**0 Critical／0 Warning／1 Suggestion。**

- 第四輪 W-1 已修，兩半都修好了。用真的 wagmi 加假錢包實跑：錢包停在 999 或 8453 時，按鈕顯示「切換到 Arbitrum」且可以按。
  按下後只送出 `wallet_switchEthereumChain`，按鈕變回「重新授權」，要客戶再按一次才簽。客戶自己在錢包切回 Arbitrum，按鈕也會自動恢復。
  第四輪探針 P3／P4 的結果從「永久反灰」變成上面這個行為。
- 第四輪 S-1、S-2、S-3 都已修。S-2、S-3 當時存活的變異（N3、A2），現在分別被新測試 (j)、(k) 抓到。
- J1 各子項全部符合。按鈕狀態機在我能構造的所有組合下都正確，前四輪確認過的行為（P1、P2、P6）沒有被破壞。
- 唯一的 Suggestion 和錢無關：J2 的新文案「錢包尚未連接」是一個關於狀態的斷言。錯誤訊息本來就會一直留著（fix4 就是這樣），
  所以錢包從別的路徑連上之後，這句話就變成假的，而且會和「已更新授權」並排顯示。

---

## 範圍對照

| plan 項目 | 結論 |
|---|---|
| J1 行為（切換到 Arbitrum） | 完成。子項逐條見下表 |
| J2 重連失敗文案 | 完成（`AgentAuthRow.tsx:278-282`；變異 K26、K27 被抓到；探針 P5／R11 顯示新文案）。殘留一個「舊錯誤一直顯示」的問題 → S-1 |
| J3 文案三鍵 | 完成：`copy.ts:1154-1156`／`:2906-2908`，字串與 plan 一字不差。放在 `reconnectBtn` 旁邊；`COPY_EN: DeepString<typeof COPY_ZH>`，tsc 通過 |
| J4 測試 (a)–(k) | 完成，另外多寫了 (c2)(c3)(c4)(d2)(e2)(e3)(f2) 和一條文案測試。既有測試沒有刪；只有既有 (e) 的輸入從任意字串改成 `COPY.login.noWallet`，這是 J2 改變行為後必要的調整（觀察 7） |
| J5 驗收 | 完成：`npm test` 86 檔／964 passed；`npx tsc --noEmit` exit 0；`git diff --stat a2e185d -- src tests scripts deploy` 輸出 0 行 |
| J6 commit | 完成：`fix:` 一行，結尾 `Co-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>`；`git show --stat 574fba5` 只動 4 個 web 檔 |
| 超出範圍 | 沒有。沒動 `useSignTypedData.ts`、`wagmi.ts`、`useWalletLogin.ts`、`providers.tsx`、`StepSign.tsx`、`globals.css`，後端也沒動 |

### 第四輪四條

| # | 結論 | 證據 |
|---|---|---|
| W-1 | **已修**（含「切回 Arbitrum 不恢復」那一半） | 實跑 `zsh P4/../probes4/run_probe4.sh`：`P3-new 0x3e7 … "button":"切換到 Arbitrum\|enabled","notes":[]`、`P3-new 0x2105` 同樣、`P4 {"before":"切換到 Arbitrum\|enabled","after":"重新授權\|enabled"}`。另見 P5 探針 R1、R2、R4、R5、R8（下表） |
| S-1 | **已修**（文案已換）；殘留問題另列 S-1（本輪） | `P5 {"notes":["錢包尚未連接。準備好後再點一次「重新連接錢包」即可。"]…}`；測試 (i)；變異 K26、K27 被抓到 |
| S-2 | **已修** | 第四輪存活的 N3（needReconnect 漏掉 busy）現在被 (j) 抓到（`mut5.py N3`） |
| S-3 | **已修** | 第四輪存活的 A2（快速階段 no_agent 不 invalidate）現在被 (k) 抓到（`mut5.py A2`） |

### Task 10-fix5 J1 子項

| J1 子項 | 結論 | 依據 |
|---|---|---|
| 元件內呼叫 `useConnectorClient()` 取 `isError`／`refetch`，並用 `useSwitchChain()` 取 `switchChainAsync`；與 `useSignTypedData` 是同一筆 query | 符合 | `AgentAuthRow.tsx:83-84`。參數同樣是空的，所以 queryKey 都是 `['connectorClient',{chainId:config.state.chainId,connectorUid}]`（`@wagmi/core/query/getConnectorClient.js:17-23`）。R2b 實測切鏈後 1 秒內沒有多餘的 `eth_chainId` |
| `chainBlocked` ＝ connected ∧ ¬signable ∧ isError ∧ ¬lockButton | 符合 | `:249`；變異 K2、K3、K4 被抓到；K1 存活，屬近似等價（見變異表） |
| 優先序 1 `lockButton`：照舊 | 符合 | `needReconnect`、`chainBlocked` 都帶 `!lockButton`，所以會落到第三個分支，結果是 disabled；文字是 `busy ? renewBusy : renewBtn`。(g) 與 K4 證明 confirming 這半；busy 這半沒有測試（觀察 1） |
| 優先序 2 `needReconnect`：不變 | 符合 | diff 沒動 `:247`；P1、P6 和第四輪結果相同；(e3) |
| 優先序 3：文字 `switchChainBtn`、可按；`!loginAddress` 或切換中 disabled；class 不變 | 符合 | `:264-265, 274`；K6–K9、K12 被抓到；R1 的 `seen` 有「切換到 Arbitrum\|enabled → 切換到 Arbitrum\|disabled → 重新授權\|enabled」 |
| 按下只做 `switchChainAsync({chainId: arbitrum.id})` → `await refetch()`；不打 payload、不簽、不自動續簽 | 符合 | `:202-216`；R1 `afterSwitch {"payload":0,"signs":0,"switches":["switch:0xa4b1"]}`，要再按一次才 `payloadArgs:[42161]`、簽 1 次；K10、K11、K13、K28 被抓到 |
| 拋錯或 refetch 後仍 isError → `switchChainFailed`（role=status）；下次按下先清、可簽時也清 | 符合 | R3、R4b、R5 實跑都出現提示；K14、K15、K16、K23、K25 被抓到 |
| 其餘：可簽可按；connected 但載入中、connecting／reconnecting 時 disabled 且無提示 | 符合 | (e)、(b2)、K3；R1／R8 的 `seen` 第一格都是「重新授權\|disabled」，沒有閃出切換鈕 |
| 客戶自己切鏈：`useEffect` 看 `useAccount().chainId`，有變動且 isError 時 refetch 一次；不會無限重抓 | 符合 | `:103-108`；R2 實跑自動恢復（`switchReqs:0`）；R2b 切到另一條未設定的鏈後，下一秒 `eth_chainId` 增量是 0；K19–K22 被抓到 |
| 不加紅框或急迫用語；chainBlocked 且沒失敗時不顯示說明句 | 符合 | R1 `notesAtLoad: []`；沒有新增 CSS；新文案語氣中性 |

---

## Critical

未發現。我檢查過：
- 「切換到 Arbitrum」在每一種錢包回應下都不會觸發 payload 或簽名：接受、拒絕（4001）、缺鏈後新增（4902→`wallet_addEthereumChain` 接受或拒絕）、不支援（4200）、請求一直懸著、卸載。對應 R1、R3、R4、R4b、R5、R6、R10，加上 K10、K11。
- 確認中（慢速輪詢）期間，鏈或錢包狀態怎麼變，按鈕都不會變成可按（(g)、K4；真的 wagmi 的 P6 結果與第四輪相同）。
- 後端零改動，引擎、金鑰、平倉路徑都不受影響。

## Warning

未發現。重點 1 的 (a)–(h) 我都查過：
- (a) 沒有「永遠按不下去又沒有說明」的組合。只剩「錢包裡懸著一個切換請求」（R6），而且客戶在錢包手動切換後會恢復（觀察 4）。
- (b) 每次按下只做一件事（onClick 三選一；K11 被抓到）。
- (c) 確認中不會變成可按。
- (d) effect 只在 chainId 變動且 query 處於錯誤時才重抓（K19–K21）。查詢沒有資料時，TanStack v5 的 `Query.fetch` 會共用同一個進行中的請求，所以 effect 和 `handleSwitchChain` 同時 refetch 只會發一次（推論；R1 的最終狀態符合）。
  斷線時 effect 會 refetch 一筆已被移除的 query，錢包沒有收到任何請求（R12 `requestsAfterLock: []`）。
- (e) injected connector 的 `switchChain` 要等 `change` 事件帶著目標 chainId 才 resolve（`injected.js:294-321`），而 `change` 會先更新 connection（`createConfig.js:250-264`），所以 resolve 時 wagmi 狀態已經同步。
  `config.state.chainId=1`（上次用 mainnet）時，切換後 queryKey 會改變。實跑 R8：最後是「重新授權\|enabled」，沒有殘留提示。
- (f) 錢包沒有 Arbitrum：wagmi 會自動改送 `wallet_addEthereumChain`，接受就成功（R4）；拒絕就顯示中性提示、按鈕仍可按（R4b）。
- (g) 非「鏈不對」原因的 isError → 觀察 3。
- (h) 卸載後不再 setState（`:213`；R10 沒有 console.error）。

## Suggestion

**S-1　重新連接失敗的提示「錢包尚未連接」不會消失：錢包從別的路徑連上、甚至續簽完成之後，它仍和「已更新授權」並排顯示**
- 位置：`web/src/components/dashboard/AgentAuthRow.tsx:278-282`（只看 `login.error`，不看錢包現況）。文案在 `web/src/lib/copy.ts:1156`／`:2908`。
  `login.error` 只有在下一次 `login.start()` 時才會清掉（`web/src/lib/useWalletLogin.ts:107`）。
- 觸發情境：客戶按「重新連接錢包」後在錢包視窗按取消（4001），接著自己點擴充套件解鎖，或從錢包介面連線（錢包會送 `accountsChanged`）。
  這時 wagmi 變成 connected、按鈕變回「重新授權」，提示卻還寫著「錢包尚未連接。準備好後再點一次「重新連接錢包」即可。」。
  客戶照常續簽成功後，畫面同時顯示這句和「已更新授權」，要重新整理頁面才會消失。
- 怎麼確認的（實跑）：`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes5/run_probe5.sh`，看 R11：
  `"afterWalletSideUnlock":{"status":"connected","btn":"重新授權|enabled","notes":["錢包尚未連接。…"]},"afterRenewDone":["錢包尚未連接。…","已更新授權"]`。
  對照修改前的版本：`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes5/run_probe5_old.sh`（a2e185d 的元件）得到
  `["你在錢包中取消了簽署。準備好後再點一次「連接錢包」即可。","已更新授權"]`。
  可見提示不消失是 fix4 就有的行為，fix5 只是把文案換成一句會變成假話的狀態描述，而且這句提到的按鈕當下已經不在畫面上。
- 為什麼只是 Suggestion：不碰錢；按鈕狀態是對的，客戶照樣能續簽；需要「先取消、再從錢包那端連上」這種順序才會遇到。
  方向（交給實作）：只在 `needReconnect` 時顯示 `login.error`，或在錢包變成 connected 時把它清掉。

---

## 觀察（說不出會出問題的觸發情境，或屬既有行為）

1. **`chainBlocked` 的 busy 防護沒有測試（變異 K5 存活）**：把 `!lockButton` 改成只排除 confirming，全部測試仍通過。現在的程式是對的。
   要在執行期走到「busy 中 ready=false 且 isError=true」，需要 query 換 key，而且新 key 的那次讀取剛好碰到錯的鏈，例如簽名視窗開著時，錢包在極短時間內 42161→1→999。
   失敗的重抓會保留舊 client，ready 仍為真，所以其他路徑走不到。實務上幾乎碰不到（推論），所以不列 finding。要補的話仿 (j) 寫一條即可。
2. **wagmi 已經拿到 client 之後，錢包才移到未設定的鏈：會直接在那條鏈上簽，不會出現「切換到 Arbitrum」（既有行為，fix5 沒有改變）**。
   實跑 R7：先在 42161 載入，錢包再切到 999 → 「重新授權\|enabled」→ 按下得到 `payloadArgs:[999]`、簽 1 次、送出 1 次；R6 最後一步也一樣。
   原因是 queryKey 沒變、client 一直留在快取，`useAccount().chainId` 卻已經是 999。後端是刻意這樣設計的：`src/spark/publicapi/approvals.py:35-40`
   取錢包當下的鏈作為 `signatureChainId`，SDK 註解也寫 "can be any chain"（`docs/superpowers/research/2026-07-17-hl-sdk-external-signing.md:120-123`）。
   我離線驗證不了 HL 是否接受 0x3e7，所以不列 finding。但它和 R21 的理由（「不採直接在任意鏈上簽…沒有主網實證」）只在「載入時就在錯的鏈」這一半成立。主線程可以考慮記進 §7。
3. **非「鏈不對」的 isError 會讓按鈕顯示「切換到 Arbitrum」，即使錢包已經在 Arbitrum**：實跑 R9，錢包切回 42161 時，那次重抓的 `eth_chainId` 暫時失敗一次。
   按下後 `wallet_switchEthereumChain` 切到當前鏈是空操作，接著重抓成功，變回「重新授權」，所以可以恢復。
   同一類情況下，若是「切換成功但重抓失敗」（(c2) 那條路），失敗提示「請在錢包中手動切換…本頁會自動更新」不成立，因為鏈不會再變。不過按鈕仍可按，再按一次就恢復。只有 provider 暫時出錯才會發生。
4. **切換請求一直懸在錢包裡**（R6）：「切換到 Arbitrum\|disabled」，沒有提示。這時錢包本身有一個待處理的視窗，和第四輪觀察 3（連線視窗懸著）同一類。
   客戶在錢包手動切到 Arbitrum 後變回可按的「重新授權」；事後那個請求被拒絕，也不會冒出提示。
5. **晚到的失敗會把 `switchFailed` 設成 true 但不顯示**（R6 `afterLateReject`）：只有 `chainBlocked` 再次成立時才會冒出來。
   因為快取的 client 會讓 signable 維持為真，R6 切回 999 後沒有冒出來，實務上走不到。
6. **J2 的比對依賴語言**：`login.error` 存的是發生錯誤當下那個語言的字串。之後切換中英文，`=== COPY.login.noWallet` 就不成立，「未偵測到瀏覽器錢包」會被顯示成 `reconnectFailed`。需要「出錯後切語言」才會發生。
7. **既有測試 (e) 的輸入被改了**（`AgentAuthRow.test.tsx:596-601`）：從任意字串改成 `COPY.login.noWallet`。J2 改了行為（非 noWallet 一律換字），舊斷言本來就不可能成立，所以這不算違反「不得改斷言的意思」。其他錯誤種類由 (i) 守。
8. **`StatusCard.agentExpiry.test.tsx` 的 mock 補丁**：只補上 `chainId`、`useConnectorClient`（isError=false）、`useSwitchChain`。該檔沒有任何按鈕斷言（`grep -c button` 為 0），原斷言的意思沒變。
9. 同一筆 query 現在有兩個 observer：位址變動時 wagmi 的 invalidate 會跑兩次，TanStack 會取消或合併重複的請求，無害（推論）。
10. ZH「切換到 Arbitrum」比「重新授權」長。390px 寬下會不會換行我沒驗（禁止 build 與 dev server），§9 的 fix5 列也沒有提到 390px 的截圖。

---

## 變異表（全部親做；每個做完都還原，並以 `git diff --quiet` 確認）

指令：`cd /private/tmp/claude-501/s/080011051729/scratchpad/probes5 && python3 mut5.py [id …]`（目標 `web/src/components/dashboard/AgentAuthRow.tsx`；
測試＝`npx vitest run src/components/dashboard/AgentAuthRow.test.tsx src/components/dashboard/StatusCard.agentExpiry.test.tsx`；結果在 `P5/mut5_results.jsonl`）。

| # | 位置 | 變異 | 結果 |
|---|---|---|---|
| K1 | :249 | chainBlocked 不看 `connected` | 存活：近似等價。disconnected 時 needReconnect 先生效；connecting／reconnecting 時 `useAccount().connector` 為空，query 停用，isError 不會由本次 session 變真（推論；R1／R8 的 `seen` 沒有中間態） |
| K2 | :249 | 不看 `!signable` | 抓到：(e2) |
| K3 | :249 | 不看 isError（plan 指定：isError=false 時誤顯示） | 抓到：(b2)(c4)(e) |
| K4 | :249 | 不看 lockButton（plan 指定：確認中誤顯示） | 抓到：(g) |
| K5 | :249 | `!lockButton` → 只排除 confirming（漏 busy） | **存活**：測試缺口，執行期幾乎不可達 → 觀察 1 |
| K6 | :265 | 切換鈕恆可按 | 抓到：(d)(d2) |
| K7 | :265 | 不看 switching | 抓到：(d) |
| K8 | :265 | 不看 loginAddress | 抓到：(d2) |
| K9 | :265 | chainBlocked 時仍 disabled（plan 指定） | 抓到：(a)(b)(c)(c2)(c3)(c4)… 共 7 條 |
| K10 | :269 | chainBlocked 時走續簽 | 抓到：7 條 |
| K11 | :269 | 按切換同時續簽（plan 指定：誤呼叫 payload） | 抓到：6 條 |
| K12 | :274 | 文字不切換 | 抓到：8 條 |
| K13 | :208-209 | 切換成功後不 refetch（plan 指定） | 抓到：(a)(b)(c)(c2) |
| K14 | :209 | refetch 後仍 isError 不算失敗 | 抓到：(c2) |
| K15 | :210-212 | switchChainAsync 拋錯不算失敗 | 抓到：(c)(c3)(c4) |
| K16 | :203 | 再按時不先清提示 | 抓到：(c) |
| K17 | :213 | 拿掉卸載守衛 | 存活：等價（React 18 卸載後 setState 是無作用、不警告；R10 實跑 0 個 console.error） |
| K18 | :214 | 不復位 switching | 抓到：(c)(c2)(c3)(d) |
| K19 | :105 | chainId 沒變也 refetch | 抓到：(a)(b)(c)(f) |
| K20 | :106 | 不記錄上次 chainId | 抓到：(f) |
| K21 | :107 | 不看 isError 就 refetch | 抓到：(f2) |
| K22 | :107 | chainId 變動時不 refetch（plan 指定） | 抓到：(f) |
| K23 | :111 | 可簽時不清失敗提示 | 抓到：(c3) |
| K24 | :283 | 失敗提示不看 chainBlocked | 抓到：(c4) |
| K25 | :284 | 失敗提示沒有 role=status | 抓到：(c)(c2)(c3)(c4) |
| K26 | :280 | noWallet 也換成 reconnectFailed | 抓到：(e)(i) |
| K27 | :280 | J2 回到顯示原字串 | 抓到：(i) |
| K28 | :207 | 切到 chainId 1 | 抓到：(a) |
| K29 | :274 | 文字優先序對調（chainBlocked 先於 needReconnect） | 存活：等價（兩者由 walletStatus 互斥） |
| K30 | :215 | 成功也顯示失敗提示 | 抓到：(a) |
| N3 | :247 | 第四輪 S-2 存活的變異 | 抓到：(j) |
| A2 | :157 | 第四輪 S-3 存活的變異 | 抓到：(k) |
| K31 | :83 | 對照組（加一行 `void clientIsError;`，不改行為） | 存活（預期） |

真正的變異共 32 個（不含對照組 K31），存活 4 個：3 個等價或近似等價（K1、K17、K29），1 個是測試缺口（K5，觀察 1）。
plan J5 指定的 6 個變異（K9、K11、K13、K3、K4、K22）全部被抓到。

---

## 探針（真的 wagmi，`P5/AgentAuthRow.probe5.test.tsx`）

`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes5/run_probe5.sh` 會暫時把探針複製進 `web/src/components/dashboard/`，跑完由 trap 刪除。
它用真的 wagmi `injected` connector 加上可設定的假 EIP-1193 provider（支援 switch、add、pending、reject、4200、4902、暫時性 `eth_chainId` 失敗），
渲染真的 `AgentAuthRow`、`useSignTypedData`、`useWalletLogin`，只 mock 後端 API 與 HL 送單。13 條全部通過，輸出在 `P5/probe5_output.txt`。

| 探針 | 情境 | 結果 |
|---|---|---|
| R1 | 999 載入 → 按切換（接受）→ 續簽 | 切換階段 payload 0、簽 0、只送 `switch:0xa4b1`；之後要再按一次才 payload(42161)、簽 1 次 |
| R2 | 999 載入 → 客戶在錢包自己切回 42161 | 自動變回「重新授權\|enabled」，`wallet_switchEthereumChain` 0 次 |
| R2b | 999 → 8453 | 仍是切換鈕；下一秒 `eth_chainId` 增量 0（沒有無限重抓） |
| R3 | 拒絕切換 → 再按並接受 | 先出現中性提示、按鈕仍可按 → 提示消失、恢復 |
| R4／R4b | 錢包沒有 Arbitrum（4902） | add 接受就恢復；add 拒絕就顯示提示、按鈕可按 |
| R5 | 錢包不支援切換（4200）→ 手動切換 | 出現提示，之後頁面自己恢復（「本頁會自動更新」成立） |
| R6 | 切換請求一直懸著 → 手動切換 → 那個請求晚到地被拒 → 再切回 999 | 懸著時 disabled 無提示；手動切換後恢復；晚到的拒絕不冒提示；再切回 999 時見觀察 2 |
| R7 | 42161 載入後錢包移到 999 | 「重新授權」可按，並以 999 簽名送出 → 觀察 2（既有行為） |
| R8 | config chainId=1＋錢包在 999 | 切換後最後是「重新授權\|enabled」，沒有殘留提示 |
| R9 | 錢包在 Arbitrum 但重抓時暫時失敗 | 顯示切換鈕（觀察 3），按下後恢復 |
| R10 | 切換中卸載 | 沒有 console.error，payload 0 |
| R11 | 取消重連 → 錢包端自己連上 → 續簽 | 舊提示一直留著，和「已更新授權」並排 → S-1 |
| R12 | 999 的錯誤狀態下錢包上鎖 | 變成「重新連接錢包\|enabled」，上鎖後錢包沒有收到任何請求 |

對照：`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes5/run_probe5_old.sh`（a2e185d 版元件跑 R11）→ `P5/probe5_old_output.txt`。
回歸：`zsh /private/tmp/claude-501/s/080011051729/scratchpad/probes4/run_probe4.sh`（第四輪 11 條全部通過）。
P1、P2、P6、P7、P8 和第四輪相同；P3-new、P4 變成可按的切換鈕，可以恢復；P5 變成新文案。

## 測試與型別檢查（親跑）
- `export PATH="/Users/jim/.nvm/versions/node/v24.18.0/bin:$PATH" && cd web && npm test` → `Test Files 86 passed (86)`／`Tests 964 passed (964)`
- `npx tsc --noEmit` → `tsc exit=0`
- `git diff --stat a2e185d -- src tests scripts deploy | wc -l` → `0`
- 沒有跑 `npm run build`、dev server、integration；沒有連網或 ssh、沒有讀 `.env*`，也沒碰 `/Users/jim/projects/hl-copytrader`。

## git status（審查結束時）
```
$ git status --short
?? docs/superpowers/research/2026-10-22-churn-1021-vol-weight-review.md
?? docs/superpowers/research/2026-10-22-churn-review-tools/
?? docs/superpowers/research/2026-10-28-explore-300-pool.json
?? docs/superpowers/research/2026-10-28-explore-300-pool.md
```

## 結論
**PASS**（0 Critical／0 Warning）。S-1 可選做。觀察 2 建議記入 plan §7。部署仍要使用者另外同意。
