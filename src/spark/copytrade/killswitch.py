"""回撤 kill switch（spec T3.1）：鎖檔 → 撤全部掛單 → reduce-only 全平 → 告警。

設計拍板（不得放寬）：
- `flatten_on_breach` 預設開（CopySettings，拍板 #2）。
- re-arm＝**人工**刪除 ARM_FILE（`var/copytrade/killswitch.tripped`）。
  ⚠️ **2026-07-30 使用者裁決放寬**：新增 `auto_rearm_if_cooled_down()`，冷靜期
  （`COPY_RISK_COOLDOWN_HOURS`，預設 12 小時）屆滿後自動刪 ARM 檔恢復跟單。
  理由是保留客戶該有的權力——保護要提供，但不該把客戶鎖在門外。放寬僅限該函式，
  且它對三種情形仍然 fail-closed（reason 不可恢復、時間戳讀不到、刪檔／清高水位失敗）；
  `trip()` 本身完全不變。詳見該函式 docstring。
  ⚠️ **2026-07-30 第二次放寬**：新增 `manual_rearm()`，客戶以錢包簽章授權即可
  **立即**解除鎖定（不必等冷靜期）。驗章在 `spark.filet.risk_settings_apply`，
  ARM 檔的判定與刪除全在本模組（誰擁有鎖，誰負責開鎖）。兩條恢復路徑共用同一份
  「哪些 reason 可以恢復」判定（`rearm_allowed_for`），且各自都要求「請求晚於熔斷」
  或「冷靜期已過」——`trip()` 仍然完全不變。
  ⚠️ **2026-09-29 第三次放寬**（使用者裁決：客戶是懶人投資法，不會回來簽章）：
  `total_drawdown` 進 `_AUTO_REARM_REASONS` 並於解鎖時清全期高水位；殘留暴險不再擋
  自動恢復；冷靜期地板 2 小時（`config.effective_cooldown_hours`），不再有 0。
  語意收斂為「要嘛不熔斷，熔斷了就等冷靜期自動跟回去」。`manual_rearm()` 保留為
  快速通道，`trip()` 不變。
- 門檻語意對照線上引擎 hl-copytrader/main.py:176：`drawdown > max` 嚴格大於才觸發。
- **Lock-first**：trip 進場先寫 preliminary ARM 檔再動手——flatten 中途 process 被殺，
  重啟後 is_tripped 仍為 True，絕不因鎖檔沒落地而照常交易。鎖不住（ARM 寫入 OSError）
  → critical＋上拋、不動手：沒鎖就平倉，重啟後引擎會照常跟單重新開倉，比不平更糟。

主迴圈接入接口（Task 12 的 run_cycle 實作；本模組只提供積木）：
    cycle 開頭 `is_tripped(root)` → True 則本輪只讀報狀態（＋每小時一次 critical 提醒），
    不做任何交易動作；False 則 `evaluate(perp_equity_view(adapter, addr, root), settings, notifier)`
    （**必須用 evaluate() 而非直呼 check_drawdown**——degenerate equity 的 warn 在
    evaluate 內結構性保證）→ breached 且 settings.flatten_on_breach → `trip(...)`。

重試語意（工程原則 2/5）：trip 內的冪等呼叫（get_open_orders 讀取、reduce-only 平倉）
一律經 `spark.resilience.run` 單一邊界（重用，不另建 try/except 叢林；close 整包重試
會連帶重試其內部的 mid 讀取）。重試耗盡或語意錯誤即終態——記錄、critical、繼續
下一個動作，此層絕不無限重試；殘留暴險交由人工處置（ARM_FILE 已鎖死交易）。

持久證據層（M1）：trip 內每則 critical 同步 append 至 `var/copytrade/alerts.log`
（時間戳＋訊息）——「大聲」不能只等於 Telegram uptime，通知端掛掉時本地仍有證據。

緊急平倉滑價（2026-07-19 已裁決並實作）：本模組平倉一律以 `emergency=True` 呼叫
`ExecutorPort.close_reduce_only`，走 `CopySettings.flatten_slippage`（預設 0.30，
`COPY_FLATTEN_SLIPPAGE` 可調）而非一般跟單用的 `slippage`（0.05）。理由：一般平倉
未成交只是下一輪再試，緊急平倉未成交＝保護整個失效、部位繼續曝險。IOC 限價語意是
「可接受的最差價」而非「成交在該價」——寬頻寬只確保跳空時仍能出場，不等於接受該幅度虧損。
仍可能未成交（如市場暫停），該情形如實記入 failures 並 critical。
"""
from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterable

from spark.copytrade.config import CopySettings, effective_cooldown_hours
from spark.copytrade.costbreaker import reset_log as reset_cost_log
from spark.copytrade.equity import (
    LIFETIME_PEAK_RELPATH,
    SAMPLES_RELPATH,
    reset_lifetime_peak,
    reset_samples,
)
from spark.copytrade.executor import ExecutorPort
from spark.copytrade.notifier import Notifier
from spark.exchange.base import EquityView, Position
from spark.resilience import run as resilient_run

logger = logging.getLogger(__name__)

ARM_FILE_RELPATH = Path("var/copytrade/killswitch.tripped")
ALERTS_LOG_RELPATH = Path("var/copytrade/alerts.log")


@dataclass(frozen=True)
class DrawdownStatus:
    current: Decimal
    peak: Decimal
    drawdown_pct: Decimal
    breached: bool
    # ⭐ 觸發的是哪一道閘（2026-07-30）：`"rolling"`＝7 天滾動窗、`"lifetime"`＝
    # 自開始跟單以來的絕對底線。兩者解鎖時的差別（2026-09-29 起）只剩「要不要清
    # 全期高水位」：絕對底線解鎖＝以當下權益為新基準；滾動窗解鎖不動高水位。
    basis: str = "rolling"


def check_drawdown(ev: EquityView, max_dd_pct: Decimal) -> DrawdownStatus:
    """純函式回撤判定。drawdown = (peak - current) / peak；`drawdown > max` 才觸發。

    同源不變量（工程原則 1）：ev.current 與 ev.recent_peak 必須同源同單位——引擎路徑
    由 `perp_equity_view()` 保證（同一欄位 perp accountValue 的即時值與滾動樣本最大值）。
    呼叫端不得拿不同來源（例如一邊 portfolio 一邊 marginSummary）拼一個 EquityView 進來。

    peak <= 0（新帳戶無歷史、或 portfolio 回應異常）→ drawdown=0、breached=False；
    這是「無資料」不是「安全」——warn 由 `evaluate()` 結構性保證。引擎呼叫端一律走
    evaluate()，不要直呼本函式（本函式保持純函式、不做 IO，供測試與 evaluate 使用）。
    """
    if ev.recent_peak <= 0:
        return DrawdownStatus(current=ev.current, peak=ev.recent_peak,
                              drawdown_pct=Decimal("0"), breached=False)
    dd = (ev.recent_peak - ev.current) / ev.recent_peak
    return DrawdownStatus(current=ev.current, peak=ev.recent_peak,
                          drawdown_pct=dd, breached=dd > max_dd_pct)


