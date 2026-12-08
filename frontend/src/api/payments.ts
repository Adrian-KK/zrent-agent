// API client for Concordium Testnet simulation rent payments.
import { ApiError, apiCall, S2_USER_ID } from "./requests";

export const DEMO_B02_LEASE_ID = "lease-demo-b02";
export const DEMO_B02_ROOM_ID = "B02";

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
  leaseId: string;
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

// Shared wording so /status and /payment describe the disabled switch identically.
export const PAYMENTS_DISABLED_TITLE = "测试网付款暂未开放";
export const PAYMENTS_DISABLED_DETAIL = "服务端目前没有开启测试网付款，暂时不能创建付款。收入预检和其他申请进度不受影响。";

export type PaymentsAvailability =
  | { state: "enabled"; items: Payment[] }
  | { state: "disabled" }
  | { state: "unknown" };

// The backend exposes no capability or lease-list endpoint, so availability is probed through
// GET /api/payments: it checks the payments switch before lease ownership. The only lease the
// backend seeds is the B02 demo lease, so that is the lease probed (its history comes back for free).
// A "disabled" answer reflects server config and is cached for the page session to avoid repeat 404s.
let disabledCache = false;

export async function getPaymentsAvailability(userId: string = S2_USER_ID): Promise<PaymentsAvailability> {
  if (disabledCache) return { state: "disabled" };
  try {
    const { items } = await listPayments(DEMO_B02_LEASE_ID, userId);
    return { state: "enabled", items };
  } catch (err) {
    if (err instanceof ApiError && err.code === "payments_disabled") {
      disabledCache = true;
      return { state: "disabled" };
    }
    if (err instanceof ApiError && err.code === "not_found_or_not_owned") return { state: "enabled", items: [] };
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
