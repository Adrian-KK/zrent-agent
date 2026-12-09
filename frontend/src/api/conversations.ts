import { API_BASE, ApiError, S2_USER_ID, apiCall } from "./requests";

export type RunStatus = "running" | "waiting" | "completed" | "failed" | "cancelled";

export interface RunCard {
  requestId: string;
  action: string;
  proofStatus: string;
  businessStatus: string;
  nextAction: string;
  verificationUrl?: string;
}

export interface ConversationRun {
  conversationId: string;
  runId: string;
  replyLocale?: "en" | "zh" | null;
  status: RunStatus;
  createdAt: string;
  waitReason: string;
  errorCode?: string | null;
  result: { text: string; cards: RunCard[]; nextAction?: string } | null;
}

export interface MessageInput {
  locale?: "en" | "zh";
  clientMessageId: string;
  text: string;
}

function runsPath(conversationId: string): string {
  return "/api/conversations/" + encodeURIComponent(conversationId) + "/runs";
}

function runPath(conversationId: string, runId: string): string {
  return runsPath(conversationId) + "/" + encodeURIComponent(runId);
}

export function checkBackend(signal?: AbortSignal): Promise<{ ok: boolean; agentConfigured?: boolean }> {
  return apiCall("/health", { signal }, S2_USER_ID);
}

const jsonHeaders = { "Content-Type": "application/json" };

export function createConversation(signal: AbortSignal): Promise<{ conversationId: string }> {
  return apiCall("/api/conversations", { method: "POST", headers: jsonHeaders, body: "{}", signal }, S2_USER_ID);
}

export interface ConversationSummary {
  conversationId: string;
  createdAt: string;
  lastActivityAt: string;
  turnCount: number;
}

interface HistoryPage<T> {
  items: T[];
  nextBefore: string | null;
}

function historyQuery(before?: string): string {
  return before ? "?before=" + encodeURIComponent(before) : "";
}

export function listConversations(before?: string, signal?: AbortSignal): Promise<HistoryPage<ConversationSummary>> {
  return apiCall("/api/conversations" + historyQuery(before), { signal }, S2_USER_ID);
}

export function listConversationRuns(
  conversationId: string,
  before?: string,
  signal?: AbortSignal,
): Promise<HistoryPage<ConversationRun>> {
  return apiCall(runsPath(conversationId) + historyQuery(before), { signal }, S2_USER_ID);
}

export function getConversationRun(conversationId: string, runId: string, signal?: AbortSignal): Promise<ConversationRun> {
  return apiCall(runPath(conversationId, runId), { signal }, S2_USER_ID);
}

export function cancelConversationRun(conversationId: string, runId: string): Promise<ConversationRun> {
  return apiCall(runPath(conversationId, runId) + "/cancel", { method: "POST" }, S2_USER_ID);
}

function decodeEvent(frame: string): { name: string; data: string } {
  const lines = frame.split(/\r?\n/);
  const name = lines.find((line) => line.startsWith("event:"))?.slice(6).trim() ?? "";
  const data = lines.filter((line) => line.startsWith("data:"))
    .map((line) => line.slice(5).replace(/^ /, "")).join("\n");
  return { name, data };
}

export async function sendConversationMessage(
  conversationId: string,
  input: MessageInput,
  onRunStarted: (runId: string) => void,
  signal: AbortSignal,
): Promise<ConversationRun> {
  const response = await fetch(API_BASE + runsPath(conversationId), {
    method: "POST",
    headers: { ...jsonHeaders, "X-ZRent-User-Id": S2_USER_ID, Accept: "text/event-stream" },
    body: JSON.stringify({ ...input, stream: true }),
    signal,
  });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, body?.error?.code ?? "run_request_failed",
      body?.error?.message ?? "暂时无法发送消息，请重试。");
  }

  // Replaying an active clientMessageId returns JSON 202 instead of a fresh stream.
  if (!response.headers.get("Content-Type")?.includes("text/event-stream") || !response.body) {
    return await response.json() as ConversationRun;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    for (;;) {
      const chunk = await reader.read();
      buffer += decoder.decode(chunk.value, { stream: !chunk.done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() ?? "";
      for (const frame of frames) {
        const event = decodeEvent(frame);
        if (event.name === "run.started") onRunStarted(JSON.parse(event.data).runId);
        if (event.name === "run.completed" || event.name === "run.failed" || event.name === "run.cancelled") {
          return JSON.parse(event.data) as ConversationRun;
        }
      }
      if (chunk.done) break;
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
  throw new Error("对话连接已中断。可以重新连接同一轮。");
}
