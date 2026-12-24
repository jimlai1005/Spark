"use client";
import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useAccount, useConnectorClient, useSwitchChain } from "wagmi";
import { arbitrum } from "wagmi/chains";
import { WalletPicker } from "@/components/WalletPicker";
import {
  ApiError, postAgentRenewalConfirm, postAgentRenewalPayload,
  type DashboardAgentAuthz,
} from "@/lib/api";
import { runApprovalFlow, type ApprovalResult } from "@/lib/approvalFlow";
import { useCopy } from "@/lib/lang";
import { recoverSigner, submitToHl, type HlSubmitResult } from "@/lib/hl";
import { useSignTypedData } from "@/lib/useSignTypedData";
import { useWalletLogin } from "@/lib/useWalletLogin";
import { InfoHint } from "./InfoHint";

/** 剩餘天數 → 顏色層級（只用數字顏色表達，不加外框／背景；2026-09-29 裁決）。 */
export function agentLevel(daysLeft: number | null): "ok" | "warn" | "danger" {
  if (daysLeft == null) return "ok";
  if (daysLeft <= 3) return "danger";
  if (daysLeft <= 14) return "warn";
  return "ok";
}

/** 續簽確認的快速重試上限（含第一次）；409 `not_yet_onchain` 代表鏈上尚未看到新金鑰。 */
const CONFIRM_ATTEMPTS = 5;
const CONFIRM_RETRY_MS = 2000;
/**
 * 快速重試用完（或遇到其他錯誤）後的慢速輪詢（R17）：每 10 秒一次、最多 12 次（約 2 分鐘）。
 * 畫面上「稍後會自動更新」這句話靠它成真——儀表板本身不輪詢。
 */
const SLOW_CONFIRM_ATTEMPTS = 12;
const SLOW_CONFIRM_RETRY_MS = 10_000;

type Phase =
  | { t: "idle" }
  | { t: "busy" }
  | { t: "done" }
  | { t: "confirming" }
  | { t: "pending" }
  | { t: "error"; message: string; retrySubmit?: () => Promise<HlSubmitResult> };

/** 單次 confirm 的結果。ok＝鏈上確實讀到新授權；not_yet＝409 not_yet_onchain；
 *  no_agent＝409 no_agent（不可能自行恢復）；other＝其他錯誤，或 200 但不是 known && authorized。 */
type ConfirmOutcome = "ok" | "not_yet" | "no_agent" | "other";

async function tryConfirm(): Promise<ConfirmOutcome> {
  try {
    const r = await postAgentRenewalConfirm();
    return r.known === true && r.authorized === true ? "ok" : "other";
  } catch (err) {
    if (err instanceof ApiError && err.status === 409) {
      if (err.code === "not_yet_onchain") return "not_yet";
      if (err.code === "no_agent") return "no_agent";
    }
    return "other";
  }
}

/**
 * 策略狀態卡的「授權到期日」列（plan 2026-12-24 Task 7；U3／U5／U6）。
 * 到期日常駐；「重新授權」只在後端判定 `renewable` 時渲染（不存在，非 disabled）。
 */