def evaluate(ev: EquityView, settings: CopySettings, notifier: Notifier,
             *, coverage=None, lifetime_peak: Decimal | None = None) -> DrawdownStatus:
    """回撤判定＋degenerate／覆蓋不足／慢速底線的結構性告警出口。

    **Task 12 run_cycle 必須用本函式，而非直呼 check_drawdown**——三種告警都在這裡發，
    不靠呼叫端記得補：
    1. peak<=0 的 degenerate warn（dedup_key="equity_degenerate"）
    2. 樣本覆蓋不足 → **critical**（findings F1/C1：空樣本會讓 drawdown 恆 0，
       「無資料」偽裝成「無回撤」；此時回撤保護實質不存在，必須大聲）
    3. 慢速絕對底線（findings F1/C2）：7 天窗只量虧損速度，慢跌可繞過；
       以 lifetime_peak 為基準的回撤超過 max_total_drawdown_pct 即判 breached
    """
    status = check_drawdown(ev, settings.max_drawdown_pct)
    if ev.recent_peak <= 0:
        notifier.warn(
            "killswitch",
            f"權益資料 degenerate（peak={ev.recent_peak}）——回撤判定停用"
            f"（breached=False），請檢查資料源",
            dedup_key="equity_degenerate",
        )
    if coverage is not None and not coverage.sufficient:
        notifier.critical(
            "killswitch",
            f"**回撤保護尚未生效**：樣本覆蓋 {coverage.count} 筆／最舊 "
            f"{coverage.oldest_age_s / 60:.0f} 分鐘"
            f"{'（樣本檔讀取失敗！）' if coverage.read_error else ''}"
            f"——熔斷在覆蓋足夠前不會觸發，請勿據 drawdown 數字判斷風險",
            dedup_key="equity_coverage_insufficient",
        )
    if (lifetime_peak is not None and settings.max_total_drawdown_pct > 0
            and lifetime_peak > 0):
        total_dd = (lifetime_peak - status.current) / lifetime_peak
        if total_dd > settings.max_total_drawdown_pct:
            notifier.critical(
                "killswitch",
                f"**慢速絕對底線觸發**：自開始跟單以來回撤 {total_dd}"
                f"（高水位 {lifetime_peak} → {status.current}）"
                f"超過上限 {settings.max_total_drawdown_pct}",
                dedup_key="equity_total_drawdown",
            )
            status = replace(status, drawdown_pct=total_dd, breached=True,
                             basis="lifetime")
    return status


def is_tripped(root: Path) -> bool:
    """ARM_FILE 存在即 tripped。root 為專案根（ARM_FILE 相對路徑掛在其下）。"""
    return (root / ARM_FILE_RELPATH).exists()


# ── 觸發原因（ARM payload 的 `reason`）與各自的恢復語意 ────────────────────
# ⚠️⚠️ **空字串不屬於任何一張清單**——這是 2026-07-30 獨立審查 F1 的修正。原本
# `""`（呼叫端沒傳 reason）被當成「回撤觸發、可自動恢復」，於是 `scripts/panic.py`
# 的營運端緊急停機（它不傳 reason）會在冷靜期後自己解鎖，客戶還能在一分鐘內按掉它；
# （殘留暴險自 2026-09-29 起刻意允許自動恢復，見 auto_rearm_if_cooled_down）。
# 現在每一條 trip 路徑都必須**明講**自己是什麼，說不出來的只能人工處理。
REASON_ROLLING_DRAWDOWN = "drawdown"          # 7 天滾動窗：跌得太快
REASON_TOTAL_DRAWDOWN = "total_drawdown"      # 絕對底線：自開始跟單以來虧太多
REASON_COST_BREACH = "cost_breach"            # 成本熔斷累犯升級
REASON_LEADER_REVOKED = "leader_revoked"      # 治理動作（平台撤銷 leader）
# ⭐ 2026-08-28（Task 15 kill switch 第二級）：owner 自己簽章要求「平倉並撤銷」。
# 與 `leader_revoked` 同一個恢復語意——**不進任何 rearm 清單**：owner 已經明確
# 選擇退出這顆引擎，不該有冷靜期自動恢復、也不該有「立即恢復跟單」的自助解鎖
# （那支簽章的域與這裡完全不同，見 filet/close_all.py）。恢復只能是人工
# re-arm（見 deploy/RUNBOOK.md 新增節）。
REASON_OWNER_CLOSE = "owner_close"
# ⭐ 2026-12-24（plan 2026-12-24-agent-expiry-renewal，U5／D13）：代理授權到期前
# 15 分鐘引擎自動平倉停跟。授權過期後引擎無法下單，既有部位就沒人管；所以在最後
# 15 分鐘先走既有的 trip（撤單→reduce-only 全平→鎖死）。
# 恢復語意（刻意與上面三種都不同）：**不進** `_AUTO_REARM_REASONS`／`_MANUAL_REARM_REASONS`
# ——冷靜期過了不解鎖（授權仍然是快到期的那一把，解了只會立刻再平倉或在到期後無人管理）、
# 客戶的「立即恢復跟單」也不解鎖（那顆按鈕解不了授權問題）。唯一的解法是續簽，
# 由 `rearm_after_agent_renewal` 在引擎親眼看到鏈上新的、遠期的授權之後刪鎖。
REASON_AGENT_EXPIRY = "agent_expiry"

# 冷靜期屆滿可**自動**恢復的原因。
# ⚠️ 2026-09-29 使用者裁決（推翻 2026-07-30 審查 F2）：`total_drawdown` 也進本清單。
# 理由：客戶是懶人投資法，放著不會再進來簽任何東西；絕對底線若只能簽章解鎖，等於
# 把客戶永久鎖在門外。代價（已知情接受）：全期高水位隨每次絕對底線熔斷重設，
# 理論上每個冷靜期可再虧一次 40%。清高水位的動作在 `auto_rearm_if_cooled_down` 內。
_AUTO_REARM_REASONS = (REASON_ROLLING_DRAWDOWN, REASON_COST_BREACH, REASON_TOTAL_DRAWDOWN)

# 客戶**親自簽章**可以恢復的原因：自 2026-09-29 起與自動清單相同（簽章只是「不想等
# 冷靜期」的快速通道）。保留兩個名字與 `manual` 參數：呼叫端語意不同、日後若再分岔
# 只改這一行。⚠️ 兩張清單都不含 `leader_revoked`（治理動作）、`owner_close`（owner 主動
# 退出）與 `""`（營運端緊急停機）。
_MANUAL_REARM_REASONS = _AUTO_REARM_REASONS


def rearm_allowed_for(reason: object, *, manual: bool = False) -> bool:
    """這個觸發原因可否被恢復。`manual=True` ＝客戶親自簽章的解鎖（清單較寬）。

    ⭐ 自動與人工共用同一個述詞、只差一個參數，不各自抄一份判定：抄一份的下場是
    有人在其中一條路徑加了新的 reason，另一條卻仍然放行／仍然擋著，而
    「leader 被撤銷卻能被恢復」這個方向是 fail-open（引擎回去跟一個已撤銷的 leader）。

    非字串（payload 被手改成別的型別）或空字串一律 False：判不出來就不恢復，
    方向與「ARM payload 讀不到就不恢復」一致（讀不到 ≠ 可以解鎖）。
    """
    allowed = _MANUAL_REARM_REASONS if manual else _AUTO_REARM_REASONS
    return isinstance(reason, str) and reason in allowed


def _read_arm_payload(arm_path: Path) -> tuple[str, str, float, bool] | None:
    """ARM 檔 → `(tripped_at 原字串, reason, tripped_at epoch 秒, 有無殘留暴險)`；
    讀不出來回 None。

    **單一解析點**（兩條恢復路徑共用）：`tripped_at` 是「冷靜期過了沒」與「這筆解鎖
    請求是不是在熔斷之後簽的」兩個比較的基準，兩處各解析一次就會有兩個答案，而
    其中一個答案正好是擋重放的那一半（工程原則 1）。
    """
    try:
        payload = json.loads(arm_path.read_text())
        tripped_at = payload.get("tripped_at")
        reason = payload.get("reason", "")
        # ⭐ 殘留暴險（審查 F1-B）：平倉失敗的 coin，或掛單清單根本沒讀到。
        # 2026-09-29 起它**不擋**任何恢復路徑（自動／簽章都放行），只用於揭露：
        # halt_status 給前端、auto_rearm 的恢復告警都要帶上它。
        residual = bool(payload.get("failures")) or bool(
            payload.get("orders_not_cancelled"))
        return tripped_at, reason, datetime.fromisoformat(tripped_at).timestamp(), residual
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return None


