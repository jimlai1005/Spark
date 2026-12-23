"use client";
import { useCallback } from "react";
import { useAccount, useConnectorClient } from "wagmi";

/**
 * 錢包簽 typed data 的共用 hook（抽自 `StepSign`）。
 * `signRaw` 走 raw `eth_signTypedData_v4`，typed data 原文——不經 viem 高階 API 重組
 * （設計定案 1／紅線 4）。`ready`＝錢包 client 與位址都已就緒；`chainId` 缺失時呼叫端
 * 應把送出鈕 disabled。
 */
export function useSignTypedData(): {
  signRaw: (typedDataJson: string) => Promise<string>;
  chainId: number | undefined;
  ready: boolean;
} {
  const { address, chainId } = useAccount();
  const { data: client } = useConnectorClient();

  const signRaw = useCallback(
    (typedDataJson: string): Promise<string> => {
      if (!client || !address) return Promise.reject(new Error("wallet not ready"));
      return client.request({
        method: "eth_signTypedData_v4",
        params: [address, typedDataJson],
      } as never) as Promise<string>;
    },
    [client, address],
  );

  return { signRaw, chainId, ready: Boolean(client && address) };
}
