import { useEffect, useRef, useState, type ReactNode } from "react";
import { ApiError, listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { getResidency, type CredentialStatus } from "../api/residency";
import { DEMO_B02_LEASE_ID, listPayments, type PaymentStatus } from "../api/payments";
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

export function StatusPage({ detail }: { detail?: ReactNode }) {
  const [requests, setRequests] = useState<RequestSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [residency, setResidency] = useState<string>("正在读取入住状态…");
  const detailOpen = !!detail;
  const [payment, setPayment] = useState("正在读取付款…");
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
    void listPayments(DEMO_B02_LEASE_ID).then(({ items }) => {
      if (!controller.signal.aborted && pageEpoch.current === epoch) {
        const latest = items[0];
        setPayment(latest ? latest.billingMonth + " · " + paymentLabel[latest.status] : "暂无付款记录");
      }
    }).catch((error: unknown) => {
      if (!controller.signal.aborted) setPayment(error instanceof ApiError && error.code === "payments_disabled" ?
        "测试网付款未启用" : "暂时无法读取付款");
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
    <section className={styles.workspace} aria-label="办理情况">
      <header className={styles.workspaceHeader}>
        <h1 data-status-heading tabIndex={-1}>办理情况</h1>
        {detailOpen
          ? <a href="/status" className={styles.textAction}>返回办理概览</a>
          : <button type="button" className={styles.secondary} onClick={() => setRefresh((count) => count + 1)} disabled={loading}>刷新</button>}
      </header>
      {detail ?? (
        <div className={styles.columns}>
          <section className={styles.statusRecords} aria-labelledby="request-history-title">
            <header className={styles.asideHeader}><h2 id="request-history-title">申请历史</h2></header>
            {error && <p className={styles.feedback} role="alert">暂时无法读取申请历史。{" "}
              <button type="button" className={styles.textAction} onClick={() => setRefresh((count) => count + 1)}>重试</button>
            </p>}
            {!requests.length && !error && <p className={styles.feedback} role="status">
              {loading ? "正在读取申请…" : "暂无申请。"}
            </p>}
            {requests.map((item) => <RequestRecord key={item.requestId} item={item} />)}
            {cursor && <button type="button" className={styles.textAction} onClick={() => void more()} disabled={loading}>更早的申请</button>}
          </section>
          <aside className={styles.context} aria-labelledby="manage-title">
            <header className={styles.asideHeader}><h2 id="manage-title">租住服务</h2></header>
            <nav aria-label="租住服务">
              <a href="/status?view=payment" className={styles.request}>
                <span className={styles.requestBody}>租金付款<span className={styles.requestStatus}>{payment}</span></span>
                <span className={styles.requestAction}>查看账单</span>
              </a>
              <a href="/status?view=residency" className={styles.request}>
                <span className={styles.requestBody}>入住凭证<span className={styles.requestStatus}>{residency}</span></span>
                <span className={styles.requestAction}>查看凭证</span>
              </a>
              <a href="/status?view=parking" className={styles.request}><span>居民停车</span><span className={styles.requestAction}>办理</span></a>
              <a href="/status?view=reviews" className={styles.request}><span>匿名评价</span><span className={styles.requestAction}>查看</span></a>
            </nav>
          </aside>
        </div>
      )}
    </section>
  );
}
