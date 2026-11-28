/**
 * C3 Task Coordinator: AgentTask persistence, logical operationId per (taskId, intentVersion, action),
 * hard Pause on waiting_user/waiting_wallet/waiting_property (zero LLM polling),
 * Resume re-reading authoritative backend state, and write-unknown operation reconciliation.
 */
import { createHash, randomUUID } from "node:crypto";
import type { BusinessClient } from "../clients/business-client.ts";
import type { ConversationBinding } from "./bindings.ts";

export type WaitReason =
  | "none"
  | "waiting_user"
  | "waiting_wallet"
  | "waiting_property"
  | "waiting_service";

export interface AgentTask {
  taskId: string;
  userId: string;
  conversationId: string;
  runtimeSessionId: string;
  taskType: "income_precheck";
  selectedRoomId?: string;
  requestId?: string;
  intentVersion: number;
  operationIds: Record<string, string>;
  waitReason: WaitReason;
  observedVersion: number;
  resumeCondition: string;
  updatedAt: string;
}

export class TaskCoordinator {
  private readonly tasksById = new Map<string, AgentTask>();
  private readonly latestTaskBySession = new Map<string, string>();

  getOrCreateTask(
    binding: ConversationBinding,
    taskType: "income_precheck",
    selectedRoomId?: string,
  ): AgentTask {
    const existingId = this.latestTaskBySession.get(binding.runtimeSessionId);
    if (existingId) {
      const existing = this.tasksById.get(existingId);
      if (existing && existing.userId === binding.userId && existing.taskType === taskType) {
        if (selectedRoomId && existing.selectedRoomId && existing.selectedRoomId !== selectedRoomId) {
          // User explicitly switched target room -> bump intentVersion for a fresh logical operationId
          existing.selectedRoomId = selectedRoomId;
          existing.intentVersion += 1;
          existing.requestId = undefined;
          existing.waitReason = "none";
          existing.observedVersion = 0;
          existing.updatedAt = new Date().toISOString();
        } else if (selectedRoomId) {
          existing.selectedRoomId = selectedRoomId;
        }
        return existing;
      }
    }

    const task: AgentTask = {
      taskId: `tsk_${randomUUID().replace(/-/g, "").slice(0, 16)}`,
      userId: binding.userId,
      conversationId: binding.conversationId,
      runtimeSessionId: binding.runtimeSessionId,
      taskType,
      selectedRoomId,
      intentVersion: 1,
      operationIds: {},
      waitReason: "none",
      observedVersion: 0,
      resumeCondition: "none",
      updatedAt: new Date().toISOString(),
    };
    this.tasksById.set(task.taskId, task);
    this.latestTaskBySession.set(binding.runtimeSessionId, task.taskId);
    return task;
  }

  /**
   * Persists a stable logical operationId keyed by (taskId, intentVersion, action).
   * Technical retries reuse the same operationId; only an explicit new intent bumps intentVersion.
   */
  resolveOperationId(task: AgentTask, action: string): string {
    const key = `${task.taskId}:${task.intentVersion}:${action}`;
    const existing = task.operationIds[key];
    if (existing) return existing;
    const digest = createHash("sha256").update(key).digest("hex").slice(0, 20);
    const opId = `op_${digest}`;
    task.operationIds[key] = opId;
    task.updatedAt = new Date().toISOString();
    return opId;
  }

  /** Explicitly bumps intentVersion when renter chooses to start a brand-new application. */
  startNewIntent(task: AgentTask, selectedRoomId?: string): void {
    task.intentVersion += 1;
    task.selectedRoomId = selectedRoomId ?? task.selectedRoomId;
    task.requestId = undefined;
    task.waitReason = "none";
    task.observedVersion = 0;
    task.resumeCondition = "none";
    task.updatedAt = new Date().toISOString();
  }

  /** Records pause state after a draft tool returns a confirmation card (ends LLM loop immediately). */
  pauseTask(
    task: AgentTask,
    params: {
      requestId: string;
      version: number;
      waitReason: WaitReason;
      resumeCondition: string;
    },
  ): AgentTask {
    task.requestId = params.requestId;
    if (params.version > task.observedVersion) {
      task.observedVersion = params.version;
    }
    task.waitReason = params.waitReason;
    task.resumeCondition = params.resumeCondition;
    task.updatedAt = new Date().toISOString();
    return task;
  }

  getLatestTask(runtimeSessionId: string): AgentTask | undefined {
    const id = this.latestTaskBySession.get(runtimeSessionId);
    return id ? this.tasksById.get(id) : undefined;
  }

  /**
   * Resumes a paused task by re-reading authoritative backend state for the stored requestId.
   * Never trusts chat summaries as live eligibility or consent.
   */
  async resumeTask(
    binding: ConversationBinding,
    client: BusinessClient,
    requestId?: string,
  ): Promise<{ task: AgentTask; freshState: Record<string, unknown> }> {
    const task = this.getLatestTask(binding.runtimeSessionId);
    const targetRequestId = requestId ?? task?.requestId;
    if (!targetRequestId) {
      throw new Error("当前会话没有待恢复的申请编号。");
    }

    const resp = await client.request({
      method: "GET",
      path: `/api/requests/${encodeURIComponent(targetRequestId)}`,
      binding,
    });
    if (!resp.ok) {
      throw new Error(
        String((resp.body.error as Record<string, unknown> | undefined)?.code ?? "not_found_or_not_owned"),
      );
    }

    const activeTask = task ?? this.getOrCreateTask(binding, "income_precheck");
    const serverVersion = Number(resp.body.version ?? 0);
    if (serverVersion >= activeTask.observedVersion) {
      activeTask.observedVersion = serverVersion;
      activeTask.requestId = targetRequestId;
      activeTask.waitReason = (resp.body.waitReason as WaitReason) ?? "none";
      activeTask.updatedAt = new Date().toISOString();
    }
    return { task: activeTask, freshState: resp.body };
  }

  /**
   * Phase 03 §7.1: Write-unknown reconciliation via GET /api/internal/agent/operations/{operationId}.
   */
  async reconcileUnknownWrite(
    binding: ConversationBinding,
    client: BusinessClient,
    operationId: string,
    action: string,
  ): Promise<
    | { outcome: "committed"; requestId: string; freshState: Record<string, unknown> }
    | { outcome: "not_found" }
    | { outcome: "unknown" }
  > {
    try {
      const lookup = await client.lookupOperation(binding, operationId, action);
      if (!lookup.ok) return { outcome: "unknown" };
      if (lookup.body.found && typeof lookup.body.resourceId === "string") {
        const fresh = await client.request({
          method: "GET",
          path: `/api/requests/${encodeURIComponent(lookup.body.resourceId)}`,
          binding,
        });
        if (fresh.ok) {
          return {
            outcome: "committed",
            requestId: lookup.body.resourceId,
            freshState: fresh.body,
          };
        }
        return { outcome: "unknown" };
      }
      return { outcome: "not_found" };
    } catch {
      return { outcome: "unknown" };
    }
  }
}
