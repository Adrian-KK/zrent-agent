import type { ClaimKind, ClaimSession, ClaimStatus, PreparedClaim, WalletIssueResult } from "../wallet/credentialClaim";
import { ClaimError } from "../wallet/credentialClaim";

async function post<T>(path: string, userId: string, body: object): Promise<T> {
  // Capabilities and wallet signatures stay on the page's origin, including through redirects.
  if (!window.isSecureContext || window.top !== window.self) throw new ClaimError("secure_origin_required");
  let response: Response;
  try {
    response = await fetch("/api/credential-claims/" + path, {
      method: "POST", headers: { "Content-Type": "application/json", "X-ZRent-User-Id": userId },
      body: JSON.stringify(body), mode: "same-origin", credentials: "same-origin", redirect: "error",
      cache: "no-store", referrerPolicy: "no-referrer",
    });
  } catch { throw new ClaimError("claim_unreachable"); }
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new ClaimError(typeof data?.error?.code === "string" ? data.error.code : "claim_unavailable");
  if (!data || typeof data !== "object") throw new ClaimError("issuer_reply_incomplete");
  return data as T;
}
export function prepare(userId: string, kind: ClaimKind, walletAccount: string, invitationToken?: string) {
  return post<PreparedClaim>("prepare", userId, { kind, walletAccount, invitationToken });
}
export async function lookupAccountKey(userId: string, claimId: string): Promise<string> {
  const result = await post<{accountPublicKey: string}>(encodeURIComponent(claimId) + "/account-key", userId, {});
  if (typeof result.accountPublicKey !== "string" || !/^[a-f0-9]{64}$/i.test(result.accountPublicKey)) {
    throw new ClaimError("issuer_reply_incomplete");
  }
  return result.accountPublicKey;
}
export function authorize(userId: string, prepared: PreparedClaim, signature: Record<string, Record<string,string>>,
  accountPublicKey: string, invitationToken?: string) {
  return post<{claimSession:string}>(encodeURIComponent(prepared.claimId) + "/authorize", userId,
    { challenge: prepared.challenge, signature, accountPublicKey, invitationToken });
}
export function issue(userId: string, claim: ClaimSession, holderDid: string, attemptId?: string) {
  return post<Partial<WalletIssueResult> & {status?: string}>(encodeURIComponent(claim.claimId) + "/issue", userId,
    { claimSession: claim.claimSession, holderDid, attemptId });
}
export function retry(userId: string, claim: ClaimSession, attemptId: string) {
  return post<ClaimStatus>(encodeURIComponent(claim.claimId) + "/retry", userId,
    { claimSession: claim.claimSession, attemptId });
}
export function status(userId: string, claim: ClaimSession) {
  return post<ClaimStatus>(encodeURIComponent(claim.claimId) + "/status", userId, {claimSession: claim.claimSession});
}
export function saved(userId: string, claim: ClaimSession) {
  return post<ClaimStatus>(encodeURIComponent(claim.claimId) + "/saved", userId, {claimSession: claim.claimSession});
}
