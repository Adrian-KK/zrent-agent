import { useEffect, useRef, useState } from "react";
import { listConversations, type ConversationSummary } from "../api/conversations";
import { recordTime } from "./RequestRecord";
import styles from "./Workspace.module.css";

export function ConversationHistory({ selected, revision, disabled, onSelect }: {
  selected?: string;
  revision: number;
  disabled: boolean;
  onSelect: (id: string) => void;
}) {
  const [items, setItems] = useState<ConversationSummary[]>([]);
  const [before, setBefore] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(false);
  const [reload, setReload] = useState(0);
  const pageEpoch = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    pageEpoch.current += 1;
    setLoading(true);
    setError(false);
    void listConversations(undefined, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      setItems(page.items);
      setBefore(page.nextBefore);
    }).catch(() => {
      if (!controller.signal.aborted) setError(true);
    }).finally(() => {
      if (!controller.signal.aborted) setLoading(false);
    });
    return () => controller.abort();
  }, [revision, reload]);

  async function more() {
    if (!before || loading) return;
    const epoch = pageEpoch.current;
    setLoading(true);
    setError(false);
    try {
      const page = await listConversations(before);
      if (pageEpoch.current !== epoch) return;
      setItems((old) => [...old, ...page.items.filter((item) =>
        !old.some((existing) => existing.conversationId === item.conversationId))]);
      setBefore(page.nextBefore);
    } catch {
      if (pageEpoch.current === epoch) setError(true);
    } finally {
      if (pageEpoch.current === epoch) setLoading(false);
    }
  }

  return (
    <section aria-labelledby="conversation-history-title">
      <header className={styles.asideHeader}><h2 id="conversation-history-title">对话历史</h2></header>
      {error && <p role="alert" className={styles.feedback}>暂时无法读取对话。{" "}
        <button type="button" className={styles.textAction} onClick={() => setReload((count) => count + 1)}>重试</button>
      </p>}
      {!items.length && !error && <p role="status" className={styles.feedback}>
        {loading ? "正在读取历史…" : "暂无历史对话"}
      </p>}
      {items.map((item) => (
        <button key={item.conversationId} type="button" className={styles.historyRow}
          aria-current={selected === item.conversationId ? "true" : undefined}
          disabled={disabled || selected === item.conversationId} onClick={() => onSelect(item.conversationId)}>
          <time dateTime={item.lastActivityAt}>{recordTime(item.lastActivityAt)}</time>
          <span>{item.turnCount} 轮{selected === item.conversationId ? " · 当前" : ""}</span>
        </button>
      ))}
      {before && <button type="button" className={styles.textAction} onClick={() => void more()} disabled={loading}>更早的对话</button>}
    </section>
  );
}
