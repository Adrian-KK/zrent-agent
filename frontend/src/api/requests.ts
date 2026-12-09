// Browser API client for ZRent request, consent, and proof endpoints.
// VITE_ZRENT_API wins when non-empty; otherwise production builds call the page's own origin and
// only the dev server falls back to the local backend. An empty "" counts as unset.
export const API_BASE =
  ((import.meta.env.VITE_ZRENT_API as string | undefined)?.trim() ||
    (import.meta.env.PROD ? window.location.origin : "http://127.0.0.1:8000")).replace(/\/+$/, "");

// Public demo visitors keep an anonymous identity in this browser. Local CLI
// walkthroughs can still opt into the seeded accounts with the Vite settings.
function browserRenter(): string {
  const key = "zrent:visitor";
  const fresh = () => "visitor-" + Array.from(crypto.getRandomValues(new Uint8Array(16)),
    byte => byte.toString(16).padStart(2, "0")).join("");
  try {
    const saved = localStorage.getItem(key);
    if (saved && /^visitor-[a-f0-9]{32}$/.test(saved)) return saved;
    const id = fresh();
    localStorage.setItem(key, id);
    return id;
  } catch {
    return fresh();
  }
}

const visitor = import.meta.env.DEV ? undefined : browserRenter();
export const DEV_USER_ID =
  (import.meta.env.VITE_ZRENT_DEV_USER as string | undefined)?.trim() || visitor || "demo-renter";

// Reuse the visitor identity across every public flow. Local development can use the seeded renter.
export const S2_USER_ID =
  (import.meta.env.VITE_ZRENT_B02_USER as string | undefined)?.trim() ||
  (import.meta.env.VITE_ZRENT_DEV_USER as string | undefined)?.trim() ||
  visitor || "renter-demo-b02";

export type ZoneId = "A" | "B" | "C" | "D" | "E";

export interface CardRef {
  kind: string;
  id: string;
}

export interface RequestData {
  slot?: import("./facilities").FacilitySlot;
  bookingId?: string;
  oldBooking?: { bookingId: string; bookingVersion: number; slot: import("./facilities").FacilitySlot };
  roomId?: string;
  roomName?: string;
  monthlyRent?: number;
  minimumMonthlyIncome?: number;
  currency?: string;
  zoneId?: ZoneId;
  draftId?: string;
  draftVersion?: number;
  communityId?: string;
  receiptId?: string;
  verifiedAt?: string;
  ruleVersion: string;
  expiresAt: string;
  [key: string]: unknown;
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

export interface RequestSummary {
  requestId: string;
  action: string;
  proofStatus: string;
  businessStatus: string;
  nextAction: string;
  summary: string;
  updatedAt: string;
}

export interface RequestListResponse {
  ok: boolean;
  items: RequestSummary[];
  nextCursor: string | null;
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

export async function apiCall<T>(
  path: string,
  init: RequestInit = {},
  userId: string = DEV_USER_ID,
): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    ...init,
    headers: { "X-ZRent-User-Id": userId, ...(init.headers ?? {}) },
  });
  const body = await res.json().catch(() => null);
  if (!res.ok) {
    const code = body?.error?.code ?? body?.code ?? body?.detail?.code ?? `http_${res.status}`;
    const message = body?.error?.message ?? body?.message ?? `Request failed (HTTP ${res.status})`;
    throw new ApiError(res.status, String(code), String(message));
  }
  return body as T;
}

export function getRequest(requestId: string, userId: string = DEV_USER_ID): Promise<ZRentRequest> {
  return apiCall<ZRentRequest>(`/api/requests/${encodeURIComponent(requestId)}`, {}, userId);
}

export function listRequests(
  types: string[],
  limit = 10,
  userId: string = S2_USER_ID,
  signal?: AbortSignal,
  cursor?: string,
): Promise<RequestListResponse> {
  const params = new URLSearchParams();
  for (const t of types) params.append("type", t);
  params.set("limit", String(limit));
  if (cursor) params.set("cursor", cursor);
  return apiCall<RequestListResponse>(`/api/requests?${params.toString()}`, { signal }, userId);
}

