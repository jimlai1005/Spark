/**
 * StatusCard — 授權已到期標籤覆寫（plan 2026-12-24 D11／Task 7 第 4 點）。
 * 新檔（不改既有 `StatusCard.test.tsx`）。
 */
import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import type { DashboardAgentAuthz, DashboardStatus } from "@/lib/api";
import { COPY_ZH as COPY } from "@/lib/copy";

vi.mock("@/lib/useSignTypedData", () => ({
  useSignTypedData: () => ({ signRaw: vi.fn(), chainId: 42161, ready: true }),
}));

import { StatusCard } from "./StatusCard";

const c = COPY.dashboard.status;
const EXPIRED: DashboardAgentAuthz = {
  known: true, authorized: false, valid_until: null, days_left: null, renewable: true,
};
const LIVE: DashboardAgentAuthz = {
  known: true, authorized: true, valid_until: "2027-06-20T12:00:00Z", days_left: 100, renewable: false,
};

function renderCard(state: DashboardStatus["state"], agent: DashboardAgentAuthz | null | undefined) {
  const status: DashboardStatus = {
    strategy_name: "Filet Alpha", state, following_days: 12, signal_source_ok: true,
    agent,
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
