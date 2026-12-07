import { useEffect, useState } from "react";
import {
  ApiError,
  S2_USER_ID,
  getProofRequest,
  getRequest,
  postConsent,
  postPresentation,
  postWalletOutcome,
  type ProofRequest,
  type WalletOutcome,
  type ZRentRequest,
} from "../api/requests";
import {
  DEMO_COMMUNITY_ID,
  REVIEW_TAG_LABEL,
  REVIEW_TAG_OPTIONS,
  createReviewDraft,
  listPublicReviews,
  updateReviewDraft,
  type PublicReview,
  type ReviewDraftResult,
  type ReviewTag,
} from "../api/reviews";
import { requestWalletProof } from "../wallet/concordium";
import styles from "../components/StageTwo.module.css";

function consentKey(requestId: string, version: number, contentVersion: number): string {
  const storageKey = `zrent:review:consent:${requestId}:${version}:v${contentVersion}`;
  try {
    const saved = sessionStorage.getItem(storageKey);
    if (saved) return saved;
    const fresh = `review-consent-${crypto.randomUUID().replace(/-/g, "")}`;
    sessionStorage.setItem(storageKey, fresh);
    return fresh;
  } catch {
    return `review-consent-${crypto.randomUUID().replace(/-/g, "")}`;
  }
}

function saveDraftCache(draftId: string, draftVersion: number, body: string, tags: ReviewTag[]) {
  try {
    sessionStorage.setItem(
      `zrent:review:draft:${draftId}:${draftVersion}`,
      JSON.stringify({ body, tags }),
    );
  } catch {
    /* ignore storage errors */
  }
}

