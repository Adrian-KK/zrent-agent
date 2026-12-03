// B02 入住凭证状态：租客只读，不需要钱包。
import { API_BASE, ApiError } from "./requests";

// 联调身份；正式页面沿用项目的租客登录态。
export const B02_USER_ID =
  (import.meta.env.VITE_ZRENT_B02_USER as string | undefined) ?? "renter-demo-b02";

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

export async function getResidency(): Promise<Residency> {
  const res = await fetch(`${API_BASE}/api/me/residency`, {
    headers: { "X-ZRent-User-Id": B02_USER_ID },
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const code = body?.error?.code ?? body?.code ?? `http_${res.status}`;
    const message = body?.error?.message ?? `请求失败（HTTP ${res.status}）`;
    throw new ApiError(res.status, String(code), String(message));
  }
  return body as Residency;
}
