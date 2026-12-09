import { createPortal } from "react-dom";
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  cancelConversationRun, checkBackend, createConversation, getConversationRun, listConversationRuns, sendConversationMessage,
  type ConversationRun, type MessageInput, type RunCard,
} from "../api/conversations";
import { ApiError, listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { AgentMarkdown } from "../components/AgentMarkdown";
import { ConversationHistory } from "../components/ConversationHistory";
import { RequestRecord, recordTime, statusLabel } from "../components/RequestRecord";
import { RoomCards } from "../components/RoomCards";
import styles from "../components/Workspace.module.css";

// Quick entries are sent straight to the Agent on click.
const prompts = [
  { label: "C02-6A 收入预检", text: "帮我给 C02-6A 发起收入预检。" },
  { label: "看看可租房源", text: "帮我看看 ZRent Harbor 有哪些可租房源。" },
  { label: "查看申请进度", text: "帮我查询最近一笔租务申请的办理进度。" },
];

const startSteps = [
  { title: "问房源", body: "告诉 Agent 预算、户型或楼栋，找到想租的房间。" },
  { title: "收入预检", body: "钱包里用零知识证明说明收入达标，不交出收入金额。" },
  { title: "付款搬入", body: "测试网付首月租金，物业确认搬入后签发居住凭证。" },
];

const MAX_MESSAGE = 2000;
const WARN_AT = 1800;

const waitReasons: Record<string, string> = {
  waiting_user: "等待你确认", waiting_wallet: "等待钱包", waiting_property: "等待物业",
};

const storageKey = "zrent:workspace:" + S2_USER_ID;

type SavedSession = { conversationId: string };
type Turn = { key: string; text?: string; run?: ConversationRun; error?: string };
type Busy = { key: string; input?: MessageInput; runId?: string };
type Backend = "checking" | "ready" | "unconfigured" | "offline";

function restoreSession(): SavedSession | null {
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) ?? "null");
    if (typeof saved?.conversationId === "string") return { conversationId: saved.conversationId };
  } catch {
    // Storage is optional. The current conversation still works in memory.
  }
  return null;
}

function persistSession(session: SavedSession | null) {
  try {
    if (session) sessionStorage.setItem(storageKey, JSON.stringify(session));
    else sessionStorage.removeItem(storageKey);
  } catch {
    // The backend is the source of truth for conversation runs.
  }
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : "无法连接服务，请重试。";
}

function runText(run: ConversationRun): string {
  if (run.status === "failed") {
    if (run.errorCode === "runtime_timeout") return "Agent 响应超时。你可以重新发送这条消息。";
    return "Agent 暂时无法完成本轮请求。请检查运行时连接后重试。";
  }
  if (run.status === "cancelled") return "已停止本轮对话。";
  if (run.errorCode === "operation_outcome_unknown") return "办理结果暂未确定，请稍后查询原申请。";
  return run.result?.text || (run.status === "waiting" ? waitReasons[run.waitReason] ?? "等待业务处理。" : "本轮已结束。");
}

