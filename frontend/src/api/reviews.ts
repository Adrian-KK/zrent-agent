// API client for version-bound anonymous resident review drafts and public listings.
import { API_BASE, ApiError, apiCall, S2_USER_ID } from "./requests";

export const DEMO_COMMUNITY_ID = "zrent-harbor";

export type ReviewTag =
  | "property_service"
  | "facility_maintenance"
  | "living_environment"
  | "safety_parking"
  | "other";

export const REVIEW_TAG_OPTIONS: { key: ReviewTag; label: string }[] = [
  { key: "property_service", label: "Property Service" },
  { key: "facility_maintenance", label: "Facility & Maintenance" },
  { key: "living_environment", label: "Living Environment" },
  { key: "safety_parking", label: "Safety & Parking" },
  { key: "other", label: "Other" },
];

export const REVIEW_TAG_LABEL: Record<ReviewTag, string> = {
  property_service: "Property Service",
  facility_maintenance: "Facility & Maintenance",
  living_environment: "Living Environment",
  safety_parking: "Safety & Parking",
  other: "Other",
};

export interface ReviewDraftResult {
  ok: true;
  draftId: string;
  draftVersion: number;
  requestId: string;
  bodyPreview: string;
}

export interface PublicReview {
  body: string;
  tags: ReviewTag[];
  verifiedAt: string;
  validUntil: string;
  historical: boolean;
}

export interface PublicReviewList {
  ok: true;
  items: PublicReview[];
  nextCursor: string | null;
}

export function createReviewDraft(
  body: string,
  tags: ReviewTag[],
  options?: { communityId?: string; idempotencyKey?: string; userId?: string },
): Promise<ReviewDraftResult> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (options?.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  return apiCall<ReviewDraftResult>(
    "/api/review-drafts",
    {
      method: "POST",
      headers,
      body: JSON.stringify({
        communityId: options?.communityId ?? DEMO_COMMUNITY_ID,
        body,
        tags,
      }),
    },
    options?.userId ?? S2_USER_ID,
  );
}

export function updateReviewDraft(
  draftId: string,
  expectedVersion: number,
  body: string,
  tags: ReviewTag[],
  options?: { idempotencyKey?: string; userId?: string },
): Promise<ReviewDraftResult> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (options?.idempotencyKey) headers["Idempotency-Key"] = options.idempotencyKey;
  return apiCall<ReviewDraftResult>(
    `/api/review-drafts/${encodeURIComponent(draftId)}`,
    {
      method: "PATCH",
      headers,
      body: JSON.stringify({ expectedVersion, body, tags }),
    },
    options?.userId ?? S2_USER_ID,
  );
}

// Public anonymous endpoint: no user identity header needed.
export async function listPublicReviews(
  communityId: string = DEMO_COMMUNITY_ID,
  options?: { cursor?: string | null; limit?: number },
): Promise<PublicReviewList> {
  const params = new URLSearchParams();
  params.set("limit", String(options?.limit ?? 10));
  if (options?.cursor) params.set("cursor", options.cursor);
  const res = await fetch(
    `${API_BASE}/api/communities/${encodeURIComponent(communityId)}/reviews?${params.toString()}`,
  );
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    const code = data?.error?.code ?? data?.code ?? `http_${res.status}`;
    const message = data?.error?.message ?? `Failed to load reviews (HTTP ${res.status})`;
    throw new ApiError(res.status, String(code), String(message));
  }
  return data as PublicReviewList;
}