def halt_status(root: Path) -> dict | None:
    """目前的熔斷狀態摘要，供心跳發布給營運面板與客戶頁面；未熔斷 → None。

    ⭐ 為什麼要把 `reason` 發布出去（2026-07-30）：客戶頁面上的「立即恢復跟單」是一次
    真實的錢包簽章。`reason="leader_revoked"` 的鎖定**不可**由客戶自助解除
    （`rearm_allowed_for`），前端若不知道原因就只能讓他簽一份注定被拒的請求——
    白費一次簽名，而且失敗訊息出現在他按下之後，看起來像系統壞了。
    `resumable` 由 `rearm_allowed_for` 導出（**不是**前端自己比對字串），
    這樣「哪些原因可恢復」永遠只有一個定義點。

    ⚠️ 讀不到 ARM payload（檔在但內容壞掉）→ 回 `resumable=False` ＋ `reason=None`：
    判不出來就不宣稱可以恢復，與兩條恢復路徑的 fail-closed 方向一致。
    payload 內容不含任何簽章材料（見 `trip` 寫入的欄位），可安全進心跳。
    """
    arm_path = root / ARM_FILE_RELPATH
    if not arm_path.exists():
        return None
    parsed = _read_arm_payload(arm_path)
    if parsed is None:
        return {"tripped": True, "reason": None, "tripped_at": None,
                "residual_exposure": None, "resumable": False}
    tripped_at, reason, _, residual = parsed
    # `resumable` 回答的是「**客戶自己**能不能解」（頁面上那顆按鈕），所以用 manual
    # 語意：自 2026-09-29 起 manual 與 auto 清單相同，這裡用 manual 只是語意上對應那顆按鈕。
    # ⚠️ 殘留暴險**不影響** resumable（2026-07-31 使用者裁決，見 manual_rearm），
    # 但必須單獨揭露：客戶按那顆按鈕之前有權知道「熔斷時有部位沒平乾淨」。
    return {"tripped": True, "reason": reason, "tripped_at": tripped_at,
            "residual_exposure": residual,
            "resumable": rearm_allowed_for(reason, manual=True)}


# 「已確認帳戶清空」標記檔（R25）：引擎親自向交易所讀到「無部位且無掛單」之後才寫。
# 內容 `{"tripped_at": <該鎖的 tripped_at 原字串>, "confirmed_at": <ISO UTC>}`；以 `tripped_at`
# 綁定單一把鎖——上一把鎖留下的舊標記自然失效，不必刪。
EXPIRY_FLAT_MARK_RELPATH = Path("var/copytrade/agent_expiry_flat.json")

# R28：永久靜音必須建立在「跨輪次、連續多次」的正面讀取上，不是一次觀察。
# 引擎連續 `EXPIRY_FLAT_CONFIRM_READS` 輪（每次計入的讀取至少相隔 `EXPIRY_FLAT_CONFIRM_MIN_GAP_S`
# 秒）都向交易所讀到「無部位且無掛單」才寫標記；確認期間（尚無標記）鎖完成後
# `EXPIRY_FLAT_GRACE_S` 秒內的重複告警先安靜（見 `expiry_lock_quiet`）。
EXPIRY_FLAT_CONFIRM_READS = 3
EXPIRY_FLAT_CONFIRM_MIN_GAP_S = 30
EXPIRY_FLAT_GRACE_S = 300


def _read_json_dict(path: Path) -> dict | None:
    """讀 JSON 檔且必為 dict；讀不到／壞掉／不是 dict 一律 None（絕不 raise）。"""
    try:
        payload = json.loads(path.read_text())
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _complete_expiry_lock_tripped_at(root: Path) -> str | None:
    """鎖是 `reason == agent_expiry` 且 `phase == "complete"` → 回該鎖的 `tripped_at` 原字串，否則 None。"""
    payload = _read_json_dict(root / ARM_FILE_RELPATH)
    if payload is None:
        return None
    if payload.get("reason") != REASON_AGENT_EXPIRY or payload.get("phase") != "complete":
        return None
    tripped_at = payload.get("tripped_at")
    return tripped_at if isinstance(tripped_at, str) and tripped_at else None


def _flat_mark_matches(root: Path, tripped_at: str) -> bool:
    mark = _read_json_dict(root / EXPIRY_FLAT_MARK_RELPATH)
    return mark is not None and mark.get("tripped_at") == tripped_at


def expiry_flat_pending_tripped_at(root: Path) -> str | None:
    """`agent_expiry` 鎖已 `phase == "complete"`、但還沒有與該鎖 `tripped_at` 相符的「已確認清空」
    標記 → 回該鎖的 `tripped_at` 字串（呼叫端該去向交易所讀一次）；其餘（沒鎖、別種鎖、
    未完成、鎖檔讀不到、已有相符標記）→ None。絕不 raise。"""
    try:
        tripped_at = _complete_expiry_lock_tripped_at(root)
        if tripped_at is None or _flat_mark_matches(root, tripped_at):
            return None
        return tripped_at
    except Exception:  # noqa: BLE001 —— 判不出來就當作「不 pending」；靜音另有 agent_expiry_lock 把關
        logger.warning("expiry_flat_pending_tripped_at 判定失敗", exc_info=True)
        return None


def expiry_flat_check_pending(root: Path) -> bool:
    """`expiry_flat_pending_tripped_at(root)` 非 None（定義見該函式）。絕不 raise。"""
    return expiry_flat_pending_tripped_at(root) is not None


def mark_expiry_lock_flat(root: Path) -> bool:
    """引擎已向交易所讀到「無部位且無掛單」→ 寫標記檔（原子寫：tmp＋`os.replace`），回 True。

    只在 `expiry_flat_check_pending(root)` 為真時才寫；非 pending 或寫檔失敗（OSError）回
    False＋`logger.warning`，絕不 raise。**不改寫鎖檔本身。**
    """
    try:
        if not expiry_flat_check_pending(root):
            return False
        tripped_at = _complete_expiry_lock_tripped_at(root)
        if tripped_at is None:
            return False
        mark_path = root / EXPIRY_FLAT_MARK_RELPATH
        tmp_path = mark_path.with_name(mark_path.name + ".tmp")
        try:
            mark_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(
                {"tripped_at": tripped_at,
                 "confirmed_at": datetime.now(timezone.utc).isoformat()},
                ensure_ascii=False, indent=2) + "\n")
            os.replace(tmp_path, mark_path)
        except OSError as e:
            logger.warning("到期鎖清空標記寫入失敗（維持大聲路徑）: %r", e)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        # 刻意用 warning：本 repo 的 root logger 停在 WARNING，info 進不了 journald；
        # 這是「從此刻起靜音」的狀態轉換，必須有外部可查的紀錄（不寫 alerts.log，避免動到心跳告警計數）。
        logger.warning(
            "到期鎖清空標記已寫入（tripped_at=%s）：已連續 %d 輪向交易所確認無永續部位、無掛單，"
            "此後到期鎖定改為每日提醒、最多三則", tripped_at, EXPIRY_FLAT_CONFIRM_READS)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("mark_expiry_lock_flat 失敗", exc_info=True)
        return False


def agent_expiry_lock(root: Path) -> dict | None:
    """目前的鎖是「已平倉完成**且已向交易所確認帳戶清空**」的 `agent_expiry` 鎖 →
    回 `halt_status` 的 dict，否則 None。

    ⭐ 靜音只建立在交易所讀到的事實上（R25／第二輪審核 C1）：鎖檔是「我們做過什麼」的記錄，
    不是帳戶現況——單張撤單失敗、IOC 部分成交、快照之後才成交的掛單，鎖檔都長得像乾淨完成。
    所以除了 `reason == agent_expiry` 與 `phase == "complete"`（R24），還必須有
    **與該鎖 `tripped_at` 相符的標記檔**（`mark_expiry_lock_flat` 在引擎讀到無部位且無掛單
    之後寫）。標記讀不到／不是 dict／`tripped_at` 不符（上一把鎖的舊標記）→ None。
    沒鎖、別種鎖、`phase` 非 complete／缺鍵、鎖檔讀不到／不是 dict 一律 None
    （沿用 `owner_close_terminal` 的 fail-closed 先例）；呼叫端拿 None 就走改動前的大聲路徑。
    不動 `halt_status` 的回傳形狀（它進心跳）。
    """
    status = halt_status(root)
    if status is None or status.get("reason") != REASON_AGENT_EXPIRY:
        return None
    tripped_at = _complete_expiry_lock_tripped_at(root)
    if tripped_at is None or not _flat_mark_matches(root, tripped_at):
        return None
    return status


