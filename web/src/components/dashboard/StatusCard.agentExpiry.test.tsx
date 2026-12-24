/**
 * StatusCard — 授權已到期標籤覆寫（plan 2026-12-24 D11／Task 7 第 4 點）。
 * 新檔（不改既有 `StatusCard.test.tsx`）。
 */
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import type { DashboardAgentAuthz, DashboardStatus } from "@/lib/api";
import { COPY_EN, COPY_ZH as COPY } from "@/lib/copy";

vi.mock("@/lib/useSignTypedData", () => ({
  useSignTypedData: () => ({ signRaw: vi.fn(), chainId: 42161, ready: true }),
}));
// AgentAuthRow 的重新連接路徑需要 wagmi 與 useWalletLogin；本檔不測它，只給「已連線」的預設。
vi.mock("wagmi", () => ({
  useAccount: () => ({ status: "connected", chainId: 42161 }),
  useConnectorClient: () => ({ isError: false, refetch: vi.fn() }),
  useSwitchChain: () => ({ switchChainAsync: vi.fn() }),
}));
vi.mock("@/lib/useWalletLogin", () => ({
  useWalletLogin: () => ({
    phase: "idle", error: null, pickerOpen: false, candidates: [],
    start: vi.fn(), choose: vi.fn(), cancelPicker: vi.fn(),
  }),
}));

import { StatusCard } from "./StatusCard";

const c = COPY.dashboard.status;
const EXPIRED: DashboardAgentAuthz = {
  known: true, authorized: false, valid_until: null, days_left: null, renewable: true,
};
const LIVE: DashboardAgentAuthz = {
  known: true, authorized: true, valid_until: "2027-06-20T12:00:00Z", days_left: 100, renewable: false,
};

function renderCard(
  state: DashboardStatus["state"],
  agent: DashboardAgentAuthz | null | undefined,
  haltReason?: DashboardStatus["halt_reason"],
) {
  const status: DashboardStatus = {
    strategy_name: "Filet Alpha", state, following_days: 12, signal_source_ok: true,
    agent,
    ...(haltReason !== undefined ? { halt_reason: haltReason } : {}),
    guards: {
      scale: { now: "0.2", max: "0.25" }, leverage: { now: "1.0", max: "3.0" },
      drawdown: { now: null, max: "-0.10", enabled: true },
    },
  };
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <StatusCard status={status} me={{ address: "0xabc", account_id: "f" }} positions={null}
        closeAllPending={false} closeAllFailed={false} riskControlsEnabled
        onActionSettled={vi.fn()} onCloseAllSubmitted={vi.fn()} />
    </QueryClientProvider>,
  );
}

describe("StatusCard — 授權已到期標籤覆寫", () => {
  it.each(["following", "halted"] as const)("authorized=false 且 state=%s → 標籤「授權已到期」、data-state=auth-expired", (state) => {
    renderCard(state, EXPIRED);
    const badge = screen.getByText(c.stateAuthExpired);
    expect(badge).toHaveAttribute("data-state", "auth-expired");
    expect(badge.className).toContain("dash-status-badge");
  });

  // Task 10-fix1 F4（D5 前端面）：鏈上讀不到（known=false、authorized=null）≠ 已到期。
  const UNKNOWN: DashboardAgentAuthz = {
    known: false, authorized: null, valid_until: null, days_left: null, renewable: false,
  };
  it.each([
    ["following", c.stateFollowing],
    ["halted", c.stateHalted],
  ] as const)("known=false 且 state=%s → 徽章維持既有文字、data-state 不是 auth-expired", (state, label) => {
    renderCard(state, UNKNOWN);
    expect(screen.queryByText(c.stateAuthExpired)).toBeNull();
    const badge = screen.getByText(label);
    expect(badge).toHaveAttribute("data-state", state);
    expect(badge.getAttribute("data-state")).not.toBe("auth-expired");
  });

  it("paused 不覆寫（只覆寫 following／halted）", () => {
    renderCard("paused", EXPIRED);
    expect(screen.queryByText(c.stateAuthExpired)).toBeNull();
    expect(screen.getByText(c.statePaused)).toBeInTheDocument();
  });

  it("授權有效 → 照常顯示原狀態，並掛上到期日列", () => {
    renderCard("following", LIVE);
    expect(screen.getByText(c.stateFollowing)).toBeInTheDocument();
    expect(screen.queryByText(c.stateAuthExpired)).toBeNull();
    expect(screen.getByText(c.authExpiryLabel)).toBeInTheDocument();
  });

  it("agent 為 null → 不渲染到期日列", () => {
    renderCard("following", null);
    expect(screen.queryByText(c.authExpiryLabel)).toBeNull();
  });
});

