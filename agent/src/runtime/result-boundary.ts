/**
 * C4 Execution Boundary & Guardrails:
 * - `execute.before`: blocks forbidden model fields, blocks dev tools, enforces Run budget
 *   (30s / 4 steps / 6 tool calls), max 1 draft write per turn (`tool_batch_conflict`),
 *   and max 2 recoverable failures per normalized params (`tool_retry_exhausted`).
 * - `execute.after` final boundary: validates output structure & strips any leaked sensitive fields
 *   (raw ZK proof, challenge, wallet secrets, exact monthly income) before returning to model/logs.
 */
import { createHash } from "node:crypto";
import { evaluatePermission, type ZRentAgentConfig } from "./zrent-agent.ts";

export const FORBIDDEN_MODEL_INPUT_KEYS = new Set([
  "userId",
  "agentId",
  "agentProfileId",
  "sessionId",
  "conversationId",
  "issuer",
  "trustedIssuers",
  "network",
  "threshold",
  "minimumMonthlyIncome",
  "challenge",
  "consentConfirmed",
  "proof",
  "presentation",
  "operationId",
  "exactIncome",
  "monthlyIncome",
]);

export const SENSITIVE_OUTPUT_KEYS = new Set([
  "proof",
  "presentation",
  "rawProof",
  "challenge",
  "statement",
  "serviceToken",
  "privateKey",
  "walletAddress",
  "exactIncome",
  "monthlyIncome",
  "secret",
  "authorization",
]);

export const DRAFT_WRITE_TOOLS = new Set([
  "create_income_check_draft",
  "create_parking_request",
  "create_review_draft",
  "create_facility_booking_request",
  "cancel_facility_booking",
  "reschedule_facility_booking",
]);

export interface RunBudgetConfig {
  readonly timeoutMs: number;
  readonly maxSteps: number;
  readonly maxToolCalls: number;
  readonly maxConcurrentReads: number;
}

export const DEFAULT_RUN_BUDGET: RunBudgetConfig = {
  timeoutMs: 30_000,
  maxSteps: 4,
  maxToolCalls: 6,
  maxConcurrentReads: 2,
};

export interface ToolBoundaryError {
  readonly ok: false;
  readonly error: {
    readonly code: string;
    readonly retryable: boolean;
    readonly nextAction: string;
    readonly message: string;
  };
}

export interface AuditHookEntry {
  readonly runId: string;
  readonly toolCallId: string;
  readonly tool: string;
  readonly status: "completed" | "error";
  readonly code?: string;
  readonly durationMs: number;
  readonly timestamp: string;
}