def expiry_lock_quiet(root: Path, *, now_s: float | None = None) -> bool:
    """到期鎖定期間，「每輪重複的 tripped／rearm_blocked 告警」是否該安靜。任何例外 → False（大聲）。

    回 True 若且唯若下列任一成立：
    (i)  `agent_expiry_lock(root) is not None`——已連續確認清空、標記已寫（該函式本身不改）；
    (ii) 確認期間的短暫安靜期（R28）：鎖是 `agent_expiry`、`phase == "complete"`、鎖檔的
         `residual_exposure` **恰為 False**（True 或 None 都不算）、`tripped_at` 能解析成帶時區
         的時間，且 `0 <= now_s − tripped_at <= EXPIRY_FLAT_GRACE_S`（`tripped_at` 在未來＝
         負值＝不算）。理由：正常平倉後要連讀三輪才寫標記，這段期間若每輪都發 `tripped`
         ／`rearm_blocked`，就會先吵一次使用者要求拿掉的兩則訊息。
    已知並接受：鎖檔沒有殘留旗標、但帳戶其實沒清空時，兩則訊息最多晚 `EXPIRY_FLAT_GRACE_S` 秒開始。
    不寫、不讀交易所；`agent_watch` 的三則上限與「已向交易所確認」文字仍只看 `agent_expiry_lock`。
    """
    try:
        if agent_expiry_lock(root) is not None:
            return True
        tripped_at = _complete_expiry_lock_tripped_at(root)
        if tripped_at is None:
            return False
        status = halt_status(root)
        if status is None or status.get("residual_exposure") is not False:
            return False
        tripped_dt = datetime.fromisoformat(tripped_at)
        if tripped_dt.tzinfo is None:
            return False
        now = time.time() if now_s is None else now_s
        age = now - tripped_dt.timestamp()
        return 0 <= age <= EXPIRY_FLAT_GRACE_S
    except Exception:  # noqa: BLE001 —— 判不出來就大聲
        logger.warning("expiry_lock_quiet 判定失敗，維持大聲", exc_info=True)
        return False


OWNER_CLOSE_ARCHIVE_RELPATH = Path("var/copytrade/owner_close_archive")


def owner_close_terminal(root: Path) -> dict | None:
    """ARM 檔為「owner_close 且 phase == complete」→ 回 payload dict（另加兩鍵：
    `residual: bool`＝有無殘留暴險，與 `_read_arm_payload` 同一個布林算式；
    `tripped_s: float | None`＝`tripped_at` 換算的 epoch 秒）；否則 None。

    ⚠️ fail-closed：ARM 不存在、JSON 壞掉、不是 dict、`reason` 不是 `owner_close`、
    或 `phase` 不是 `"complete"`（例如收尾中途崩潰停在 `flatten_in_progress`）——
    一律回 None，不宣稱終態。裁決 D1：終態判定只看 `reason`/`phase`，殘留暴險
    （`failures`／`orders_not_cancelled`）不影響終態本身，只影響 `residual` 這個鍵。

    ⭐ `tripped_s`（第二輪審查 C1，2026-09-08）：供 `CloseAllApplier.consume`
    與 auto-activate watcher 判定「這份請求／簽章是否晚於這次 owner_close」。
    epoch 取自 `_read_arm_payload`（本模組唯一的 ARM 解析點），此處只**另外**
    檢查 tzinfo（S1，2026-09-08 第三輪審查：措辭修正——`_read_arm_payload`
    本身不拒 naive（無時區）時間戳，它把 naive 當本地時間換算 epoch，這是
    它既有、別的呼叫端依賴的行為，不得改；本函式拿到它的結果後才另外判斷
    `tzinfo is None`，不是「造第二個解析點」）：naive 一律視同「讀不出」，
    `tripped_s=None`——把 naive 字串當 UTC（或任何固定時區）是一個看不見的
    假設，錯的方向會讓「簽在熔斷前」的重放請求被誤判成「晚於熔斷」
    （fail-open）。`tripped_at` 缺漏、非字串或解析失敗（`_read_arm_payload`
    回 None）同樣 → `tripped_s=None`。
    """
    arm_path = root / ARM_FILE_RELPATH
    if not arm_path.exists():
        return None
    try:
        payload = json.loads(arm_path.read_text())
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("reason") != REASON_OWNER_CLOSE:
        return None
    if payload.get("phase") != "complete":
        return None
    residual = bool(payload.get("failures")) or bool(payload.get("orders_not_cancelled"))
    tripped_s = None
    parsed = _read_arm_payload(arm_path)
    if parsed is not None and datetime.fromisoformat(parsed[0]).tzinfo is not None:
        tripped_s = parsed[2]
    return {**payload, "residual": residual, "tripped_s": tripped_s}


def last_owner_close_s(root: Path) -> float | None:
    """最近一次 owner_close 收尾的觸發時間（epoch 秒）；無歸檔或讀不出 → `None`。

    供 `CloseAllApplier.consume`（第二輪審查 C1）判定「這筆平倉並撤銷請求是否
    簽在上一次收尾之前」——用戶重新跟單之後，一份簽在上一次收尾之前的舊
    close_all 請求（殘留未清、或被重放）早已被那次收尾消化過，不該再觸發
    一次新的收尾（那會讓一份舊簽章意外平掉新一輪的部位）。

    取 `owner_close_history(root)`**所有可解析（aware）條目**的最大 epoch
    （W2/W3，2026-09-08 第三輪審查）——不是只看排序後的最後一筆：目錄名／
    payload 內容都可能被手動操作或衝突後綴打亂，若只挑最後一筆而那一筆恰好
    `tripped_at` 壞掉（naive、非字串、解析失敗），會整個回 `None`，白白丟掉
    其他筆仍然合法可用的歷史；改成掃全部、取可解析者的最大值，單一筆壞掉
    不擋其餘歷史提供的保護。每筆的判定條件不變：缺該欄位、非字串、naive
    （無時區，理由同 `owner_close_terminal` 的 `tripped_s`）或解析失敗 →
    該筆略過不計入。一筆都算不出（或無歸檔目錄）→ `None`（fail-closed：
    判不出「上一次收尾在何時」就不擋這筆請求，交給既有的驗章與
    `is_tripped` 短路把關，不會因為這條新檢查而多放行任何東西）。
    """
    hist = owner_close_history(root)
    epochs: list[float] = []
    for entry in hist:
        tripped_at = entry.get("tripped_at")
        if not isinstance(tripped_at, str) or not tripped_at:
            continue
        try:
            dt = datetime.fromisoformat(tripped_at)
        except ValueError:
            continue
        if dt.tzinfo is None:
            continue
        epochs.append(dt.timestamp())
    return max(epochs) if epochs else None