// plan 2026-12-24 Task 7B（R11）：授權到期停跟時畫面與事實一致。
describe("StatusCard — 授權到期停跟（halt_reason=agent_expiry）", () => {
  it("(g) expiryHalt：沒有「已完成平倉並撤銷」指引卡，只有一行中性說明", () => {
    renderCard("halted", EXPIRED, "agent_expiry");
    expect(screen.queryByText(c.closeAllDone.title)).toBeNull();
    expect(screen.queryByText(c.closeAllDone.note)).toBeNull();
    const note = screen.getByText(c.authExpiryHaltNote);
    expect(note).toHaveAttribute("role", "status");
    expect(note.className).toContain("dash-agent-note");
  });

  it("(g) 說明行不依賴 status.agent（agent 為 null 也顯示）", () => {
    renderCard("halted", null, "agent_expiry");
    expect(screen.getByText(c.authExpiryHaltNote)).toBeInTheDocument();
    expect(screen.queryByText(c.closeAllDone.title)).toBeNull();
  });

  it("(h) halted 但沒有 halt_reason → 指引卡照舊、沒有說明行", () => {
    renderCard("halted", EXPIRED);
    expect(screen.getByText(c.closeAllDone.title)).toBeInTheDocument();
    expect(screen.queryByText(c.authExpiryHaltNote)).toBeNull();
  });

  it("(h) halt_reason=null 同上（其他熔斷原因後端回 null）", () => {
    renderCard("halted", LIVE, null);
    expect(screen.getByText(c.closeAllDone.title)).toBeInTheDocument();
    expect(screen.queryByText(c.authExpiryHaltNote)).toBeNull();
  });

  it("(i) state=following 卻帶 halt_reason=agent_expiry（不一致輸入）→ 沒有說明行", () => {
    renderCard("following", LIVE, "agent_expiry");
    expect(screen.queryByText(c.authExpiryHaltNote)).toBeNull();
    expect(screen.queryByText(c.closeAllDone.title)).toBeNull();
  });

  it("(i) state=paused 帶 halt_reason 同樣不顯示", () => {
    renderCard("paused", LIVE, "agent_expiry");
    expect(screen.queryByText(c.authExpiryHaltNote)).toBeNull();
  });

  it("到期前 15 分鐘內（授權仍有效）徽章仍是「已停止」、不是「授權已到期」", () => {
    renderCard("halted", LIVE, "agent_expiry");
    expect(screen.getByText(c.stateHalted)).toBeInTheDocument();
    expect(screen.queryByText(c.stateAuthExpired)).toBeNull();
    expect(screen.getByText(c.authExpiryHaltNote)).toBeInTheDocument();
  });
});

describe("新文案不含急迫用語（2026-09-29 裁決）", () => {
  const URGENT = /請儘速|儘速|立即|馬上|urgent|immediately|as soon as possible/i;
  const texts = (): string[] => [
    COPY.dashboard.status.authExpiryHaltNote,
    COPY_EN.dashboard.status.authExpiryHaltNote,
    COPY.settings.risk.halted.agentExpiryNote,
    COPY.settings.risk.halted.agentExpiryLink,
    COPY_EN.settings.risk.halted.agentExpiryNote,
    COPY_EN.settings.risk.halted.agentExpiryLink,
  ];

  it("(l) ZH／EN 新文案皆非空且無急迫用語", () => {
    for (const t of texts()) {
      expect(t.length).toBeGreaterThan(0);
      expect(t).not.toMatch(URGENT);
    }
  });
});