// Confirm purpose. Caller persists idempotencyKey per (requestId, version) so retries reuse the same key.
export function postConsent(
  requestId: string,
  expectedVersion: number,
  idempotencyKey: string,
  options?: { confirmedContentVersion?: number; userId?: string },
): Promise<ZRentRequest> {
  const payload: Record<string, unknown> = { expectedVersion };
  if (options?.confirmedContentVersion !== undefined) {
    payload.confirmedContentVersion = options.confirmedContentVersion;
  }
  return apiCall<ZRentRequest>(
    `/api/requests/${encodeURIComponent(requestId)}/consent`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": idempotencyKey },
      body: JSON.stringify(payload),
    },
    options?.userId ?? DEV_USER_ID,
  );
}

// Non-presentation wallet outcomes carry no credential contents.
export type WalletOutcome = "proof_not_obtained" | "user_cancelled";

export function postWalletOutcome(
  requestId: string,
  outcome: WalletOutcome,
  userId: string = DEV_USER_ID,
): Promise<ZRentRequest> {
  return apiCall<ZRentRequest>(
    `/api/requests/${encodeURIComponent(requestId)}/presentation`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ outcome }),
    },
    userId,
  );
}

// Raw presentation is submitted only to this verification endpoint (never logged or stored locally).
export function postPresentation(
  requestId: string,
  presentation: Record<string, unknown>,
  userId: string = DEV_USER_ID,
): Promise<ZRentRequest> {
  return apiCall<ZRentRequest>(
    `/api/requests/${encodeURIComponent(requestId)}/presentation`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      // Normalize any BigInt values returned by the wallet extension before JSON serialization.
      body: JSON.stringify({ outcome: "presentation", presentation }, (_k, v) =>
        typeof v === "bigint" ? Number(v) : v,
      ),
    },
    userId,
  );
}

// Start a fresh income pre-check draft with a new Idempotency-Key.
export function createDraft(roomId: string, userId: string = DEV_USER_ID): Promise<ZRentRequest> {
  return apiCall<ZRentRequest>(
    "/api/requests",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": `c03-draft-${crypto.randomUUID().replace(/-/g, "")}`,
      },
      body: JSON.stringify({ action: "income_precheck", target: { roomId } }),
    },
    userId,
  );
}

// Create a general parking eligibility request for a chosen zone (or backend default zone when omitted).
export function createParkingRequest(
  zoneId?: ZoneId,
  idempotencyKey?: string,
  userId: string = S2_USER_ID,
): Promise<ZRentRequest> {
  const key = idempotencyKey ?? `parking-${crypto.randomUUID().replace(/-/g, "")}`;
  const target = zoneId ? { zoneId } : {};
  return apiCall<ZRentRequest>(
    "/api/requests",
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "Idempotency-Key": key,
      },
      body: JSON.stringify({ action: "parking_general", target }),
    },
    userId,
  );
}

export type AttributeInRangeStatement = {
  type: "AttributeInRange";
  attributeTag: string;
  lower: number;
  upper: number;
};

export type AttributeInSetStatement = {
  type: "AttributeInSet";
  attributeTag: string;
  set: string[];
};

export type ProofStatement = AttributeInRangeStatement | AttributeInSetStatement;

export interface ProofRequest {
  ok: boolean;
  requestId: string;
  proofRequestId: string;
  challenge: string;
  registryIndex: number;
  registrySubindex?: number;
  credentialType: string;
  network: string;
  statement: ProofStatement;
  expiresAt: string;
}

// Read-only per request; safe to re-read to restore challenge expiry on refresh.
export function getProofRequest(
  requestId: string,
  userId: string = DEV_USER_ID,
): Promise<ProofRequest> {
  return apiCall<ProofRequest>(
    `/api/requests/${encodeURIComponent(requestId)}/proof-request`,
    {},
    userId,
  );
}