def archive_owner_close(root: Path, *, now: datetime | None = None) -> Path:
    """把 ARM、equity_lifetime_peak.json、equity_samples.json 搬進
    `OWNER_CLOSE_ARCHIVE_RELPATH/<tripped_at 去掉冒號>/` 並回傳該目錄。

    前置：`owner_close_terminal(root)` 非 None，否則 raise ValueError——歸檔動作
    不對非終態的 ARM 執行（呼叫端在搬走鎖檔之前必須先證明「這是一次完成的
    owner_close 收尾」，不是意外把仍在鎖著交易的 ARM 檔搬走）。

    目錄名優先用 payload 的 `tripped_at`；那個欄位讀不到（型別壞掉／空字串，
    理論上不該發生在已通過 `owner_close_terminal` 的 payload 上，但仍 fail-safe）
    時退回 `now`（未注入則用目前 UTC 時間）——與模組其餘函式的 `now_s`/`sleep_fn`
    可注入慣例一致，保留可測試性。

    缺 peak/samples 檔時略過不報錯（新帳戶可能還沒累積過樣本）。
    目錄名衝突（同一秒觸發兩次、或重跑測試）時加 `-2`、`-3` 後綴。

    ⚠️ W3（第二輪審查 2026-09-08）：**先搬 peak／samples，ARM 最後搬**——ARM
    是 `owner_close_terminal` 唯一認的閘門。若先搬 ARM 再搬 peak／samples，
    中途任一 rename 失敗（OSError）會留下「ARM 已消失但歸檔未完成」的狀態：
    `owner_close_terminal` 判不出這仍是待歸檔的終態，下一輪 watcher 與人工都
    無從安全重試。ARM 最後搬的話，任何前段失敗都讓 ARM 留在原位，終態判定
    不變，下一輪可以直接重跑整個 `archive_owner_close`（冪等：已搬走的
    peak/samples 這次 `src.exists()` 為 False，略過不報錯）。
    """
    terminal = owner_close_terminal(root)
    if terminal is None:
        raise ValueError(
            "archive_owner_close: ARM 檔非 owner_close 終態（reason/phase 不符），"
            "拒絕歸檔")
    tripped_at = terminal.get("tripped_at")
    name_source = tripped_at if isinstance(tripped_at, str) and tripped_at else (
        now or datetime.now(timezone.utc)).isoformat()
    safe_name = name_source.replace(":", "")

    base_dir = root / OWNER_CLOSE_ARCHIVE_RELPATH
    dest = base_dir / safe_name
    suffix = 1
    while dest.exists():
        suffix += 1
        dest = base_dir / f"{safe_name}-{suffix}"
    dest.mkdir(parents=True, exist_ok=False)

    for relpath in (LIFETIME_PEAK_RELPATH, SAMPLES_RELPATH):
        src = root / relpath
        if src.exists():
            src.rename(dest / relpath.name)
    arm_path = root / ARM_FILE_RELPATH
    arm_path.rename(dest / ARM_FILE_RELPATH.name)
    return dest


