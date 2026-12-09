import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { ApiError } from "../api/requests";
import { clearHistory, getResidency, type Residency } from "../api/residency";
import {
  PAYMENTS_DISABLED_DETAIL,
  PAYMENTS_DISABLED_TITLE,
  getPaymentsAvailability,
} from "../api/payments";
import { formatNotice, NoticeDetail, type Notice } from "../components/Feedback";
import { JourneyProgress, RefreshPaymentProgress, ReportResidency, useJourneySteps } from "../components/JourneyProgress";
import { residencyView } from "../components/residencyView";
import { RequestHistoryList } from "../components/RequestHistoryList";
import { text as t } from "../i18n";
import { flowLabel } from "../flowLabels";
import stage from "../components/StageTwo.module.css";
import styles from "../components/Workspace.module.css";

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
  if (props.view === "reviews") {
    return <section className={styles.workspace} aria-label={props.title}>
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>{props.title}</h1>
        <a href="/status" className={styles.textAction}>{t("Back to progress", "返回办理进度")}</a>
      </header>
      {props.detail}
    </section>;
  }
  return <StatusView key={clearCount} {...props} cleared={clearCount > 0}
    onCleared={() => setClearCount((count) => count + 1)} />;
}

function StatusView({ detail, title = t("Progress", "办理进度"), view, cleared, onCleared }:
  StatusPageProps & { cleared: boolean; onCleared: () => void }) {
  const [refresh, setRefresh] = useState(0);
  const [residency, setResidency] = useState<Residency | null>(null);
  const [residencyFailed, setResidencyFailed] = useState(false);
  const detailOpen = !!detail;
  const [paymentAvailability, setPaymentAvailability] = useState<"loading" | "enabled" | "disabled" | "unknown">("loading");
  const { steps, reportResidency, refreshPaymentProgress } = useJourneySteps(refresh, view === "residency");
  const clearDialog = useRef<HTMLDialogElement>(null);
  const [clearing, setClearing] = useState(false);
  const [clearError, setClearError] = useState<Notice | null>(null);

  useEffect(() => {
    if (detailOpen) return;
    const controller = new AbortController();
    setResidencyFailed(false);
    void getResidency().then((data) => {
      if (!controller.signal.aborted) setResidency(data);
    }).catch(() => {
      if (controller.signal.aborted) return;
      setResidencyFailed(true);
    });
    void getPaymentsAvailability().then((availability) => {
      if (controller.signal.aborted) return;
      setPaymentAvailability(availability.state);
    });
    return () => controller.abort();
  }, [detailOpen, refresh]);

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
  const paymentStep = steps.find((step) => step.href === "/status?view=payment");
  const progress = {
    done: t("Payment confirmed", "付款已确认"),
    locked: t("Complete the income pre-check first", "需先通过收入预检"),
    current: t("Awaiting first rent payment", "等待首月付款"),
    unknown: t("Payment status unknown", "付款状态未知"),
  };
  const paymentStatus = {
    enabled: progress[paymentStep?.state ?? "unknown"],
    loading: t("Loading payment…", "正在读取付款…"),
    disabled: t("Testnet payments unavailable", PAYMENTS_DISABLED_TITLE),
    unknown: t("Payment unavailable", "暂时无法读取付款"),
  }[paymentAvailability];
  const paymentsDisabled = paymentAvailability === "disabled";
  const residencyStatus = residencyFailed ? t("Residency unavailable", "暂时无法读取入住状态")
    : residency ? flowLabel(residencyView(residency).badge) : t("Loading residency…", "正在读取入住状态…");
  const cards: OverviewCard[] = [
    { key: "precheck", href: "/status?view=precheck", title: t("Income pre-check", "收入预检"), status: t("Start in chat and prove eligibility in your wallet", "在对话里发起，钱包出证"), action: t("Start pre-check →", "去做收入预检 →") },
    {
      key: "payment", href: "/status?view=payment", title: t("Rent payment", "租金付款"), status: paymentStatus,
      detail: paymentsDisabled ? t("Testnet payments are currently disabled. You can still use income pre-check and track your requests.", PAYMENTS_DISABLED_DETAIL) : undefined,
      action: paymentsDisabled ? t("Payment details →", "查看付款说明 →") : t("Go to payment →", "前往付款 →"),
    },
    { key: "residency", href: "/status?view=residency", title: t("Residency", "入住凭证"), status: residencyStatus, action: t("View credential →", "查看凭证 →") },
    { key: "parking", href: "/status?view=parking", title: t("Resident parking", "居民停车"), status: t("Check parking eligibility", "办理停车资格"), action: t("View parking →", "办理停车 →") },
    { key: "reviews", href: "/reviews", title: t("Community reviews", "社区评价"), status: t("Read reviews or write one (optional)", "浏览评价，也可自愿匿名发表"), action: t("Read reviews →", "浏览评价 →") },
    { key: "facility", href: "/status?view=facilities", title: t("Facilities", "设施预订"), status: t("View available times", "查看可约时段"), action: t("View bookings →", "查看预约 →") },
  ];
  const nextIndex = steps.findIndex((step) => step.state !== "done");
  const nextStep = nextIndex >= 0 && (steps[nextIndex].state === "current" || steps[nextIndex].state === "locked")
    ? steps[nextIndex] : null;
  const nextCard = nextStep ? cards.find((card) => card.href === nextStep.href) ?? null : null;
  const secondaryAccount = cards.filter((card) => (card.key === "payment" || card.key === "residency") && card !== nextCard);
  const secondaryServices = cards.filter((card) => (card.key === "parking" || card.key === "reviews" || card.key === "facility") && card !== nextCard);

  return (
    <section className={styles.workspace} aria-label={title}>
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>{title}</h1>
        {detailOpen
          ? <a href="/status" className={styles.textAction}>{t("Back to overview", "返回办理概览")}</a>
          : <button type="button" className={styles.secondary} onClick={() => setRefresh((count) => count + 1)}>{t("Refresh", "刷新")}</button>}
      </header>
      <JourneyProgress steps={steps} view={view} />
      {detail ? (
        <ReportResidency.Provider value={reportResidency}>
          <RefreshPaymentProgress.Provider value={refreshPaymentProgress}>{detail}</RefreshPaymentProgress.Provider>
        </ReportResidency.Provider>
      ) : (
        <div className={styles.overview}>
          {nextCard && (
            <a href={nextCard.href} className={styles.nextCard} onPointerMove={moveCardLight}>
              <span className={styles.nextLabel}>{t(`Next · Step ${nextIndex + 1} of ${steps.length}`, `下一步 · 第 ${nextIndex + 1}/${steps.length} 步`)}</span>
              <strong>{nextStep?.label ?? nextCard.title}</strong>
              <span>{nextCard.status}</span>
              {nextCard.detail && <span>{nextCard.detail}</span>}
              <span className={styles.nextButton}>{nextCard.action}</span>
            </a>
          )}
          {secondaryAccount.length > 0 && (
            <section className={styles.accountOverview} aria-label={t("Payment and residency", "付款与入住进展")} onPointerMove={moveCardLight}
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
          <section aria-labelledby="manage-title" className={styles.residentServices}>
            <h2 id="manage-title">{t("Resident services", "住户服务")}</h2>
            <nav aria-labelledby="manage-title" onPointerMove={moveCardLight}>
              {secondaryServices.map((card) => <a key={card.key} href={card.href}>{card.title}<span>{card.status}</span></a>)}
            </nav>
          </section>
          <section className={styles.ledger} aria-labelledby="request-history-title">
            <header className={styles.asideHeader}>
              <h2 id="request-history-title">{t("Request history", "申请历史")}</h2>
              <button type="button" className={styles.secondary} onClick={openClearDialog} disabled={clearing}>
                {clearing ? t("Clearing…", "正在清空…") : t("Clear rental history", "清空历史")}
              </button>
            </header>
            {cleared && <p className={styles.feedback} role="status">{t("History cleared. You can start a new rental.", "已清空，可以重新租房。")}</p>}
            {cleared && residencyFailed && <p className={styles.feedback} role="alert">{t("Residency unavailable.", "暂时无法读取入住状态。")}{" "}
              <button type="button" className={styles.textAction} onClick={() => setRefresh((count) => count + 1)}>{t("Retry", "重试")}</button>
            </p>}
            {/* Same native modal pattern as the homepage intro; Esc / backdrop click = 取消. */}
            <dialog ref={clearDialog} className={styles.intro} aria-labelledby="clear-history-text"
              onCancel={(event) => { if (clearing) event.preventDefault(); }}
              onClick={(event) => { if (event.target === event.currentTarget && !clearing) event.currentTarget.close(); }}>
              <div className={styles.introBody}>
                <p id="clear-history-text">{t("Clear your rental history? This deletes your rental records and lets you rent the same home again.", "确定要清空吗？此操作会删除你的租房记录，之后可以重新租同一间房。")}</p>
                {clearError && (
                  <div className={styles.feedback} role="alert">
                    {formatNotice(clearError)}
                    <NoticeDetail code={clearError.code} />
                  </div>
                )}
                <div className={stage.actions}>
                  <button type="button" className={stage.danger} onClick={() => void clearAll()} disabled={clearing}>
                    {clearing ? t("Clearing…", "正在清空…") : t("Clear history", "确定清空")}
                  </button>
                  <button type="button" className={stage.secondary} onClick={() => clearDialog.current?.close()}
                    disabled={clearing}>
                    {t("Cancel", "取消")}
                  </button>
                </div>
              </div>
            </dialog>
            <RequestHistoryList key={refresh} />
          </section>
        </div>
      )}
    </section>
  );
}
