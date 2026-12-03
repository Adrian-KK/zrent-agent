// Concordium 浏览器钱包封装。调用方式参照仓库里的 experiments/wallet-trial/trial.html：
// connect() → requestVerifiablePresentation(challenge, statements)。
import type { ProofRequest } from "../api/requests";

interface ConcordiumWallet {
  connect(): Promise<unknown>;
  requestVerifiablePresentation(challenge: string, statements: unknown[]): Promise<unknown>;
}

declare global {
  interface Window {
    concordium?: ConcordiumWallet;
  }
}

export type WalletResult =
  | { kind: "presentation"; presentation: Record<string, unknown> }
  | { kind: "cancelled" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string };

// 钱包拒绝时抛出的错误没有统一的错误码，只能按消息归类：
// 用户主动关闭或拒绝 → cancelled；其余一律当作通用报错，不替用户判定「收入不足」。
const CANCEL_PATTERN = /reject|cancel|declin|denied|dismiss|closed|拒绝|取消/i;

export function classifyWalletError(err: unknown): WalletResult {
  const message = err instanceof Error ? err.message : typeof err === "string" ? err : "";
  if (CANCEL_PATTERN.test(message)) return { kind: "cancelled" };
  return { kind: "error", message: message || "钱包返回了未知错误" };
}

// 按后端给的挑战、登记号和条件向钱包要证明。条件和登记号都来自后端，页面不自己拼。
export async function requestIncomeProof(proof: ProofRequest): Promise<WalletResult> {
  const wallet = window.concordium;
  if (!wallet) return { kind: "unavailable" };

  try {
    await wallet.connect();

    const { statement } = proof;
    if (statement.type !== "AttributeInRange") {
      return { kind: "error", message: `不支持的证明条件：${statement.type}` };
    }
    const statements = [
      {
        idQualifier: { type: "sci", issuers: [{ index: BigInt(proof.registryIndex), subindex: 0n }] },
        statement: [{ ...statement, lower: BigInt(statement.lower), upper: BigInt(statement.upper) }],
      },
    ];

    const raw = await wallet.requestVerifiablePresentation(proof.challenge, statements);
    const presentation = (typeof raw === "string" ? JSON.parse(raw) : raw) as Record<string, unknown>;
    return { kind: "presentation", presentation };
  } catch (err) {
    return classifyWalletError(err);
  }
}
