// B02 入住凭证状态：租客只读，不需要钱包。
import { apiCall, S2_USER_ID } from "./requests";

// 联调身份；正式页面沿用项目的租客登录态。
export const B02_USER_ID = S2_USER_ID;

export type CredentialStatus = "not_started" | "pending_issuance" | "issued";

export interface Residency {
  ok: boolean;
  occupancyStatus: "not_confirmed" | "confirmed";
  credentialStatus: CredentialStatus;
}

// 来自联调包 mock-responses.json 的三种状态样例。
export const MOCK_RESIDENCY: Record<"before" | "pending" | "issued", Residency> = {
  before: { ok: true, occupancyStatus: "not_confirmed", credentialStatus: "not_started" },
  pending: { ok: true, occupancyStatus: "confirmed", credentialStatus: "pending_issuance" },
  issued: { ok: true, occupancyStatus: "confirmed", credentialStatus: "issued" },
};

export function getResidency(): Promise<Residency> {
  return apiCall("/api/me/residency", {}, B02_USER_ID);
}
