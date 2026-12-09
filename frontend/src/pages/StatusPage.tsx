import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { ApiError, listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { clearHistory, getResidency, type CredentialStatus } from "../api/residency";
import {
  PAYMENTS_DISABLED_DETAIL,
  PAYMENTS_DISABLED_TITLE,
  getPaymentsAvailability,
} from "../api/payments";
import { NoticeDetail, type Notice } from "../components/Feedback";
import { JourneyProgress, useJourneySteps } from "../components/JourneyProgress";
import { RequestRecord } from "../components/RequestRecord";
import stage from "../components/StageTwo.module.css";
import styles from "../components/Workspace.module.css";

const residencyLabel: Record<CredentialStatus, string> = {
  not_started: "待签发",
  pending_issuance: "居住凭证待签发",
  issued: "居住凭证已签发",
};

// Warm pointer light adapted from LeiBox Interactive Gradient Cards.
function moveCardLight(event: PointerEvent<HTMLElement>) {
  if (event.pointerType === "touch") return;
  const card = event.target instanceof Element ? event.target.closest("a") : null;
  if (!card) return;
  const bounds = card.getBoundingClientRect();
  card.style.setProperty("--light-x", `${event.clientX - bounds.left}px`);
  card.style.setProperty("--light-y", `${event.clientY - bounds.top}px`);
}

// Keep the backend's own reason and code; the local text is only for transport failures.
function backendNotice(err: unknown, fallback: string): Notice {
  if (err instanceof ApiError) {
    const ownMessage = err.message && !/^Request failed \(HTTP \d+\)$/.test(err.message);
    return { message: ownMessage ? err.message : fallback, code: err.code };
  }
  return { message: fallback };
}

interface OverviewCard { key: string; href: string; title: string; status: string; detail?: string; action: string }

interface StatusPageProps { detail?: ReactNode; title?: string; view?: string }

// A confirmed clear remounts the view, so no pre-clear rows, cursor, residency label or journey facts
// survive; the new view starts from its loading/unknown state and keeps the "已清空" confirmation.
export function StatusPage(props: StatusPageProps) {
  const [clearCount, setClearCount] = useState(0);
  return <StatusView key={clearCount} {...props} cleared={clearCount > 0}
    onCleared={() => setClearCount((count) => count + 1)} />;
}

function StatusView({ detail, title = "办理进度", view, cleared, onCleared }:
  StatusPageProps & { cleared: boolean; onCleared: () => void }) {
  const [requests, setRequests] = useState<RequestSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [residency, setResidency] = useState<string>("正在读取入住状态…");
  const [residencyFailed, setResidencyFailed] = useState(false);
  const detailOpen = !!detail;
  const [payment, setPayment] = useState("正在读取付款…");
  const [paymentsDisabled, setPaymentsDisabled] = useState(false);
  const [paymentsEnabled, setPaymentsEnabled] = useState(false);
  const pageEpoch = useRef(0);
  const steps = useJourneySteps(refresh);
  const clearDialog = useRef<HTMLDialogElement>(null);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<Notice | null>(null);

  useEffect(() => {
    const epoch = ++pageEpoch.current;
    if (detailOpen) return;
    const controller = new AbortController();
    setLoading(true);
    setError(false);
    void listRequests([], 12, S2_USER_ID, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      setRequests(page.items);
      setCursor(page.nextCursor);
    }).catch(() => {
      if (!controller.signal.aborted) setError(true);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    setResidencyFailed(false);
    void getResidency().then((data) => {
      if (!controller.signal.aborted) setResidency(residencyLabel[data.credentialStatus]);
    }).catch(() => {
      if (controller.signal.aborted) return;
      setResidency("暂时无法读取入住状态");
      setResidencyFailed(true);
    });
    void getPaymentsAvailability().then((availability) => {
      if (controller.signal.aborted || pageEpoch.current !== epoch) return;
      setPaymentsDisabled(availability.state === "disabled");
      // Enabled: the card follows the journey's payment step below. The payment list needs a lease id
      // that the browser cannot derive for the visitor's room, so no fixed demo lease is queried here.
      setPaymentsEnabled(availability.state === "enabled");
      if (availability.state === "disabled") setPayment(PAYMENTS_DISABLED_TITLE);
      else if (availability.state === "unknown") setPayment("暂时无法读取付款");
    });
    return () => controller.abort();
  }, [detailOpen, refresh]);

  async function more() {
    if (!cursor || loading) return;
    const epoch = pageEpoch.current;
    setLoading(true);
    setError(false);
    try {
      const page = await listRequests([], 12, S2_USER_ID, undefined, cursor);
      if (pageEpoch.current !== epoch) return;
      setRequests((old) => [...old, ...page.items.filter((item) =>
        !old.some((existing) => existing.requestId === item.requestId))]);
      setCursor(page.nextCursor);
    } catch {
      if (pageEpoch.current === epoch) setError(true);
    } finally {
      if (pageEpoch.current === epoch) setLoading(false);
    }
  }

  function openClearDialog() {
    setClearError(null);
    if (!clearDialog.current?.open) clearDialog.current?.showModal();
  }

  async function clearAll() {
    if (clearing) return;
    setClearing(true);
    setClearError(null);
    try {
      await clearHistory();
      clearDialog.current?.close();
      // Drop the old view and re-fetch requests, residency, payment availability and journey steps.
      onCleared();
    } catch (err) {
      // Keep the dialog open with the backend's reason; page state stays as is.
      setClearError(backendNotice(err, "暂时无法连接服务，请稍后重试。"));
    } finally {
      setClearing(false);
    }
  }

  // Overview cards. The "next step" is the first journey step that is not done; it is promoted to the
  // primary card only when its state is known (current or locked), never guessed while loading.
  // Never report "可以发起首月付款" without knowing there is no payment: unknown stays "付款状态未知".
  const paymentStep = steps.find((step) => step.href === "/status?view=payment");
  const paymentStatus = !paymentsEnabled ? payment
    : paymentStep?.state === "done" ? "付款已确认"
    : paymentStep?.state === "locked" ? "需先通过收入预检"
    : "付款状态未知";
  const cards: OverviewCard[] = [
    { key: "precheck", href: "/status?view=precheck", title: "收入预检", status: "在对话里发起，钱包出证", action: "去做收入预检 →" },
    {
      key: "payment", href: "/status?view=payment", title: "租金付款", status: paymentStatus,
      detail: paymentsDisabled ? PAYMENTS_DISABLED_DETAIL : undefined,
      action: paymentsDisabled ? "查看付款说明 →" : "前往付款 →",
    },
    { key: "residency", href: "/status?view=residency", title: "入住凭证", status: residency, action: "查看凭证 →" },
    { key: "parking", href: "/status?view=parking", title: "居民停车", status: "办理停车资格", action: "办理停车 →" },
    { key: "reviews", href: "/status?view=reviews", title: "匿名评价", status: "查看住户评价", action: "去评价 →" },
    { key: "facility", href: "/", title: "设施预订", status: "在对话里预订", action: "去对话预订 →" },
  ];
  const nextIndex = steps.findIndex((step) => step.state !== "done");
  const nextStep = nextIndex >= 0 && (steps[nextIndex].state === "current" || steps[nextIndex].state === "locked")
    ? steps[nextIndex] : null;
  const nextCard = nextStep ? cards.find((card) => card.href === nextStep.href) ?? null : null;
  const secondaryAccount = cards.filter((card) => (card.key === "payment" || card.key === "residency") && card !== nextCard);
  const secondaryServices = cards.filter((card) => (card.key === "parking" || card.key === "reviews") && card !== nextCard);

  return (
    <section className={styles.workspace} aria-label={title}>
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>{title}</h1>
        {detailOpen
          ? <a href="/status" className={styles.textAction}>返回办理概览</a>
          : <button type="button" className={styles.secondary} onClick={() => setRefresh((count) => count + 1)} disabled={loading}>刷新</button>}
      </header>
      <JourneyProgress steps={steps} view={view} />
      {detail ?? (
        <div className={styles.overview}>
          {nextCard && (
            <a href={nextCard.href} className={styles.nextCard} onPointerMove={moveCardLight}>
              <span className={styles.nextLabel}>下一步 · 第 {nextIndex + 1}/{steps.length} 步</span>
              <strong>{nextStep?.label ?? nextCard.title}</strong>
              <span>{nextCard.status}</span>
              {nextCard.detail && <span>{nextCard.detail}</span>}
              <span className={styles.nextButton}>{nextCard.action}</span>
            </a>
          )}
          {secondaryAccount.length > 0 && (
            <section className={styles.accountOverview} aria-label="付款与入住进展" onPointerMove={moveCardLight}
              data-secondary={!!nextCard}>
              {secondaryAccount.map((card) => (
                <a key={card.key} href={card.href}>
                  <span className={styles.summaryLabel}>{card.title}</span>
                  <strong>{card.status}</strong>
                  {card.detail && <span className={styles.summaryLabel}>{card.detail}</span>}
                  <span className={styles.summaryAction}>{card.action}</span>
                </a>
              ))}
            </section>
          )}
          <section className={styles.ledger} aria-labelledby="request-history-title">
            <header className={styles.asideHeader}>
              <h2 id="request-history-title">申请历史</h2>
              <button type="button" className={styles.secondary} onClick={openClearDialog} disabled={clearing}>
                {clearing ? "正在清空…" : "清空历史"}
              </button>
            </header>
            {cleared && <p className={styles.feedback} role="status">已清空，可以重新租房。</p>}
            {cleared && residencyFailed && <p className={styles.feedback} role="alert">暂时无法读取入住状态。{" "}
              <button type="button" className={styles.textAction} onClick={() => setRefresh((count) => count + 1)}>重试</button>
            </p>}
            {/* Same native modal pattern as the homepage intro; Esc / backdrop click = 取消. */}
            <dialog ref={clearDialog} className={styles.intro} aria-labelledby="clear-history-text"
              onCancel={(event) => { if (clearing) event.preventDefault(); }}
              onClick={(event) => { if (event.target === event.currentTarget && !clearing) event.currentTarget.close(); }}>
              <div className={styles.introBody}>
                <p id="clear-history-text">确定要清空吗？此操作会删除你的租房记录，之后可以重新租同一间房。</p>
                {clearError && (
                  <div className={styles.feedback} role="alert">
                    {clearError.message}
                    <NoticeDetail code={clearError.code} />
                  </div>
                )}
                <div className={stage.actions}>
                  <button type="button" className={stage.danger} onClick={() => void clearAll()} disabled={clearing}>
                    {clearing ? "正在清空…" : "确定清空"}
                  </button>
                  <button type="button" className={stage.secondary} onClick={() => clearDialog.current?.close()}
                    disabled={clearing}>
                    取消
                  </button>
                </div>
              </div>
            </dialog>
            {error && <p className={styles.feedback} role="alert">暂时无法读取申请历史。{" "}
              <button type="button" className={styles.textAction} onClick={() => setRefresh((count) => count + 1)}>重试</button>
            </p>}
            {!requests.length && !error && <p className={styles.feedback} role="status">
              {loading ? "正在读取申请…" : "还没有申请记录。"}
            </p>}
            {requests.map((item) => <RequestRecord key={item.requestId} item={item} />)}
            {!loading && !error && !requests.length && <a href="/" className={styles.textAction}>前往对话发起申请 →</a>}
            {cursor && <button type="button" className={styles.textAction} onClick={() => void more()} disabled={loading}>更早的申请</button>}
          </section>
          <section aria-labelledby="manage-title" className={styles.residentServices}>
            <h2 id="manage-title">住户服务</h2>
            <nav aria-labelledby="manage-title" onPointerMove={moveCardLight}>
              {secondaryServices.map((card) => <a key={card.key} href={card.href}>{card.title}<span>{card.status}</span></a>)}
            </nav>
          </section>
        </div>
      )}
    </section>
  );
}
