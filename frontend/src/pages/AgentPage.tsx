import { text as welcomeText } from "../i18n";
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  cancelConversationRun, checkBackend, createConversation, getConversationRun, listConversationRuns, sendConversationMessage,
  type ConversationRun, type MessageInput, type RunCard,
} from "../api/conversations";
import { ApiError, listRequests, S2_USER_ID, type RequestSummary } from "../api/requests";
import { getLocale, text, useLocale } from "../i18n";
import { AgentMarkdown } from "../components/AgentMarkdown";
import { ConversationHistory } from "../components/ConversationHistory";
import { RequestRecord, recordTime, statusLabel } from "../components/RequestRecord";
import { RoomCards } from "../components/RoomCards";
import styles from "../components/Workspace.module.css";

// Quick entries are sent straight to the Agent on click.
const welcomePrompts = () => [
  { label: welcomeText("Pre-check C02-6A", "C02-6A 收入预检"), text: welcomeText("Start an income pre-check for C02-6A.", "帮我给 C02-6A 发起收入预检。") },
  { label: welcomeText("Browse available homes", "看看可租房源"), text: welcomeText("Which homes are available at ZRent Harbor?", "帮我看看 ZRent Harbor 有哪些可租房源。") },
  { label: welcomeText("Track a request", "查看申请进度"), text: welcomeText("Check the status of my latest rental request.", "帮我查询最近一笔租务申请的办理进度。") },
];

const welcomeSteps = () => [
  { title: welcomeText("Find a home", "问房源"), body: welcomeText("Search by budget, layout or building.", "按预算、户型或楼栋找到想租的房间。") },
  { title: welcomeText("Check eligibility", "收入预检"), body: welcomeText("Prove you meet the income threshold using your wallet.", "用钱包证明收入达标，无需透露具体金额。") },
  { title: welcomeText("Pay and move in", "付款搬入"), body: welcomeText("Pay the first rent on testnet. Confirm your move-in and request a credential.", "在测试网付首月租金，确认搬入后申请居住凭证。") },
];

const MAX_MESSAGE = 2000;
const WARN_AT = 1800;

const messages = {
  offline: ["Couldn’t connect. Check your connection and try again.", "无法连接服务，请检查网络后重试。"],
  unconfigured: ["Chat is unavailable because the site’s Agent runtime is not configured. Your message was not sent.", "本站尚未配置 Agent 运行时，消息未发送。"],
  runtime: ["The Agent is temporarily unavailable. Try again shortly.", "Agent 暂时不可用，请稍后重试。"],
  timeout: ["The reply is taking longer than expected. Reconnect to check this turn.", "等待回复超时，可以重连查看这一轮。"],
  noRun: ["There is no turn to reconnect to.", "没有可恢复的对话轮次。"],
  gone: ["This conversation is no longer available. Start a new chat.", "原会话已经不可访问。可以开始新对话。"],
  history: ["Couldn’t load this conversation.", "暂时无法读取这段对话。"],
  older: ["Couldn’t load earlier messages.", "暂时无法读取更早的消息。"],
  rejected: ["The message could not be accepted. Review it and try again.", "服务未接受这条消息，请检查后重试。"],
  runLost: ["The connection closed before the result arrived. Reconnect to check this turn.", "收到结果前连接已中断，可以重连查看这一轮。"],
} as const;
type Notice = keyof typeof messages;
function notice(code: Notice) {
  const [en, zh] = messages[code];
  return text(en, zh);
}

const storageKey = "zrent:workspace:" + S2_USER_ID;

// Keep the renter's words in this tab. Server-side history deliberately stores only a hash.
const messagePrefix = storageKey + ":message:";
function savedMessage(conversation: string, run: string): string | undefined {
  try { return sessionStorage.getItem(messagePrefix + conversation + ":" + run) ?? undefined; }
  catch { return undefined; }
}
function saveMessage(conversation: string, run: string, text: string) {
  try { sessionStorage.setItem(messagePrefix + conversation + ":" + run, text); } catch { /* Memory still holds this turn. */ }
}
function clearSavedMessages(conversation?: string) {
  const prefix = conversation ? messagePrefix + conversation + ":" : messagePrefix;
  try {
    for (let i = sessionStorage.length - 1; i >= 0; i--) {
      const k = sessionStorage.key(i);
      if (k?.startsWith(prefix)) sessionStorage.removeItem(k);
    }
  } catch { /* Storage is optional. */ }
}