def owner_close_history(root: Path) -> list[dict]:
    """歸檔目錄底下每個子目錄的 killswitch.tripped payload，依 **payload 的
    `tripped_at` 欄位**排序（缺該欄位的排最前）——不靠目錄名（2026-09-07 審查
    S2：目錄名雖然通常源自 `tripped_at`，但衝突後綴（`-2`、`-3`）與手動操作都可能
    讓目錄名與 payload 內容分岔，排序基準必須直接讀 payload，不能假設兩者同步）。

    讀不到（JSON 壞掉、非 dict）的子目錄略過，不擋其餘筆數。
    `OWNER_CLOSE_ARCHIVE_RELPATH` 目錄本身不存在 → `[]`（從未 owner_close 過）。

    ⚠️ W2/W3（第三輪審查 2026-09-08）：`iterdir()` 與每個子目錄的 `read_text()`
    各自接 `OSError` 並略過——`base_dir.exists()` 為真之後，目錄仍可能在
    `iterdir()` 當下變成不可讀（權限變更、掛載脫落等競態），一顆掛掉的
    `OSError` 不該讓整份歷史清單直接 raise（本函式是 fail-safe 的顯示/判斷
    輔助，不是安全閘門本身）；`iterdir()` 失敗 → 視同讀不到任何歷史，回
    `[]`（與目錄不存在同一個結果，呼叫端不需要區分兩者）。單一子目錄的
    `read_text()` 失敗則維持既有行為：只略過那一筆，不擋其餘。
    """
    base_dir = root / OWNER_CLOSE_ARCHIVE_RELPATH
    if not base_dir.exists():
        return []
    try:
        subdirs = sorted(base_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    history: list[dict] = []
    for sub in subdirs:
        if not sub.is_dir():
            continue
        arm_path = sub / ARM_FILE_RELPATH.name
        try:
            payload = json.loads(arm_path.read_text())
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            history.append(payload)

    def _sort_key(payload: dict) -> tuple[bool, str]:
        # ⚠️ W4（第二輪審查 2026-09-08）：第二個元素**必須**永遠是同一個型別
        # （str），否則 `tripped_at` 被手改成數字之類的非字串值時，兩筆
        # `isinstance` 皆為 False 的條目會拿數字與空字串互相比較——Python 3
        # 不允許跨型別排序比較，會直接 raise TypeError，讓整份歷史清單掛掉。
        t = payload.get("tripped_at")
        return (isinstance(t, str), t if isinstance(t, str) else "")

    history.sort(key=_sort_key)
    return history


def announce_owner_close_history(root: Path, notifier: Notifier) -> None:
    """引擎啟動時提示：這顆帳戶先前是否曾 owner_close 過（歸檔紀錄非空）。
    供 `scripts/run_copytrade.py` 在 `main_loop` 之前呼叫（接線見該檔，本函式
    只負責邏輯，便於離線測試不必起真的 runner）。無歸檔 → 靜默不發。"""
    hist = owner_close_history(root)
    if not hist:
        return
    last = hist[-1].get("tripped_at")
    notifier.warn(
        "killswitch",
        f"提醒：此帳號先前曾平倉並撤銷 {len(hist)} 次（最近一次 {last}），"
        f"記錄已歸檔；本次啟動為新一輪跟單，全期高水位重新起算",
        dedup_key="owner_close_history")


def _rebase_lifetime_peak_or_stay(root: Path, notifier: Notifier, *, who: str) -> bool:
    """絕對底線解鎖前的 rebase：清全期高水位並**驗證真的不在了**。回 True 才可以刪 ARM。

    ⭐ 順序是紅線（2026-09-29 審查 W1）：先清高水位、再刪 ARM。反過來（先刪 ARM）
    的兩種失敗都會變成「下一輪拿舊高水位立刻再 trip」：(a) `_unlink_quietly` 吞掉
    OSError、高水位還在；(b) 刪完 ARM 行程被殺（部署 restart 正是這個時刻）。
    先清高水位的失敗模式只剩「高水位已清、ARM 還在」：`is_tripped` 短路不會 evaluate，
    之後真的解鎖時高水位從當下權益重建——結果與預期相同。
    `reset_lifetime_peak` 絕不拋例外（見其 docstring），所以這裡用 exists() 驗證結果。
    """
    reset_lifetime_peak(root)
    if (root / LIFETIME_PEAK_RELPATH).exists():
        msg = (f"{who}：絕對底線熔斷的全期高水位檔清不掉（{root / LIFETIME_PEAK_RELPATH}）"
               f"——維持鎖定，否則下一輪會拿舊高水位立刻再熔斷；需人工處理")
        # 跨輪持續的狀態（step 0 每輪重跑）：Telegram 端去重，否則每分鐘一則會把
        # 告警通道打爆（loop.py 記過 429 之後所有告警都送不出去）；alerts.log 照記。
        notifier.critical("killswitch", msg, dedup_key=f"rebase_peak_failed:{who}")
        _append_alert(root, msg)
        return False
    return True


def auto_rearm_if_cooled_down(root: Path, settings: CopySettings, notifier: Notifier,
                              *, now_s: float | None = None) -> bool:
    """冷靜期屆滿 → 自動解除鎖定（刪 ARM 檔）。回傳是否真的解除了。

    ⭐⭐ 語意沿革：
    - 2026-07-30 使用者裁決：從「re-arm 一律人工」放寬成冷靜期自動恢復（保留客戶該有的
      權力——保護要提供，但不該把客戶鎖在門外）。
    - 2026-09-29 使用者裁決：客戶是懶人投資法，放著不會再進來操作。於是
      (1) `total_drawdown` 也自動恢復並清全期高水位；(2) 殘留暴險不擋；
      (3) 冷靜期地板 2 小時、不再有「設 0＝只有簽章才恢復」。
      語意收斂成一句：**要嘛不熔斷，熔斷了就等冷靜期（最少 2 小時）自動跟回去。**
    `trip()` 與 `manual_rearm()` 的行為不變。

    **仍不會自動恢復的情形（每一條都是刻意的 fail-closed）**：
    - `reason` 不在 `_AUTO_REARM_REASONS`（`leader_revoked`／`owner_close`／空字串）：
      治理動作或 owner 主動退出，不是等一段時間就作廢的風險事件。
    - ARM payload 讀不到、或 `tripped_at` 解析不出來：**無法證明冷靜期已過**就不恢復。
    - 刪檔失敗（OSError）：維持鎖定並 critical——鎖不掉就不該宣稱已解除。
    - `total_drawdown` 的全期高水位清不掉：維持鎖定並 critical（見
      `_rebase_lifetime_peak_or_stay`）——否則下一輪拿舊高水位立刻再熔斷。

    恢復時的基準處理：7 天滾動樣本已在 `trip()` 觸發當下清掉，恢復後不會被崩跌前的
    舊 peak 立刻再熔斷。全期高水位**只在 `reason == total_drawdown` 時清**——滾動窗與
    成本熔斷的解鎖不清，否則絕對底線會被滾動熔斷逐次重設而失去意義。
    """
    arm_path = root / ARM_FILE_RELPATH
    if not arm_path.exists():
        return False
    # ⭐ 2026-09-29：地板 2 小時、永不為 0（見 config.effective_cooldown_hours）。
    hours = effective_cooldown_hours(settings)
    now_s = time.time() if now_s is None else now_s

    def _stay(reason_text: str, key: str) -> bool:
        notifier.warn("killswitch", f"維持鎖定：{reason_text}", dedup_key=key)
        return False

    parsed = _read_arm_payload(arm_path)
    if parsed is None:
        return _stay(
            f"ARM 檔的觸發時間無法解析（{arm_path}），不能證明冷靜期已過——"
            f"自動恢復不執行，需人工刪檔", "rearm_unparseable")
    tripped_at, reason, tripped_s, residual = parsed
    # ⭐ 2026-12-25（plan U8／R22）：`agent_expiry` 的鎖不靠冷靜期解除（唯一解法是錢包主人
    # 重新授權、引擎自動解鎖），且「到期鎖定」的通知已合成 `agent_unauthorized` 一則
    # （每天一次、最多三則）——這裡不再每輪重發叫人去人工處理的 warn。
    # R28：靜音含「確認清空前的 300 秒安靜期」，所以看 expiry_lock_quiet 而非 agent_expiry_lock。
    if expiry_lock_quiet(root, now_s=now_s):
        return False
    if not rearm_allowed_for(reason):
        return _stay(
            f"觸發原因為 `{reason or '未標示'}`，不屬於可自動恢復的風險事件"
            f"（leader 撤銷、營運端緊急停機等只能人工處理）", f"rearm_blocked:{reason}")
    # ⚠️ 殘留暴險（平倉失敗／掛單未撤）**不擋**自動恢復（2026-09-29 使用者裁決，
    # 推翻 2026-07-30 F1-B）：理由與 manual_rearm 的 2026-07-31 裁決同一條——恢復本身
    # 就是收拾殘局的手段，下一輪 sync_positions 會把殘留部位往 leader 目標收斂；
    # 鎖著只會讓它無人管理。差別在於現在沒有「知情的人按了按鈕」，所以告警必須揭露。

    elapsed_h = (now_s - tripped_s) / 3600
    if elapsed_h < float(hours):
        return False        # 還在冷靜期內：安靜等待（tripped 的提醒由呼叫端負責）
    # ⭐ 2026-09-29 審查 W1：先清高水位再刪 ARM，理由見 `_rebase_lifetime_peak_or_stay`。
    rebased = reason == REASON_TOTAL_DRAWDOWN
    if rebased and not _rebase_lifetime_peak_or_stay(root, notifier, who="冷靜期自動恢復"):
        return False
    try:
        arm_path.unlink()
    except OSError as e:
        notifier.critical("killswitch",
                          f"冷靜期已滿但 ARM 檔刪除失敗 {arm_path}: {e!r}"
                          f"——維持鎖定，需人工處理", dedup_key="auto_rearm_unlink_failed")
        _append_alert(root, f"自動恢復失敗（刪檔）: {e!r}")
        return False
    msg = (f"**已自動恢復跟單**：冷靜期 {hours} 小時已滿"
           f"（觸發於 {tripped_at}，實際經過 {elapsed_h:.1f} 小時）。"
           f"權益基準已於觸發當下重置，下一輪起恢復交易動作。"
           + ("｜⚠️ 這是**絕對底線**的熔斷，已以目前權益作為新的高水位基準。"
              if rebased else "")
           + ("｜⚠️ 熔斷當下有**殘留暴險**（部位平倉失敗或掛單未撤），"
              "引擎下一輪起會把它們往 leader 目標收斂，請留意帳戶。"
              if residual else ""))
    notifier.critical("killswitch", msg)
    _append_alert(root, msg)
    return True


def manual_rearm(root: Path, notifier: Notifier, *,
                 requested_at_iso: str) -> bool:
    """客戶**自助**解除熔斷鎖定（刪 ARM 檔）。回傳是否真的解除了。

    ⭐⭐ 呼叫端的責任分工（2026-07-30）：**驗章在外、刪檔在內**。
    `spark.filet.risk_settings_apply.RiskSettingsApplier.consume_unlock_request`
    負責證明「這是錢包主人本人、而且是剛剛簽的」（EIP-191 驗章＋600 秒時效），
    本函式負責 ARM 檔那一側的所有判定與唯一的刪除動作。ARM 檔是本模組的東西——
    第二個模組長出自己的 `arm_path.unlink()` 之後，`trip()` 的鎖語意就有兩個擁有者。

    `requested_at_iso` ＝客戶簽署解鎖請求的時間（記錄的 `issued_at`）。

    **不會解除的情形（每一條都是刻意的 fail-closed，與 auto_rearm 同一套判定）**：
    - ARM 檔不存在：沒有鎖可解（回 False，不告警——這是最常見的正常狀態）。
    - payload 讀不到／`tripped_at` 解析不出來：**無法證明這筆請求晚於熔斷**就不解除。
    - `reason` 不在 `_MANUAL_REARM_REASONS`（`leader_revoked`／`owner_close`／空字串）：
      治理動作或 owner 主動退出，不是客戶可以自己作廢的風險事件。共用 `rearm_allowed_for`，
      不複製清單——兩份清單漂移的方向是 fail-open。
    - `requested_at_iso` **不晚於** `tripped_at`：⭐ 這是防重放的那一半。少了它，
      一份熔斷**之前**簽好的解鎖請求（客戶當時只是預先簽著、或攻擊者留存的舊記錄）
      會在下一次熔斷發生的當下把鎖自動打開——保護等於不存在。時效檢查擋不住這一格：
      600 秒內先簽好解鎖、再讓熔斷觸發，在時效上完全合法。
    - 刪檔失敗（OSError）：維持鎖定並 critical——鎖不掉就不該宣稱已解除。

    冷靜期結束後不需要重置權益基準的理由同 `auto_rearm_if_cooled_down`：
    `trip()` 已在觸發當下呼叫 `reset_samples()`／`reset_log()`。
    """
    arm_path = root / ARM_FILE_RELPATH
    if not arm_path.exists():
        return False

    def _stay(reason_text: str, key: str) -> bool:
        notifier.warn("killswitch", f"維持鎖定：{reason_text}", dedup_key=key)
        return False

    parsed = _read_arm_payload(arm_path)
    if parsed is None:
        return _stay(
            f"ARM 檔的觸發時間無法解析（{arm_path}），不能證明這筆解除請求晚於"
            f"熔斷本身——自助解除不執行，需人工處理", "manual_rearm_unparseable")
    tripped_at, reason, tripped_s, residual = parsed
    if isinstance(reason, str) and reason == REASON_AGENT_EXPIRY:
        return _stay(
            f"觸發原因為 `{REASON_AGENT_EXPIRY}`（代理授權到期前自動平倉）：這種鎖定無法以"
            f"『立即恢復跟單』解除；錢包主人重新授權後會自動解除，不需人工處理",
            f"manual_rearm_blocked:{reason}")
    if not rearm_allowed_for(reason, manual=True):
        return _stay(
            f"觸發原因為 `{reason or '未標示'}`，不屬於客戶可自助解除的風險事件"
            f"（leader 撤銷、營運端緊急停機等只能人工處理）",
            f"manual_rearm_blocked:{reason}")
    # ⚠️ 殘留暴險（平倉失敗／掛單未撤）**不擋自助解除**（2026-07-31 使用者裁決）。
    # 我原本擋在這裡，使用者的理由更好：客戶明確要求恢復時，恢復本身就是收拾殘局的
    # 手段——引擎下一輪的 `sync_positions` 會把殘留部位往 leader 的目標收斂，而維持
    # 鎖定只會讓那個部位**無人管理**地留在市場上。2026-09-29 起 `auto_rearm_if_cooled_down`
    # 也採同一條理由不再擋（使用者裁決：客戶不會回來按），差別只剩自動路徑的告警要
    # 主動揭露殘留。客戶按下去之前會在頁面上看到「有部位未平乾淨」的提示
    # （`halt_status` 的 `residual_exposure`），這是「知情的決定」的那一半。
    _ = residual
    try:
        requested_s = datetime.fromisoformat(requested_at_iso).timestamp()
    except (ValueError, TypeError):
        return _stay(
            f"解除請求的簽署時間無法解析（{requested_at_iso!r}）——"
            f"不能證明它晚於熔斷，維持鎖定", "manual_rearm_bad_request_time")
    if requested_s <= tripped_s:
        return _stay(
            f"解除請求簽署於 {requested_at_iso}，**不晚於**熔斷時間 {tripped_at}"
            f"——一份熔斷前就簽好的解除授權不得用來解除這次熔斷", "manual_rearm_stale")
    # ⭐ 絕對底線的熔斷被客戶親自解除 ⇒ 他接受以現在的權益作為新的基準（審查 F2）。
    # ⭐ 2026-09-29 審查 W1：先清高水位再刪 ARM，理由見 `_rebase_lifetime_peak_or_stay`。
    rebased = reason == REASON_TOTAL_DRAWDOWN
    if rebased and not _rebase_lifetime_peak_or_stay(root, notifier, who="客戶簽章解除"):
        return False
    try:
        arm_path.unlink()
    except OSError as e:
        notifier.critical("killswitch",
                          f"客戶自助解除熔斷失敗（ARM 檔刪除失敗 {arm_path}: {e!r}）"
                          f"——維持鎖定，需人工處理", dedup_key="manual_rearm_unlink_failed")
        _append_alert(root, f"自助解除失敗（刪檔）: {e!r}")
        return False
    msg = (f"**已依客戶簽章授權解除熔斷鎖定**（熔斷於 {tripped_at}，原因 `{reason}`，"
           f"解除請求簽署於 {requested_at_iso}）。下一輪起恢復交易動作"
           f"——這是客戶本人的決定，不是冷靜期屆滿。"
           + ("｜⚠️ 這是**絕對底線**的熔斷，客戶已接受以目前權益作為新的高水位基準。"
              if rebased else ""))
    notifier.critical("killswitch", msg)
    _append_alert(root, msg)
    return True


def rearm_after_agent_renewal(root: Path, notifier: Notifier) -> bool:
    """代理授權已續簽 → 解除 `agent_expiry` 的鎖（刪 ARM 檔）。回傳是否真的解除了。

    ⭐ 這是 `REASON_AGENT_EXPIRY` 唯一的解鎖路徑（plan 2026-12-24 D15）。**只動 reason 是
    `agent_expiry` 的鎖**：任何其他原因（回撤、成本熔斷、leader 撤銷、owner_close、
    營運端緊急停機＝空字串）的鎖一律原封不動，不論呼叫端認為授權多健康。

    「授權確實已續簽」的證據由呼叫端負責（`scripts/run_copytrade.cycle`：本輪鏈上判定為
    authorized 且到期時刻不在平倉視窗內）；本函式只負責 ARM 檔那一側——與 `manual_rearm`
    同一個分工，刪檔只在本模組做。刪檔方式與 `auto_rearm_if_cooled_down`／`manual_rearm`
    相同（`arm_path.unlink()`）。不清任何高水位：這顆鎖與回撤無關。

    **不會解除的情形（fail-closed，一律回 False 且不動任何檔）**：
    - ARM 檔不存在（最常見的正常狀態，不告警）。
    - payload 讀不到／`tripped_at` 解析不出來：判不出這顆鎖是什麼，不解。
    - `reason` 不是 `agent_expiry`（含非字串、缺欄位）。
    - 刪檔失敗（OSError）：維持鎖定並 critical——鎖不掉就不該宣稱已解除。
    """
    arm_path = root / ARM_FILE_RELPATH
    if not arm_path.exists():
        return False
    parsed = _read_arm_payload(arm_path)
    if parsed is None:
        return False
    _, reason, _, _ = parsed
    if not (isinstance(reason, str) and reason == REASON_AGENT_EXPIRY):
        return False
    try:
        arm_path.unlink()
    except OSError as e:
        notifier.critical("killswitch",
                          f"代理授權已續簽但 ARM 檔刪除失敗 {arm_path}: {e!r}"
                          f"——維持鎖定，需人工處理", dedup_key="agent_renewal_unlink_failed")
        _append_alert(root, f"代理授權續簽後解鎖失敗（刪檔）: {e!r}")
        return False
    notifier.info("killswitch", "代理授權已更新，解除到期鎖定、恢復跟單")
    return True


@dataclass(frozen=True)
class CloseAction:
    coin: str
    is_buy: bool   # 平倉下單方向：平多=False（賣出）、平空=True（買回）
    size: Decimal  # 全量 |szi|


def plan_close_actions(positions: Iterable[Position]) -> tuple[CloseAction, ...]:
    """由持倉產生平倉動作清單（純函式）。szi==0 跳過（無倉可平）。

    trip() 的實際動作與 scripts/panic.py 的 dry-run 預覽**共用本函式**——
    預覽與實際執行不得雙實作（漂移＝預覽騙人）。
    """
    return tuple(
        CloseAction(coin=p.coin, is_buy=p.szi < 0, size=abs(p.szi))
        for p in positions if p.szi != 0
    )


@dataclass(frozen=True)
class FlattenReport:
    cancelled: int               # 成功撤銷的掛單張數
    closed: tuple[str, ...]      # 成功平掉的 coin
    failures: tuple[str, ...]    # close 失敗（ok=False 或例外）的 coin
    arm_file: str                # 寫入的 ARM_FILE 絕對路徑
    orders_not_cancelled: bool = False  # get_open_orders 重試耗盡→掛單清單未知、一張都沒撤


def _append_alert(root: Path, text: str) -> None:
    """持久告警檔（M1 持久證據層）：critical 同步落地本地檔。
    寫失敗不擋主流程（平倉優先於留證據），但 stderr 印出，不靜默。"""
    try:
        path = root / ALERTS_LOG_RELPATH
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat()} {text}\n")
    except OSError as e:
        print(f"alerts.log 寫入失敗: {e!r}｜原訊息: {text}", file=sys.stderr)


