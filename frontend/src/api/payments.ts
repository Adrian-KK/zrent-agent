// API client for Concordium Testnet simulation rent payments.
import { API_BASE, apiCall, S2_USER_ID } from "./requests";

export type PaymentStatus = "pending" | "confirmed" | "failed" | "cancelled";

export interface Payment {
  paymentId: string;
  roomId: string;
  leaseId: string;
  requestId: string;
  billingMonth: string;
  amountCcd: string;
  amountMicroCcd: number;
  recipient: string;
  memo: string;
  status: PaymentStatus;
  transactionHash: string | null;
  explorerUrl: string | null;
  failureCode: string | null;
  createdAt: string;
  confirmedAt: string | null;
  network: "testnet";
  simulation: true;
}

export interface PaymentList {
  items: Payment[];
}

export interface CreatePaymentInput {
  roomId: string;
  // Optional: when omitted the backend resolves (or creates a real active lease + occupancy for) this renter + room.
  leaseId?: string;
  requestId: string;
}

export function createPayment(
  input: CreatePaymentInput,
  idempotencyKey: string,
  userId: string = S2_USER_ID,
): Promise<Payment> {
  return apiCall<Payment>(
    "/api/payments",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": idempotencyKey,
      },
      body: JSON.stringify(input),
    },
    userId,
  );
}

export function getPayment(paymentId: string, userId: string = S2_USER_ID): Promise<Payment> {
  return apiCall<Payment>(`/api/payments/${encodeURIComponent(paymentId)}`, {}, userId);
}

export function listPayments(leaseId: string, userId: string = S2_USER_ID): Promise<PaymentList> {
  const params = new URLSearchParams({ leaseId });
  return apiCall<PaymentList>(`/api/payments?${params.toString()}`, {}, userId);
}

export function getPaymentProgress(signal: AbortSignal) {
  return apiCall<{ paymentsEnabled: boolean; paymentConfirmed: boolean }>(
    "/api/me/payment-progress", { signal }, S2_USER_ID,
  );
}

// Shared wording so /status and /payment describe the disabled switch identically.
export const PAYMENTS_DISABLED_TITLE = "测试网付款暂未开放";
export const PAYMENTS_DISABLED_DETAIL = "服务端目前没有开启测试网付款，暂时不能创建付款。收入预检和其他申请进度不受影响。";

export type PaymentsAvailability = { state: "enabled" } | { state: "disabled" } | { state: "unknown" };

// GET /health reports the effective payments switch as `paymentsEnabled` (no identity header needed).
// A "disabled" answer reflects server config and is cached for the page session to avoid repeat requests.
let disabledCache = false;

export async function getPaymentsAvailability(): Promise<PaymentsAvailability> {
  if (disabledCache) return { state: "disabled" };
  try {
    const res = await fetch(`${API_BASE}/health`);
    if (!res.ok) return { state: "unknown" };
    const body = (await res.json()) as { paymentsEnabled?: unknown };
    if (body.paymentsEnabled === true) return { state: "enabled" };
    if (body.paymentsEnabled === false) {
      disabledCache = true;
      return { state: "disabled" };
    }
    return { state: "unknown" };
  } catch {
    return { state: "unknown" };
  }
}

export function reportPaymentTransaction(
  paymentId: string,
  transactionHash: string,
  payerAddress: string,
  userId: string = S2_USER_ID,
): Promise<Payment> {
  return apiCall<Payment>(
    `/api/payments/${encodeURIComponent(paymentId)}/transaction`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ transactionHash, payerAddress }),
    },
    userId,
  );
}

export function cancelPayment(paymentId: string, userId: string = S2_USER_ID): Promise<Payment> {
  return apiCall<Payment>(
    `/api/payments/${encodeURIComponent(paymentId)}/cancel`,
    { method: "POST" },
    userId,
  );
}
