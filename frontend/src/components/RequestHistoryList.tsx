import { useEffect, useRef, useState } from "react";
import { facilityActions } from "../api/facilities";
import { listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { useLocale } from "../i18n";
import { RequestRecord } from "./RequestRecord";
import styles from "./Workspace.module.css";

const rentalActions = ["income_precheck", "parking_general", ...facilityActions];
const reviewActions = ["resident_review"];

export function RequestHistoryList({ reviews = false }: { reviews?: boolean }) {
  const { t } = useLocale();
  const [items, setItems] = useState<RequestSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  const controller = useRef<AbortController | null>(null);
  const actions = reviews ? reviewActions : rentalActions;

  useEffect(() => {
    const current = new AbortController();
    controller.current = current;
    setLoading(true);
    setFailed(false);
    void listRequests(actions, 12, S2_USER_ID, current.signal).then(page => {
      if (current.signal.aborted) return;
      setItems(page.items);
      setCursor(page.nextCursor);
    }).catch(() => {
      if (!current.signal.aborted) setFailed(true);
    }).finally(() => {
      if (!current.signal.aborted) setLoading(false);
    });
    return () => current.abort();
  }, [actions, retry]);

  async function more() {
    const signal = controller.current?.signal;
    if (loading || !cursor || !signal || signal.aborted) return;
    setLoading(true);
    setFailed(false);
    try {
      const page = await listRequests(actions, 12, S2_USER_ID, signal, cursor);
      if (signal.aborted) return;
      setItems(old => [...old, ...page.items.filter(item => !old.some(row => row.requestId === item.requestId))]);
      setCursor(page.nextCursor);
    } catch {
      if (!signal.aborted) setFailed(true);
    } finally {
      if (!signal.aborted) setLoading(false);
    }
  }

  return <>
    {failed && <p className={styles.feedback} role="alert">
      {reviews ? t("Your reviews could not be loaded.", "暂时无法读取你的评价。") : t("Request history unavailable.", "暂时无法读取申请历史。")}{" "}
      <button type="button" className={styles.textAction} onClick={() => cursor ? void more() : setRetry(n => n + 1)}>{t("Retry", "重试")}</button>
    </p>}
    {!items.length && !failed && <p className={styles.feedback} role="status">
      {loading ? t("Loading…", "正在读取…") : reviews ? t("No saved reviews yet.", "你还没有保存过评价。") : t("No rental requests yet.", "还没有申请记录。")}
    </p>}
    {items.map(item => <RequestRecord key={item.requestId} item={item} />)}
    {!reviews && !items.length && !loading && !failed && <a href="/" className={styles.textAction}>{t("Open chat to start a request →", "前往对话发起申请 →")}</a>}
    {cursor && !failed && <button type="button" className={styles.textAction} onClick={() => void more()} disabled={loading}>
      {reviews ? t("Earlier reviews", "更早的评价") : t("Earlier requests", "更早的申请")}
    </button>}
  </>;
}
