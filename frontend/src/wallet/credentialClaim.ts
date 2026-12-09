import { AccountAddress } from "@concordium/web-sdk/types";
import type { ConcordiumWallet } from "./concordium";
import { TESTNET_GENESIS } from "./concordium.ts";

export type ClaimKind = "income" | "residence";
export interface ClaimCredential<Attribute = string | number> {
  $schema: string;
  type: string[];
  issuer: string;
  issuanceDate: string;
  credentialSubject: { attributes: Record<string, Attribute> };
  credentialSchema: { id: string; type: string };
}
export interface PreparedClaim {
  claimId: string;
  registry: { index: string; subindex: string };
  walletAccount: string;
  kind: ClaimKind;
  challenge: string;
  credential: ClaimCredential;
  metadataUrl: string;
  expiresAt: string;
}
export interface ClaimSession {
  claimId: string;
  claimSession: string;
}
export interface ClaimStatus {
  status: "authorized" | "issuing" | "not_submitted" | "submitted" | "issued" | "rejected" | "reconciliation_required";
  attemptId?: string;
  walletSaved: boolean;
  transactionHash?: string | null;
}
export interface WalletIssueResult {
  proof: { type: string; proofPurpose: string; verificationMethod: string; proofValue: string };
  randomness: Record<string, string>;
}
export class ClaimError extends Error {}

export function claimSigningError(reason: unknown): ClaimError {
  const detail = reason && typeof reason === "object" && "message" in reason ? reason.message : reason;
  const message = typeof detail === "string" ? detail : "";
  if (/another prompt is already open/i.test(message)) return new ClaimError("wallet_prompt_pending");
  if (/site is not whitelisted|not allowlisted|wallet is locked/i.test(message)) return new ClaimError("wallet_connection_required");
  if (/message (port|channel) closed|extension context invalidated|receiving end does not exist/i.test(message)) return new ClaimError("wallet_connection_lost");
  if (/reject|cancel|declin|dismiss/i.test(message)) return new ClaimError("wallet_cancelled");
  return new ClaimError("wallet_sign_failed");
}

const holderPattern = /^did:ccd:testnet:pkc:[0-9a-f]{64}$/i;

export function metadataResource(value: unknown): value is string {
  if (typeof value !== "string" || value.length > 128 * 1024) return false;
  const data = /^data:(?:application\/json(?:;charset=utf-8)?(;base64)?)?,/i.exec(value);
  if (data) {
    const body = value.slice(data[0].length);
    try {
      const decoded = data[1] ? new TextDecoder().decode(Uint8Array.from(atob(body), c => c.charCodeAt(0))) : body;
      const json = JSON.parse(decoded.startsWith("{") ? decoded : decodeURIComponent(decoded));
      return json !== null && typeof json === "object" && !Array.isArray(json);
    } catch { return false; }
  }
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password;
  } catch { return false; }
}

export async function requireClaimWallet(wallet: ConcordiumWallet | undefined) {
  if (!wallet) throw new ClaimError("wallet_missing");
  if (!wallet.addWeb3IdCredential || !wallet.signMessage || !wallet.getSelectedChain) {
    throw new ClaimError("wallet_outdated");
  }
  const connected = await wallet.connect();
  const account = typeof connected === "string" ? connected : await wallet.getMostRecentlySelectedAccount?.();
  if (!account) throw new ClaimError("wallet_cancelled");
  await checkSelection(wallet, account);
  try { AccountAddress.fromBase58(account); } catch { throw new ClaimError("account_unsupported"); }
  return account;
}

export async function checkSelection(wallet: ConcordiumWallet, account: string) {
  if ((await wallet.getSelectedChain?.())?.toLowerCase() !== TESTNET_GENESIS) throw new ClaimError("testnet_required");
  if (wallet.getMostRecentlySelectedAccount && await wallet.getMostRecentlySelectedAccount() !== account) {
    throw new ClaimError("wallet_changed");
  }
}

async function readWalletAccount(wallet: ConcordiumWallet, address: AccountAddress.Type) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    if (!wallet.grpcTransport) return null;
    const { ConcordiumGRPCClient } = await import("@concordium/web-sdk/grpc");
    return await Promise.race([
      new ConcordiumGRPCClient(wallet.grpcTransport).getAccountInfo(address),
      new Promise<null>(resolve => { timer = setTimeout(() => resolve(null), 4000); }),
    ]);
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

export async function accountVerificationKey(wallet: ConcordiumWallet, account: string, lookupOnSite: () => Promise<string>) {
  const info = await readWalletAccount(wallet, AccountAddress.fromBase58(account));
  if (!info) return lookupOnSite();
  const keys = info.accountCredentials[0]?.value.contents.credentialPublicKeys;
  const key = keys?.keys[0]?.verifyKey;
  if (info.accountThreshold !== 1 || Object.keys(info.accountCredentials).length !== 1 ||
    keys?.threshold !== 1 || Object.keys(keys.keys).length !== 1 || !key || !/^[a-f0-9]{64}$/i.test(key)) {
    throw new ClaimError("account_unsupported");
  }
  return key;
}