function loadDraftCache(
  draftId: string,
  draftVersion: number,
): { body: string; tags: ReviewTag[] } | null {
  try {
    const raw = sessionStorage.getItem(`zrent:review:draft:${draftId}:${draftVersion}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { body?: string; tags?: ReviewTag[] };
    if (typeof parsed.body === "string" && Array.isArray(parsed.tags)) {
      return { body: parsed.body, tags: parsed.tags };
    }
  } catch {
    /* ignore */
  }
  return null;
}

function syncUrl(requestId: string | null, draftId: string | null, draftVersion: number | null) {
  const url = new URL(window.location.href);
  if (requestId) url.searchParams.set("requestId", requestId);
  else url.searchParams.delete("requestId");
  if (draftId) url.searchParams.set("draftId", draftId);
  else url.searchParams.delete("draftId");
  if (draftVersion) url.searchParams.set("draftVersion", String(draftVersion));
  else url.searchParams.delete("draftVersion");
  window.history.replaceState(null, "", `${url.pathname}${url.search}`);
}

function formatDateTime(iso: string): string {
  return new Date(iso).toLocaleString("en-US", {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

function formatClock(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-US", { hour12: false });
}

type View = "confirm" | "waiting" | "published" | "not_obtained" | "expired" | "failed" | "stale";

function viewOf(r: ZRentRequest): View {
  if (r.businessStatus === "stale_version") return "stale";
  if (r.proofStatus === "expired" || r.businessStatus === "expired") return "expired";
  if (r.proofStatus === "proof_not_obtained") return "not_obtained";
  if (r.proofStatus === "verified" || r.businessStatus === "published") return "published";
  if (r.proofStatus === "verification_failed") return "failed";
  if (r.nextAction === "open_wallet" || r.proofStatus === "service_error") return "waiting";
  return "confirm";
}

export function ReviewsPage() {
  const [body, setBody] = useState("");
  const [selectedTags, setSelectedTags] = useState<ReviewTag[]>(["property_service"]);
  const [savedBody, setSavedBody] = useState<string | null>(null);
  const [savedTags, setSavedTags] = useState<ReviewTag[] | null>(null);

  const [draft, setDraft] = useState<ReviewDraftResult | null>(null);
  const [request, setRequest] = useState<ZRentRequest | null>(null);
  const [proof, setProof] = useState<ProofRequest | null>(null);

  const [publicReviews, setPublicReviews] = useState<PublicReview[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loadingPublic, setLoadingPublic] = useState(false);

  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);

  useEffect(() => {
    document.title = "ZRent · Anonymous Resident Reviews";
  }, []);

  async function refreshPublicReviews(appendCursor?: string | null) {
    setLoadingPublic(true);
    try {
      const res = await listPublicReviews(DEMO_COMMUNITY_ID, {
        cursor: appendCursor ?? undefined,
        limit: 10,
      });
      setPublicReviews((prev) => (appendCursor ? [...prev, ...res.items] : res.items));
      setNextCursor(res.nextCursor);
    } catch {
      /* non-fatal on initial load */
    } finally {
      setLoadingPublic(false);
    }
  }

  // Load public reviews and restore in-progress draft/request from URL on refresh.
  useEffect(() => {
    void refreshPublicReviews();
    const params = new URLSearchParams(window.location.search);
    const reqId = params.get("requestId");
    if (!reqId) return;

    let cancelled = false;
    setBusy("load");
    getRequest(reqId, S2_USER_ID)
      .then((req) => {
        if (cancelled) return;
        setRequest(req);
        const draftId = (req.data.draftId ?? params.get("draftId") ?? "") as string;
        const draftVersion = Number(req.data.draftVersion ?? params.get("draftVersion") ?? 1);
        if (draftId) {
          const cached = loadDraftCache(draftId, draftVersion);
          if (cached) {
            setBody(cached.body);
            setSelectedTags(cached.tags);
            setSavedBody(cached.body);
            setSavedTags(cached.tags);
          }
          setDraft({
            ok: true,
            draftId,
            draftVersion,
            requestId: req.requestId,
            bodyPreview: cached?.body ?? "(Saved draft restored from backend)",
          });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(err instanceof ApiError ? `${err.message} (${err.code})` : "Unable to load review request.");
      })
      .finally(() => !cancelled && setBusy(null));

    return () => {
      cancelled = true;
    };
  }, []);

  const view = request ? viewOf(request) : null;

  useEffect(() => {
    if (!request || view !== "waiting") {
      setProof(null);
      return;
    }
    let cancelled = false;
    getProofRequest(request.requestId, S2_USER_ID)
      .then((p) => !cancelled && setProof(p))
      .catch(() => !cancelled && setProof(null));
    return () => {
      cancelled = true;
    };
  }, [request?.requestId, view]);

  const isDirty =
    draft !== null &&
    savedBody !== null &&
    savedTags !== null &&
    (body !== savedBody ||
      selectedTags.length !== savedTags.length ||
      selectedTags.some((t, i) => t !== savedTags[i]));

  function toggleTag(tag: ReviewTag) {
    setSelectedTags((prev) =>
      prev.includes(tag) ? prev.filter((t) => t !== tag) : [...prev, tag],
    );
  }

  function showError(err: unknown) {
    setError(err instanceof ApiError ? `${err.message} (${err.code})` : "Unable to reach backend.");
  }

  async function recover(requestId: string, err: unknown): Promise<boolean> {
    if (err instanceof ApiError && (err.status === 409 || err.status === 410)) {
      try {
        setRequest(await getRequest(requestId, S2_USER_ID));
        return true;
      } catch {
        return false;
      }
    }
    return false;
  }

  async function handleSaveDraft() {
    if (!body.trim()) {
      setError("Please enter your review text before saving.");
      return;
    }
    if (selectedTags.length === 0) {
      setError("Please select at least one category tag.");
      return;
    }

    setBusy("save");
    setError(null);
    setWalletNotice(null);
    try {
      let saved: ReviewDraftResult;
      if (draft && view !== "published") {
        saved = await updateReviewDraft(draft.draftId, draft.draftVersion, body, selectedTags, {
          idempotencyKey: `review-patch-${crypto.randomUUID().replace(/-/g, "")}`,
          userId: S2_USER_ID,
        });
      } else {
        saved = await createReviewDraft(body, selectedTags, {
          communityId: DEMO_COMMUNITY_ID,
          idempotencyKey: `review-create-${crypto.randomUUID().replace(/-/g, "")}`,
          userId: S2_USER_ID,
        });
      }
      const req = await getRequest(saved.requestId, S2_USER_ID);
      saveDraftCache(saved.draftId, saved.draftVersion, body, selectedTags);
      setDraft(saved);
      setRequest(req);
      setSavedBody(body);
      setSavedTags([...selectedTags]);
      syncUrl(req.requestId, saved.draftId, saved.draftVersion);
    } catch (err) {
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function openWallet(requestId: string) {
    setBusy("wallet");
    setError(null);
    setWalletNotice(null);
    try {
      let challenge: ProofRequest;
      try {
        challenge = await getProofRequest(requestId, S2_USER_ID);
      } catch (err) {
        if (!(await recover(requestId, err))) showError(err);
        return;
      }
      setProof(challenge);

      const result = await requestWalletProof(challenge);
      switch (result.kind) {
        case "unavailable":
          setWalletNotice("Concordium Browser Wallet not detected. Please install and unlock the extension.");
          return;
        case "error":
          setWalletNotice(`Wallet error: ${result.message}. You can retry while the challenge is valid.`);
          return;
        case "cancelled": {
          setRequest(await postWalletOutcome(requestId, "user_cancelled", S2_USER_ID));
          return;
        }
        case "presentation": {
          const updated = await postPresentation(requestId, result.presentation, S2_USER_ID);
          setRequest(updated);
          if (updated.businessStatus === "published") {
            void refreshPublicReviews();
          }
          return;
        }
      }
    } catch (err) {
      if (await recover(requestId, err)) return;
      if (err instanceof ApiError && err.status === 503) {
        try {
          setRequest(await getRequest(requestId, S2_USER_ID));
        } catch {
          /* keep notice */
        }
        setWalletNotice("Concordium verifier is temporarily unavailable. Your challenge is preserved — retry below.");
        return;
      }
      showError(err);
    } finally {
      setBusy(null);
    }
  }

  async function handleConfirmAndPublish() {
    if (!request || !draft) return;
    if (isDirty) {
      setError("You edited the draft text or tags. Save the updated draft version before verifying.");
      return;
    }
    setBusy("confirm");
    setError(null);
    let next: ZRentRequest;
    try {
      next = await postConsent(
        request.requestId,
        request.version,
        consentKey(request.requestId, request.version, draft.draftVersion),
        { confirmedContentVersion: draft.draftVersion, userId: S2_USER_ID },
      );
      setRequest(next);
    } catch (err) {
      if (!(await recover(request.requestId, err))) showError(err);
      setBusy(null);
      return;
    }
    setBusy(null);
    if (next.nextAction === "open_wallet") {
      await openWallet(next.requestId);
    }
  }

  async function handleDevOutcome(outcome: WalletOutcome) {
    if (!request) return;
    setBusy(outcome);
    setError(null);
    try {
      setRequest(await postWalletOutcome(request.requestId, outcome, S2_USER_ID));
    } catch (err) {
      if (!(await recover(request.requestId, err))) showError(err);
    } finally {
      setBusy(null);
    }
  }

  function handleStartAnotherReview() {
    setBody("");
    setSelectedTags(["property_service"]);
    setSavedBody(null);
    setSavedTags(null);
    setDraft(null);
    setRequest(null);
    setProof(null);
    setError(null);
    setWalletNotice(null);
    syncUrl(null, null, null);
  }

  return (
    <div className={styles.page}>
      <section className={styles.card} aria-label="Write Anonymous Resident Review">
        <header className={styles.header}>
          <span className={styles.tag}>Anonymous Review · 18-Building ZK Proof</span>
          <span className={styles.status}>Community: {DEMO_COMMUNITY_ID}</span>
        </header>

        <h1 className={styles.title}>Write a Verified Resident Review</h1>
        <p className={styles.subtitle}>
          Prove you hold an active Residence credential across all 18 buildings of ZRent Harbor. Your building, unit
          number, and account identity stay hidden from public readers. Parking receipts cannot publish a review.
        </p>

        <div className={styles.field}>
          <label htmlFor="review-body">Review Content</label>
          <textarea
            id="review-body"
            className={styles.textarea}
            placeholder="Share your honest experience about property service, maintenance, living environment, or safety..."
            value={body}
            onChange={(e) => setBody(e.target.value)}
            disabled={busy !== null || view === "published"}
          />
        </div>

        <div className={styles.field}>
          <label>Category Tags (1–5)</label>
          <div className={styles.chipRow}>
            {REVIEW_TAG_OPTIONS.map((opt) => {
              const active = selectedTags.includes(opt.key);
              return (
                <button
                  key={opt.key}
                  type="button"
                  className={`${styles.chip} ${active ? styles.chipActive : ""}`}
                  onClick={() => toggleTag(opt.key)}
                  disabled={busy !== null || view === "published"}
                  aria-pressed={active}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        </div>

        {view !== "published" && (
          <div className={styles.actions}>
            <button
              type="button"
              className={draft && !isDirty ? styles.secondary : styles.primary}
              onClick={handleSaveDraft}
              disabled={busy !== null || !body.trim() || selectedTags.length === 0}
            >
              {busy === "save"
                ? "Saving Draft…"
                : draft
                  ? isDirty
                    ? `Save Updated Draft (v${draft.draftVersion + 1})`
                    : `Draft v${draft.draftVersion} Saved`
                  : "Save Draft & Prepare ZK Verification"}
            </button>
          </div>
        )}

        {isDirty && (
          <div className={styles.bannerWarn} role="status" style={{ marginTop: 12 }}>
            <strong>Draft Modified</strong>
            <span>
              Editing the text or tags requires saving a new draft version, which invalidates any previous unfinished
              proof challenge.
            </span>
          </div>
        )}

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>Error</strong>
            <span>{error}</span>
          </div>
        )}
      </section>

      {draft && request && view && (
        <section className={styles.card} aria-label="Review Verification Step">
          <header className={styles.header}>
            <span className={styles.tag}>
              Draft {draft.draftId} · Version {draft.draftVersion}
            </span>
            <span className={styles.status}>
              {request.businessStatus} · {request.proofStatus}
            </span>
          </header>

          <h2 className={styles.title}>Confirm & Verify Resident Status</h2>
          <p className={styles.subtitle}>
            Locks exact draft version <strong>v{draft.draftVersion}</strong> so the published review matches what you
            approved in your wallet.
          </p>

          <dl className={styles.rows}>
            <div>
              <dt>Draft Preview</dt>
              <dd>{draft.bodyPreview}</dd>
            </div>
            <div>
              <dt>Request ID</dt>
              <dd className={styles.mono}>{request.requestId}</dd>
            </div>
            {proof && proof.statement.type === "AttributeInSet" && (
              <div>
                <dt>Community Anonymity Set</dt>
                <dd>{proof.statement.set.length} buildings (A01–E02)</dd>
              </div>
            )}
          </dl>

          {view === "confirm" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>Step 1 · Confirm Draft Version v{draft.draftVersion}</strong>
                <span>
                  Confirm publishing draft v{draft.draftVersion} anonymously and open your Concordium wallet to prove
                  community residency.
                </span>
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handleConfirmAndPublish}
                  disabled={busy !== null || isDirty}
                >
                  {busy === "confirm" ? "Confirming…" : `Confirm Draft v${draft.draftVersion} & Open Wallet`}
                </button>
              </div>
            </>
          )}

          {view === "waiting" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>Step 2 · Present 18-Building Residence Proof</strong>
                <span>
                  Approve the ZK residency proof in Concordium Browser Wallet
                  {proof ? ` (challenge valid until ${formatClock(proof.expiresAt)})` : ""}.
                </span>
                {request.proofStatus === "user_cancelled" && (
                  <span>You cancelled the wallet prompt. Click below to retry.</span>
                )}
                {request.proofStatus === "service_error" && (
                  <span>Verifier temporarily unavailable. Your challenge is preserved — retry below.</span>
                )}
                {walletNotice && <span>{walletNotice}</span>}
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={() => openWallet(request.requestId)}
                  disabled={busy !== null || isDirty}
                >
                  {busy === "wallet" ? "Waiting for Wallet…" : "Open Concordium Wallet"}
                </button>
              </div>

              {import.meta.env.DEV && new URLSearchParams(location.search).get("dev") === "1" && (
                <details className={styles.details}>
                  <summary>Dev Simulation Controls</summary>
                  <div className={styles.devButtons}>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("proof_not_obtained")}
                    >
                      Record proof_not_obtained
                    </button>
                    <button
                      type="button"
                      disabled={busy !== null}
                      onClick={() => handleDevOutcome("user_cancelled")}
                    >
                      Record user_cancelled
                    </button>
                  </div>
                </details>
              )}
            </>
          )}

          {view === "published" && (
            <>
              <div className={styles.bannerSuccess} role="status">
                <strong>Review Published Anonymously</strong>
                <span>
                  Draft v{draft.draftVersion} passed 18-building ZK residency verification and is now visible in the
                  public community feed below with your identity hidden.
                </span>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.secondary} onClick={handleStartAnotherReview}>
                  Write Another Review
                </button>
              </div>
            </>
          )}

          {view === "not_obtained" && (
            <div className={styles.bannerWarn} role="status">
              <strong>Proof Not Obtained</strong>
              <span>Your wallet did not return a qualifying Residence credential for ZRent Harbor.</span>
            </div>
          )}

          {(view === "expired" || view === "failed" || view === "stale") && (
            <div className={styles.bannerError} role="status">
              <strong>
                {view === "stale"
                  ? "This draft version was superseded. Save an updated draft above to continue."
                  : view === "expired"
                    ? "Verification challenge expired. Save a new draft above to retry."
                    : "Verification failed. Save a new draft above to retry."}
              </strong>
            </div>
          )}

          <p className={styles.meta}>
            Request {request.requestId} · Draft {draft.draftId} v{draft.draftVersion} · Version {request.version}
          </p>
        </section>
      )}

      <section className={styles.card} aria-label="Public Community Reviews">
        <header className={styles.header}>
          <span className={styles.tagGreen}>Public Community Feed · ZRent Harbor</span>
          <button
            type="button"
            className={styles.secondary}
            onClick={() => refreshPublicReviews()}
            disabled={loadingPublic}
          >
            {loadingPublic ? "Refreshing…" : "Refresh Feed"}
          </button>
        </header>

        <h2 className={styles.title}>Verified Resident Reviews</h2>
        <p className={styles.subtitle}>
          Every review below is cryptographically backed by an active Concordium Residence proof. Reviewer building,
          unit, and wallet identity are never disclosed.
        </p>

        {publicReviews.length === 0 ? (
          <p className={styles.subtitle}>No public reviews published yet. Be the first verified resident to share!</p>
        ) : (
          <div className={styles.reviewList}>
            {publicReviews.map((item, idx) => (
              <article key={`${item.verifiedAt}-${idx}`} className={styles.reviewItem}>
                <div className={styles.header}>
                  <span className={item.historical ? styles.tagAmber : styles.tagGreen}>
                    {item.historical ? "Verified Resident (Historical)" : "Verified Resident"}
                  </span>
                  <span className={styles.meta} style={{ marginTop: 0 }}>
                    Verified {formatDateTime(item.verifiedAt)}
                  </span>
                </div>
                <p className={styles.reviewBody}>{item.body}</p>
                <div className={styles.pillList}>
                  {item.tags.map((tag) => (
                    <span key={tag} className={styles.pill}>
                      {REVIEW_TAG_LABEL[tag] ?? tag}
                    </span>
                  ))}
                </div>
                <div className={styles.meta} style={{ marginTop: 0 }}>
                  Residency valid through {formatDateTime(item.validUntil)} · Reviewer identity hidden
                </div>
              </article>
            ))}
          </div>
        )}

        {nextCursor && (
          <div className={styles.actions}>
            <button
              type="button"
              className={styles.secondary}
              onClick={() => refreshPublicReviews(nextCursor)}
              disabled={loadingPublic}
            >
              {loadingPublic ? "Loading…" : "Load Older Reviews"}
            </button>
          </div>
        )}
      </section>
    </div>
  );
}
