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
import { Deadline, NoticeDetail, toNotice, type Notice } from "../components/Feedback";
import styles from "../components/StageTwo.module.css";
import { statusLabel } from "../components/RequestRecord";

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
  const [error, setError] = useState<Notice | null>(null);
  const [walletNotice, setWalletNotice] = useState<string | null>(null);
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
            bodyPreview: cached?.body ?? "（已从服务端恢复保存的草稿）",
          });
        }
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setError(toNotice(err, "暂时无法读取这条评价申请。"));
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
      setError({ message: "请先填写评价内容再保存。" });
      return;
    }
    if (selectedTags.length === 0) {
      setError({ message: "请至少选择一个评价分类。" });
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
          setWalletNotice("没有检测到 Concordium 浏览器钱包。请先安装并解锁钱包扩展，再点“打开钱包”。");
          return;
        case "error":
          setWalletNotice(`钱包返回错误：${result.message}。本次验证请求仍在有效期内，可以直接重试。`);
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
        setWalletNotice("验证服务暂时不可用，本次请求已保留，请点下方按钮重试。");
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
      setError({ message: "你修改了评价内容或分类，请先保存更新后的草稿，再进行验证。" });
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
    !body.trim() ? "再写点评价内容" : null,
    selectedTags.length === 0 ? "至少选 1 个分类" : null,
  ].filter(Boolean).join("，并");

  return (
    <div className={styles.page}>
      <div className={styles.composeBar}>
        <p>想分享你的居住体验？发布前需要用居住凭证验证住户身份。</p>
        {!inProgress && (
          <button
            type="button"
            className={composeOpen ? styles.secondary : styles.primary}
            aria-expanded={composeOpen}
            aria-controls="review-compose"
            onClick={() => setComposeOpen((open) => !open)}
          >
            {composeOpen ? "收起评价表单" : "写评价"}
          </button>
        )}
      </div>

      {formOpen && (
      <>
      <section className={styles.card} id="review-compose" aria-label="写一条住户匿名评价">
        <header className={styles.header}>
          <span className={styles.tag}>住户匿名评价</span>
          <span className={styles.status}>社区：{DEMO_COMMUNITY_ID}</span>
        </header>

        <h2 className={styles.title}>写一条已验证的住户评价</h2>
        <p className={styles.subtitle}>
          发布前需要用钱包里的居住凭证证明你是本社区住户。只证明“住在社区 18 栋楼之一”，你的楼栋、房号和账户身份都不会公开。
          停车核验记录不能代替居住凭证发布评价。
        </p>

        <div className={styles.field}>
          <label htmlFor="review-body">评价内容</label>
          <textarea
            id="review-body"
            className={styles.textarea}
            placeholder="说说你对物业服务、维修、居住环境或安全的真实感受…"
            value={body}
            onChange={(e) => setBody(e.target.value)}
            disabled={busy !== null || view === "published"}
          />
        </div>

        <div className={styles.field}>
          <div className={styles.fieldHead}>
            <label id="review-tags-label">评价分类（1–5 个，请自行选择）</label>
            <span className={styles.counter} aria-live="polite">已选 {selectedTags.length}/5</span>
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
                ? "正在保存草稿…"
                : draft
                  ? isDirty
                    ? "保存修改后的草稿"
                    : "草稿已保存"
                  : "保存草稿，准备住户身份验证"}
            </button>
          </div>
        )}
        {view !== "published" && busy === null && missing && (
          <p className={styles.hint}>保存前还需要：{missing}。</p>
        )}
        {view !== "published" && !draft && (
          <p className={styles.meta}>
            这一步先把评价保存为草稿（还不会公开），并准备好零知识（ZK）住户身份验证；下一步需要你在钱包里证明自己是本社区住户，验证通过后才会匿名发布。
          </p>
        )}

        {isDirty && (
          <div className={styles.bannerWarn} role="status" style={{ marginTop: 12 }}>
            <strong>草稿已修改，尚未保存</strong>
            <span>
              改了内容或分类后，需要重新保存草稿；之前没完成的身份验证会作废，保存后重新验证即可。
            </span>
          </div>
        )}

        {error && (
          <div className={styles.bannerError} role="alert" style={{ marginTop: 12 }}>
            <strong>出错了</strong>
            <span>{error.message}</span>
            <NoticeDetail code={error.code} />
          </div>
        )}
      </section>

      {draft && request && view && (
        <section className={styles.card} aria-label="住户身份验证">
          <header className={styles.header}>
            <span className={styles.tag}>评价草稿</span>
            <span className={styles.status}>{statusLabel(request)}</span>
          </header>

          <h2 className={styles.title}>确认草稿并验证住户身份</h2>
          <p className={styles.subtitle}>
            验证会锁定你保存的这一版草稿，公开发布的内容和你在钱包里确认的完全一致。
          </p>

          <dl className={styles.rows}>
            <div>
              <dt>草稿预览</dt>
              <dd>{draft.bodyPreview}</dd>
            </div>
            {proof && proof.statement.type === "AttributeInSet" && (
              <div>
                <dt>匿名范围</dt>
                <dd>社区全部 {proof.statement.set.length} 栋楼（A01–E02），外人看不出你住哪一栋</dd>
              </div>
            )}
          </dl>

          {view === "confirm" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>第 1 步 · 确认草稿</strong>
                <span>
                  确认匿名发布这版草稿，然后打开 Concordium 钱包证明你是本社区住户。
                </span>
              </div>
              <div className={styles.actions}>
                <button
                  type="button"
                  className={styles.primary}
                  onClick={handleConfirmAndPublish}
                  disabled={busy !== null || isDirty}
                >
                  {busy === "confirm" ? "正在确认…" : "确认草稿并打开钱包"}
                </button>
              </div>
            </>
          )}

          {view === "waiting" && (
            <>
              <div className={styles.bannerWaiting} role="status">
                <strong>第 2 步 · 在钱包里出示住户证明</strong>
                <span>
                  请在 Concordium 浏览器钱包里同意出示证明。
                  {proof && <> 本次请求有效至 <Deadline iso={proof.expiresAt} /></>}
                </span>
                {request.proofStatus === "user_cancelled" && (
                  <span>你关闭了钱包窗口。本次请求仍有效，点下方按钮重试即可。</span>
                )}
                {request.proofStatus === "service_error" && (
                  <span>验证服务暂时不可用，本次请求仍有效，请点下方按钮重试。</span>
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
                  {busy === "wallet" ? "等待钱包确认…" : "打开 Concordium 钱包"}
                </button>
              </div>

              {import.meta.env.DEV && new URLSearchParams(location.search).get("dev") === "1" && (
                <details className={styles.details}>
                  <summary>开发模拟（仅开发环境）</summary>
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
                <strong>已匿名发布</strong>
                <span>
                  住户身份验证通过，你的评价已出现在下方公开列表里，不会显示你的身份。
                </span>
              </div>
              <div className={styles.actions}>
                <button type="button" className={styles.secondary} onClick={handleStartAnotherReview}>
                  再写一条评价
                </button>
              </div>
            </>
          )}

          {view === "not_obtained" && (
            <div className={styles.bannerWarn} role="status">
              <strong>未能出示住户证明</strong>
              <span>钱包里没有可用的本社区居住凭证。请先确认入住凭证已签发，再回来发布。</span>
            </div>
          )}

          {(view === "expired" || view === "failed" || view === "stale") && (
            <div className={styles.bannerError} role="status">
              <strong>
                {view === "stale"
                  ? "这版草稿已被更新的版本取代。请在上方保存最新草稿后继续。"
                  : view === "expired"
                    ? "验证请求已过期。请在上方重新保存草稿后再试。"
                    : "住户身份验证未通过。请在上方重新保存草稿后再试。"}
              </strong>
            </div>
          )}

          <details className={styles.details}>
            <summary>技术详情</summary>
            <dl className={styles.rows}>
              <div>
                <dt>申请编号</dt>
                <dd className={styles.mono}>{request.requestId}</dd>
              </div>
              <div>
                <dt>草稿</dt>
                <dd className={styles.mono}>{draft.draftId} · v{draft.draftVersion}</dd>
              </div>
              <div>
                <dt>状态码</dt>
                <dd className={styles.mono}>{request.businessStatus} · {request.proofStatus}</dd>
              </div>
              {proof && proof.statement.type === "AttributeInSet" && (
                <div>
                  <dt>证明语句</dt>
                  <dd className={styles.mono}>AttributeInSet(buildingId ∈ {proof.statement.set.join(", ")})</dd>
                </div>
              )}
            </dl>
          </details>
        </section>
      )}
      </>
      )}

      <section className={styles.card} aria-label="社区公开评价">
        <header className={styles.header}>
          <span className={styles.tagGreen}>社区公开评价</span>
          <button
            type="button"
            className={styles.secondary}
            onClick={() => refreshPublicReviews()}
            disabled={loadingPublic}
          >
            {loadingPublic ? "正在刷新…" : "刷新"}
          </button>
        </header>

        <h2 className={styles.title}>住户评价</h2>
        <p className={styles.subtitle}>
          下面每条评价的作者都已用居住凭证证明自己是本社区住户；作者的楼栋、房号和钱包身份都不会公开。
        </p>

        {publicReviews.length === 0 ? (
          <p className={styles.subtitle}>还没有公开评价。来做第一个分享真实体验的住户吧。</p>
        ) : (
          <div className={styles.reviewList}>
            {publicReviews.map((item, idx) => (
              <article key={`${item.verifiedAt}-${idx}`} className={styles.reviewItem}>
                <span className={styles.verifiedMark} data-historical={item.historical}>
                  <svg viewBox="0 0 16 16" aria-hidden="true"><path d="M3.5 8.5l3 3 6-7" /></svg>
                  {item.historical ? "已验证住户（历史记录）" : "已验证住户"}
                </span>
                <p className={styles.reviewBody}>{item.body}</p>
                <div className={styles.pillList}>
                  {item.tags.map((tag) => (
                    <span key={tag} className={styles.pill}>
                      {REVIEW_TAG_LABEL[tag] ?? tag}
                    </span>
                  ))}
                </div>
                <p className={styles.reviewMeta}>
                  验证于 {formatDateTime(item.verifiedAt)} · 居住资格有效至 {formatDateTime(item.validUntil)} · 作者身份已隐藏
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
              {loadingPublic ? "正在加载…" : "查看更早的评价"}
            </button>
          </div>
        )}
      </section>
    </div>
  );
}
