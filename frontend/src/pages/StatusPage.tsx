import { useEffect, useRef, useState, type PointerEvent, type ReactNode } from "react";
import { listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { getResidency, type CredentialStatus } from "../api/residency";
import {
  DEMO_B02_LEASE_ID,
  PAYMENTS_DISABLED_DETAIL,
  PAYMENTS_DISABLED_TITLE,
  getPaymentsAvailability,
  listPayments,
  type PaymentStatus,
} from "../api/payments";
import { JourneyProgress } from "../components/JourneyProgress";
import { RequestRecord } from "../components/RequestRecord";
import styles from "../components/Workspace.module.css";

const residencyLabel: Record<CredentialStatus, string> = {
  not_started: "等待物业确认",
  pending_issuance: "居住凭证待签发",
  issued: "居住凭证已签发",
};

const paymentLabel: Record<PaymentStatus, string> = {
  pending: "付款待确认", confirmed: "付款已确认", failed: "付款核验失败", cancelled: "付款已取消",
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

export function StatusPage({ detail, title = "办理进度" }: { detail?: ReactNode; title?: string }) {
  const [requests, setRequests] = useState<RequestSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [residency, setResidency] = useState<string>("正在读取入住状态…");
  const detailOpen = !!detail;
  const [payment, setPayment] = useState("正在读取付款…");
  const [paymentsDisabled, setPaymentsDisabled] = useState(false);
  const pageEpoch = useRef(0);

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
    void getResidency().then((data) => {
      if (!controller.signal.aborted) setResidency(residencyLabel[data.credentialStatus]);
    }).catch(() => {
      if (!controller.signal.aborted) setResidency("暂时无法读取入住状态");
    });
    void getPaymentsAvailability().then(async (availability) => {
      if (controller.signal.aborted || pageEpoch.current !== epoch) return;
      setPaymentsDisabled(availability.state === "disabled");
      if (availability.state === "disabled") setPayment(PAYMENTS_DISABLED_TITLE);
      else if (availability.state === "unknown") setPayment("暂时无法读取付款");
      else {
        // Payments are on: show the latest record on the B02 demo lease, if this renter has one.
        const items = await listPayments(DEMO_B02_LEASE_ID, S2_USER_ID).then((res) => res.items).catch(() => []);
        if (controller.signal.aborted || pageEpoch.current !== epoch) return;
        const latest = items[0];
        setPayment(latest ? latest.billingMonth + " · " + paymentLabel[latest.status] : "可以发起首月付款");
      }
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

  return (
    <section className={styles.workspace} aria-label={title}>
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>{title}</h1>
        {detailOpen
          ? <a href="/status" className={styles.textAction}>返回办理概览</a>
          : <button type="button" className={styles.secondary} onClick={() => setRefresh((count) => count + 1)} disabled={loading}>刷新</button>}
      </header>
      <JourneyProgress refresh={refresh} />
      {detail ?? (
        <div className={styles.overview}>
          <section className={styles.accountOverview} aria-label="付款与入住进展" onPointerMove={moveCardLight}>
            <a href="/status?view=payment">
              <span className={styles.summaryLabel}>租金付款</span>
              <strong>{payment}</strong>
              {paymentsDisabled && <span className={styles.summaryLabel}>{PAYMENTS_DISABLED_DETAIL}</span>}
              <span className={styles.summaryAction}>{paymentsDisabled ? "查看付款说明 →" : "前往付款 →"}</span>
            </a>
            <a href="/status?view=residency">
              <span className={styles.summaryLabel}>入住凭证</span>
              <strong>{residency}</strong>
              <span className={styles.summaryAction}>查看凭证 →</span>
            </a>
          </section>
          <section className={styles.ledger} aria-labelledby="request-history-title">
            <header className={styles.asideHeader}><h2 id="request-history-title">申请历史</h2></header>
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
              <a href="/status?view=parking">居民停车<span>办理停车资格</span></a>
              <a href="/status?view=reviews">匿名评价<span>查看住户评价</span></a>
            </nav>
          </section>
        </div>
      )}
    </section>
  );
}
