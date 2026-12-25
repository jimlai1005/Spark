"""引擎的代理授權監看核心（plan 2026-12-24 Task 4）。

背景：2026-12-21 一個實盤跟單帳戶的代理授權到期，引擎毫無徵兆地繼續「正常運轉」兩天
（寫入全被交易所拒絕、心跳照報 ok）。本模組是引擎判斷「我的簽章金鑰還有沒有授權、什麼
時候到期、該不該換用新金鑰」的唯一地方。

三條不變量（優先於一切）：
- **讀不到 ≠ 未授權**（D5）：`extraAgents` 讀取失敗一律是 unknown，沿用上一次已知的狀態
  （含上次讀到的到期時刻），不告警「已到期」、不換金鑰、不動檔案。
- **`AgentWatch.tick` 絕不 raise**：它跑在引擎主迴圈裡，監看壞掉不能讓跟單當掉。
- **判定規則與 plan 逐字一致**：純函式 `decide`／`due_alert`／`should_check`／
  `is_agent_rejection`／`in_flatten_window` 無 IO，單獨可測。

本模組不碰網路與金鑰檔：所有外部依賴（查鏈上、載入金鑰、換簽章者、通知）由建構子注入；
唯一自己讀寫的檔案是告警狀態檔 `state_path`（原子寫入）。私鑰不經過本模組——
`load_*` 回傳的 signer 只讀 `.address`，其餘原樣交給 `rebind`；日誌與告警不帶例外訊息。
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from spark.agent_authz import ALERT_THRESHOLDS_DAYS, DAY_MS, AgentApproval, days_left, find_agent
from spark.copytrade.notifier import Notifier

logger = logging.getLogger(__name__)

CHECK_INTERVAL_S = 600
STAGED_FAST_POLL_S = 1800
UNAUTHORIZED_REALERT_S = 86_400
UNKNOWN_WARN_AFTER = 6
AGENT_REJECT_PHRASES = ("does not exist", "Must deposit before performing actions")   # E6
EXPIRY_FLATTEN_LEAD_S = 900
# plan U8／R22：`agent_expiry` 鎖存在期間，「代理授權已到期」告警每天一則、最多這麼多則。
EXPIRY_LOCK_ALERT_MAX = 3


@dataclass(frozen=True)
class AgentView:
    status: str                    # "authorized" | "unauthorized" | "unknown"
    address: str | None            # 判定後應使用的代理位址（小寫）
    valid_until_ms: int | None
    switch_to: str | None          # None | "active_file" | "staged_file"


# ═══════════════════════════════════════════════════════════════════════
# 純函式
# ═══════════════════════════════════════════════════════════════════════

def decide(*, agents: list[AgentApproval] | None, in_use: str,
           active_file: str | None, staged_file: str | None) -> AgentView:
    """依鏈上清單判定授權狀態與該換哪把金鑰（D4、D8）。

    - `agents is None`（讀不到）→ unknown，不換。
    - 使用中在清單 → authorized，不換。
    - 否則正式檔（且 ≠ 使用中）在清單 → 換正式檔；再否則預備檔在清單 → 換預備檔。
    - 都不在 → unauthorized。
    """
    in_use_l = in_use.lower()
    if agents is None:
        return AgentView("unknown", in_use_l, None, None)
    hit = find_agent(agents, in_use_l)
    if hit is not None:
        return AgentView("authorized", in_use_l, hit.valid_until_ms, None)
    if active_file is not None and active_file.lower() != in_use_l:
        hit = find_agent(agents, active_file)
        if hit is not None:
            return AgentView("authorized", active_file.lower(), hit.valid_until_ms, "active_file")
    if staged_file is not None:
        hit = find_agent(agents, staged_file)
        if hit is not None:
            return AgentView("authorized", staged_file.lower(), hit.valid_until_ms, "staged_file")
    return AgentView("unauthorized", in_use_l, None, None)


def due_alert(*, valid_until_ms: int, now_ms: int, sent: frozenset[int]) -> int | None:
    """剩餘毫秒 ≤ T×DAY_MS 且 T 不在 `sent` 的**最小** T；沒有回 None。

    已過期（剩餘 ≤ 0）回 None——那是 unauthorized 的事。呼叫端須把所有 ≥ 該 T 的門檻
    一併記為已發（引擎在剩 2 天時啟動只發「3 天」，不補發 14、7）。"""
    remaining = valid_until_ms - now_ms
    if remaining <= 0:
        return None
    due = [t for t in ALERT_THRESHOLDS_DAYS if remaining <= t * DAY_MS and t not in sent]
    return min(due) if due else None


def should_check(*, now_s: float, last_check_s: float | None, force: bool,
                 signature_changed: bool, staged_mtime_s: float | None,
                 known_valid_until_ms: int | None) -> bool:
    """本輪要不要查鏈上（D10）。任一成立即 True。"""
    if last_check_s is None or force or signature_changed:
        return True
    if staged_mtime_s is not None and now_s - staged_mtime_s <= STAGED_FAST_POLL_S:
        return True
    if (known_valid_until_ms is not None
            and now_s * 1000 >= known_valid_until_ms - EXPIRY_FLATTEN_LEAD_S * 1000):
        return True
    return now_s - last_check_s >= CHECK_INTERVAL_S


def is_agent_rejection(error_text: str | None) -> bool:
    """交易所對「代理不存在／被取代」的拒單字串（E6 兩種片語）。"""
    if not error_text:
        return False
    return any(p in error_text for p in AGENT_REJECT_PHRASES)


def in_flatten_window(*, valid_until_ms: int | None, now_ms: int) -> bool:
    """D14：0 < vu − now <= EXPIRY_FLATTEN_LEAD_S*1000。已過期（≤0）不算——已無法下單。"""
    if valid_until_ms is None:
        return False
    return 0 < valid_until_ms - now_ms <= EXPIRY_FLATTEN_LEAD_S * 1000


# ═══════════════════════════════════════════════════════════════════════
# 告警狀態檔
# ═══════════════════════════════════════════════════════════════════════

@dataclass
class _State:
    valid_until_ms: int | None = None
    sent: frozenset[int] = frozenset()
    unauthorized_alerted_at_s: float | None = None
    unknown_streak: int = 0
    unauthorized_alert_count: int = 0

    def to_json(self) -> dict:
        return {
            "valid_until_ms": self.valid_until_ms,
            "sent": sorted(self.sent),
            "unauthorized_alerted_at_s": self.unauthorized_alerted_at_s,
            "unknown_streak": self.unknown_streak,
            "unauthorized_alert_count": self.unauthorized_alert_count,
        }


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _load_state(path: Path) -> _State:
    """讀不到或格式壞 → 全新狀態，不 raise。"""
    try:
        if not path.exists():
            return _State()
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("not a dict")
        vu = raw["valid_until_ms"]
        sent = raw["sent"]
        alerted = raw["unauthorized_alerted_at_s"]
        streak = raw["unknown_streak"]
        if vu is not None and not _is_int(vu):
            raise ValueError("valid_until_ms")
        if not isinstance(sent, list) or not all(_is_int(t) for t in sent):
            raise ValueError("sent")
        if alerted is not None and (isinstance(alerted, bool) or not isinstance(alerted, (int, float))):
            raise ValueError("unauthorized_alerted_at_s")
        if not _is_int(streak) or streak < 0:
            raise ValueError("unknown_streak")
        # 2026-12-25（U8）：新鍵。正式機既有的狀態檔沒有它——缺鍵當 0、其餘欄位照常保留
        # （落到「全新狀態」會清掉 `sent`、重發到期提醒）；有鍵但不是非負整數才算壞檔。
        count = raw.get("unauthorized_alert_count", 0)
        if not _is_int(count) or count < 0:
            raise ValueError("unauthorized_alert_count")
        return _State(valid_until_ms=vu, sent=frozenset(sent),
                      unauthorized_alerted_at_s=None if alerted is None else float(alerted),
                      unknown_streak=streak, unauthorized_alert_count=count)
    except Exception as e:  # noqa: BLE001 —— 狀態檔壞掉只影響告警去重，不得影響引擎
        logger.warning("agent_watch 狀態檔讀取失敗（%s）: %s，當作全新狀態", path, type(e).__name__)
        return _State()


def _save_state(path: Path, state: _State) -> bool:
    """原子寫（tmp+pid+os.replace，同 costbreaker.save_log 慣例）。失敗回 False，不 raise。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f"{path.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(state.to_json()), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError as e:
        logger.warning("agent_watch 狀態檔寫入失敗（%s）: %s", path, type(e).__name__)
        return False