type SavedSession = { conversationId: string };
type Turn = { key: string; text?: string; run?: ConversationRun; error?: Notice };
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

function errorCode(error: unknown, fallback: Notice = "offline"): Notice {
  if (error instanceof ApiError) {
    if (error.code === "runtime_timeout") return "timeout";
    if (error.code === "missing_run") return "noRun";
    if (error.code === "runtime_unavailable") return "runtime";
    if (error.code === "runtime_not_configured") return "unconfigured";
    if (error.status === 404) return "gone";
    if (error.status >= 400 && error.status < 500) return "rejected";
  }
  return fallback;
}

function runText(run: ConversationRun, original?: string): string {
  if (run.status === "failed") {
    if (run.errorCode === "runtime_timeout") return text("The Agent timed out. Send your message again.", "Agent 响应超时。你可以重新发送这条消息。");
    if (run.errorCode === "runtime_unavailable") return notice("runtime");
    if (run.errorCode === "runtime_reply_failed") return text("The model returned no usable reply. Please retry.", "模型未返回有效回复，请重试。");
    if (run.errorCode === "runtime_rate_limited") return text("The Agent is receiving too many requests. Try again shortly.", "Agent 请求过于频繁，请稍后重试。");
    if (run.errorCode === "runtime_auth_failed") return text("The Agent service could not authenticate. The operator needs to check its configuration.", "Agent 服务认证失败，需要管理员检查配置。");
    if (run.errorCode?.startsWith("badge_")) return text("The Agent authorization check failed.", "Agent 授权校验失败。");
    return text("The Agent couldn’t finish this reply. Please try again.", "Agent 暂时无法完成本轮请求，请重试。");
  }
  if (run.status === "cancelled") return text("This turn was stopped.", "已停止本轮对话。");
  if (run.errorCode === "operation_outcome_unknown") return text("The outcome is pending. Check the original request again shortly.", "办理结果暂未确定，请稍后查询原申请。");
  const reply = run.result?.text;
  if (reply && run.replyLocale) return reply;
  // Older runs stored only the reply. Recover the language from the visible turn when available.
  const oldPromptIsEnglish = original ? !/[\u3400-\u9fff]/u.test(original) && /[a-z]{2}/i.test(original) : getLocale() === "en";
  const oldDraft = /^请在确认卡上核对房源 ([A-Z]\d{2}(?:-\d+[A-Z])?)，确认后在钱包中完成出证。$/u.exec(reply || "");
  if (oldDraft && oldPromptIsEnglish && run.result?.cards.some(card => card.action === "income_precheck")) {
    return `Review room ${oldDraft[1]} on the confirmation card, then prove eligibility with your wallet.`;
  }
  if (run.result?.cards.some(card => card.action === "facility_booking") && reply === "请打开确认卡核对设施和预约时段。") return oldPromptIsEnglish ? "Open the confirmation card to check the facility and time slot." : reply;
  if (run.result?.cards.some(card => (card.action === "income_precheck" || card.action === "facility_booking")) && reply === "请在确认卡核对房源和用途，确认后在钱包中完成出证。") return oldPromptIsEnglish ? "Review the room and purpose on the confirmation card, then submit proof with your wallet." : reply;
  if (reply) return reply;
  if (run.status === "waiting") {
    if (run.waitReason === "waiting_user") return text("Waiting for your confirmation.", "等待你确认。");
    if (run.waitReason === "waiting_wallet") return text("Waiting for your wallet.", "等待钱包。");
    if (run.waitReason === "waiting_property") return text("Waiting for the property team.", "等待物业。");
    return text("Waiting for processing.", "等待业务处理。");
  }
  return text("This turn has ended.", "本轮已结束。");
}