export function canonicalizeArgs(value: unknown): string {
  if (value === null || typeof value !== "object") {
    return JSON.stringify(value);
  }
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalizeArgs(item)).join(",")}]`;
  }
  const entries = Object.entries(value as Record<string, unknown>)
    .filter(([, v]) => v !== undefined)
    .sort(([a], [b]) => a.localeCompare(b));
  return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${canonicalizeArgs(v)}`).join(",")}}`;
}

export function containsForbiddenInputKeys(input: unknown): string[] {
  const found: string[] = [];
  const visit = (node: unknown, prefix: string): void => {
    if (!node || typeof node !== "object") return;
    if (Array.isArray(node)) {
      node.forEach((item, idx) => visit(item, `${prefix}[${idx}]`));
      return;
    }
    for (const [key, val] of Object.entries(node as Record<string, unknown>)) {
      const path = prefix ? `${prefix}.${key}` : key;
      if (FORBIDDEN_MODEL_INPUT_KEYS.has(key)) {
        found.push(path);
      }
      visit(val, path);
    }
  };
  visit(input, "");
  return found;
}

/** Deep whitelist/denylist sanitizer executed AFTER `execute.after` hooks (Phase 03 §4.1). */
export function sanitizeToolOutput<T>(value: T): { sanitized: T; strippedKeys: string[] } {
  const strippedKeys: string[] = [];
  const clean = (node: unknown, prefix: string): unknown => {
    if (node === null || node === undefined || typeof node !== "object") {
      return node;
    }
    if (Array.isArray(node)) {
      return node.map((item, idx) => clean(item, `${prefix}[${idx}]`));
    }
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
      const path = prefix ? `${prefix}.${k}` : k;
      if (SENSITIVE_OUTPUT_KEYS.has(k)) {
        strippedKeys.push(path);
        continue;
      }
      out[k] = clean(v, path);
    }
    return out;
  };
  return { sanitized: clean(value, "") as T, strippedKeys };
}

export function makeToolError(
  code: string,
  message: string,
  retryable = false,
  nextAction = "none",
): ToolBoundaryError {
  return {
    ok: false,
    error: { code, retryable, nextAction, message },
  };
}

/** Tracks per-Run execution budgets, single-draft turn lock, and same-args retry caps. */
export class RunGuardContext {
  readonly runId: string;
  readonly startedAt: number;
  readonly budget: RunBudgetConfig;
  private stepCount = 0;
  private toolCallCount = 0;
  private draftAcceptedInCurrentStep = false;
  private readonly recoverableFailuresBySignature = new Map<string, number>();
  readonly auditLog: AuditHookEntry[] = [];

  constructor(runId: string, budget: RunBudgetConfig = DEFAULT_RUN_BUDGET) {
    this.runId = runId;
    this.startedAt = Date.now();
    this.budget = budget;
  }

  beginStep(): ToolBoundaryError | null {
    this.stepCount += 1;
    this.draftAcceptedInCurrentStep = false;
    if (this.stepCount > this.budget.maxSteps) {
      return makeToolError(
        "tool_budget_exceeded",
        `已达到单轮最大模型步数上限（${this.budget.maxSteps} 步），停止继续调用工具。`,
      );
    }
    return null;
  }

  remainingMs(): number {
    return Math.max(0, this.budget.timeoutMs - (Date.now() - this.startedAt));
  }

  /** C4 `tool.execute.before` deterministic gate. */
  beforeExecute(
    agent: ZRentAgentConfig,
    toolName: string,
    input: unknown,
  ): ToolBoundaryError | null {
    this.toolCallCount += 1;

    if (this.remainingMs() <= 0 || this.toolCallCount > this.budget.maxToolCalls) {
      return makeToolError(
        "tool_budget_exceeded",
        "当前轮次工具调用次数或总时长已达预算上限。",
      );
    }

    // 1. Permission allowlist enforcement (blocks shell/read/write/edit/codemode even if model hallucinates them)
    if (evaluatePermission(agent.permissions, toolName, "*") !== "allow") {
      return makeToolError(
        "tool_not_available",
        `工具 "${toolName}" 不在 ZRent 白名单内，已被执行边界拦截。`,
      );
    }

    // 2. Reject model-supplied trusted identity / threshold / proof fields
    const forbidden = containsForbiddenInputKeys(input);
    if (forbidden.length > 0) {
      return makeToolError(
        "invalid_input",
        `禁止模型传入受控身份或密码学字段: ${forbidden.join(", ")}`,
      );
    }

    // 3. Single draft write per model response step (`tool_batch_conflict`)
    if (DRAFT_WRITE_TOOLS.has(toolName)) {
      if (this.draftAcceptedInCurrentStep) {
        return makeToolError(
          "tool_batch_conflict",
          "单次模型响应至多受理一笔草稿写入，其余草稿调用已拒绝。",
        );
      }
      this.draftAcceptedInCurrentStep = true;
    }

    // 4. Same-parameter recoverable failure cap (2 failures -> 3rd intercepted before downstream)
    const sig = this.signature(toolName, input);
    const priorFailures = this.recoverableFailuresBySignature.get(sig) ?? 0;
    if (priorFailures >= 2) {
      return makeToolError(
        "tool_retry_exhausted",
        `工具 "${toolName}" 相同参数已连续失败 ${priorFailures} 次，停止重复调用。`,
        false,
        "refresh_request",
      );
    }

    return null;
  }

  recordRecoverableFailure(toolName: string, input: unknown): void {
    const sig = this.signature(toolName, input);
    const next = (this.recoverableFailuresBySignature.get(sig) ?? 0) + 1;
    this.recoverableFailuresBySignature.set(sig, next);
  }

  /** C4 post-`execute.after` final boundary validation & redaction. */
  finalizeOutput(
    toolCallId: string,
    toolName: string,
    rawOutput: Record<string, unknown>,
    durationMs: number,
  ): {
    output: Record<string, unknown>;
    shouldPauseTurn: boolean;
    strippedKeys: string[];
  } {
    const { sanitized, strippedKeys } = sanitizeToolOutput(rawOutput);
    const ok = sanitized.ok === true;
    const errorCode = !ok
      ? String((sanitized.error as Record<string, unknown> | undefined)?.code ?? "tool_error")
      : undefined;

    this.auditLog.push({
      runId: this.runId,
      toolCallId,
      tool: toolName,
      status: ok ? "completed" : "error",
      code: errorCode,
      durationMs,
      timestamp: new Date().toISOString(),
    });

    const waitReason = typeof sanitized.waitReason === "string" ? sanitized.waitReason : "none";
    const shouldPauseTurn = ok && DRAFT_WRITE_TOOLS.has(toolName) && waitReason !== "none";

    return { output: sanitized, shouldPauseTurn, strippedKeys };
  }

  private signature(toolName: string, input: unknown): string {
    return createHash("sha256")
      .update(`${toolName}:${canonicalizeArgs(input)}`)
      .digest("hex");
  }
}
