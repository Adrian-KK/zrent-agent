// API client for Concordium Testnet simulation rent payments.
import { apiCall, S2_USER_ID } from "./requests";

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
