// B02 入住凭证状态：租客只读，不需要钱包。
import { apiCall, S2_USER_ID } from "./requests";

// 联调身份；正式页面沿用项目的租客登录态。
export const B02_USER_ID = S2_USER_ID;

export type CredentialStatus = "not_started" | "pending_issuance" | "issued" | "revoked";
export type IssuanceStage = "awaiting_issuer" | "issuer_claimed" | "awaiting_finality" | "registration_rejected" | "record_unverified";

export interface Residency {
  ok: boolean;
  occupancyStatus: "not_confirmed" | "confirmed";
  credentialStatus: CredentialStatus;
  issuerTrackingEnabled?: boolean | null;
  issuanceStage?: IssuanceStage | null;
  registrationExplorerUrl?: string | null;
  // 仅在入住已确认（occupancyStatus == "confirmed"）时返回，否则缺省或为 null。
  roomId?: string | null;
  roomName?: string | null;
  buildingId?: string | null;
  zoneId?: string | null;
}

// 来自联调包 mock-responses.json 的三种状态样例。
export const MOCK_RESIDENCY: Record<"before" | "pending" | "issued", Residency> = {
  before: { ok: true, occupancyStatus: "not_confirmed", credentialStatus: "not_started" },
  pending: {
    ok: true,
    occupancyStatus: "confirmed",
    credentialStatus: "pending_issuance",
    roomId: "B02",
    roomName: "河畔公寓·两居室",
    buildingId: "B02",
    zoneId: "B",
  },
  issued: {
    ok: true,
    occupancyStatus: "confirmed",
    credentialStatus: "issued",
    roomId: "B02",
    roomName: "河畔公寓·两居室",
    buildingId: "B02",
    zoneId: "B",
  },
};

async function readOrRequestResidency(path: string, init: RequestInit, signal?: AbortSignal): Promise<Residency> {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (signal?.aborted) abort();
  else signal?.addEventListener("abort", abort, { once: true });
  const timeout = window.setTimeout(abort, 15000);
  try {
    return await apiCall<Residency>(path, { ...init, signal: controller.signal }, B02_USER_ID);
  } finally {
    window.clearTimeout(timeout);
    signal?.removeEventListener("abort", abort);
  }
}

export function getResidency(signal?: AbortSignal): Promise<Residency> {
  return readOrRequestResidency("/api/me/residency", {}, signal);
}

const jsonHeaders = { "Content-Type": "application/json" };

// 租客自助签发居住凭证；资格以后端为准（未付款/没有可签发的入住时返回 404/409）。
export function issueResidency(): Promise<Residency> {
  return readOrRequestResidency("/api/me/residency/issue", { method: "POST", headers: jsonHeaders, body: "{}" });
}

// 演示重置：清空当前租客自己的租房记录，之后可以重新租同一间房。
export function clearHistory(): Promise<{ cleared: boolean; deleted: Record<string, number> }> {
  return apiCall("/api/me/history/clear", { method: "POST", headers: jsonHeaders, body: "{}" }, B02_USER_ID);
}