export function AgentPage({ active, detail, requestRevision, historyControl, historyOpen, onOpenChat }: {
  active: boolean;
  detail?: ReactNode;
  requestRevision: number;
  historyControl: ReactNode;
  historyOpen: boolean;
  onOpenChat: () => void;
}) {
  const { t } = useLocale();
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
  const [historyError, setHistoryError] = useState<Notice>();
  const [sendError, setSendError] = useState<Notice>();
  const [busy, setBusy] = useState<Busy>();
  const [retry, setRetry] = useState<Busy>();
  const [cancelError, setCancelError] = useState<Notice>();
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
    void listRequests(["income_precheck", "parking_general", "resident_review", "facility_booking"], 5, S2_USER_ID, signal)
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
      setHistoryError(error instanceof ApiError && error.status === 404 ? "gone" : "history");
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
    return { key: run.runId, text: userMessages.current.get(run.runId) ?? savedMessage(run.conversationId, run.runId), run };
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
      if (!controller.signal.aborted) setHistoryError("older");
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
    const retrying = retry?.key === item.key;
    let mayHaveSent = Boolean(runId || retrying);
    setBusy(item);
    setSendError(undefined);
    setRetry(undefined);
    setCancelError(undefined);
    setTurns((items) => items.map((turn) => turn.key === item.key ? { ...turn, error: undefined } : turn));

    try {
      if (!reconnect) {
        const health = await checkBackend(controller.signal);
        if (health.agentConfigured === false) {
          setBackend("unconfigured");
          throw new ApiError(503, "runtime_not_configured", "Agent unavailable");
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
        if (item.input) {
          userMessages.current.set(id, item.input.text);
          saveMessage(conversationId, id, item.input.text);
        }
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
        mayHaveSent = true;
        run = await sendConversationMessage(conversationId, item.input, markStarted, controller.signal);
      } else {
        throw new ApiError(404, "missing_run", "No turn to reconnect to");
      }
      if (run.status === "running") {
        markStarted(run.runId);
        while (run.status === "running" && !controller.signal.aborted) {
          await new Promise<void>((resolve) => window.setTimeout(resolve, 1100));
          if (!controller.signal.aborted) run = await readRun();
        }
      }
      if (controller.signal.aborted) throw new Error("runtime_timeout");
      if (item.input) saveMessage(conversationId, run.runId, item.input.text);
      settle(item.key, run);
      // A finished run proves the service is reachable; clears a stale "offline" left by an earlier
      // failure (the reconnect path skips the health check).
      setBackend("ready");
    } catch (error) {
      if (execution.current !== controller) return;
      if (!retrying && !runId && error instanceof ApiError && error.status >= 400 && error.status < 500) mayHaveSent = false;
      if (mayHaveSent) {
        setTurns((items) => items.map((turn) => turn.key === item.key
          ? { ...turn, error: controller.signal.aborted ? "timeout" : errorCode(error, "runLost") } : turn));
        setRetry({ ...item, runId });
      } else {
        setTurns((items) => items.filter((turn) => turn.key !== item.key));
        const unsent = item.input?.text;
        if (unsent) setDraft((current) => current || unsent);
        setSendError(controller.signal.aborted ? "offline" : errorCode(error));
      }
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
    void execute({ key, input: { clientMessageId: key, text, locale: getLocale() } });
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
      setCancelError(errorCode(error));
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
    setSendError(undefined);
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

  const connection = {
    checking: t("Checking connection…", "正在连接服务…"),
    ready: t("Business API connected", "业务 API 已连接"),
    unconfigured: t("Agent not configured", "Agent 未配置"),
    offline: t("Disconnected", "连接已断开"),
  }[backend];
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
        <h1 data-workspace-heading tabIndex={-1}>{t("Rental assistant", "租务助理")}</h1>
        {historyControl}
      </header>
      <div className={styles.columns} data-history-open={historyOpen}>
        <aside className={styles.historyPanel} id="workspace-history" aria-label={t("Chat history", "对话历史")} hidden={!historyOpen}>
          {historyOpen && <>
            <button type="button" className={styles.newConversation} onClick={() => selectConversation()}
              disabled={!!busy || loadingHistory}>
              <span aria-hidden="true">＋</span> {t("New chat", "新对话")}
            </button>
            <ConversationHistory selected={selectedHistory} revision={historyRevision}
              disabled={!!busy || loadingHistory} onSelect={selectConversation}
              onRemove={id=>{clearSavedMessages(id); userMessages.current.clear(); if (!id || id===selectedHistory || id===session.current?.conversationId) selectConversation();}} />
          </>}
        </aside>
        <section className={styles.chat} aria-label={t("Chat with the Agent", "Agent 对话")}>
          <div
            className={styles.log} ref={log} role="log" aria-label={t("Conversation", "对话记录")} aria-live="polite"
            onScroll={(event) => {
              const { scrollTop, scrollHeight, clientHeight } = event.currentTarget;
              if (clientHeight) followLatest.current = scrollHeight - scrollTop - clientHeight < 72;
            }}
          >
            {loadingHistory && <p className={styles.feedback}>{t("Restoring chat…", "正在恢复对话…")}</p>}
            {historyError && <p className={styles.feedback} role="alert">{notice(historyError)}{" "}
              {!olderBefore && selectedHistory && !turns.length &&
                <button type="button" className={styles.textAction} onClick={() => setHistoryReload((count) => count + 1)}>{t("Retry", "重试")}</button>}
            </p>}
            {olderBefore && <button type="button" className={styles.textAction} disabled={loadingOlder} onClick={() => void loadOlder()}>
              {loadingOlder ? t("Loading…", "正在读取…") : t("Earlier messages", "更早的消息")}
            </button>}
            {!turns.length && !loadingHistory && (
              <div className={styles.welcomeHome}>
                <h2>{welcomeText("Welcome to", "你好，我是")} <span lang="en">ZRent</span>{welcomeText(" Harbor", " 租务助理")}</h2>
                <p className={styles.welcomeIntro}>
                  {welcomeText("Find a home, check income eligibility privately and pay your first month’s rent. Once you move in, your residence credential gives you access to parking, resident reviews and facility bookings.", "在 ZRent Harbor 找房、预检收入、支付首月租金。入住后，凭居住凭证办理停车、发表评价和预约设施。收入和居住资格通过零知识证明核验。")}
                </p>
                <div className={styles.welcomeArt} aria-hidden="true">
                  <img src="/zrent-logo.webp" alt="" />
                </div>
                <div className={styles.welcomeSteps}>
                  <button type="button" className={styles.startStepsToggle} aria-expanded={startStepsOpen}
                    aria-controls="start-steps" onClick={() => setStartStepsOpen((open) => !open)}>
                    {welcomeText("How renting works", "租房入门三步")} <span aria-hidden="true">›</span>
                  </button>
                  <ol id="start-steps" className={styles.startSteps} aria-label={welcomeText("Getting started", "入门三步")} data-open={startStepsOpen}>
                    {welcomeSteps().map((step, index) => (
                      <li key={index}>
                        <b aria-hidden="true">{index + 1}</b>
                        <span><strong>{step.title}</strong>{step.body}</span>
                      </li>
                    ))}
                  </ol>
                </div>
                <div className={styles.welcomeActions}>
                  <h3 className={styles.promptsTitle}>{welcomeText("What would you like to do?", "需要办理什么？")}</h3>
                  <div className={styles.prompts}>
                    {welcomePrompts().map((prompt) => (
                      <button type="button" key={prompt.label} disabled={!!busy || !!retry || loadingHistory || offline}
                        onClick={() => send(prompt.text)}>{prompt.label}</button>
                    ))}
                  </div>
                </div>
              </div>
            )}
            {turns.map((turn) => (
              <div key={turn.key} className={styles.turn}>
                {turn.text ? <div className={styles.userMessage}>{turn.text}</div> :
                  turn.run && <div className={styles.turnMeta}>{t("Your earlier message is unavailable in this tab.", "这条历史消息的原文未保存在当前标签页。")}</div>}
                {turn.run && turn.run.status !== "running" && (
                  <div className={styles.agentMessage}>
                    <div className={styles.turnMeta}>
                      <span className={styles.speaker}>ZRent Agent</span>
                      <time dateTime={turn.run.createdAt}>{recordTime(turn.run.createdAt)}</time>
                    </div>
                    <AgentMarkdown text={runText(turn.run, turn.text)} />
                    {turn.run.result?.text && !turn.run.result.cards.some((card) => (card.action === "income_precheck" || card.action === "facility_booking")) &&
                      <RoomCards text={turn.run.result.text} disabled={!!busy} />}
                    {turn.run.result?.cards.map((card) => {
                      const current = recent.find((item) => item.requestId === card.requestId);
                      const status = loadingRecent && !current ? t("Loading request status…", "正在读取申请状态…") :
                        !current || recentError ? t("Last recorded · ", "上次记录 · ") + statusLabel(current ?? card) : undefined;
                      return <RequestRecord key={card.requestId} item={current ?? card} status={status} thread />;
                    })}
                  </div>
                )}
                {turn.error && <p className={styles.feedback} role="alert">{notice(turn.error)}</p>}
                {busy?.key === turn.key && (
                  <p className={styles.agentWaiting} role="status">
                    <span className={styles.workingDots} aria-hidden="true"><i /><i /><i /></span>
                    {t("Waiting for the Agent…", "正在等待 Agent 回复…")}
                  </p>
                )}
              </div>
            ))}
          </div>
          <form className={styles.composer} onSubmit={submit}>
            {sendError && <p className={styles.feedback} role="alert">{notice(sendError)}</p>}
            {cancelError && <p className={styles.feedback} role="alert">{notice(cancelError)}</p>}
            {retry && (
              <div className={styles.recovery}>
                <span>{t("The last message has no confirmed result yet.", "上一轮尚未确认结果。")}</span>
                <button type="button" className={styles.secondary} onClick={() => void execute(retry, !!retry.runId)}>{t("Reconnect", "重连上一轮")}</button>
              </div>
            )}
            {offline && (
              <div role="alert">
                <button type="button" className={styles.offlineBanner} onClick={retryConnection}>
                  {t("Connection lost. Try again", "连接已断开，点此重试")}
                </button>
              </div>
            )}
            <div className={styles.inputRow}>
              <textarea
                ref={composer} rows={1} value={draft} aria-label={t("Message the Agent", "发给 Agent 的消息")}
                aria-describedby={draft.length >= WARN_AT ? "composer-count" : undefined}
                placeholder={t("For example, start an income pre-check for C02-6A", "例如：帮我给 C02-6A 发起收入预检")}
                onChange={(event) => setDraft(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.nativeEvent.keyCode !== 229) {
                    event.preventDefault();
                    event.currentTarget.form?.requestSubmit();
                  }
                }}
              />
              <div className={styles.composerActions}>
              <span className={styles.composerShortcut}>{t("Enter to send · Shift + Enter for a new line", "Enter 发送 · Shift + Enter 换行")}</span>
              {busy ? (
                <button className={styles.secondary} type="button" disabled={!busy.runId || stopping} onClick={() => void stop()}>
                  {stopping ? t("Stopping…", "正在停止…") : t("Stop", "停止")}
                </button>
              ) : (
                <button className={styles.primary} type="submit"
                  disabled={!draft.trim() || draft.length > MAX_MESSAGE || !!retry || loadingHistory || offline}><span>{t("Send ↑", "发送 ↑")}</span></button>
              )}
              </div>
            </div>
            {draft.length >= WARN_AT && (
              <p id="composer-count" className={styles.charCount} data-over={draft.length > MAX_MESSAGE} aria-live="polite">
                {draft.length > MAX_MESSAGE
                  ? t(`Remove ${draft.length - MAX_MESSAGE} characters to send (limit ${MAX_MESSAGE}).`, `已超出 ${draft.length - MAX_MESSAGE} 字（上限 ${MAX_MESSAGE} 字），请删减后再发送。`)
                  : t(`${MAX_MESSAGE - draft.length} of ${MAX_MESSAGE} characters remaining.`, `还可输入 ${MAX_MESSAGE - draft.length} 字（上限 ${MAX_MESSAGE} 字）。`)}
              </p>
            )}
            <div className={styles.composerMeta}>
              <p className={styles.inputNote}>{t("Keep income amounts and ID details out of the chat.", "请勿在对话中填写收入金额或证件信息。")}</p>
              <button
                type="button" className={styles.connection} data-state={backend} data-quiet={quietConnection}
                data-tip={t(`${connection} · Check again`, `${connection}（点击重新检查）`)}
                aria-label={t(`${connection}. Check connection again`, `${connection}，点击重新检查连接`)}
                onClick={retryConnection}
              >{quietConnection ? null : connection}</button>
            </div>
          </form>
        </section>

        {detail && <aside className={styles.context} aria-label={t("Request details", "办理详情")}>{detail}</aside>}
      </div>
    </div>
  );
}