export function AgentPage({ active, detail, requestRevision, historyHost, onOpenChat }: {
  active: boolean;
  detail?: ReactNode;
  requestRevision: number;
  historyHost: HTMLElement | null;
  onOpenChat: () => void;
}) {
  const detailOpen = !!detail;
  const [initialSession] = useState(restoreSession);
  const session = useRef<SavedSession | null>(initialSession);
  const [startStepsOpen, setStartStepsOpen] = useState(false);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [recent, setRecent] = useState<RequestSummary[]>([]);
  const [recentError, setRecentError] = useState(false);
  const [loadingRecent, setLoadingRecent] = useState(true);
  const refreshGeneration = useRef(0);
  const [backend, setBackend] = useState<Backend>("checking");
  const [selectedHistory, setSelectedHistory] = useState(session.current?.conversationId);
  const [historyRevision, setHistoryRevision] = useState(0);
  const [historyReload, setHistoryReload] = useState(0);
  const [loadingHistory, setLoadingHistory] = useState(Boolean(selectedHistory));
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderBefore, setOlderBefore] = useState<string | null>(null);
  const userMessages = useRef(new Map<string, string>());
  const olderScrollHeight = useRef<number | null>(null);
  const olderRequest = useRef<AbortController | null>(null);
  const [historyError, setHistoryError] = useState<string>();
  const [busy, setBusy] = useState<Busy>();
  const [retry, setRetry] = useState<Busy>();
  const [cancelError, setCancelError] = useState<string>();
  const [stopping, setStopping] = useState(false);
  const [draft, setDraft] = useState("");
  const execution = useRef<AbortController | null>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const log = useRef<HTMLDivElement>(null);
  const followLatest = useRef(true);

  function refreshWorkspace(signal?: AbortSignal) {
    const generation = ++refreshGeneration.current;
    const isCurrent = () => !signal?.aborted && generation === refreshGeneration.current;
    setLoadingRecent(true);
    void checkBackend(signal).then((health) => {
      if (isCurrent()) setBackend(health.agentConfigured === false ? "unconfigured" : "ready");
    }).catch(() => {
      if (isCurrent()) setBackend("offline");
    });
    void listRequests(["income_precheck", "parking_general", "resident_review"], 5, S2_USER_ID, signal)
      .then((result) => {
        if (!isCurrent()) return;
        setRecent(result.items);
        setRecentError(false);
      }).catch(() => {
        if (isCurrent()) setRecentError(true);
      }).finally(() => {
        if (isCurrent()) setLoadingRecent(false);
      });
  }

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const refresh = () => refreshWorkspace(controller.signal);
    refresh();
    window.addEventListener("focus", refresh);
    return () => {
      controller.abort();
      window.removeEventListener("focus", refresh);
    };
  }, [active, detailOpen, requestRevision]);

  useEffect(() => {
    if (!selectedHistory) return;
    const controller = new AbortController();
    setLoadingHistory(true);
    setHistoryError(undefined);
    void listConversationRuns(selectedHistory, undefined, controller.signal).then((page) => {
      if (controller.signal.aborted) return;
      setTurns(page.items.slice().reverse().map(toHistoricalTurn));
      setOlderBefore(page.nextBefore);
      followLatest.current = true;
      const pending = page.items.find((run) => run.status === "running");
      setRetry(pending ? { key: pending.runId, runId: pending.runId } : undefined);
    }).catch((error: unknown) => {
      if (controller.signal.aborted) return;
      setHistoryError(error instanceof ApiError && error.status === 404 ?
        "原会话已经不可访问。可以开始新对话。" : "暂时无法读取这段对话。");
    }).finally(() => {
      if (!controller.signal.aborted) setLoadingHistory(false);
    });
    return () => controller.abort();
  }, [selectedHistory, historyReload]);

  useEffect(() => () => {
    execution.current?.abort();
    olderRequest.current?.abort();
  }, []);

  useLayoutEffect(() => {
    if (!active || !log.current?.clientHeight) return;
    if (olderScrollHeight.current !== null) {
      log.current.scrollTop += log.current.scrollHeight - olderScrollHeight.current;
      olderScrollHeight.current = null;
    } else if (followLatest.current) {
      log.current.scrollTop = log.current.scrollHeight;
    }
  }, [turns, active, detail]);

  function toHistoricalTurn(run: ConversationRun): Turn {
    return { key: run.runId, text: userMessages.current.get(run.runId), run };
  }

  async function loadOlder() {
    const id = session.current?.conversationId;
    if (!id || !olderBefore || olderRequest.current) return;
    const controller = new AbortController();
    olderRequest.current = controller;
    setLoadingOlder(true);
    setHistoryError(undefined);
    try {
      const page = await listConversationRuns(id, olderBefore, controller.signal);
      if (controller.signal.aborted) return;
      followLatest.current = false;
      olderScrollHeight.current = log.current?.scrollHeight ?? null;
      setTurns((current) => [...page.items.slice().reverse().map(toHistoricalTurn), ...current]);
      setOlderBefore(page.nextBefore);
    } catch {
      if (!controller.signal.aborted) setHistoryError("暂时无法读取更早的消息。");
    } finally {
      if (olderRequest.current === controller) {
        olderRequest.current = null;
        setLoadingOlder(false);
      }
    }
  }

  function settle(key: string, run: ConversationRun) {
    setTurns((items) => items.map((item) => {
      if (item.key !== key) return item;
      if (item.text) userMessages.current.set(run.runId, item.text);
      return { ...item, run, error: undefined };
    }));
    setRetry(undefined);
    setHistoryRevision((revision) => revision + 1);
    refreshWorkspace();
  }

  async function execute(item: Busy, reconnect = false) {
    if (execution.current) return;
    const controller = new AbortController();
    execution.current = controller;
    const timeout = window.setTimeout(() => controller.abort(), 120_000);
    let runId = item.runId;
    setBusy(item);
    setRetry(undefined);
    setCancelError(undefined);
    setTurns((items) => items.map((turn) => turn.key === item.key ? { ...turn, error: undefined } : turn));

    try {
      if (!reconnect) {
        const health = await checkBackend(controller.signal);
        if (health.agentConfigured === false) {
          setBackend("unconfigured");
          throw new Error("业务 API 已连接，但 Agent 运行时尚未配置。");
        }
      }
      if (!session.current) {
        const created = await createConversation(controller.signal);
        session.current = { conversationId: created.conversationId };
        persistSession(session.current);
      }
      const conversationId = session.current.conversationId;
      const markStarted = (id: string) => {
        runId = id;
        if (item.input) userMessages.current.set(id, item.input.text);
        setHistoryRevision((revision) => revision + 1);
        setBusy({ ...item, runId: id });
      };
      const readRun = () => getConversationRun(conversationId, runId!, controller.signal);
      let run: ConversationRun;
      if (reconnect && runId) {
        run = await readRun();
        if (run.status === "running" && item.input) {
          run = await sendConversationMessage(conversationId, item.input, markStarted, controller.signal);
        }
      } else if (item.input) {
        run = await sendConversationMessage(conversationId, item.input, markStarted, controller.signal);
      } else {
        throw new Error("没有可恢复的对话轮次。");
      }
      if (run.status === "running") {
        markStarted(run.runId);
        while (run.status === "running" && !controller.signal.aborted) {
          await new Promise<void>((resolve) => window.setTimeout(resolve, 1100));
          if (!controller.signal.aborted) run = await readRun();
        }
      }
      if (controller.signal.aborted) throw new Error("等待 Agent 超时，可以重新连接同一轮。");
      settle(item.key, run);
      // A finished run proves the service is reachable; clears a stale "offline" left by an earlier
      // failure (the reconnect path skips the health check).
      setBackend("ready");
    } catch (error) {
      if (execution.current !== controller) return;
      setTurns((items) => items.map((turn) => turn.key === item.key
        ? { ...turn, error: controller.signal.aborted ? "等待 Agent 超时，可以重新连接同一轮。" : errorMessage(error) }
        : turn));
      setRetry({ ...item, runId });
      if (error instanceof TypeError) setBackend("offline");
    } finally {
      window.clearTimeout(timeout);
      if (execution.current === controller) {
        execution.current = null;
        setBusy(undefined);
      }
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    if (draft.length > MAX_MESSAGE || backend === "offline") return;
    send(draft, true);
  }

  function send(raw: string, fromComposer = false) {
    const text = raw.trim();
    if (!text || execution.current || retry || loadingHistory) return;
    const key = crypto.randomUUID();
    followLatest.current = true;
    if (fromComposer) setDraft("");
    setTurns((items) => [...items, { key, text }]);
    void execute({ key, input: { clientMessageId: key, text } });
  }

  async function stop() {
    const conversationId = session.current?.conversationId;
    if (!conversationId || !busy?.runId || stopping) return;
    setStopping(true);
    setCancelError(undefined);
    const activeExecution = execution.current;
    try {
      const run = await cancelConversationRun(conversationId, busy.runId);
      if (execution.current === activeExecution) {
        execution.current = null;
        activeExecution?.abort();
        setBusy(undefined);
        settle(busy.key, run);
      }
    } catch (error) {
      setCancelError(errorMessage(error));
    } finally {
      setStopping(false);
    }
  }

  function selectConversation(id?: string) {
    if (busy || loadingHistory) return;
    olderRequest.current?.abort();
    olderRequest.current = null;
    session.current = id ? { conversationId: id } : null;
    persistSession(session.current);
    setSelectedHistory(id);
    setTurns([]);
    setRetry(undefined);
    setHistoryError(undefined);
    setCancelError(undefined);
    setDraft("");
    setOlderBefore(null);
    setLoadingOlder(false);
    olderScrollHeight.current = null;
    followLatest.current = true;
    onOpenChat();
    if (active && !detailOpen) composer.current?.focus();
  }

  const connection = { checking: "正在连接服务…", ready: "连接正常", unconfigured: "Agent 未配置", offline: "连接已断开" }[backend];
  // Normal states show only the dot; the explanation appears on hover/focus.
  const quietConnection = backend === "ready" || backend === "checking";
  const offline = backend === "offline";
  function retryConnection() {
    setBackend("checking");
    refreshWorkspace();
  }

  return (
    <div className={styles.workspace} hidden={!active} data-detail={detailOpen}>
      <header className={styles.workspaceHeader}>
        <h1 data-workspace-heading tabIndex={-1}>租务助理</h1>
      </header>
      {historyHost && createPortal(
        <>
          <button type="button" className={styles.newConversation} onClick={() => selectConversation()}
            disabled={!!busy || loadingHistory}>
            <span aria-hidden="true">＋</span> 新对话
          </button>
          <ConversationHistory selected={selectedHistory} revision={historyRevision}
            disabled={!!busy || loadingHistory} onSelect={selectConversation} />
        </>, historyHost)}
      <div className={styles.columns}>
        <section className={styles.chat} aria-label="Agent 对话">
          <div
            className={styles.log} ref={log} role="log" aria-label="对话记录" aria-live="polite"
            onScroll={(event) => {
              const { scrollTop, scrollHeight, clientHeight } = event.currentTarget;
              if (clientHeight) followLatest.current = scrollHeight - scrollTop - clientHeight < 72;
            }}
          >
            {loadingHistory && <p className={styles.feedback}>正在恢复对话…</p>}
            {historyError && <p className={styles.feedback} role="alert">{historyError}{" "}
              {!olderBefore && selectedHistory && !turns.length &&
                <button type="button" className={styles.textAction} onClick={() => setHistoryReload((count) => count + 1)}>重试</button>}
            </p>}
            {olderBefore && <button type="button" className={styles.textAction} disabled={loadingOlder} onClick={() => void loadOlder()}>
              {loadingOlder ? "正在读取…" : "更早的消息"}
            </button>}
            {!turns.length && !loadingHistory && (
              <div className={styles.welcome}>
                <img src="/zrent-logo.webp" alt="ZRent" style={{ width: "min(120px, 32vw)", height: "auto", display: "block", marginBottom: 12 }} />
                <h2>你好，我是 ZRent 租务助理</h2>
                <p className={styles.welcomeIntro}>
                  ZRent 帮你在 ZRent Harbor 办完租房全流程：租房收入预检、首月付款、搬入、居住凭证、居民停车、匿名评价和设施预订。
                  收入和居住信息通过零知识证明核验，不会交出原始资料。
                </p>
                {/* Phones (≤760px) fold the three steps into one line so prompts and the composer stay on screen. */}
                <button type="button" className={styles.startStepsToggle} aria-expanded={startStepsOpen}
                  aria-controls="start-steps" onClick={() => setStartStepsOpen((open) => !open)}>
                  三步办完租房 <span aria-hidden="true">›</span>
                </button>
                <ol id="start-steps" className={styles.startSteps} aria-label="入门三步" data-open={startStepsOpen}>
                  {startSteps.map((step, index) => (
                    <li key={step.title}>
                      <b aria-hidden="true">{index + 1}</b>
                      <span><strong>{step.title}</strong>{step.body}</span>
                    </li>
                  ))}
                </ol>
                <h3 className={styles.promptsTitle}>需要办理什么？点一下直接发送</h3>
                <div className={styles.prompts}>
                  {prompts.map((prompt) => (
                    <button type="button" key={prompt.label} disabled={!!busy || !!retry || loadingHistory || offline}
                      onClick={() => send(prompt.text)}>{prompt.label}</button>
                  ))}
                </div>
              </div>
            )}
            {turns.map((turn) => (
              <div key={turn.key} className={styles.turn}>
                {turn.text && <div className={styles.userMessage}>{turn.text}</div>}
                {turn.run && turn.run.status !== "running" && (
                  <div className={styles.agentMessage}>
                    <div className={styles.turnMeta}>
                      <span className={styles.speaker}>ZRent Agent</span>
                      <time dateTime={turn.run.createdAt}>{recordTime(turn.run.createdAt)}</time>
                    </div>
                    <AgentMarkdown text={runText(turn.run)} />
                    {turn.run.result?.text && !turn.run.result.cards.some((card) => card.action === "income_precheck") &&
                      <RoomCards text={turn.run.result.text} disabled={!!busy} />}
                    {turn.run.result?.cards.map((card) => {
                      const current = recent.find((item) => item.requestId === card.requestId);
                      const status = loadingRecent && !current ? "正在读取申请状态…" :
                        !current || recentError ? "上次记录 · " + statusLabel(current ?? card) : undefined;
                      return <RequestRecord key={card.requestId} item={current ?? card} status={status} thread />;
                    })}
                  </div>
                )}
                {turn.error && <p className={styles.feedback} role="alert">{turn.error}</p>}
                {busy?.key === turn.key && (
                  <p className={styles.agentWaiting} role="status">
                    <span className={styles.workingDots} aria-hidden="true"><i /><i /><i /></span>
                    正在等待 Agent 回复…
                  </p>
                )}
              </div>
            ))}
          </div>
          <form className={styles.composer} onSubmit={submit}>
            {cancelError && <p className={styles.feedback} role="alert">{cancelError}</p>}
            {retry && (
              <div className={styles.recovery}>
                <span>上一轮尚未确认结果。</span>
                <button type="button" className={styles.secondary} onClick={() => void execute(retry, !!retry.runId)}>重连上一轮</button>
              </div>
            )}
            {offline && (
              <div role="alert">
                <button type="button" className={styles.offlineBanner} onClick={retryConnection}>
                  连接已断开，点此重试
                </button>
              </div>
            )}
            <div className={styles.inputRow}>
              <textarea
                ref={composer} rows={1} value={draft} aria-label="发给 Agent 的消息"
                aria-describedby={draft.length >= WARN_AT ? "composer-count" : undefined}
                placeholder="例如：帮我给 C02-6A 发起收入预检"
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
                    event.preventDefault();
                    event.currentTarget.form?.requestSubmit();
                  }
                }}
              />
              <div className={styles.composerActions}>
              <span className={styles.composerShortcut}>Enter 发送 · Shift + Enter 换行</span>
              {busy ? (
                <button className={styles.secondary} type="button" disabled={!busy.runId || stopping} onClick={() => void stop()}>
                  {stopping ? "正在停止…" : "停止"}
                </button>
              ) : (
                <button className={styles.primary} type="submit"
                  disabled={!draft.trim() || draft.length > MAX_MESSAGE || !!retry || loadingHistory || offline}><span>发送 ↑</span></button>
              )}
              </div>
            </div>
            {draft.length >= WARN_AT && (
              <p id="composer-count" className={styles.charCount} data-over={draft.length > MAX_MESSAGE} aria-live="polite">
                {draft.length > MAX_MESSAGE
                  ? `已超出 ${draft.length - MAX_MESSAGE} 字（上限 ${MAX_MESSAGE} 字），请删减后再发送。`
                  : `还可输入 ${MAX_MESSAGE - draft.length} 字（上限 ${MAX_MESSAGE} 字）。`}
              </p>
            )}
            <div className={styles.composerMeta}>
              <p className={styles.inputNote}>请勿在对话中填写收入金额或证件信息。</p>
              <button
                type="button" className={styles.connection} data-state={backend} data-quiet={quietConnection}
                data-tip={`${connection}（点击重新检查）`} aria-label={`${connection}，点击重新检查连接`}
                onClick={retryConnection}
              >{quietConnection ? null : connection}</button>
            </div>
          </form>
        </section>

        {detail && <aside className={styles.context} aria-label="办理详情">{detail}</aside>}
      </div>
    </div>
  );
}