def count_alerts(path) -> int | None:
    """告警記錄的行數；**讀不到 → None（不是 0）**。檔案不存在 → 0。

    ⭐ 落在寫端旁邊（`_append_alert` 是唯一的寫入者）且**全 repo 只有這一份**：
    兩個讀端各數一次會漂移。營運面板有兩條取得這個數字的路徑——filet-api 直讀
    狀態根，以及引擎把它放進健康心跳——兩條路徑必須算出同一個數，否則面板上
    「直讀說 3、心跳說 0」而讀者無從判斷該信哪一個（工程原則 1：同源同基準）。

    0 是「沒有任何告警」＝面板上最令人安心的數字。讀不到卻顯示 0，等於在
    「告警檔權限壞掉」的當下告訴操作者一切正常——健康面板謊報健康比沒有面板更危險。
    「檔案不存在」在**讀得到的**狀態根之下確實是 0（引擎從未寫過告警）；狀態根本身
    讀不到或不存在時，呼叫端根本不該走到這裡（見 publicapi.ops.follower_health）。
    """
    p = Path(path)
    if not p.exists():
        return 0        # 檔案不存在＝引擎從未寫過告警，這確實是 0
    try:
        return sum(1 for line in p.read_text().splitlines() if line.strip())
    except OSError as e:
        logger.warning("告警記錄讀取失敗（%s）: %r", p, e)
        return None


