// Concordium browser wallet adapter:
// - Web3 ID verifiable presentations (AttributeInRange & AttributeInSet)
// - Native Testnet CCD TransferWithMemo with RFC 8949 CBOR text-string memo
import {
  AccountAddress,
  CcdAmount,
  DataBlob,
  type SimpleTransferWithMemoPayload,
} from "@concordium/web-sdk/types";
import type { ProofRequest } from "../api/requests";

export const ACCOUNT_TRANSACTION_TYPE_TRANSFER_WITH_MEMO = 22;
// Concordium Testnet /v0/genesisHash, also returned by the browser wallet's getSelectedChain().
export const TESTNET_GENESIS = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796";

export interface ConcordiumWallet {
  grpcTransport?: import("@protobuf-ts/runtime-rpc").RpcTransport;
  signMessage?(account: string, message: string): Promise<Record<string, Record<string, string>>>;
  addWeb3IdCredential?(
    credential: import("./credentialClaim").ClaimCredential<string | bigint>,
    metadata: { url: string },
    issue: (holderDid: string) => Promise<import("./credentialClaim").WalletIssueResult>,
  ): Promise<string>;
  connect(): Promise<string | undefined | unknown>;
  getMostRecentlySelectedAccount?(): Promise<string | undefined>;
  getSelectedChain?(): Promise<string | undefined>;
  requestVerifiablePresentation(challenge: string, statements: unknown[]): Promise<unknown>;
  sendTransaction?(
    accountAddress: string,
    type: number,
    payload: unknown,
  ): Promise<string>;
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

export type PaymentTransferResult =
  | { kind: "submitted"; transactionHash: string; payerAddress: string }
  | { kind: "testnet_required" }
  | { kind: "cancelled" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string };

export interface PaymentTransferParams {
  amountMicroCcd: number;
  recipient: string;
  memo: string;
}

// Concordium browser wallet rejections have no uniform error code, so classify by message:
// user dismissal/rejection -> cancelled; all other errors -> generic error without guessing eligibility.
const CANCEL_PATTERN = /reject|cancel|declin|denied|dismiss|closed|拒绝|取消/i;
const TX_HASH_PATTERN = /^[0-9a-fA-F]{64}$/;
const ACCOUNT_ADDRESS_PATTERN = /^[1-9A-HJ-NP-Za-km-z]{50}$/;

export function classifyWalletError(err: unknown): WalletResult {
  const message = err instanceof Error ? err.message : typeof err === "string" ? err : "";
  if (CANCEL_PATTERN.test(message)) return { kind: "cancelled" };
  return { kind: "error", message: message || "Wallet returned an unknown error" };
}

export function buildProofStatements(proof: ProofRequest): unknown[] {
  const subindex = BigInt(proof.registrySubindex ?? 0);
  const { statement } = proof;

  let walletStatement: Record<string, unknown>;
  if (statement.type === "AttributeInRange") {
    walletStatement = {
      ...statement,
      lower: BigInt(statement.lower),
      upper: BigInt(statement.upper),
    };
  } else if (statement.type === "AttributeInSet") {
    walletStatement = {
      type: "AttributeInSet",
      attributeTag: statement.attributeTag,
      set: [...statement.set],
    };
  } else {
    throw new Error(`Unsupported proof statement type: ${(statement as { type?: string }).type ?? "unknown"}`);
  }

  return [
    {
      idQualifier: {
        type: "sci",
        issuers: [{ index: BigInt(proof.registryIndex), subindex }],
      },
      statement: [walletStatement],
    },
  ];
}

// Request a Web3 ID verifiable presentation from window.concordium using backend-issued challenge & statement.
export async function requestWalletProof(proof: ProofRequest): Promise<WalletResult> {
  const wallet = window.concordium;
  if (!wallet) return { kind: "unavailable" };

  try {
    await wallet.connect();
    const statements = buildProofStatements(proof);
    const raw = await wallet.requestVerifiablePresentation(proof.challenge, statements);
    const presentation = (typeof raw === "string" ? JSON.parse(raw) : raw) as Record<string, unknown>;
    return { kind: "presentation", presentation };
  } catch (err) {
    return classifyWalletError(err);
  }
}

// Backwards-compatible alias used by C03Card.
export const requestIncomeProof = requestWalletProof;

// Encode a UTF-8/ASCII string as an RFC 8949 CBOR text string (major type 3).
// For ZRent payment memos ("zrent-" + 64-char sha256 hex = 70 ASCII bytes):
// prefix is 0x78 0x46 followed by the 70 ASCII bytes, matching backend/app/payments/service.py.
export function encodeCborTextMemo(text: string): Uint8Array {
  const encoded = new TextEncoder().encode(text);
  const len = encoded.length;
  let header: Uint8Array;
  if (len <= 23) {
    header = new Uint8Array([0x60 + len]);
  } else if (len <= 255) {
    header = new Uint8Array([0x78, len]);
  } else if (len <= 65535) {
    header = new Uint8Array([0x79, (len >> 8) & 0xff, len & 0xff]);
  } else {
    throw new Error("Memo exceeds maximum CBOR length");
  }
  const out = new Uint8Array(header.length + len);
  out.set(header, 0);
  out.set(encoded, header.length);
  return out;
}

export function bytesToHex(bytes: Uint8Array): string {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function encodeCborTextMemoHex(text: string): string {
  return bytesToHex(encodeCborTextMemo(text));
}

// Concordium Wallet for Web rebuilds a type-22 payload from amount.microCcdAmount,
// toAddress.decodedAddress and memo.data, so pass @concordium/web-sdk value objects.
export function buildTransferWithMemoPayload(params: PaymentTransferParams): SimpleTransferWithMemoPayload {
  // Uint8Array.from copies into a fresh, exactly sized ArrayBuffer: .buffer holds only the CBOR bytes.
  const memoBytes = Uint8Array.from(encodeCborTextMemo(params.memo));
  return {
    amount: CcdAmount.fromMicroCcd(BigInt(params.amountMicroCcd)),
    toAddress: AccountAddress.fromBase58(params.recipient),
    memo: new DataBlob(memoBytes.buffer),
  };
}

function extractAccountAddress(value: unknown): string | null {
  if (typeof value === "string" && ACCOUNT_ADDRESS_PATTERN.test(value.trim())) {
    return value.trim();
  }
  if (Array.isArray(value) && typeof value[0] === "string" && ACCOUNT_ADDRESS_PATTERN.test(value[0].trim())) {
    return value[0].trim();
  }
  return null;
}

// Trigger a Concordium Testnet TransferWithMemo from the user's browser wallet.
export async function sendPaymentTransfer(
  params: PaymentTransferParams,
): Promise<PaymentTransferResult> {
  const wallet = window.concordium;
  if (!wallet) return { kind: "unavailable" };
  if (typeof wallet.sendTransaction !== "function") {
    return {
      kind: "error",
      message: "Your Concordium Browser Wallet does not expose sendTransaction. Please update the wallet extension.",
    };
  }

  try {
    const connected = await wallet.connect();
    let payerAddress = extractAccountAddress(connected);
    if (!payerAddress && typeof wallet.getMostRecentlySelectedAccount === "function") {
      payerAddress = extractAccountAddress(await wallet.getMostRecentlySelectedAccount());
    }
    if (!payerAddress) {
      return { kind: "cancelled" };
    }

    const chain = await wallet.getSelectedChain?.();
    if (chain?.toLowerCase() !== TESTNET_GENESIS) {
      return { kind: "testnet_required" };
    }

    const payload = buildTransferWithMemoPayload(params);
    const rawTxHash = await wallet.sendTransaction(
      payerAddress,
      ACCOUNT_TRANSACTION_TYPE_TRANSFER_WITH_MEMO,
      payload,
    );
    const txHash = typeof rawTxHash === "string" ? rawTxHash.trim() : "";
    if (!TX_HASH_PATTERN.test(txHash)) {
      return {
        kind: "error",
        message: "Wallet did not return a valid 64-character transaction hash. Check your wallet activity before retrying.",
      };
    }
    return { kind: "submitted", transactionHash: txHash, payerAddress };
  } catch (err) {
    const classified = classifyWalletError(err);
    if (classified.kind === "cancelled") return { kind: "cancelled" };
    return {
      kind: "error",
      message: classified.kind === "error" ? classified.message : "Wallet transaction failed",
    };
  }
}