export function AgentAuthRow({
  agent, loginAddress, retryDelayMs = CONFIRM_RETRY_MS,
  slowRetryDelayMs = SLOW_CONFIRM_RETRY_MS,
}: {
  agent: DashboardAgentAuthz | null | undefined;
  loginAddress: string;
  /** 測試用：confirm 409 重試的間隔（預設 2 秒）。 */
  retryDelayMs?: number;
  /** 測試用：慢速輪詢 confirm 的間隔（預設 10 秒）。 */
  slowRetryDelayMs?: number;
}) {
  const COPY = useCopy();
  const c = COPY.dashboard.status;
  const queryClient = useQueryClient();
  const { signRaw, chainId, ready } = useSignTypedData();
  const { status: walletStatus, chainId: accountChainId } = useAccount();
  // 與 useSignTypedData 內是同一筆 query（不會多發請求）；錢包停在 wagmi 未設定的鏈時它會
  // 丟 ConnectorChainMismatchError，而全站 query 不重試、永不過期，錯誤會一直留著（R21）。
  const { isError: clientIsError, refetch: refetchClient } = useConnectorClient();
  const { switchChainAsync } = useSwitchChain();
  const signable = ready && Boolean(chainId);
  // server session 仍有效、只是瀏覽器錢包上鎖／未連接：只連錢包、不重簽（同 wizard/ReconnectGate）。
  const login = useWalletLogin({ connectOnly: true });
  const [phase, setPhase] = useState<Phase>({ t: "idle" });
  // 卸載後必須停止輪詢（不再呼叫 confirm、不再 setState）。
  const aliveRef = useRef(true);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      if (timerRef.current != null) clearTimeout(timerRef.current);
      timerRef.current = null;
    };
  }, []);
  const [switching, setSwitching] = useState(false);
  const [switchFailed, setSwitchFailed] = useState(false);
  // 客戶自己在錢包切鏈：只在 chainId 變動、且 client query 處於錯誤時重抓一次（不會無限重抓）。
  const prevChainRef = useRef(accountChainId);
  useEffect(() => {
    if (prevChainRef.current === accountChainId) return;
    prevChainRef.current = accountChainId;
    if (clientIsError) void refetchClient();
  }, [accountChainId, clientIsError, refetchClient]);
  // 變成可簽時清掉「切換失敗」提示，避免日後再被擋時舊提示冒出來。
  useEffect(() => {
    if (signable) setSwitchFailed(false);
  }, [signable]);
  const sleep = (ms: number) =>
    new Promise<void>((resolve) => {
      timerRef.current = setTimeout(() => {
        timerRef.current = null;
        resolve();
      }, ms);
    });

  if (agent == null) return null;

  const errorCopy = (r: Extract<ApprovalResult, { ok: false }>): string => {
    const e = COPY.wizard.errors;
    switch (r.kind) {
      case "payload-failed": return e.payloadFailed;
      case "wallet-rejected": return e.walletRejected;
      case "signer-mismatch": return e.signerMismatch;
      case "hl-transient": return e.hlTransient;
      case "hl-semantic": return e.hlSemantic;
    }
  };

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["me-dashboard"] });

  /**
   * HL 已收下簽名之後：快速確認（409 重試）→ 慢速輪詢 → 刷新儀表板。
   * 只有鏈上確實讀到（`known && authorized`）才算成功；任何錯誤都不算失敗，只是還沒確認。
   */
  async function confirmAndRefresh() {
    let outcome: ConfirmOutcome = "other";
    for (let attempt = 1; attempt <= CONFIRM_ATTEMPTS; attempt++) {
      outcome = await tryConfirm();
      if (!aliveRef.current) return;
      if (outcome !== "not_yet" || attempt === CONFIRM_ATTEMPTS) break;
      await sleep(retryDelayMs);
      if (!aliveRef.current) return;
    }
    if (outcome === "ok") {
      setPhase({ t: "done" });
      void refresh();
      return;
    }
    if (outcome === "no_agent") {
      // 不可能自行恢復（後端已無這個帳號的 agent）：不進慢速輪詢、立即停止。
      setPhase({ t: "pending" });
      void refresh();
      return;
    }
    // 簽名已送出、鏈上尚未確認：中性提示，並在有限時間內慢速輪詢 confirm，
    // 讓「稍後會自動更新」成真。按鈕在 confirming 期間 disabled（再按會備出新金鑰，撞 E7）。
    setPhase({ t: "confirming" });
    void refresh();
    for (let i = 0; i < SLOW_CONFIRM_ATTEMPTS; i++) {
      await sleep(slowRetryDelayMs);
      if (!aliveRef.current) return;
      outcome = await tryConfirm();
      if (!aliveRef.current) return;
      if (outcome === "ok") {
        setPhase({ t: "done" });
        void refresh();
        return;
      }
      if (outcome === "no_agent") break; // 不可能自行恢復：立即停止
    }
    setPhase({ t: "pending" });
    void refresh();
  }

  async function handleRenew() {
    if (!chainId) return;
    setPhase({ t: "busy" });
    const r = await runApprovalFlow(
      {
        fetchPayload: () => postAgentRenewalPayload(chainId).then((x) => x.typed_data),
        signTypedData: signRaw,
        recover: recoverSigner,
        submit: submitToHl,
      },
      { expectedSigner: loginAddress },
    );
    if (r.ok) {
      await confirmAndRefresh();
    } else if (r.kind === "hl-transient") {
      setPhase({ t: "error", message: errorCopy(r), retrySubmit: r.retrySubmit });
    } else {
      setPhase({ t: "error", message: errorCopy(r) });
    }
  }

  /** 只做一件事：切到 Arbitrum 並重抓 client；不簽名、不自動接著續簽。 */
  async function handleSwitchChain() {
    setSwitchFailed(false);
    setSwitching(true);
    let failed = false;
    try {
      await switchChainAsync({ chainId: arbitrum.id });
      const r = await refetchClient();
      if (r?.isError) failed = true;
    } catch {
      failed = true;
    }
    if (!aliveRef.current) return;
    setSwitching(false);
    if (failed) setSwitchFailed(true);
  }

  async function handleRetrySubmit(retry: () => Promise<HlSubmitResult>) {
    setPhase({ t: "busy" });
    const res = await retry();
    if (res.ok) await confirmAndRefresh();
    else setPhase({ t: "error", message: COPY.wizard.errors.hlSemantic });
  }

  let value: React.ReactNode;
  let level: "ok" | "warn" | "danger" | undefined;
  if (!agent.known) {
    value = c.authUnknown;
  } else if (agent.authorized === false) {
    value = c.authExpired;
    level = "danger";
  } else if (agent.authorized === true && agent.valid_until) {
    level = agentLevel(agent.days_left);
    value = `${agent.valid_until.slice(0, 10)}${
      agent.days_left != null ? `${c.authDaysLeftPrefix}${agent.days_left}${c.authDaysLeftSuffix}` : ""
    }`;
  } else {
    value = c.authUnknown;
  }

  const busy = phase.t === "busy";
  // 確認中（含慢速輪詢期間）也不可再按：再按一次會備出新金鑰（撞 E7）。
  const lockButton = busy || phase.t === "confirming";
  const showButton = agent.known && agent.renewable;
  // 只在「錢包確定未連接」且不在簽名／確認流程中時，按鈕改為重新連接；
  // connecting／reconnecting（頁面剛載入還原連線）維持原樣，避免文字閃動。
  const needReconnect = !signable && walletStatus === "disconnected" && !lockButton;
  // 錢包已連線、卻簽不了、且 connector client 報錯（網路不是 wagmi 設定的鏈）：給「切換到 Arbitrum」。
  const chainBlocked = walletStatus === "connected" && !signable && clientIsError && !lockButton;

  return (
    <div className="dash-agent-row">
      <div className="dash-agent-line">
        <span className="dash-agent-label">{c.authExpiryLabel}</span>
        <InfoHint text={c.authExpiryHint} label={c.authExpiryHintLabel} />
        <span className="mono dash-agent-value" data-level={level}>{value}</span>
        {showButton && (
          <button
            type="button"
            className={`btn dash-agent-btn ${agent.authorized === false ? "btn-primary" : "btn-secondary"}`}
            disabled={
              needReconnect
                ? !loginAddress || login.phase !== "idle"
                : chainBlocked
                  ? !loginAddress || switching
                  : !signable || !loginAddress || lockButton
            }
            onClick={() => void (
              needReconnect ? login.start() : chainBlocked ? handleSwitchChain() : handleRenew()
            )}
          >
            {busy
              ? c.renewBusy
              : needReconnect ? c.reconnectBtn : chainBlocked ? c.switchChainBtn : c.renewBtn}
          </button>
        )}
      </div>
      {/* 只在仍需重新連接時顯示：錢包已從別的路徑連上後，這句就不再成立（第五輪 S-1）。 */}
      {login.error && needReconnect && (
        <p className="dash-agent-note" role="status">
          {login.error === COPY.login.noWallet ? login.error : c.reconnectFailed}
        </p>
      )}
      {switchFailed && chainBlocked && (
        <p className="dash-agent-note" role="status">{c.switchChainFailed}</p>
      )}
      {login.pickerOpen && (
        <WalletPicker
          candidates={login.candidates}
          busy={login.phase !== "idle"}
          onPick={(conn) => void login.choose(conn)}
          onCancel={login.cancelPicker}
        />
      )}
      {phase.t === "done" && <p className="dash-agent-note" role="status">{c.renewDone}</p>}
      {phase.t === "confirming" && <p className="dash-agent-note" role="status">{c.renewConfirming}</p>}
      {phase.t === "pending" && <p className="dash-agent-note" role="status">{c.renewPending}</p>}
      {phase.t === "error" && (
        <p className="dash-agent-note" role="status">
          {phase.message}
          {phase.retrySubmit && (
            <>
              {" "}
              <button type="button" className="btn btn-ghost dash-agent-retry"
                onClick={() => void handleRetrySubmit(phase.retrySubmit!)}>
                {COPY.common.retry}
              </button>
            </>
          )}
        </p>
      )}
    </div>
  );
}
