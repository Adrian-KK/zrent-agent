import { text, useLocale } from "../i18n";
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
import { Deadline, NoticeDetail, formatNotice, toNotice, type Notice } from "../components/Feedback";
import styles from "../components/StageTwo.module.css";
import { statusLabel } from "../components/RequestRecord";
import { RequestHistoryList } from "../components/RequestHistoryList";
import workspace from "../components/Workspace.module.css";

const chineseTags: Record<ReviewTag, string> = {
  property_service: "物业服务", facility_maintenance: "设施维修", living_environment: "居住环境",
  safety_parking: "安全与停车", other: "其他",
};

function reviewTagLabel(tag: ReviewTag) {
  return text(REVIEW_TAG_LABEL[tag] ?? tag, chineseTags[tag] ?? tag);
}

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
  return new Date(iso).toLocaleString(text("en-US", "zh-CN"), {
    year: "numeric",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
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
  useLocale();
  const [body, setBody] = useState("");
  const [selectedTags, setSelectedTags] = useState<ReviewTag[]>([]);
  const [savedBody, setSavedBody] = useState<string | null>(null);
  const [savedTags, setSavedTags] = useState<ReviewTag[] | null>(null);

  const [draft, setDraft] = useState<ReviewDraftResult | null>(null);
  const [request, setRequest] = useState<ZRentRequest | null>(null);
  const [proof, setProof] = useState<ProofRequest | null>(null);

  const [publicReviews, setPublicReviews] = useState<PublicReview[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loadingPublic, setLoadingPublic] = useState(false);

  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<(Notice & { english?: string }) | null>(null);
  const [walletNotice, setWalletNotice] = useState<[string, string] | null>(null);
  // The write form is folded by default; it opens on demand, or straight away when the URL restores an
  // in-progress review request (so a refresh never hides a draft the user is working on).
  const [composeOpen, setComposeOpen] = useState(
    () => new URLSearchParams(window.location.search).has("requestId"),
  );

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
        if (req.action !== "resident_review") throw new ApiError(422, "wrong_action", "请选择一条社区评价记录。");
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
            bodyPreview: cached?.body ?? "",
          });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(toNotice(err));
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
    setError(toNotice(err));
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
      setError({ english: "Enter your review before saving.", message: "请先填写评价内容再保存。" });
      return;
    }
    if (selectedTags.length === 0) {
      setError({ english: "Select at least one category.", message: "请至少选择一个评价分类。" });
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
          setWalletNotice(["Install and unlock the Concordium Browser Wallet, then choose Open wallet.", "没有检测到 Concordium 浏览器钱包。请先安装并解锁钱包扩展，再点“打开钱包”。"]);
          return;
        case "error":
          setWalletNotice([`Your wallet reported an error: ${result.message}. You can retry while this verification request is valid.`, `钱包返回错误：${result.message}。本次验证请求仍在有效期内，可以直接重试。`]);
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
        setWalletNotice(["The verification service is unavailable. Your request has been saved, and you can retry below.", "验证服务暂时不可用，本次请求已保留，请点下方按钮重试。"]);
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
      setError({ english: "Save your updated review and categories before verifying your residency.", message: "你修改了评价内容或分类，请先保存更新后的草稿，再进行验证。" });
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
    setComposeOpen(true);
    setBody("");
    setSelectedTags([]);
    setSavedBody(null);
    setSavedTags(null);
    setDraft(null);
    setRequest(null);
    setProof(null);
    setError(null);
    setWalletNotice(null);
    syncUrl(null, null, null);
  }

  // A saved draft / restored request keeps the form open: it holds work in progress.
  const inProgress = draft !== null || request !== null;
  const formOpen = composeOpen || inProgress;
  const missing = [
    !body.trim() ? text("enter your review", "再写点评价内容") : null,
    selectedTags.length === 0 ? text("select at least one category", "至少选 1 个分类") : null,
  ].filter(Boolean).join(text(" and ", "，并"));

  return (
    <div className={styles.page}>
      {!inProgress && <div className={styles.composeBar}>
        <p>{text("Writing a review is optional. You can use parking and book facilities without posting.", "匿名评价自愿填写。跳过后仍可办理停车和预约设施。")}</p>
        <div className={styles.actions}>
          <button
            type="button"
            className={composeOpen ? styles.secondary : styles.primary}
            aria-expanded={composeOpen}
            aria-controls="review-compose"
            onClick={() => setComposeOpen((open) => !open)}
          >
            {composeOpen ? text("Hide review form", "收起评价表单") : text("Write a review", "写评价")}
          </button>
          {!body.trim() && !selectedTags.length && <a className={workspace.textAction} href="/status">{text("Skip for now", "暂时跳过")}</a>}
        </div>
      </div>}

      {formOpen && view !== "published" && (
      <section className={styles.card} id="review-compose" aria-label={text("Write an anonymous resident review", "写一条住户匿名评价")}>
        <header className={styles.header}>
          <span className={styles.tag}>{text("Anonymous resident review", "住户匿名评价")}</span>
          <span className={styles.status}>{text("Community · ", "社区：")}{DEMO_COMMUNITY_ID}</span>
        </header>

        <h2 className={styles.title}>{text("Write a verified resident review", "写一条已验证的住户评价")}</h2>
        <p className={styles.subtitle}>
          {text("Use your Residence credential to prove you live in one of the community’s 18 buildings. Your building, unit and wallet identity stay private. Publishing a review requires its own proof.", "发布前需要用钱包里的居住凭证证明你是本社区住户。只证明“住在社区 18 栋楼之一”，你的楼栋、房号和账户身份都不会公开。 停车核验记录不能代替居住凭证发布评价。")}
        </p>

        <div className={styles.field}>
          <label htmlFor="review-body">{text("Review Content", "评价内容")}</label>
          <textarea
            id="review-body"
            className={styles.textarea}
            placeholder={text("Share your experience of management, maintenance, the neighborhood or safety…", "说说你对物业服务、维修、居住环境或安全的真实感受…")}
            value={body}
            onChange={(e) => setBody(e.target.value)}
            disabled={busy !== null}
          />
        </div>

        <div className={styles.field}>
          <div className={styles.fieldHead}>
            <label id="review-tags-label">{text("Categories (choose 1–5)", "评价分类（1–5 个，请自行选择）")}</label>
            <span className={styles.counter} aria-live="polite">{text("Selected", "已选")} {selectedTags.length}/5</span>
          </div>
          <div className={styles.chipRow} role="group" aria-labelledby="review-tags-label">
            {REVIEW_TAG_OPTIONS.map((opt) => {
              const active = selectedTags.includes(opt.key);
              return (
                <button
                  key={opt.key}
                  type="button"
                  className={`${styles.chip} ${active ? styles.chipActive : ""}`}
                  onClick={() => toggleTag(opt.key)}
                  disabled={busy !== null}
                  aria-pressed={active}
                >
                  {reviewTagLabel(opt.key)}
                </button>
              );
            })}
          </div>
        </div>

          <div className={styles.actions}>
            <button
              type="button"
              className={draft && !isDirty ? styles.secondary : styles.primary}
              onClick={handleSaveDraft}
              disabled={busy !== null || !body.trim() || selectedTags.length === 0}
            >
              {busy === "save"
                ? text("Saving draft…", "正在保存草稿…")
                : draft
                  ? isDirty
                    ? text("Save changes", "保存修改后的草稿")
                    : text("Draft saved", "草稿已保存")
                  : text("Save draft to verify residency", "保存草稿，准备住户身份验证")}
            </button>
          </div>
        {busy === null && missing && (
          <p className={styles.hint}>{text("To save, ", "保存前还需要：")}{missing}{text(".", "。")}</p>
        )}
        {!draft && (
          <p className={styles.meta}>
            {text("Save a private draft first. Your wallet then proves your residency with a zero-knowledge proof. Once verified, the review is published anonymously.", "这一步先把评价保存为草稿（还不会公开），并准备好零知识（ZK）住户身份验证；下一步需要你在钱包里证明自己是本社区住户，验证通过后才会匿名发布。")}
          </p>
        )}

        {isDirty && (
          <div className={styles.bannerWarn} role="status" style={{ marginTop: 12 }}>
            <strong>{text("Unsaved changes", "草稿已修改，尚未保存")}</strong>
            <span>
              {text("Save your changes and verify the updated draft. Saving replaces any unfinished verification of the previous version.", "改了内容或分类后，需要重新保存草稿；之前没完成的身份验证会作废，保存后重新验证即可。")}
            </span>
          </div>
        )}

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>{text("Something went wrong", "出错了")}</strong>
            <span>{error.english ? text(error.english, error.message) : formatNotice(error)}</span>
            <NoticeDetail code={error.code} />
          </div>
        )}
      </section>
      )}

      {draft && request && view && (
        <section className={styles.card} aria-label={text("Residency verification", "住户身份验证")}>
          <header className={styles.header}>
            <span className={styles.tag}>{view === "published" ? text("Community review", "社区评价") : text("Review draft", "评价草稿")}</span>
            <span className={styles.status}>{statusLabel(request)}</span>
          </header>

          <h2 className={styles.title}>{view === "published" ? text("Your published review", "你已发表的评价") : text("Confirm draft and verify residency", "确认草稿并验证住户身份")}</h2>
          {view !== "published" && <p className={styles.subtitle}>
            {text("Verification locks this version of your draft. The published review will match the version you confirm.", "验证会锁定你保存的这一版草稿，公开发布的内容和你在钱包里确认的完全一致。")}
          </p>}

          <dl className={styles.rows}>
            {(view !== "published" || draft.bodyPreview) && <div>
              <dt>{view === "published" ? text("Review text", "评价正文") : text("Draft preview", "草稿预览")}</dt>
              <dd>{draft.bodyPreview || text("(Saved draft restored)", "（已从服务端恢复保存的草稿）")}</dd>
            </div>}
            {proof && proof.statement.type === "AttributeInSet" && (
              <div>
                <dt>{text("Privacy scope", "匿名范围")}</dt>
                <dd>{text("Any of the", "社区全部")} {proof.statement.set.length} {text("community buildings (A01–E02). Your building stays private.", "栋楼（A01–E02），外人看不出你住哪一栋")}</dd>
              </div>
            )}
          </dl>

          {view === "confirm" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>{text("Step 1 · Confirm draft", "第 1 步 · 确认草稿")}</strong>
                <span>
                  {text("Confirm this draft for anonymous publication, then prove your residency in your Concordium wallet.", "确认匿名发布这版草稿，然后打开 Concordium 钱包证明你是本社区住户。")}
                </span>
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handleConfirmAndPublish}
                  disabled={busy !== null || isDirty}
                >
                  {busy === "confirm" ? text("Confirming…", "正在确认…") : text("Confirm draft and open wallet", "确认草稿并打开钱包")}
                </button>
              </div>
            </>
          )}

          {view === "waiting" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>{text("Step 2 · Present proof of residency", "第 2 步 · 在钱包里出示住户证明")}</strong>
                <span>
                  {text("Approve the proof request in your Concordium Browser Wallet.", "请在 Concordium 浏览器钱包里同意出示证明。")}
                  {proof && <> {text("This request expires at", "本次请求有效至")} <Deadline iso={proof.expiresAt} /></>}
                </span>
                {request.proofStatus === "user_cancelled" && (
                  <span>{text("The wallet window was closed. Retry while the request is still valid.", "你关闭了钱包窗口。本次请求仍有效，点下方按钮重试即可。")}</span>
                )}
                {request.proofStatus === "service_error" && (
                  <span>{text("The verification service is temporarily unavailable. Retry while this request is valid.", "验证服务暂时不可用，本次请求仍有效，请点下方按钮重试。")}</span>
                )}
                {walletNotice && <span>{text(...walletNotice)}</span>}
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={() => openWallet(request.requestId)}
                  disabled={busy !== null || isDirty}
                >
                  {busy === "wallet" ? text("Waiting for wallet…", "等待钱包确认…") : text("Open Concordium Wallet", "打开 Concordium 钱包")}
                </button>
              </div>

              {import.meta.env.DEV && new URLSearchParams(location.search).get("dev") === "1" && (
                <details className={styles.details}>
                  <summary>{text("Developer simulation", "开发模拟（仅开发环境）")}</summary>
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
                <strong>{text("Published anonymously", "已匿名发布")}</strong>
                <span>
                  {text("Your verified review now appears in the public list. Your identity stays private.", "住户身份验证通过，你的评价已出现在下方公开列表里，不会显示你的身份。")}
                </span>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.secondary} onClick={handleStartAnotherReview}>
                  {text("Write Another Review", "再写一条评价")}
                </button>
              </div>
            </>
          )}

          {view === "not_obtained" && (
            <div className={styles.bannerWarn} role="status">
              <strong>{text("Residence proof unavailable", "未能出示住户证明")}</strong>
              <span>{text("Your wallet has no eligible Residence credential for this community. Check that your credential has been issued before publishing.", "钱包里没有可用的本社区居住凭证。请先确认入住凭证已签发，再回来发布。")}</span>
            </div>
          )}

          {(view === "expired" || view === "failed" || view === "stale") && (
            <div className={styles.bannerError} role="status">
              <strong>
                {view === "stale"
                  ? text("A newer version replaced this draft. Save the latest draft above to continue.", "这版草稿已被更新的版本取代。请在上方保存最新草稿后继续。")
                  : view === "expired"
                    ? text("The verification request expired. Save the draft again to retry.", "验证请求已过期。请在上方重新保存草稿后再试。")
                    : text("Residency could not be verified. Save the draft again to retry.", "住户身份验证未通过。请在上方重新保存草稿后再试。")}
              </strong>
            </div>
          )}

          <details className={styles.details}>
            <summary>{text("Technical details", "技术详情")}</summary>
            <dl className={styles.rows}>
              <div>
                <dt>{text("Request ID", "申请编号")}</dt>
                <dd className={styles.mono}>{request.requestId}</dd>
              </div>
              <div>
                <dt>{text("Draft", "草稿")}</dt>
                <dd className={styles.mono}>{draft.draftId} · v{draft.draftVersion}</dd>
              </div>
              <div>
                <dt>{text("Status code", "状态码")}</dt>
                <dd className={styles.mono}>{request.businessStatus} · {request.proofStatus}</dd>
              </div>
              {proof && proof.statement.type === "AttributeInSet" && (
                <div>
                  <dt>{text("Proof statement", "证明语句")}</dt>
                  <dd className={styles.mono}>AttributeInSet(buildingId ∈ {proof.statement.set.join(", ")})</dd>
                </div>
              )}
            </dl>
          </details>
        </section>
      )}

      <section className={styles.card} aria-label={text("Public Community Reviews", "社区公开评价")}>
        <header className={styles.header}>
          <span className={styles.tagGreen}>{text("Public Community Reviews", "社区公开评价")}</span>
          <button
            type="button"
            className={styles.secondary}
            onClick={() => refreshPublicReviews()}
            disabled={loadingPublic}
          >
            {loadingPublic ? text("Refreshing…", "正在刷新…") : text("Refresh", "刷新")}
          </button>
        </header>

        <h2 className={styles.title}>{text("Resident reviews", "住户评价")}</h2>
        <p className={styles.subtitle}>
          {text("Reviewers use a Residence credential to verify they live here. Their building, unit and wallet identities stay private.", "下面每条评价的作者都已用居住凭证证明自己是本社区住户；作者的楼栋、房号和钱包身份都不会公开。")}
        </p>

        {publicReviews.length === 0 ? (
          <p className={styles.subtitle}>{text("No public reviews yet. Share your experience of living here.", "还没有公开评价。来做第一个分享真实体验的住户吧。")}</p>
        ) : (
          <div className={styles.reviewList}>
            {publicReviews.map((item, idx) => (
              <article key={`${item.verifiedAt}-${idx}`} className={styles.reviewItem}>
                <span className={styles.verifiedMark} data-historical={item.historical}>
                  <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7" /></svg>
                  {item.historical ? text("Verified resident (historical)", "已验证住户（历史记录）") : text("Verified resident", "已验证住户")}
                </span>
                <p className={styles.reviewBody}>{item.body}</p>
                <div className={styles.pillList}>
                  {item.tags.map((tag) => (
                    <span key={tag} className={styles.pill}>
                      {reviewTagLabel(tag)}
                    </span>
                  ))}
                </div>
                <p className={styles.reviewMeta}>
                  {text("Verified", "验证于")} {formatDateTime(item.verifiedAt)} {text("· Residency valid until", "· 居住资格有效至")} {formatDateTime(item.validUntil)} {text("· Author identity hidden", "· 作者身份已隐藏")}
                </p>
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
              {loadingPublic ? text("Loading…", "正在加载…") : text("Earlier reviews", "查看更早的评价")}
            </button>
          </div>
        )}
      </section>
      {!formOpen && <section className={styles.card} aria-labelledby="my-reviews-title">
        <h2 id="my-reviews-title" className={styles.title}>{text("My reviews", "我的评价")}</h2>
        <RequestHistoryList reviews />
      </section>}
    </div>
  );
}
