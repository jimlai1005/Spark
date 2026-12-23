"use client";
import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import {
  ApiError, postAgentRenewalConfirm, postAgentRenewalPayload,
  type DashboardAgentAuthz,
} from "@/lib/api";
import { runApprovalFlow, type ApprovalResult } from "@/lib/approvalFlow";
import { useCopy } from "@/lib/lang";
import { recoverSigner, submitToHl, type HlSubmitResult } from "@/lib/hl";
import { useSignTypedData } from "@/lib/useSignTypedData";
import { InfoHint } from "./InfoHint";

/** 剩餘天數 → 顏色層級（只用數字顏色表達，不加外框／背景；2026-09-29 裁決）。 */
export function agentLevel(daysLeft: number | null): "ok" | "warn" | "danger" {
  if (daysLeft == null) return "ok";
  if (daysLeft <= 3) return "danger";
  if (daysLeft <= 14) return "warn";
  return "ok";
}

/** 續簽確認的重試上限（含第一次）；409 `not_yet_onchain` 代表鏈上尚未看到新金鑰。 */
const CONFIRM_ATTEMPTS = 5;
const CONFIRM_RETRY_MS = 2000;

type Phase =
  | { t: "idle" }
  | { t: "busy" }
  | { t: "done" }
  | { t: "confirming" }
  | { t: "error"; message: string; retrySubmit?: () => Promise<HlSubmitResult> };

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

/**
 * 策略狀態卡的「授權到期日」列（plan 2026-12-24 Task 7；U3／U5／U6）。
 * 到期日常駐；「重新授權」只在後端判定 `renewable` 時渲染（不存在，非 disabled）。
 */
export function AgentAuthRow({
  agent, loginAddress, retryDelayMs = CONFIRM_RETRY_MS,
}: {
  agent: DashboardAgentAuthz | null | undefined;
  loginAddress: string;
  /** 測試用：confirm 409 重試的間隔（預設 2 秒）。 */
  retryDelayMs?: number;
}) {
  const COPY = useCopy();
  const c = COPY.dashboard.status;
  const queryClient = useQueryClient();
  const { signRaw, chainId } = useSignTypedData();
  const [phase, setPhase] = useState<Phase>({ t: "idle" });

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

  /** HL 已收下簽名之後：確認（409 重試）→ 刷新儀表板。只有鏈上確實讀到才算成功。 */
  async function confirmAndRefresh() {
    for (let attempt = 1; attempt <= CONFIRM_ATTEMPTS; attempt++) {
      try {
        const r = await postAgentRenewalConfirm();
        if (r.known === true && r.authorized === true) {
          setPhase({ t: "done" });
        } else {
          // 200 但鏈上讀不到（或仍未授權）：不算續簽成功。
          setPhase({ t: "confirming" });
        }
        await refresh();
        return;
      } catch (err) {
        const retryable = err instanceof ApiError && err.status === 409 && err.code === "not_yet_onchain";
        if (retryable && attempt < CONFIRM_ATTEMPTS) {
          await sleep(retryDelayMs);
          continue;
        }
        break;
      }
    }
    // 五次仍未確認，或其他錯誤：簽名已送出，中性提示即可，儀表板輪詢會自行更新。
    setPhase({ t: "confirming" });
    await refresh();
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
  const showButton = agent.known && agent.renewable;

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
            disabled={!chainId || !loginAddress || busy}
            onClick={() => void handleRenew()}
          >
            {busy ? c.renewBusy : c.renewBtn}
          </button>
        )}
      </div>
      {phase.t === "done" && <p className="dash-agent-note" role="status">{c.renewDone}</p>}
      {phase.t === "confirming" && <p className="dash-agent-note" role="status">{c.renewConfirming}</p>}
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
