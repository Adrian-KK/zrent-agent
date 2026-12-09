import { useEffect, useRef, useState } from "react";
import { apiCall, S2_USER_ID } from "../api/requests";
import { listConversations, type ConversationSummary } from "../api/conversations";
import { useLocale } from "../i18n";
import { recordTime } from "./RequestRecord";
import styles from "./Workspace.module.css";

export function ConversationHistory({ selected, revision, disabled, onSelect, onRemove }: {
  selected?: string;
  revision: number;
  disabled: boolean;
  onRemove: (id?: string) => void;
  onSelect: (id: string) => void;
}) {
  const { t } = useLocale();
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

  const [removing, setRemoving] = useState(false);
  const [removeError, setRemoveError] = useState(false);
  async function remove(id?: string) {
    const prompt = id ? t("Remove this chat from history?", "从历史中移除此对话？") : t("Clear all your chat history?", "清空你的所有对话历史？");
    if (disabled || removing || !window.confirm(prompt)) return;
    setRemoving(true); setRemoveError(false);
    try {
      await apiCall("/api/conversations" + (id ? "/" + encodeURIComponent(id) : ""), {method:"DELETE"}, S2_USER_ID);
      onRemove(id); setReload(n => n+1);
    } catch {setRemoveError(true);} finally {setRemoving(false);}
  }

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
      <header className={styles.asideHeader}><h2 id="conversation-history-title">{t("Chat history", "对话历史")}</h2></header>
      {!!items.length && <button type="button" className={styles.textAction} disabled={disabled || removing} onClick={()=>void remove()}>{t("Clear chat history", "清空对话历史")}</button>}
      {removeError && <p role="alert">{t("Could not remove the chat. Finish any active turn and retry.", "未能移除对话，请在当前回复结束后重试。")}</p>}
      {error && <p role="alert" className={styles.feedback}>{t("Couldn’t load chats.", "暂时无法读取对话。")}{" "}
        <button type="button" className={styles.textAction} onClick={() => setReload((count) => count + 1)}>{t("Retry", "重试")}</button>
      </p>}
      {!items.length && !error && <p role="status" className={styles.feedback}>
        {loading ? t("Loading history…", "正在读取历史…") : t("No conversations yet", "暂无历史对话")}
      </p>}
      {items.map((item) => (
        <div key={item.conversationId}><button type="button" className={styles.historyRow}
          aria-current={selected === item.conversationId ? "true" : undefined}
          disabled={disabled || selected === item.conversationId} onClick={() => onSelect(item.conversationId)}>
          <time dateTime={item.lastActivityAt}>{recordTime(item.lastActivityAt)}</time>
          <span>{t(`${item.turnCount} ${item.turnCount === 1 ? "turn" : "turns"}`, `${item.turnCount} 轮`)}{selected === item.conversationId && t(" · Current", " · 当前")}</span>
        </button><button type="button" className={styles.textAction} disabled={disabled || removing}
          onClick={()=>void remove(item.conversationId)}>{t("Remove chat","移除对话")}</button></div>
      ))}
      {before && <button type="button" className={styles.textAction} onClick={() => void more()} disabled={loading}>{t("Earlier conversations", "更早的对话")}</button>}
    </section>
  );
}