export function validatePrepared(claim: PreparedClaim, kind: ClaimKind, walletAccount: string) {
  const name = kind === "income" ? "SimulatedMonthlyIncome" : "Residence";
  const credential = claim?.credential;
  const attrs = credential?.credentialSubject?.attributes;
  const registry = claim?.registry;
  const isRegistryIndex = (value: unknown): value is string =>
    typeof value === "string" && /^(0|[1-9][0-9]{0,18})$/.test(value) && BigInt(value) < (1n << 63n);
  const issuer = registry && isRegistryIndex(registry.index) && isRegistryIndex(registry.subindex) &&
    (kind !== "income" || registry.subindex === "0")
    ? `did:ccd:testnet:sci:${registry.index}:${registry.subindex}/issuer` : null;
  const message = ["ZRent Testnet | Authorize " + kind + " credential delivery", "Wallet: " + walletAccount,
    "Claim: " + claim?.claimId, "Expires: " + claim?.expiresAt, "Nonce: "].join("\n");
  if (claim?.kind !== kind || claim.walletAccount !== walletAccount ||
      !/^wc_[0-9a-f]{32}$/.test(claim.claimId) || typeof claim.challenge !== "string" ||
      !claim.challenge.startsWith(message) || !/^[a-f0-9]{64}$/.test(claim.challenge.slice(message.length)) ||
      credential?.$schema !== "https://json-schema.org/draft/2020-12/schema" ||
      !issuer || credential.issuer !== issuer ||
      !["VerifiableCredential", "ConcordiumVerifiableCredential", name].every(type => credential.type?.includes(type)) ||
      credential.credentialSchema?.type !== name || !metadataResource(credential.credentialSchema.id) ||
      !metadataResource(claim.metadataUrl) || !Number.isFinite(Date.parse(credential.issuanceDate)) ||
      !attrs || (kind === "income" ? !Number.isSafeInteger(attrs.monthlyIncome) : typeof attrs.buildingId !== "string")) {
    throw new ClaimError("invalid_template");
  }
}

// The wallet only receives the proof and randomness. Never persist either in browser storage.
export async function addPreparedCredential(
  wallet: ConcordiumWallet, claim: PreparedClaim,
  issue: (holderDid: string) => Promise<WalletIssueResult>,
) {
  if (!wallet.addWeb3IdCredential) throw new ClaimError("wallet_outdated");
  await checkSelection(wallet, claim.walletAccount);
  let suppliedDid: string | undefined;
  let issuance: Promise<WalletIssueResult> | undefined;
  // The browser wallet SDK represents numeric Web3 ID attributes as bigint.
  const attributes = Object.fromEntries(Object.entries(claim.credential.credentialSubject.attributes)
    .map(([tag, value]) => [tag, typeof value === "number" ? BigInt(value) : value]));
  const credential = {...claim.credential, credentialSubject: {attributes}};
  const savedDid = await wallet.addWeb3IdCredential(credential, { url: claim.metadataUrl }, async did => {
    if (!holderPattern.test(did) || (suppliedDid && suppliedDid !== did)) throw new ClaimError("invalid_holder");
    suppliedDid = did;
    await checkSelection(wallet, claim.walletAccount);
    issuance ??= issue(did);
    return issuance;
  });
  if (!suppliedDid || savedDid !== suppliedDid || !issuance) throw new ClaimError("wallet_save_unconfirmed");
  await issuance;
}

export function walletProof(result: Partial<WalletIssueResult> & {status?: string}, credential: ClaimCredential): WalletIssueResult {
  const { proof, randomness } = result;
  if (result.status === "reconciliation_required") throw new ClaimError("reconciliation_required");
  // The authenticated issuer bridge checks that the public-key DID, if used by the
  // Concordium issuer, matches the operator's configured on-chain issuer public key.
  const method = proof?.verificationMethod;
  const boundMethod = method === credential.issuer || (typeof method === "string" && holderPattern.test(method));
  if (!proof || proof.type !== "Ed25519Signature2020" || proof.proofPurpose !== "assertionMethod" ||
      !/^[a-f0-9]{128}$/i.test(proof.proofValue) || !boundMethod ||
      !randomness || !Object.keys(credential.credentialSubject.attributes).every(tag => /^[a-f0-9]{64}$/i.test(randomness[tag]))) {
    throw new ClaimError("issuer_reply_incomplete");
  }
  return { proof, randomness };
}