# ═══════════════════════════════════════════════════════════════════════
# AgentWatch
# ═══════════════════════════════════════════════════════════════════════

def _iso_utc(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class AgentWatch:
    """每個 follower 引擎一個實例；依賴全注入；`tick` 絕不 raise。"""

    def __init__(self, *, user_address: str, in_use_address: str,
                 query_agents: Callable[[], list[AgentApproval]],
                 load_active: Callable[[], object | None],     # 回 signer（有 .address）或 None
                 load_staged: Callable[[], object | None],
                 key_signature: Callable[[], tuple],
                 staged_mtime_s: Callable[[], float | None],
                 rebind: Callable[[object], None],
                 notifier: Notifier, state_path: Path,
                 now_s: Callable[[], float] = time.time,
                 expiry_lock: Callable[[], dict | None] = lambda: None):
        self._user = user_address
        self._in_use = in_use_address.lower()
        self._query_agents = query_agents
        self._load_active = load_active
        self._load_staged = load_staged
        self._key_signature = key_signature
        self._staged_mtime_s = staged_mtime_s
        self._rebind = rebind
        self._notifier = notifier
        self._state_path = state_path
        self._now_s = now_s
        self._expiry_lock = expiry_lock
        self._state = _load_state(state_path)
        self._persisted: dict | None = self._state.to_json()
        self._last_check_s: float | None = None
        self._last_sig: tuple | None = None
        # 最後一次「成功讀到鏈上」的判定（D5：unknown 時沿用）；None＝從未成功過
        self._known: AgentView | None = None
        self._checked_at_s: float | None = None

    # ── 公開介面 ────────────────────────────────────────────────────────

    def tick(self, *, force: bool = False) -> AgentView:
        try:
            return self._tick(force)
        except Exception as e:  # noqa: BLE001 —— tick 絕不 raise（跑在引擎主迴圈）
            logger.error("agent_watch.tick 非預期錯誤: %s", type(e).__name__)
            return self._current_view()

    def snapshot(self) -> dict:
        k = self._known
        return {
            "known": k is not None,
            "status": k.status if k else None,
            "address": k.address if k else None,
            "valid_until_ms": k.valid_until_ms if k else None,
            "checked_at_s": self._checked_at_s if k else None,
        }

    # ── 內部 ────────────────────────────────────────────────────────────

    def _current_view(self) -> AgentView:
        """不查鏈上時回的 view：上次已知（switch_to 清掉，避免呼叫端重複動作）；從未成功＝unknown。"""
        if self._known is not None:
            return replace(self._known, switch_to=None)
        return AgentView("unknown", self._in_use, None, None)

    def _call(self, fn: Callable, what: str, default):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            logger.warning("agent_watch: %s 失敗: %s", what, type(e).__name__)
            return default

    @staticmethod
    def _address_of(signer: object | None) -> str | None:
        try:
            addr = getattr(signer, "address", None)
        except Exception:  # noqa: BLE001
            return None
        return addr.lower() if isinstance(addr, str) and addr else None

    def _notify(self, level: str, text: str, dedup_key: str) -> bool:
        """送通知。回傳 False＝沒送成功（notifier 回 False 或拋例外），呼叫端據此決定要不要
        記為已發（T4-fix1）；其餘回傳值（含 None）視為已送。"""
        try:
            return getattr(self._notifier, level)("agent", text, dedup_key=dedup_key) is not False
        except Exception as e:  # noqa: BLE001 —— 通知失敗不得炸引擎
            logger.error("agent_watch 通知失敗（%s）: %s", dedup_key, type(e).__name__)
            return False

    def _persist(self) -> None:
        cur = self._state.to_json()
        if cur != self._persisted and _save_state(self._state_path, self._state):
            self._persisted = cur

    def _tick(self, force: bool) -> AgentView:
        now_s = self._now_s()
        now_ms = int(now_s * 1000)

        sig = self._call(self._key_signature, "key_signature", self._last_sig)
        staged_mtime = self._call(self._staged_mtime_s, "staged_mtime_s", None)
        known_vu = self._known.valid_until_ms if self._known is not None else None
        if not should_check(now_s=now_s, last_check_s=self._last_check_s, force=force,
                            signature_changed=sig != self._last_sig,
                            staged_mtime_s=staged_mtime, known_valid_until_ms=known_vu):
            return self._current_view()

        prev_last_check_s = self._last_check_s
        self._last_check_s = now_s
        self._last_sig = sig

        agents = self._call(self._query_agents, "query_agents", None)
        if not isinstance(agents, list):
            agents = None

        active_signer = staged_signer = None
        if agents is not None and find_agent(agents, self._in_use) is None:
            active_signer = self._call(self._load_active, "load_active", None)
            staged_signer = self._call(self._load_staged, "load_staged", None)
        view = decide(agents=agents, in_use=self._in_use,
                      active_file=self._address_of(active_signer),
                      staged_file=self._address_of(staged_signer))

        if view.status == "unknown":
            if self._known is None:
                # R19／S-2：本進程從未成功讀到鏈上之前，讀取失敗不算一次查核——
                # 還原成呼叫前的值（None），下一輪必查。否則崩潰後自動重啟若落在
                # 到期前約 10 分鐘內，一次暫時性讀取失敗就讓 U5 平倉完全失效。
                # 成功過一次之後，失敗照舊走 CHECK_INTERVAL_S（D10 不變）。
                self._last_check_s = prev_last_check_s
            return self._on_unknown()

        self._state.unknown_streak = 0
        if view.switch_to is not None:
            view = self._do_switch(view, active_signer if view.switch_to == "active_file"
                                   else staged_signer)

        if view.status == "authorized":
            self._on_authorized(view, now_s, now_ms)
        else:
            self._on_unauthorized(view, now_s)

        self._known = replace(view, switch_to=None)
        self._checked_at_s = now_s
        self._persist()
        return view

    def _on_unknown(self) -> AgentView:
        """讀不到＝unknown（D5）：只累計連續失敗數，view 沿用上次已知。"""
        self._state.unknown_streak += 1
        if self._state.unknown_streak == UNKNOWN_WARN_AFTER:
            self._notify(
                "warn",
                f"無法讀取鏈上代理授權（錢包 {self._user}）已連續 {UNKNOWN_WARN_AFTER} 次；"
                "沿用上次已知狀態，不判定為未授權。請檢查 Hyperliquid info API 連線。",
                "agent_check_unknown")
        self._persist()
        return self._current_view()

    def _do_switch(self, view: AgentView, signer: object | None) -> AgentView:
        """進程內換簽章者。失敗＝視為未換：使用中位址仍不在鏈上，對外判 unauthorized，
        且不帶新金鑰的到期日（避免拿別把金鑰的到期時刻去觸發平倉）。"""
        which = "正式檔" if view.switch_to == "active_file" else "預備檔"
        try:
            self._rebind(signer)
        except Exception as e:  # noqa: BLE001
            logger.error("agent_watch: rebind 失敗: %s", type(e).__name__)
            self._notify(
                "critical",
                f"代理金鑰換用失敗（錢包 {self._user}，目標 {view.address}，來源 {which}，"
                f"錯誤類型 {type(e).__name__}）；引擎仍使用 {self._in_use}，寫入會被交易所拒絕。",
                "agent_rebind_failed")
            return AgentView("unauthorized", self._in_use, None, None)
        self._in_use = view.address or self._in_use
        self._notify("info", f"代理金鑰已換用 {self._in_use}（錢包 {self._user}，來源 {which}）",
                     "agent_rebound")
        return view

    def _on_authorized(self, view: AgentView, now_s: float, now_ms: int) -> None:
        st = self._state
        st.unauthorized_alerted_at_s = None
        st.unauthorized_alert_count = 0
        vu = view.valid_until_ms
        if st.valid_until_ms != vu:
            st.valid_until_ms = vu
            st.sent = frozenset()
        if vu is None:
            return
        t = due_alert(valid_until_ms=vu, now_ms=now_ms, sent=st.sent)
        if t is None:
            return
        left = days_left(vu, now_ms)
        left_txt = f"剩餘約 {left} 天" if left >= 1 else "剩餘不到 1 天"
        delivered = self._notify(
            "warn",
            f"代理授權即將到期：錢包 {self._user}，到期時刻 {_iso_utc(vu)}（{left_txt}）。"
            f"到期前 {EXPIRY_FLATTEN_LEAD_S // 60} 分鐘會自動平倉並停止跟單。"
            "請錢包主人到儀表板『策略狀態』按重新授權。",
            f"agent_expiring_{t}")
        # 發送失敗不記為已發：下一次查核會重送（T4-fix1）
        if delivered:
            st.sent = st.sent | frozenset(x for x in ALERT_THRESHOLDS_DAYS if x >= t)

    def _on_unauthorized(self, view: AgentView, now_s: float) -> None:
        st = self._state
        # 讀取鎖失敗（拋例外）→ 當作沒有鎖＝走既有不設上限的路徑（fail 到「大聲」那一側）
        lock = self._call(self._expiry_lock, "expiry_lock", None)
        # 上限只在 `agent_expiry` 鎖存在時生效（plan R22）：沒有這個鎖而授權不在鏈上，
        # 部位可能真的無人管理，維持每日重發、不設上限。
        # 有殘留暴險（R24）＝部位沒平乾淨、到期後無人管理：不設上限，每天一則到有人處理。
        residual = bool(lock is not None and lock.get("residual_exposure"))
        if (lock is not None and not residual
                and st.unauthorized_alert_count >= EXPIRY_LOCK_ALERT_MAX):
            return
        last = st.unauthorized_alerted_at_s
        # last > now_s：時鐘倒退（換機器／NTP 校正）時視為該重發，不讓告警因此長期靜默
        if last is not None and last <= now_s and now_s - last < UNAUTHORIZED_REALERT_S:
            return
        if lock is None:
            text = (f"代理授權不在鏈上：錢包 {self._user}，使用中的代理 {view.address}。"
                    "引擎無法下單，既有部位無人管理；請錢包主人到儀表板按重新授權。")
        else:
            n = st.unauthorized_alert_count + 1     # 這一則送出後的計數
            text = (f"代理授權已到期：錢包 {self._user}，使用中的代理 {view.address}。"
                    "到期前已自動平倉並停止跟單；"
                    "錢包主人到儀表板按重新授權後會自動恢復，不需人工處理（請勿手動刪除鎖定檔）。"
                    + ("⚠️ 自動平倉時有殘留暴險（部位未平乾淨或掛單未撤），請確認帳戶。"
                       if residual else
                       f"（第 {n}／{EXPIRY_LOCK_ALERT_MAX} 則，每天一則）"))
        delivered = self._notify("critical", text, "agent_unauthorized")
        # 發送失敗不更新時鐘、不累加：下一次查核會重送（T4-fix1）
        if delivered:
            st.unauthorized_alerted_at_s = now_s
            st.unauthorized_alert_count += 1
