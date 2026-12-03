// 浏览器 API 适配：只负责和后端说话，不碰界面。
export const API_BASE =
  ((import.meta.env.VITE_ZRENT_API as string | undefined)?.trim() || "http://127.0.0.1:8000").replace(/\/+$/, "");

// The confirmation page must use the same local renter as the CLI that created the request.
const DEV_USER_ID = (import.meta.env.VITE_ZRENT_DEV_USER as string | undefined)?.trim() || "demo-renter";

export interface CardRef {
  kind: string;
  id: string;
}

export interface RequestData {
  roomId: string;
  roomName: string;
  monthlyRent: number;
  minimumMonthlyIncome: number;
  currency: string;
  ruleVersion: string;
  expiresAt: string;
}

export interface ZRentRequest {
  ok: boolean;
  contractVersion: string;
  requestId: string;
  version: number;
  action: string;
  proofStatus: string;
  businessStatus: string;
  calendarSyncStatus: string;
  waitReason: string;
  nextAction: string;
  cardRef: CardRef;
  verificationUrl?: string;
  data: RequestData;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    public code: string,
    message: string,
  ) {
    super(message);
  }
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { "X-ZRent-User-Id": DEV_USER_ID, ...(init.headers ?? {}) },
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const code = body?.error?.code ?? body?.code ?? body?.detail?.code ?? `http_${res.status}`;
    const message = body?.error?.message ?? body?.message ?? `请求失败（HTTP ${res.status}）`;
    throw new ApiError(res.status, String(code), String(message));
  }
  return body as T;
}

export function getRequest(requestId: string): Promise<ZRentRequest> {
  return call<ZRentRequest>(`/api/requests/${encodeURIComponent(requestId)}`);
}

// 确认用途。idempotencyKey 由调用方保管，同一次确认重试必须复用同一个。
export function postConsent(
  requestId: string,
  expectedVersion: number,
  idempotencyKey: string,
): Promise<ZRentRequest> {
  return call<ZRentRequest>(`/api/requests/${encodeURIComponent(requestId)}/consent`, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
    body: JSON.stringify({ expectedVersion }),
  });
}

// 钱包没有给出证明时，只上报结果，不带任何凭证内容。
export type WalletOutcome = "proof_not_obtained" | "user_cancelled";

export function postWalletOutcome(requestId: string, outcome: WalletOutcome): Promise<ZRentRequest> {
  return call<ZRentRequest>(`/api/requests/${encodeURIComponent(requestId)}/presentation`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ outcome }),
  });
}

// 提交钱包给出的证明。原始证明只发给后端这一个端点，不写日志、不存本地。
export function postPresentation(
  requestId: string,
  presentation: Record<string, unknown>,
): Promise<ZRentRequest> {
  return call<ZRentRequest>(`/api/requests/${encodeURIComponent(requestId)}/presentation`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // 钱包返回的对象里可能带 BigInt，JSON 不认，统一转成数字。
    body: JSON.stringify({ outcome: "presentation", presentation }, (_k, v) =>
      typeof v === "bigint" ? Number(v) : v,
    ),
  });
}

// 「重新发起申请」：每次都用新的 Idempotency-Key，才会得到新的草稿。
export function createDraft(roomId: string): Promise<ZRentRequest> {
  return call<ZRentRequest>("/api/requests", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Idempotency-Key": `c03-draft-${crypto.randomUUID().replace(/-/g, "")}`,
    },
    body: JSON.stringify({ action: "income_precheck", target: { roomId } }),
  });
}

export interface ProofRequest {
  ok: boolean;
  requestId: string;
  proofRequestId: string;
  challenge: string;
  registryIndex: number;
  credentialType: string;
  network: string;
  statement: { type: string; attributeTag: string; lower: number; upper: number };
  expiresAt: string;
}

// 只读，且每个申请只有一份挑战，可以放心重复读取。
export function getProofRequest(requestId: string): Promise<ProofRequest> {
  return call<ProofRequest>(`/api/requests/${encodeURIComponent(requestId)}/proof-request`);
}
