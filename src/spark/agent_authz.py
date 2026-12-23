"""Hyperliquid 代理授權（extraAgents）的單一解析模組——引擎與 API 共用（工程原則 1）。

同一條鏈上事實（`extraAgents`）由 exchange adapter（引擎）與 publicapi gateway（API）
兩個獨立模組各自查詢；回應形狀的解讀（位址小寫、`validUntil` 型別、非 list 的處置）
一律住在這裡，兩邊不得各寫一份。

純函式、無 IO。到期時間以毫秒表示（HL 的 `validUntil` 單位）。

事實來源（plan 2026-12-24 §1）：
- 具名代理不帶 valid_until → 效期恰好 90 天；`agentName="<名> valid_until <epoch ms>"`
  可設到期，鏈上 `name` 只留 `<名>`（E1、E2）。
- valid_until 超過現在＋180 天會被拒（E3），所以取 180 天減 1 小時當安全邊際（D1）。
- 到期的代理不再出現在 `extraAgents`（E10）：空清單＝「沒有任何授權」，與「讀不到」
  是兩回事，所以非 list 輸入一律 raise，不得退成空清單（D5）。
"""
from dataclasses import dataclass

DAY_MS = 86_400_000
AGENT_VALIDITY_MS = 180 * DAY_MS
AGENT_VALIDITY_MARGIN_MS = 3_600_000
ALERT_THRESHOLDS_DAYS = (14, 7, 3, 1)
RENEW_BUTTON_DAYS = 30


@dataclass(frozen=True)
class AgentApproval:
    address: str               # 小寫
    name: str                  # 鏈上登記名（不含 valid_until 後綴）；缺漏為 ""
    valid_until_ms: int | None


def parse_extra_agents(raw: object) -> list[AgentApproval]:
    """解析 `extraAgents` 回應。非 list → ValueError（空 list 才是「沒有任何授權」）。

    缺 `address` 的元素略過；`validUntil` 不是 int（含 bool）→ `valid_until_ms=None`。"""
    if not isinstance(raw, list):
        raise ValueError(f"extraAgents 回應非 list: {type(raw).__name__}")
    out: list[AgentApproval] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        address = item.get("address")
        if not isinstance(address, str) or not address:
            continue
        name = item.get("name")
        vu = item.get("validUntil")
        out.append(AgentApproval(
            address=address.lower(),
            name=name if isinstance(name, str) else "",
            valid_until_ms=vu if isinstance(vu, int) and not isinstance(vu, bool) else None,
        ))
    return out


def find_agent(agents: list[AgentApproval], address: str) -> AgentApproval | None:
    target = address.lower()
    for a in agents:
        if a.address.lower() == target:
            return a
    return None


def approval_valid_until_ms(now_ms: int) -> int:
    """新授權的效期上限：now + 180d − 1h（D1）。"""
    return now_ms + AGENT_VALIDITY_MS - AGENT_VALIDITY_MARGIN_MS


def agent_name_with_expiry(name: str, valid_until_ms: int) -> str:
    return f"{name} valid_until {valid_until_ms}"


def days_left(valid_until_ms: int, now_ms: int) -> int:
    """剩餘整天數（floor）；已過期回負數。"""
    return (valid_until_ms - now_ms) // DAY_MS
