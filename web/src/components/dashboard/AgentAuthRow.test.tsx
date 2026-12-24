/**
 * AgentAuthRow — 代理授權到期日列、一鍵重新授權、到期說明提示（plan 2026-12-24 Task 7；
 * 使用者裁決 U3／U5／U6）。簽署編排（runApprovalFlow）不 mock：用真的，才能驗呼叫順序與
 * 失敗分類對成既有 `wizard.errors.*` 文案。
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError, type DashboardAgentAuthz } from "@/lib/api";
import type { HlTypedData } from "@/lib/hl";
import { COPY_EN, COPY_ZH as COPY } from "@/lib/copy";

const calls: string[] = [];
const signRaw = vi.fn();
const recoverSigner = vi.fn();
const submitToHl = vi.fn();
const postAgentRenewalPayload = vi.fn();
const postAgentRenewalConfirm = vi.fn();
let chainIdMock: number | undefined = 42161;
let readyMock = true;
let walletStatusMock: "connected" | "disconnected" | "connecting" | "reconnecting" = "connected";
const loginStart = vi.fn();
const loginChoose = vi.fn();
const loginCancelPicker = vi.fn();
const CANDIDATES = [{ id: "a", name: "Wallet A" }, { id: "b", name: "Wallet B" }];
const loginMock: {
  phase: "idle" | "connecting" | "signing"; error: string | null; pickerOpen: boolean;
} = { phase: "idle", error: null, pickerOpen: false };

vi.mock("@/lib/useSignTypedData", () => ({
  useSignTypedData: () => ({
    signRaw: (...a: unknown[]) => signRaw(...a),
    chainId: chainIdMock,
    ready: readyMock,
  }),
}));
vi.mock("wagmi", () => ({ useAccount: () => ({ status: walletStatusMock }) }));
vi.mock("@/lib/useWalletLogin", () => ({
  useWalletLogin: () => ({
    ...loginMock,
    candidates: CANDIDATES,
    start: (...a: unknown[]) => loginStart(...a),
    choose: (...a: unknown[]) => loginChoose(...a),
    cancelPicker: (...a: unknown[]) => loginCancelPicker(...a),
  }),
}));
vi.mock("@/components/WalletPicker", () => ({
  WalletPicker: (p: {
    candidates: readonly { id: string; name: string }[]; busy?: boolean;
    onPick: (c: { id: string; name: string }) => void; onCancel: () => void;
  }) => (
    <div data-testid="wallet-picker" data-busy={String(Boolean(p.busy))}>
      {p.candidates.map((cn) => (
        <button key={cn.id} type="button" onClick={() => p.onPick(cn)}>{`pick-${cn.id}`}</button>
      ))}
      <button type="button" onClick={p.onCancel}>picker-cancel</button>
    </div>
  ),
}));
vi.mock("@/lib/hl", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  recoverSigner: (...a: unknown[]) => recoverSigner(...a),
  submitToHl: (...a: unknown[]) => submitToHl(...a),
}));
vi.mock("@/lib/api", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  postAgentRenewalPayload: (...a: unknown[]) => postAgentRenewalPayload(...a),
  postAgentRenewalConfirm: (...a: unknown[]) => postAgentRenewalConfirm(...a),
}));

import { AgentAuthRow } from "./AgentAuthRow";

const c = COPY.dashboard.status;
const e = COPY.wizard.errors;
const LOGIN = "0xabc0000000000000000000000000000000000001";
const TD = { domain: {}, types: {}, primaryType: "HyperliquidTransaction:ApproveAgent", message: {} } as unknown as HlTypedData;

function agent(over: Partial<DashboardAgentAuthz> = {}): DashboardAgentAuthz {
  return {
    known: true, authorized: true, valid_until: "2027-06-20T12:00:00Z", days_left: 180,
    renewable: false, ...over,
  };
}
const EXPIRED: DashboardAgentAuthz = {
  known: true, authorized: false, valid_until: null, days_left: null, renewable: true,
};
const notYet = () => new ApiError("client", "not yet", 409, "not yet", undefined, "not_yet_onchain");

let qc: QueryClient;
// 慢速輪詢間隔預設給一個大值：既有測試只關心快速階段，不讓慢速輪詢在測試期間發生
// （卸載時計時器會被清掉）；慢速輪詢的測試明確傳小值。
function renderRow(
  a: DashboardAgentAuthz | null | undefined,
  opts: { retryDelayMs?: number; slowRetryDelayMs?: number } = {},
) {
  return render(
    <QueryClientProvider client={qc}>
      <AgentAuthRow
        agent={a}
        loginAddress={LOGIN}
        retryDelayMs={opts.retryDelayMs ?? 1}
        slowRetryDelayMs={opts.slowRetryDelayMs ?? 3_600_000}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  calls.length = 0;
  chainIdMock = 42161;
  readyMock = true;
  walletStatusMock = "connected";
  loginMock.phase = "idle";
  loginMock.error = null;
  loginMock.pickerOpen = false;
  qc = new QueryClient();
  vi.spyOn(qc, "invalidateQueries").mockImplementation(async () => { calls.push("invalidate"); });
  postAgentRenewalPayload.mockImplementation(async () => {
    calls.push("payload");
    return { typed_data: TD, agent_address: "0x" + "2".repeat(40), valid_until: "2027-06-20T12:00:00Z" };
  });
  signRaw.mockImplementation(async () => { calls.push("sign"); return "0xsig"; });
  recoverSigner.mockImplementation(async () => LOGIN);
  submitToHl.mockImplementation(async () => { calls.push("submit"); return { ok: true }; });
  postAgentRenewalConfirm.mockImplementation(async () => {
    calls.push("confirm");
    return agent({ days_left: 179 });
  });
});

describe("AgentAuthRow — 顯示", () => {
  it("agent 為 null／undefined → 不渲染", () => {
    const { container, rerender } = renderRow(null);
    expect(container).toBeEmptyDOMElement();
    rerender(
      <QueryClientProvider client={qc}>
        <AgentAuthRow agent={undefined} loginAddress={LOGIN} />
      </QueryClientProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("authorized → 「授權到期日 YYYY-MM-DD（剩 N 天）」", () => {
    renderRow(agent());
    expect(screen.getByText(c.authExpiryLabel)).toBeInTheDocument();
    expect(screen.getByText(`2027-06-20${c.authDaysLeftPrefix}180${c.authDaysLeftSuffix}`)).toBeInTheDocument();
  });

  it.each([
    [180, "ok"], [15, "ok"], [14, "warn"], [4, "warn"], [3, "danger"], [0, "danger"],
  ])("days_left=%i → data-level=%s", (days, level) => {
    const { container } = renderRow(agent({ days_left: days }));
    expect(container.querySelector("[data-level]")).toHaveAttribute("data-level", level);
  });

  it("已到期（authorized=false）→ 顯示「已到期」、data-level=danger", () => {
    renderRow(EXPIRED);
    const v = screen.getByText(c.authExpired);
    expect(v).toHaveAttribute("data-level", "danger");
  });

  it("known=false → 「—」、沒有 data-level、沒有按鈕（只有說明圖示）、不顯示已到期", () => {
    const { container } = renderRow({
      known: false, authorized: null, valid_until: null, days_left: null, renewable: false,
    });
    expect(screen.getByText(c.authUnknown)).toBeInTheDocument();
    expect(screen.queryByText(c.authExpired)).toBeNull();
    expect(container.querySelector("[data-level]")).toBeNull();
    expect(screen.queryByRole("button", { name: c.renewBtn })).toBeNull();
    // 說明圖示照樣顯示
    expect(screen.getByRole("button", { name: c.authExpiryHintLabel })).toBeInTheDocument();
  });

  it("renewable=false → DOM 內沒有重新授權按鈕（不是 disabled，是不存在）", () => {
    const { container } = renderRow(agent({ renewable: false }));
    expect(screen.queryByText(c.renewBtn)).toBeNull();
    expect(container.querySelectorAll("button")).toHaveLength(1); // 只剩說明圖示
  });

  it("renewable=true → 有按鈕；authorized 時次要樣式、已到期時主要樣式", () => {
    const { unmount } = renderRow(agent({ days_left: 20, renewable: true }));
    const b1 = screen.getByRole("button", { name: c.renewBtn });
    expect(b1.className).toContain("btn-secondary");
    expect(b1.className).not.toContain("btn-primary");
    unmount();
    renderRow(EXPIRED);
    const b2 = screen.getByRole("button", { name: c.renewBtn });
    expect(b2.className).toContain("btn-primary");
  });

  it("chainId 缺失 → 按鈕 disabled", () => {
    chainIdMock = undefined;
    renderRow(EXPIRED);
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
  });

  it("新增文案不含急迫用語（ZH／EN）", () => {
    const keys = [
      "authExpiryLabel", "authExpired", "renewBtn", "renewBusy", "renewConfirming",
      "renewDone", "stateAuthExpired", "authExpiryHintLabel", "authExpiryHint",
      "renewPending",
    ] as const;
    for (const k of keys) {
      expect(c[k]).not.toMatch(/請儘速|儘速|嚴重|立即|馬上|警告/);
      expect(COPY_EN.dashboard.status[k]).not.toMatch(
        /urgent|severe|immediately|warning|asap|as soon as possible/i);
    }
  });
});

describe("AgentAuthRow — 說明提示（U6）", () => {
  const hintBtn = () => screen.getByRole("button", { name: c.authExpiryHintLabel });

  it("預設不顯示說明（hidden，不佔版面）；aria-describedby 指向說明元素", () => {
    renderRow(agent());
    const tip = screen.getByRole("tooltip", { hidden: true });
    expect(tip).toHaveTextContent(c.authExpiryHint);
    expect(tip).not.toBeVisible();
    expect(hintBtn()).toHaveAttribute("aria-describedby", tip.id);
  });

  it("hover 顯示、移出收起", async () => {
    renderRow(agent());
    await userEvent.hover(hintBtn());
    expect(screen.getByText(c.authExpiryHint)).toBeVisible();
    await userEvent.unhover(hintBtn());
    expect(screen.getByRole("tooltip", { hidden: true })).not.toBeVisible();
  });

  it("鍵盤 focus 顯示、blur 收起", async () => {
    renderRow(agent());
    await userEvent.tab();
    expect(hintBtn()).toHaveFocus();
    expect(screen.getByText(c.authExpiryHint)).toBeVisible();
    await userEvent.tab();
    expect(screen.getByRole("tooltip", { hidden: true })).not.toBeVisible();
  });

  it("點擊（觸控）顯示、再點一次收起", () => {
    renderRow(agent());
    fireEvent.click(hintBtn());
    expect(screen.getByText(c.authExpiryHint)).toBeVisible();
    fireEvent.click(hintBtn());
    expect(screen.getByRole("tooltip", { hidden: true })).not.toBeVisible();
  });

  it("Esc 收起（即使仍在 focus 中）", async () => {
    renderRow(agent());
    await userEvent.tab();
    expect(screen.getByText(c.authExpiryHint)).toBeVisible();
    await userEvent.keyboard("{Escape}");
    expect(screen.getByRole("tooltip", { hidden: true })).not.toBeVisible();
  });

  it("已到期時同樣有說明圖示", () => {
    renderRow(EXPIRED);
    expect(hintBtn()).toBeInTheDocument();
  });
});

describe("AgentAuthRow — 一鍵重新授權", () => {
  const click = () => userEvent.click(screen.getByRole("button", { name: c.renewBtn }));

  it("成功路徑：payload → sign → submit → confirm → invalidate，顯示「已更新授權」", async () => {
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(calls).toEqual(["payload", "sign", "submit", "confirm", "invalidate"]);
    expect(postAgentRenewalPayload).toHaveBeenCalledWith(42161);
    expect(signRaw).toHaveBeenCalledWith(JSON.stringify(TD)); // typed data 原文
    expect(qc.invalidateQueries).toHaveBeenCalledWith({ queryKey: ["me-dashboard"] });
  });

  it("confirm 409 兩次後成功 → 重試至成功、才 invalidate", async () => {
    postAgentRenewalConfirm
      .mockRejectedValueOnce(notYet())
      .mockRejectedValueOnce(notYet())
      .mockResolvedValueOnce(agent());
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(3);
    expect(calls.at(-1)).toBe("invalidate");
  });

  it("confirm 五次仍 409 → 中性「確認中」提示，不顯示成功", async () => {
    postAgentRenewalConfirm.mockRejectedValue(notYet());
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(5);
    expect(screen.queryByText(c.renewDone)).toBeNull();
  });

  it("confirm 回 502（非 not_yet_onchain）→ 不重試，直接顯示確認中提示", async () => {
    postAgentRenewalConfirm.mockRejectedValue(new ApiError("upstream", "bad gateway", 502, "bad gateway"));
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(c.renewDone)).toBeNull();
    expect(calls.at(-1)).toBe("invalidate");
  });

  it("confirm 回 409 但代碼不是 not_yet_onchain（no_agent）→ 不重試、不進慢速輪詢、直接 renewPending", async () => {
    postAgentRenewalConfirm.mockRejectedValue(
      new ApiError("client", "no agent", 409, "no agent", undefined, "no_agent"),
    );
    // 慢速間隔設成 1ms：若誤進慢速輪詢，會立刻多打一次 confirm（預設 1 小時會把這個錯藏住）。
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewPending)).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(c.renewConfirming)).toBeNull();
    expect(screen.getByRole("button", { name: c.renewBtn })).not.toBeDisabled();
  });

  it("confirm 回 200 但 known=false → 不顯示續簽成功，顯示確認中提示", async () => {
    postAgentRenewalConfirm.mockResolvedValue({
      known: false, authorized: null, valid_until: null, days_left: null, renewable: false,
    });
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    expect(screen.queryByText(c.renewDone)).toBeNull();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(1);
  });

  it("錢包拒簽 → 不呼叫 submit／confirm，顯示既有的拒簽文案", async () => {
    signRaw.mockRejectedValue(new Error("user rejected"));
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(e.walletRejected)).toBeInTheDocument();
    expect(submitToHl).not.toHaveBeenCalled();
    expect(postAgentRenewalConfirm).not.toHaveBeenCalled();
    expect(qc.invalidateQueries).not.toHaveBeenCalled();
    // 按鈕仍在，可重試
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeEnabled();
  });

  it("簽名者與登入帳號不符 → 不送 HL、不 confirm，顯示帳號不符文案", async () => {
    recoverSigner.mockResolvedValue("0x" + "9".repeat(40));
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(e.signerMismatch)).toBeInTheDocument();
    expect(submitToHl).not.toHaveBeenCalled();
    expect(postAgentRenewalConfirm).not.toHaveBeenCalled();
  });

  it("取 payload 失敗 → payloadFailed 文案", async () => {
    postAgentRenewalPayload.mockRejectedValue(new ApiError("upstream", "x", 502, "x"));
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(e.payloadFailed)).toBeInTheDocument();
    expect(signRaw).not.toHaveBeenCalled();
  });

  it("HL 拒絕（semantic）→ hlSemantic 文案、不 confirm", async () => {
    submitToHl.mockResolvedValue({ ok: false, kind: "semantic", message: "no" });
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(e.hlSemantic)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).not.toHaveBeenCalled();
  });

  it("HL 暫時失敗（transient）→ 重試鈕重送同一簽名（不重取 payload），成功後 confirm", async () => {
    submitToHl
      .mockResolvedValueOnce({ ok: false, kind: "transient", message: "net" })
      .mockResolvedValueOnce({ ok: true });
    renderRow(EXPIRED);
    await click();
    expect(await screen.findByText(e.hlTransient)).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: COPY.common.retry }));
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalPayload).toHaveBeenCalledTimes(1);
    expect(signRaw).toHaveBeenCalledTimes(1);
    expect(submitToHl).toHaveBeenCalledTimes(2);
    await waitFor(() => expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(1));
  });

  it("簽署中按鈕 disabled 並顯示簽署中文案（防連點）", async () => {
    let release: (v: string) => void = () => undefined;
    signRaw.mockImplementation(() => new Promise<string>((r) => { release = r; }));
    renderRow(EXPIRED);
    await click();
    const busy = await screen.findByRole("button", { name: c.renewBusy });
    expect(busy).toBeDisabled();
    release("0xsig");
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
  });
});

// ── plan 2026-12-24 T10-fix2 G2（R17）：確認中改為慢速輪詢，「稍後會自動更新」要成真 ──────
describe("AgentAuthRow — 確認中慢速輪詢（G2）", () => {
  const click = () => userEvent.click(screen.getByRole("button", { name: c.renewBtn }));
  const badGateway = () => new ApiError("upstream", "bad gateway", 502, "bad gateway");
  const noAgent = () => new ApiError("client", "no agent", 409, "no agent", undefined, "no_agent");

  it("(f) 快速階段 5 次 409 後，慢速第 2 次成功 → renewDone、confirm 共 7 次、最後有 invalidate", async () => {
    for (let i = 0; i < 6; i++) postAgentRenewalConfirm.mockRejectedValueOnce(notYet());
    postAgentRenewalConfirm.mockResolvedValueOnce(agent({ days_left: 179 }));
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(7);
    expect(calls.at(-1)).toBe("invalidate");
    // 兩次 invalidate：進入「確認中」一次、慢速輪詢成功後再一次——少了後者，儀表板會
    // 停在續簽前的到期日與按鈕（mock 的 rejected/resolved once 不寫 calls，所以要數次數）。
    await waitFor(() => expect(qc.invalidateQueries).toHaveBeenCalledTimes(2));
    expect(screen.queryByText(c.renewConfirming)).toBeNull();
    expect(screen.queryByText(c.renewPending)).toBeNull();
  });

  it("(g) 快速階段 502 → 進慢速、第 1 次成功 → renewDone", async () => {
    postAgentRenewalConfirm.mockRejectedValueOnce(badGateway());
    postAgentRenewalConfirm.mockResolvedValueOnce(agent({ days_left: 179 }));
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(2);
    expect(calls.at(-1)).toBe("invalidate");
  });

  it("(h) 慢速 12 次全 409 → renewPending、不顯示 renewDone、confirm 共 17 次、按鈕可按、再 invalidate", async () => {
    postAgentRenewalConfirm.mockRejectedValue(notYet());
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewPending)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(17);
    expect(screen.queryByText(c.renewDone)).toBeNull();
    expect(screen.queryByText(c.renewConfirming)).toBeNull();
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeEnabled();
    expect(calls.at(-1)).toBe("invalidate");
    // 進入確認中一次、用完再一次
    expect(calls.filter((x) => x === "invalidate")).toHaveLength(2);
  });

  it("(i) 確認中（慢速輪詢期間）按鈕 disabled；簽署中也 disabled", async () => {
    postAgentRenewalConfirm.mockRejectedValue(badGateway());
    renderRow(EXPIRED, { slowRetryDelayMs: 3_600_000 });
    await click();
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
  });

  it("(j) 慢速期間卸載 → 之後 confirm 呼叫數不再增加", async () => {
    postAgentRenewalConfirm.mockRejectedValue(badGateway());
    const { unmount } = renderRow(EXPIRED, { slowRetryDelayMs: 20 });
    await click();
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    unmount();
    const n = postAgentRenewalConfirm.mock.calls.length;
    await new Promise((r) => setTimeout(r, 200)); // 足夠慢速輪詢再跑好幾次（若沒停）
    expect(postAgentRenewalConfirm.mock.calls.length).toBe(n);
  });

  it("(j2) 慢速輪詢中的 confirm 還在飛行時卸載 → 它回來之後不再排下一次、不再呼叫", async () => {
    let release: (e: unknown) => void = () => undefined;
    postAgentRenewalConfirm.mockRejectedValueOnce(badGateway());
    postAgentRenewalConfirm.mockImplementationOnce(
      () => new Promise((_res, rej) => { release = rej; }));
    postAgentRenewalConfirm.mockRejectedValue(notYet());
    const { unmount } = renderRow(EXPIRED, { slowRetryDelayMs: 20 });
    await click();
    await waitFor(() => expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(2)); // 慢速第 1 次在飛
    unmount();
    release(notYet());
    await new Promise((r) => setTimeout(r, 200));
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(2);
  });

  it("(k) 慢速遇 409 no_agent → 立即停止、renewPending", async () => {
    postAgentRenewalConfirm.mockRejectedValueOnce(badGateway());
    postAgentRenewalConfirm.mockRejectedValue(noAgent());
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewPending)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(c.renewDone)).toBeNull();
  });

  it("(l) 200 但 known=false → 繼續輪詢（不顯示成功），之後 known && authorized 才成功", async () => {
    const unknown = { known: false, authorized: null, valid_until: null, days_left: null, renewable: false };
    postAgentRenewalConfirm
      .mockResolvedValueOnce(unknown)   // 快速階段第 1 次：不算成功、進慢速
      .mockResolvedValueOnce(unknown)
      .mockResolvedValueOnce({ ...agent(), authorized: false })   // 已知但仍未授權：同樣繼續
      .mockResolvedValueOnce(agent({ days_left: 179 }));
    renderRow(EXPIRED, { slowRetryDelayMs: 1 });
    await click();
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalConfirm).toHaveBeenCalledTimes(4);
  });

  it("確認中的說明文案在 ZH／EN 都有 renewPending，且不含急迫用語", () => {
    for (const cp of [COPY.dashboard.status, COPY_EN.dashboard.status]) {
      expect(cp.renewPending).toBeTruthy();
      expect(cp.renewPending).not.toMatch(
        /儘速|立即|馬上|urgent|immediately|as soon as possible/i);
    }
  });
});

describe("AgentAuthRow — 錢包未連接時的重新連接（裁決 R20，Task 10-fix4）", () => {
  const badGateway = () => new ApiError("upstream", "bad gateway", 502, "bad gateway");
  const tree = (a: DashboardAgentAuthz, slowRetryDelayMs = 3_600_000) => (
    <QueryClientProvider client={qc}>
      <AgentAuthRow agent={a} loginAddress={LOGIN} retryDelayMs={1} slowRetryDelayMs={slowRetryDelayMs} />
    </QueryClientProvider>
  );
  const disconnect = () => { walletStatusMock = "disconnected"; chainIdMock = undefined; };

  it("(a) disconnected＋renewable：按鈕是「重新連接錢包」、可按；按下只呼叫 login.start", async () => {
    disconnect();
    renderRow(EXPIRED);
    const btn = screen.getByRole("button", { name: c.reconnectBtn });
    expect(btn).toBeEnabled();
    expect(screen.queryByRole("button", { name: c.renewBtn })).toBeNull();
    await userEvent.click(btn);
    expect(loginStart).toHaveBeenCalledTimes(1);
    expect(postAgentRenewalPayload).toHaveBeenCalledTimes(0);
    expect(signRaw).toHaveBeenCalledTimes(0);
    expect(submitToHl).toHaveBeenCalledTimes(0);
  });

  it.each(["reconnecting", "connecting"] as const)(
    "(b) %s：維持「重新授權」disabled、不出現 reconnectBtn", (st) => {
      walletStatusMock = st;
      chainIdMock = undefined;
      renderRow(EXPIRED);
      expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
      expect(screen.queryByText(c.reconnectBtn)).toBeNull();
    });

  it("(b2) 已連線、有 chainId 但簽名用的 client 還沒就緒（ready=false）→「重新授權」disabled、不出現 reconnectBtn", () => {
    // 連線剛還原的瞬間：這時讓按鈕可按，按下會直接得到「wallet not ready」的錯誤。
    readyMock = false;
    renderRow(EXPIRED);
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
    expect(screen.queryByText(c.reconnectBtn)).toBeNull();
  });

  it("(c) disconnected → 連上後 rerender：變回「重新授權」可按；此時按下才走續簽（payload 1 次）", async () => {
    disconnect();
    const { rerender } = renderRow(EXPIRED);
    expect(screen.getByRole("button", { name: c.reconnectBtn })).toBeEnabled();
    walletStatusMock = "connected";
    chainIdMock = 42161;
    rerender(tree(EXPIRED));
    const btn = screen.getByRole("button", { name: c.renewBtn });
    expect(btn).toBeEnabled();
    expect(screen.queryByText(c.reconnectBtn)).toBeNull();
    expect(postAgentRenewalPayload).toHaveBeenCalledTimes(0);
    await userEvent.click(btn);
    expect(await screen.findByText(c.renewDone)).toBeInTheDocument();
    expect(postAgentRenewalPayload).toHaveBeenCalledTimes(1);
    expect(loginStart).toHaveBeenCalledTimes(0);
  });

  it("(d) login.pickerOpen → 渲染 WalletPicker；onPick→login.choose、onCancel→login.cancelPicker", async () => {
    disconnect();
    loginMock.pickerOpen = true;
    renderRow(EXPIRED);
    expect(screen.getByTestId("wallet-picker")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "pick-a" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "pick-b" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "pick-b" }));
    expect(loginChoose).toHaveBeenCalledTimes(1);
    expect(loginChoose).toHaveBeenCalledWith(CANDIDATES[1]);
    await userEvent.click(screen.getByRole("button", { name: "picker-cancel" }));
    expect(loginCancelPicker).toHaveBeenCalledTimes(1);
  });

  it("(d2) pickerOpen 為 false → 沒有 WalletPicker", () => {
    disconnect();
    renderRow(EXPIRED);
    expect(screen.queryByTestId("wallet-picker")).toBeNull();
  });

  it("(e) login.error 有值 → 以 role=status 顯示；為 null 時不顯示", () => {
    disconnect();
    loginMock.error = "連線失敗，請再試一次";
    renderRow(EXPIRED);
    expect(screen.getByRole("status")).toHaveTextContent("連線失敗，請再試一次");
  });

  it("(e2) login.error 為 null → 沒有 status 區塊", () => {
    disconnect();
    renderRow(EXPIRED);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it.each(["connecting", "signing"] as const)(
    "(f) login.phase=%s → reconnectBtn disabled", (ph) => {
      disconnect();
      loginMock.phase = ph;
      renderRow(EXPIRED);
      expect(screen.getByRole("button", { name: c.reconnectBtn })).toBeDisabled();
    });

  it("(f2) loginAddress 為空 → reconnectBtn disabled", () => {
    disconnect();
    render(
      <QueryClientProvider client={qc}>
        <AgentAuthRow agent={EXPIRED} loginAddress="" />
      </QueryClientProvider>,
    );
    expect(screen.getByRole("button", { name: c.reconnectBtn })).toBeDisabled();
  });

  it.each([
    ["renewable:false", agent({ renewable: false })],
    ["known:false", { known: false, authorized: null, valid_until: null, days_left: null, renewable: true } as DashboardAgentAuthz],
  ])("(g) disconnected 但 %s → 沒有任何按鈕", (_n, a) => {
    disconnect();
    renderRow(a);
    expect(screen.queryByRole("button", { name: c.reconnectBtn })).toBeNull();
    expect(screen.queryByRole("button", { name: c.renewBtn })).toBeNull();
    expect(screen.queryByRole("button", { name: c.renewBusy })).toBeNull();
  });

  it("(h) 確認中途錢包變 disconnected → 按鈕仍 disabled、文字不變、輪詢照常打 confirm", async () => {
    postAgentRenewalConfirm.mockRejectedValue(badGateway());
    const { rerender } = renderRow(EXPIRED, { slowRetryDelayMs: 20 });
    await userEvent.click(screen.getByRole("button", { name: c.renewBtn }));
    expect(await screen.findByText(c.renewConfirming)).toBeInTheDocument();
    disconnect();
    rerender(tree(EXPIRED, 20));
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
    expect(screen.queryByText(c.reconnectBtn)).toBeNull();
    const before = postAgentRenewalConfirm.mock.calls.length;
    await waitFor(() => expect(postAgentRenewalConfirm.mock.calls.length).toBeGreaterThan(before));
    expect(screen.getByRole("button", { name: c.renewBtn })).toBeDisabled();
    expect(loginStart).toHaveBeenCalledTimes(0);
  });

  it("reconnectBtn 在 ZH／EN 的文案", () => {
    expect(COPY.dashboard.status.reconnectBtn).toBe("重新連接錢包");
    expect(COPY_EN.dashboard.status.reconnectBtn).toBe("Reconnect wallet");
  });
});
