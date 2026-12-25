"""主迴圈：單輪同步組裝（run_cycle）與固定間隔排程（main_loop）。

run_cycle 順序（killswitch docstring 的主迴圈接入接口 + Task 12 spec）：
  is_tripped 短路 → 回撤判定（breach → flatten_on_breach 時 trip）→ **成本熔斷判定**
  （escalate → 同樣 flatten_on_breach 時才 trip，見下）→ leader/my 讀取 → weight/scale
  → sync_open_orders（safety_net=sync_positions 接線）→ skip_trigger 告警。

⭐ 這個順序編碼了三道閘門的優先序（成本熔斷計畫 D8）：
`leader 撤銷`（在 run_copytrade 層，run_cycle 之前）> `kill switch（回撤）`
> `成本熔斷器`。前面的閘一旦成立就已 return，後面的走不到——優先序由位置保證，
不是靠呼叫端記得檢查旗標。

⭐ owner 暫停旗標（Task 15，kill switch 第一級）不是另一道「閘」——它不 trip、
不 return，只把 `settings.paused` 併入成本熔斷器已有的 `no_new_exposure` 旗標
（見 2.6），跳過新開倉與加倉、放行減倉/平倉。第二級（平倉並撤銷）走既有的
`leader 撤銷` 收尾路徑（`killswitch.trip`，reason=`owner_close`），由
`run_copytrade.cycle()` 在呼叫 `run_cycle` 之前觸發，一旦寫下 ARM 檔，本函式
步驟 1 的 `is_tripped` 短路自然接手，不需要在此另開分支。

main_loop 排程（port hl-copytrader main.py:122-131 的分鐘鍵防重跑與
:291-292,351-363 的連續錯誤熔斷；頻率由 CopySettings.interval_s 決定，
刻意覆蓋 hl 的 hourly——見 config.py）。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable

from spark.copytrade.config import CopySettings
from spark.copytrade.costbreaker import evaluate_cost
from spark.copytrade.equity import (SAMPLES_RELPATH, _load, perp_equity_view,
                                    recompute_view, sample_coverage,
                                    update_lifetime_peak)
from spark.copytrade.follower_flow import apply_follower_flows
from spark.copytrade.killswitch import (REASON_COST_BREACH, REASON_ROLLING_DRAWDOWN,
                                        REASON_TOTAL_DRAWDOWN, DrawdownStatus,
                                        auto_rearm_if_cooled_down, evaluate,
                                        expiry_lock_quiet, is_tripped, owner_close_terminal, trip)
from spark.copytrade.leader_equity import LeaderEquityUnavailable, read_leader_equity
from spark.copytrade.leader_flow import adjusted_leader_equity
from spark.copytrade.notifier import Notifier
from spark.copytrade.orders import (
    CycleReport,
    ReconcileResult,
    ReconcileState,
    sync_open_orders,
)
from spark.copytrade.positions import sync_positions
from spark.copytrade.scale_latch import (
    apply_latch, leader_fingerprint, leader_has_mirrorable_exposure, settings_key)
from spark.copytrade.sizing import (
    compute_scale_factor,
    compute_volatility_stats,
    position_weight,
)

logger = logging.getLogger(__name__)

_EMPTY_RECONCILE = ReconcileResult(placed=0, cancelled=0, modified=0, matched=0,
                                   sync_failed=False, skipped_small=())

def tripped_report(*, halt_engine: bool = False) -> CycleReport:
    """零交易動作的一輪。公開（非 _ 前綴）是因為 run_copytrade 的 leader 撤銷路徑
    也要回報「這一輪什麼都沒做」——兩處各造一份會漂移。

    `halt_engine=True`（owner_close 終態，裁決 D1/D5）：`main_loop` 見到後正常
    返回，引擎自行結束——與預設的「tripped 但迴圈續跑、等人工 re-arm」不同。"""
    return CycleReport(reconcile=_EMPTY_RECONCILE, safety_net={"skipped": True},
                       scale=Decimal("0"), tripped=True, halt_engine=halt_engine)


def run_cycle(adapter, ex, settings: CopySettings, notifier: Notifier,
              state: ReconcileState, root: Path) -> CycleReport:
    """單輪同步。adapter=讀側（ExchangeAdapter）、ex=寫側（ActionExecutor，
    自帶 live/my_address）。例外不在此攔截——上拋給 main_loop 計連續錯誤。

    equity 基準（工程原則 1；plan 2026-11-22）：
    - scale 分母（leader 權益）出自 `leader_equity.read_leader_equity`——交易所顯示的
      帳戶總值（`portfolio` 最後一點），它是 leader 權益的**唯一產生點**；分子是
      follower 自己的 perp `accountValue`。兩者來源不同是刻意的：統一帳戶 leader 的
      perp `accountValue` 只是保證金（空倉為 0），拿它當分母會把倉位放大數倍到數十倍
      （事故 2026-11-22，recon §1／§2）。讀不到／過期則本輪零交易動作，絕不退回 perp
      `accountValue`。
    - 回撤判定用 `perp_equity_view()`（perp accountValue 為基準，與 scale 同一數字；
      peak 為本地 7 天滾動樣本最大值）。2026-07-19 起改用此基準——原 `get_equity_view()`
      的 portfolio 資料源含 spot，會稀釋熔斷保護（findings F1）。
    """
    records_start = len(ex.records)

    # ── 0. 冷靜期屆滿 → 自動恢復（2026-07-30 使用者裁決）─────────────────
    # 排在 is_tripped 之前：本輪就恢復交易，而不是白等一輪。函式本身對
    # 「reason 不可恢復（leader 撤銷／owner_close／空）」「時間戳讀不到」「刪檔失敗」
    # fail-closed；殘留暴險與冷靜期 0 自 2026-09-29 起**不再**擋（見其 docstring）。
    auto_rearm_if_cooled_down(root, settings, notifier)

    # ── 1. killswitch 短路：tripped 只讀報狀態，零交易動作 ─────────────
    if is_tripped(root):
        # ⭐ owner_close 終態（裁決 D1/D5）：客戶簽章「平倉並撤銷」已收尾完成，
        # 不是等人工 re-arm 的一般熔斷——發最後一則完成通知後引擎自行結束
        # （不論有無殘留暴險都只發這一則；有殘留暴險時在訊息裡明列，交由用戶
        # 自行至 Hyperliquid 收尾）。判定只看 owner_close_terminal（fail-closed：
        # ARM 壞掉/欄位不符時它回 None，走下面既有的一般 tripped 路徑）。
        terminal = owner_close_terminal(root)
        if terminal is not None:
            residual_note = ""
            if terminal["residual"]:
                residual_note = (
                    f"⚠️ 有殘留暴險：平倉失敗 {terminal.get('failures')}、"
                    f"掛單未撤={terminal.get('orders_not_cancelled')}——"
                    f"剩餘小額部位請用戶自行至 Hyperliquid 收尾。"
                )
            notifier.critical(
                "killswitch",
                f"平倉並撤銷已完成（{terminal['tripped_at']}，撤單 "
                f"{terminal.get('cancelled')} 張、平倉 {terminal.get('closed')}）——"
                f"引擎結束運行，不再重複提醒。{residual_note}"
                f"重新跟單：用戶在站上重新選定 leader 並簽章後會自動重新啟用"
                f"（舊記錄自動歸檔）",
                dedup_key="owner_close_done",
            )
            return tripped_report(halt_engine=True)
        # ⭐ 2026-12-25（plan U8／R22）：`agent_expiry` 鎖定期間不發這則「re-arm＝人工刪除
        # 該檔」——對這種鎖是錯的指引（正確解法是錢包主人重新授權、引擎自動解鎖）。
        # 對營運者的唯一通知是 agent_watch 的 `agent_unauthorized`（每天一則、最多三則）。
        # R28：含確認清空前的 300 秒安靜期（expiry_lock_quiet），不只看已寫標記。
        if expiry_lock_quiet(root):
            return tripped_report()
        notifier.critical(
            "killswitch",
            f"kill switch 已 tripped（{root / 'var/copytrade/killswitch.tripped'}），"
            f"本輪跳過所有交易動作；re-arm＝人工刪除該檔",
            # TelegramNotifier 在 CRITICAL_DEDUP_TTL_S 內去重，避免每分鐘洗版；
            # 重送時會附上累計抑制次數，所以「還在 tripped」不會因去重而消失。
            # （2026-07-19 前這行註解宣稱有去重，但 critical 當時完全忽略 dedup_key
            #   ——註解描述的保護並不存在；I2 已補上實作，註解同步修正。）
            dedup_key="tripped",
        )
        return tripped_report()

    # ── 1.5 follower 出入金校正（2026-07-31 Wave 5）────────────────────
    # 必須在 perp_equity_view 取樣**之前**：樣本與 lifetime peak 先平移，
    # 本輪的取樣與回撤判定才建立在校正後的基準上。也必須在 risk-off 分支
    # 之前——`risk_controls_enabled=False` 時照跑，理由與下方「取樣與判定
    # 分開」相同：樣本照常累積，客戶哪天開啟風控，基準必須已經是對的。
    # 語意與 3.5 節 leader 中性化刻意不同：follower 回撤量的是交易損益，
    # 流量**永久**排除、不衰減（見 follower_flow.py 模組 docstring）。
    if settings.follower_flow_correction_enabled:
        # 時間源與本檔既有慣例一致（time.time，見 3.5 節）
        apply_follower_flows(root, adapter, ex.my_address, notifier,
                             now_ms=int(time.time() * 1000))

    # ── 2. 回撤判定（同一次 portfolio 回應的 current/peak）─────────────
    # 必須用 evaluate() 而非直呼 check_drawdown（killswitch.py 主迴圈接入接口）：
    # degenerate equity（peak<=0）的 warn 在 evaluate 內結構性內建，不靠這裡記得補。
    # ⭐⭐ 取樣與判定刻意分開（2026-07-30，風控總開關）：關閉風控時**只停止執法，
    # 不停止蒐證**——`perp_equity_view` 會續寫 7 天滾動樣本、`update_lifetime_peak`
    # 會續推高水位。理由：客戶哪天勾選啟用風控，回撤保護必須當場就有足夠樣本可用；
    # 若連取樣一起停掉，啟用後 `evaluate` 會判定「樣本覆蓋不足 ⇒ 保護尚未生效」並
    # 發 critical，等於開了也沒有保護，而畫面與設定檔都顯示已開啟。
    ev = perp_equity_view(adapter, ex.my_address, root)
    lifetime = update_lifetime_peak(root, ev.current)
    if not settings.risk_controls_enabled:
        # 保護不存在時必須留痕（工程原則 3），但**風控關閉是穩定狀態、不是事件**：
        # 每輪一則會變成每天數百則洗版共用頻道，而 notifier 撞上 429 之後所有告警
        # 都送不出去。⭐ 2026-07-31 使用者裁決：**每個進程只發一次**（啟動時），
        # 不再定期重發——「這顆引擎沒有風控」是一個設定事實，適合看面板（心跳的
        # `risk.controls_enabled` 持續帶著它），不適合佔用告警通道。
        # 引擎重啟會再發一次，那是有意義的：重啟是風控姿態可能改變的時刻。
        if state.risk_off_warned_at is None:
            state.risk_off_warned_at = time.time()
            notifier.warn(
                "killswitch",
                "**風控已由錢包主人關閉**：回撤 kill switch 與成本熔斷器均不執法"
                "（權益取樣仍持續，啟用後立即可用）。"
                f"目前 perp 淨值 {ev.current}｜7 天窗高水位 {ev.recent_peak}"
                f"｜本提醒每個引擎進程只發一次；持續狀態請看營運面板",
                dedup_key="risk_controls_disabled",
            )
    else:
        cov = sample_coverage(root)
        status = evaluate(ev, settings, notifier, coverage=cov, lifetime_peak=lifetime)
        # ── 2.1 破線二次確認（2026-07-31 Wave 3；2026-08-01 第三批審查 F1/F2/O4 修正）
        # 出金若恰落在步驟 1.5 校正之後、上面取樣之前的縫隙，本輪是拿**未校正
        # 基準**在判回撤（幻影破線；total_drawdown 一旦 trip 會在恢復時清全期高水位，
        # 幻影 trip 等於白白重設基準）。
        # 修法：判定破線後、下面的 dd_breach critical 與 flatten **之前**，重呼
        # 一次校正＋重判——縫隙裡的流量落在 1.5 寫下的標記之後，重呼看得到；
        # exactly-once 由標記天然保證（1.5 已套用過的流量不會被再套一次）。
        #
        # ⭐ 已知殘留（F3，誠實標註）：本區塊攔得住的是 dd_breach critical 與
        # trip/flatten。evaluate 內建的 equity_total_drawdown critical 在上面
        # 一次判定時**已經發出**，幻影情境下救不回——它吃 TTL 去重、不觸發任何
        # 動作，可接受；要攔它需把該告警搬進 killswitch 的動作路徑，另案。
        #
        # ⭐ fail-closed 方向（O4）：二次確認的任何失敗都不得阻止 trip——
        #   - 取數失敗被 apply_follower_flows 內部吞成 warn → 標記與基準皆不動
        #     → 下面的門檻（樣本檔無變化）不成立 → 維持原判、照常 trip；
        #   - 重算／重判拋例外 → 外層 except 收束成 warn（dedup）＋**沿用原
        #     status 照常進 trip 路徑**。IO 例外不得在 critical/trip 之前炸掉
        #     本輪（炸掉＝本輪不 trip、破線期間多跑一輪交易，方向 fail-open）。
        #
        # ⭐ 重判不重取樣（F1）：重判走 recompute_view（不重讀 AV、不 append）。
        # perp_equity_view 每呼叫必 append 一筆 current（低點），樣本檔只有
        # 1 筆歷史時（trip 後 reset 重建的頭幾輪——正是二次回撤最可能的時候），
        # 重判那筆會讓樣本數跨過 wick-guard 門檻、peak 從最高值降級成次高值，
        # **真**破線被洗掉（fail-open）。
        #
        # ⭐ recheck 窗上界＝樣本檔最新一筆的 ts（＝步驟 2 AV 快照當下），不是
        # fresh time：晚於 AV 快照的流量尚未反映在 current 裡，本輪套了會拿
        # 「已含流量的基準」對「未含流量的 current」混判——留給下一輪 step 1.5
        # （current 與基準的因果一致；marker 的 max clamp 已保證不倒退）。
        #
        # 只有校正**真的落地**（樣本檔內容改變）才重判；樣本檔是正確的門檻訊號：
        # apply 內 _shift_samples 先於 _shift_lifetime_peak 且失敗即中止，
        # 而 breach 當輪樣本檔必非空（步驟 2 剛 persist 過 current）。
        # 已接受的副作用（頻率＝breach 事件，非每輪）：多一次 get_ledger_flows。
        if status.breached and settings.follower_flow_correction_enabled:
            try:
                samples_path = root / SAMPLES_RELPATH
                samples = _load(samples_path)
                if samples:
                    before = samples_path.read_bytes()
                    recheck_now_ms = int(max(ts for ts, _ in samples) * 1000)
                    apply_follower_flows(root, adapter, ex.my_address, notifier,
                                         now_ms=recheck_now_ms)
                    after = (samples_path.read_bytes()
                             if samples_path.exists() else None)
                    if after != before:
                        ev = recompute_view(root, ev.current)
                        lifetime = update_lifetime_peak(root, ev.current)
                        cov = sample_coverage(root)
                        status2 = evaluate(ev, settings, notifier, coverage=cov,
                                           lifetime_peak=lifetime)
                        if status2.breached:
                            # 校正後仍破線＝真虧損（或校正不足以翻案）：用校正後
                            # 的較準數字進既有路徑（critical 的數字、ARM payload）。
                            status = status2
                        else:
                            notifier.warn(
                                "killswitch",
                                f"回撤破線經二次校正判定為出入金造成"
                                f"（校正後 current={status2.current} "
                                f"peak={status2.peak} "
                                f"dd={status2.drawdown_pct}），本輪不觸發熔斷",
                                dedup_key="dd_breach_averted",
                            )
                            status = status2  # not breached → 本輪照常續行
            except Exception as e:  # noqa: BLE001 — fail-closed：失敗沿用原判照常熔斷
                notifier.warn(
                    "killswitch",
                    f"破線二次確認失敗（{e!r}），沿用原判定照常進入熔斷路徑"
                    f"（fail-closed；本則之後的 dd_breach critical 數字為未校正值）",
                    dedup_key="dd_recheck_failed",
                )
        if status.breached:
            notifier.critical(
                "killswitch",
                f"回撤 {status.drawdown_pct} 超過上限 {settings.max_drawdown_pct}"
                f"（current={status.current} peak={status.peak}）",
                dedup_key="dd_breach",
            )
            if settings.flatten_on_breach:
                my_positions = {p.coin: p for p in adapter.get_positions(ex.my_address)}
                # ⭐ reason 必須明講是哪一道閘（審查 F1）：兩者解鎖時的差別是要不要清
                # 全期高水位（絕對底線清、滾動窗不清；2026-09-29 起兩者都走冷靜期自動恢復）。
                trip(ex, my_positions, notifier, root, status,
                     reason=(REASON_TOTAL_DRAWDOWN if status.basis == "lifetime"
                             else REASON_ROLLING_DRAWDOWN))
            return tripped_report()

    # ── 2.5 成本熔斷器（計畫 D8 的優先序在此結構性成立）─────────────────
    # `leader 撤銷` > `kill switch（回撤）` > `成本熔斷器`。前兩者一旦成立，
    # 上面兩段已經 return，走不到這裡——優先序不是靠註解約定，是靠位置。
    # 成本熔斷器是最輕的一道：只把 no_new_exposure 交給下游（停開新倉、
    # reduce-only 照常），不自己平倉、不覆寫前兩者的行為。
    #
    # ⭐⭐ 同基準（D2）：分母用**這一輪、這一次讀取**的 `ev.current`
    # ——就是上面回撤判定用的同一個 perp accountValue（`perp_equity_view` 的產出）。
    # 絕不改成 my_state.account_value 或 adapter.get_equity_view()：後者含 spot，
    # 分母灌水會讓換手率被低估、保護靜默失效（findings F1 同型問題）。
    # 也不要在這裡重讀一次 get_account_value：同源但不同輪，仍是混基準。
    cost = evaluate_cost(adapter, ex.my_address, ev, settings, notifier, root)
    if cost.escalate:
        # D6 累犯升級：滾動 24h 內反覆觸發 ⇒ 交給 kill switch（需人工 re-arm）。
        # 刻意重用 killswitch.trip 而非另寫收尾（同 leader_revoked 的理由：
        # 兩套實作必然漂移，而漂移的那套只在真出事時才被執行到）。
        #
        # ⭐ 2026-07-19 裁決：升級**必須比照上面的回撤路徑尊重 flatten_on_breach**。
        # 升級的語意是「把事情交給更重的那道閘」，那就該用那道閘的規則；若成本這道
        # 最輕的閘可以繞過操作者明確關掉的設定，等於最輕的閘擁有最重的權限，而且
        # 是回撤路徑做不到的事（D8 說成本熔斷器不得覆蓋前兩者的行為）。
        # 兩條路徑的形狀刻意寫成一樣：`if flatten_on_breach: trip(...)` → 一律
        # `return tripped_report()`（停止本輪所有交易動作），差別只在要不要強制平倉。
        if settings.flatten_on_breach:
            my_positions = {p.coin: p for p in adapter.get_positions(ex.my_address)}
            trip(ex, my_positions, notifier, root,
                 DrawdownStatus(current=ev.current, peak=ev.recent_peak,
                                drawdown_pct=Decimal("0"), breached=False),
                 reason=REASON_COST_BREACH)
        else:
            # 不 trip ⇒ 沒有 ARM 檔、沒有 trip 內建的總結 critical，這則告警是本情境
            # 唯一的留痕，不得省（工程原則 3）。也提醒操作者：沒鎖檔就沒有人工
            # re-arm 這道關卡，只要觸發記錄還在滾動窗內，每一輪都會停在這裡。
            notifier.critical(
                "costbreaker",
                f"**成本熔斷累犯升級**（滾動 24h 內第 {cost.breach_count} 次觸發）"
                f"｜本輪起停止所有交易動作"
                f"｜`flatten_on_breach=False`，故**未**強制平倉、**未**鎖死交易"
                f"（與回撤路徑同一規則）——既有部位仍在市場上，請人工處置",
                dedup_key="cost_escalate_no_flatten",
            )
        return tripped_report()

    # ── 2.6 owner 暫停旗標（Task 15 kill switch 第一級）──────────────────
    # ⭐ 與成本熔斷器共用**同一個** `no_new_exposure` 旗標（工程原則 1：一個「只減
    # 不開」的語意只有一個實作，見 orders.py/positions.py 的 `no_new_exposure`
    # docstring）——跳過新開倉與加倉，**放行**跟隨 leader 的減倉/平倉與既有風控
    # 動作（reduce-only 全平、撤單）。`settings.paused` 由呼叫端（run_copytrade.
    # cycle()）讀 `FILET_EXCHANGE_DIR/<addr>/pause.json` 後疊上 CopySettings
    # （IO 錯誤 fail-safe 視為 paused，見 filet/pause_flag.py），不在本函式內讀檔
    # ——run_cycle 不知道交換目錄在哪，讀檔的責任留在呼叫端（分層一致）。
    no_new_exposure = cost.breached or settings.paused

    # ── 3. leader / my 狀態讀取 ────────────────────────────────────────
    leader = settings.leader_address
    leader_orders = adapter.get_open_orders(leader)
    leader_positions = {p.coin: p for p in adapter.get_positions(leader)}
    leader_state = adapter.get_account_state(leader)

    # leader 權益＝倍率分母的唯一產生點（plan 2026-11-22 T2）。無法判定 → 本輪零交易
    # 動作＋critical；**必須在任何 ex 寫入之前**返回，且絕不退回 perp accountValue／0
    # 繼續算（那正是 2026-11-22 事故的來源）。kill switch／成本熔斷（第 1–2.5 節）已在
    # 上面照常執行；網路類例外照既有讀取的方式往外拋給 main_loop 計連續錯誤。
    # D10：只算引擎會鏡射的永續倉位與掛單（現貨單、現貨／非預設 dex 倉位不算曝險）。
    leader_has_exposure = leader_has_mirrorable_exposure(leader_positions, leader_orders)
    try:
        leader_eq = read_leader_equity(
            adapter, leader, now_ms=int(time.time() * 1000),
            leader_has_exposure=leader_has_exposure)
    except LeaderEquityUnavailable as e:
        notifier.critical(
            "leader_equity",
            f"leader 權益無法判定（{e.reason}），本輪零交易動作",
            dedup_key="leader_equity_unavailable",
        )
        return CycleReport(reconcile=_EMPTY_RECONCILE, safety_net={"skipped": True},
                           scale=Decimal("0"),
                           skip_detail=f"leader 權益無法判定：{e.reason}")

    my_orders = ex.get_open_orders()  # 經 ex：dry 讀虛擬簿、live 讀交易所
    my_positions = {p.coin: p for p in adapter.get_positions(ex.my_address)}
    my_state = adapter.get_account_state(ex.my_address)

    # ── 3.5 leader 申贖流量中性化（vault leader，預設關）────────────────
    # vault 的 accountValue 會被 depositor 申贖被動改變 → scale 分母跳動 → 跟單
    # churn。開啟時把 decay 窗內的流量按線性衰減權重從分母扣除（純數學在
    # leader_flow.py）。關閉時**完全不呼叫** get_ledger_flows——零行為變動。
    # adjusted 只取代 compute_scale_factor 的 leader_equity 參數（scale 與
    # max_target_leverage 的 eff_lev 在該函式內共用同一分母，自動同源——工程
    # 原則 1）；其餘用途（target_notional 等）不變。raw 與第 4 節的波動權重參數同樣
    # 取自 `leader_eq.value`（交易所帳戶總值，唯一產生點）。
    leader_equity = leader_eq.value
    if settings.leader_flow_neutralization_enabled:
        raw = leader_eq.value
        # 時間源與本檔既有慣例一致（time.time，見 risk_off_warned_at）——不混時間源
        now_ms = int(time.time() * 1000)
        decay_ms = int(settings.flow_decay_hours * Decimal(3_600_000))
        try:
            # basis="total"（D9）：分母是帳戶總值，spot↔perp 內部劃轉不改變總值，
            # 不得被當成流量從分母扣除（否則倍率被放大——與原事故同形）。
            flows, unknown = adapter.get_ledger_flows(
                leader, now_ms - decay_ms, basis="total")
        except Exception as e:  # noqa: BLE001 —— 取數失敗是降級不是熔斷，本輪退回 raw
            notifier.warn(
                "leader_flow",
                f"leader 申贖流量取數失敗（{e!r}），本輪退回未中性化分母",
                dedup_key="leader_flow_fetch_failed",
            )
        else:
            # 解讀段自己的 try：同一筆髒 ledger 資料（例如 unknown 含 None 讓
            # join 炸、flows 帶壞值讓 adjusted 炸）在 36h 窗內每輪都在——若例外
            # 逃出 run_cycle，連續錯誤計數會把 main_loop 推到 SystemExit 停機。
            # 解讀失敗與取數失敗同級：降級（本輪退回 raw）＋ warn，不是熔斷。
            try:
                if unknown:
                    notifier.warn(
                        "leader_flow",
                        f"leader ledger 出現白名單外型別：{', '.join(unknown)}——"
                        f"中性化的恆等式基礎可能不成立，請人工核對",
                        dedup_key="leader_flow_unknown_types",
                    )
                adj = adjusted_leader_equity(raw, flows, now_ms, decay_ms)
                if adj <= 0 < raw:
                    # 幻影歸零防護：中性化是「計算產物」，不得觸發 scale=0 的全平
                    # 語意（讀不到錢 ≠ 錢虧光——工程原則，事故 #4 同型）。
                    notifier.critical(
                        "leader_flow",
                        f"中性化後分母 {adj} ≤ 0 而 raw={raw} > 0——流量資料可疑，"
                        f"本輪退回未中性化分母（拒絕以計算產物觸發 scale=0）",
                        dedup_key="leader_flow_nonpositive",
                    )
                else:
                    leader_equity = adj
            except Exception as e:  # noqa: BLE001 —— 解讀失敗是降級不是熔斷
                leader_equity = raw
                notifier.warn(
                    "leader_flow",
                    f"leader 申贖流量解讀失敗（{e!r}），本輪退回未中性化分母",
                    dedup_key="leader_flow_interpret_failed",
                )

    # ── 4. weight / scale ─────────────────────────────────────────────
    if settings.volatility_weight_enabled:
        daily = adapter.get_daily_abs_pnl(leader)
        vol = compute_volatility_stats(daily, leader_eq.value)
        weight = position_weight(settings, vol)  # vol=None（資料不足）→ 不縮，安全預設
    else:
        weight = position_weight(settings, None)
    fresh_scale = compute_scale_factor(
        leader_equity=leader_equity,      # 分母：leader_eq.value＝交易所帳戶總值（中性化
                                          # 開啟時為其流量調整值，見 3.5 節）
        my_equity=my_state.account_value,  # 分子：follower 的 perp accountValue。與分母
                                          # 不同來源是刻意的（recon §2、plan R7）
        target_notional=leader_state.total_ntl_pos,
        settings=settings,
        weight=weight,
    )
    # 倍率鎖定（plan 2026-11-22 T2b／D7）：leader 沒有動作的期間沿用上一次的倍率，
    # 分母／分子的行情漂移不得讓 follower 調倉或重掛單。此後所有用到倍率的地方
    # （sync_open_orders、sync_positions、CycleReport.scale）一律用鎖定後的 `scale`，
    # 不得再碰 `fresh_scale`。unavailable 提前返回發生在這段之前，不會動到鎖定值。
    # D8：槓桿上限生效（有效槓桿＝leader_state.total_ntl_pos ÷ leader_equity，與
    # sizing.compute_scale_factor 的 eff_lev 同一算式、同一個 `leader_equity` 變數）時，
    # 鎖定不得凍結縮倉方向——apply_latch 在新倍率較小時重算（只縮不放）。
    cap_binding = (settings.max_target_leverage > 0 and leader_equity > 0
                   and leader_state.total_ntl_pos / leader_equity
                   > settings.max_target_leverage)
    scale, state.scale_latch = apply_latch(
        fresh_scale, state.scale_latch, leader=leader.lower(),
        fingerprint=leader_fingerprint(leader_positions, leader_orders),
        key=settings_key(settings),
        follower_has_exposure=bool(my_positions) or bool(my_orders),
        cap_binding=cap_binding)

    # ── 5. protected（M1：holding protection 預設關 → 空集合）──────────
    protected: frozenset[str] = frozenset()
    if settings.holding_protection_enabled:
        # M1 資料源缺口：anti_holding_flags 需要 fills 的 startPosition 欄位，
        # 現行 UserFill 型別未攜帶——大聲告警而非靜默假裝有保護（工程原則 3）。
        notifier.warn("protection",
                      "holding_protection_enabled=true 但 M1 尚無資料源支援，"
                      "本輪以無保護執行", dedup_key="hp_unsupported")

    # 槓桿雙源（2026-07-25 首航 CRIT 修法）：持倉幣用 leader 部位欄位（本輪已在手，
    # 免額外查詢）；map 查無的幣（leader 空手純掛單——首航盲區本體）由 fallback 查
    # activeAssetData 補缺（空手幣也查得到帳戶現行設定）。刻意**不做**持倉幣的雙源
    # 交叉驗證——省每輪 N 次查詢；兩源同出交易所帳戶狀態，分歧只可能是快照時差。
    leverage_by_coin = {c: (p.leverage, p.is_cross) for c, p in leader_positions.items()}

    def _leader_leverage(coin: str) -> tuple[int, bool]:
        return adapter.get_active_asset_leverage(leader, coin)

    # ── 6. A 段掛單對帳 + B 段部位安全網 ──────────────────────────────
    def _safety_net() -> dict:
        # live 時重抓我方部位（A 段的撤掛/成交可能已改變部位——hl orders.py:338-340
        # 語意，重抓是 callable 自己的責任）；dry 沿用本輪快照。
        pos = ({p.coin: p for p in adapter.get_positions(ex.my_address)}
               if ex.live else my_positions)
        return sync_positions(
            ex, leader_positions, pos, scale,
            settings=settings, notifier=notifier, protected=set(protected),
            size_decimals=ex.get_size_decimals, mids=adapter.get_all_mids(),
            no_new_exposure=no_new_exposure,
        )

    report = sync_open_orders(
        ex, leader_orders, my_orders, my_positions, scale,
        settings=settings, notifier=notifier, state=state, live=ex.live,
        protected=set(protected), no_new_exposure=no_new_exposure,
        leverage_by_coin=leverage_by_coin,
        leverage_fallback=_leader_leverage,
        safety_net=_safety_net,
    )

    # ── 7. 本輪新出現的 skip_trigger → warn（per-coin dedup）──────────
    skip_coins = sorted({r.coin for r in ex.records[records_start:]
                         if r.kind == "skip_trigger"})
    for coin in skip_coins:
        notifier.warn(
            "orders",
            f"[M1 限制] {coin} 出現不支援的 trigger 單型態，已跳過",
            dedup_key=f"skip_trigger:{coin}",
        )
    return report


def _seconds_until_next_interval(now_ts: float, interval_s: int) -> float:
    """距離下一個 interval 邊界的秒數（對齊邊界；port hl main.py:122-126 一般化）。"""
    return max(1.0, interval_s - (now_ts % interval_s))


def _minute_key(dt: datetime) -> tuple:
    """「年月日時分」鍵，同一分鐘內不重跑（1:1 hl main.py:129-131）。"""
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute)


def main_loop(mk_cycle: Callable[[], CycleReport], settings: CopySettings,
              notifier: Notifier, *, clock=time.time, sleep_fn=time.sleep,
              now_fn=datetime.now) -> None:
    """固定間隔主迴圈。

    - 對齊 interval 邊界醒來；minute-key 防同一分鐘重跑（hl main.py:122-131）。
    - 連續錯誤 >= settings.max_consecutive_errors → notifier.critical + SystemExit(1)
      （hl main.py:291-292,351-363）；任一輪成功即歸零。
    - tripped 的輪次不算錯誤也不停迴圈——killswitch 短路由 run_cycle 內部處理，
      re-arm 後（人工刪 ARM_FILE）迴圈自動恢復交易。例外：owner_close 終態
      （`report.halt_engine=True`，裁決 D1/D5）——引擎發完最後一則通知即正常
      返回（exit 0），不再繼續排程；unit 為 `Restart=on-failure`，不會被拉起。
    - KeyboardInterrupt → 通知後正常返回。
    """
    consecutive_errors = 0
    last_key: tuple | None = None
    try:
        while True:
            now = now_fn()
            key = _minute_key(now)
            if key != last_key:
                last_key = key
                try:
                    report = mk_cycle()
                    consecutive_errors = 0
                    if getattr(report, "halt_engine", False):
                        notifier.info("loop", "引擎已依 owner_close 終態結束")
                        return
                except Exception as e:  # noqa: BLE001 —— 熔斷計數層，KeyboardInterrupt/SystemExit 不攔
                    consecutive_errors += 1
                    logger.error("同步錯誤 (%d/%d): %s", consecutive_errors,
                                 settings.max_consecutive_errors, e, exc_info=True)
                    if consecutive_errors >= settings.max_consecutive_errors:
                        notifier.critical(
                            "loop",
                            f"連續 {consecutive_errors} 次同步失敗（最後錯誤：{e!r}），"
                            f"引擎停止，需人工介入",
                        )
                        raise SystemExit(1) from e
            sleep_fn(_seconds_until_next_interval(clock(), settings.interval_s))
    except KeyboardInterrupt:
        notifier.info("loop", "使用者中斷，引擎停止")