def _write_arm(arm_path: Path, payload: dict, notifier: Notifier, root: Path) -> None:
    """寫 ARM 檔（mkdir 與 write 併入同一失敗處理）。OSError → critical＋持久告警後
    上拋——ARM 寫不進去＝交易鎖不住，絕不吞掉（工程原則 3）。"""
    try:
        arm_path.parent.mkdir(parents=True, exist_ok=True)
        arm_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError as e:
        msg = f"ARM_FILE 寫入失敗 {arm_path}: {e!r}——交易未鎖死！"
        notifier.critical("killswitch", msg)
        _append_alert(root, msg)
        raise


def trip(ex: ExecutorPort, my_positions: dict[str, Position], notifier: Notifier,
         root: Path, status: DrawdownStatus, *, sleep_fn=time.sleep,
         reason: str = "") -> FlattenReport:
    """觸發 kill switch：鎖檔 → 撤單 → 全平 → 覆寫 ARM → 總結告警。順序是紅線，不得重排。

    reason：非回撤觸發時的原因標籤（例如 leader 被白名單撤銷 → `"leader_revoked"`），
    寫進 ARM payload 與總結告警。留空＝回撤觸發（既有行為，payload 不變）。
    沒有它的話，非回撤觸發寫出的 ARM 檔會是一份 `drawdown_pct=0 breached=false` 的
    payload，操作者讀了只會更困惑——鎖死交易的理由必須寫在鎖上。

    0. **Lock-first**：先寫 preliminary ARM（時間戳＋status＋phase=flatten_in_progress）
       ——flatten 中途 process 被殺，重啟後仍 tripped。寫不進去（OSError）→ critical
       ＋上拋、不執行任何交易動作（沒鎖就平倉，重啟後會重新開倉，比不平更糟）。
    1. 撤**全部** resting（避免平倉期間舊掛單成交增加暴險）。get_open_orders 經
       resilience 邊界重試（讀取冪等），耗盡 → **critical**＋orders_not_cancelled=True
       ＋照樣續平倉；單張 cancel 失敗/例外 → critical、繼續撤下一張，絕不中斷。
    2. 逐部位 reduce-only 全量平倉（plan_close_actions 產生動作；is_buy = not is_long）。
       每筆 close 整包經 resilience 邊界（reduce-only 冪等可重試，整包重試連帶重試
       其內部的 mid 讀取）；失敗（ok=False 或例外）→ 記 failures＋逐 coin critical、
       **繼續平下一個**——一個 coin 的失敗不能擋其他部位的平倉。
    3. 覆寫 ARM_FILE 為完整 payload（含 failures/orders_not_cancelled，phase=complete）。
       **部分失敗也要寫**：鎖死交易優先於完美平倉。
    4. 總結 critical（觸發數字＋成功/失敗清單）。

    每則 critical 同步 append 至 alerts.log（持久證據層，見 _append_alert）。
    絕不靜默；此層不在 resilience 邊界之外自行加重試（見模組 docstring）。
    re-arm＝人工刪 ARM_FILE；本函式與本模組不提供刪除路徑。
    sleep_fn：注入給 resilience 重試退避（測試不真睡）。
    """
    arm_path = root / ARM_FILE_RELPATH

    def crit(text: str) -> None:
        notifier.critical("killswitch", text)
        _append_alert(root, text)

    base_payload = {
        "tripped_at": datetime.now(timezone.utc).isoformat(),
        "current": str(status.current),
        "peak": str(status.peak),
        "drawdown_pct": str(status.drawdown_pct),
        "breached": status.breached,
        **({"reason": reason} if reason else {}),
    }

    # 0) Lock-first：任何交易動作之前先落鎖檔
    _write_arm(arm_path, {**base_payload, "phase": "flatten_in_progress"}, notifier, root)

    # 1) 撤全部 resting
    cancelled = 0
    orders_not_cancelled = False
    try:
        open_orders = resilient_run(ex.get_open_orders, what="killswitch 取掛單",
                                    idempotent=True, sleep_fn=sleep_fn)
    except Exception as e:  # noqa: BLE001 —— 安全關鍵路徑：讀失敗也要繼續平倉
        crit(f"取得掛單失敗（重試耗盡或語意錯誤）: {e!r}——掛單一張未撤，"
             f"直接平倉；殘留掛單需人工處置")
        open_orders = []
        orders_not_cancelled = True
    for o in open_orders:
        try:
            ok = ex.cancel(o.coin, o.oid)
        except Exception as e:  # noqa: BLE001
            ok = False
            crit(f"撤單例外 {o.coin} oid={o.oid}: {e!r}（繼續撤下一張）")
        else:
            if not ok:
                crit(f"撤單失敗 {o.coin} oid={o.oid}（繼續撤下一張）")
        if ok:
            cancelled += 1

    # 2) 逐部位 reduce-only 全量平倉（與 panic dry-run 共用 plan_close_actions）
    closed: list[str] = []
    failures: list[str] = []
    for act in plan_close_actions(my_positions.values()):
        try:
            res = resilient_run(
                lambda a=act: ex.close_reduce_only(a.coin, a.is_buy, a.size,
                                                   emergency=True),
                what=f"killswitch 平倉 {act.coin}", idempotent=True, sleep_fn=sleep_fn)
            ok, detail = res.ok, res.raw
        except Exception as e:  # noqa: BLE001 —— 邊界重試已耗盡或語意錯誤，即終態
            ok, detail = False, repr(e)
        if ok:
            closed.append(act.coin)
        else:
            failures.append(act.coin)
            crit(f"平倉失敗 {act.coin} size={act.size} is_buy={act.is_buy}: {detail}"
                 f"——殘留暴險，需人工處置")

    # 3) 覆寫 ARM_FILE 為完整 payload（部分失敗也要寫——鎖死交易優先）
    _write_arm(arm_path, {
        **base_payload,
        "phase": "complete",
        "cancelled": cancelled,
        "orders_not_cancelled": orders_not_cancelled,
        "closed": closed,
        "failures": failures,
    }, notifier, root)
    # 清空 perp 權益樣本：否則人工 re-arm 後，崩跌前的舊 peak 仍在 7 天窗內會立刻再熔斷。
    reset_samples(root)
    # 同理清空成本熔斷器的觸發歷史：否則人工 re-arm 後，窗內的舊觸發記錄仍在，
    # 下一次觸發就立刻再度累犯升級、再鎖死一次——人工複查等於沒有效果。
    # 兩者都是「已由人接手處理」的重置點，語意一致（reset_log 同樣絕不拋例外，
    # 它位於 ARM 落地與總結 critical 之間，拋錯會吃掉那則告警）。
    reset_cost_log(root)

    # 4) 總結告警
    crit(
        f"KILL SWITCH TRIPPED{f'（原因：{reason}）' if reason else ''}："
        f"dd={status.drawdown_pct} current={status.current} "
        f"peak={status.peak}｜撤單成功 {cancelled} 張"
        f"{'（掛單清單未知，一張未撤）' if orders_not_cancelled else ''}｜"
        f"平倉成功 {closed or '無'}｜平倉失敗 {failures or '無'}｜"
        f"已鎖死 {arm_path}"
        + ("（錢包主人重新授權後自動解除，請勿手動刪檔）"
           if reason == REASON_AGENT_EXPIRY else "（re-arm＝人工刪此檔）")
    )
    return FlattenReport(cancelled=cancelled, closed=tuple(closed),
                         failures=tuple(failures), arm_file=str(arm_path),
                         orders_not_cancelled=orders_not_cancelled)
