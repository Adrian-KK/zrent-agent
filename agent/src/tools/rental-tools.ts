/**
 * Single source of truth for ZRent S1 built-in business tools (C2).
 * Implements Finalized Decisions:
 * - 1A: `search_rooms` uses `layout` 7-way enum (`studio|1br|2br|3br|flat|penthouse|villa`) instead of `bedrooms`
 * - 5A: 11 locked `nextAction` enums
 * - 8A: `ZRENT_ENABLE_FACILITIES=false` hides all Batch 3 facility tools
 * Every tool has `codemode: false`, `additionalProperties: false`, and strict runtime input validation.
 */
import { BusinessClientError, type BusinessClient } from "../clients/business-client.ts";
import type { ConversationBinding } from "../runtime/bindings.ts";
import { makeToolError, type RunGuardContext } from "../runtime/result-boundary.ts";
import type { TaskCoordinator, WaitReason } from "../runtime/task-resume.ts";
import type { ZRentSkillRegistry } from "../skills/index.ts";

export const VALID_ZONES = new Set(["A", "B", "C", "D", "E"]);
export const VALID_LAYOUTS = new Set([
  "studio",
  "1br",
  "2br",
  "3br",
  "flat",
  "penthouse",
  "villa",
]);

export interface ZRentToolContext {
  readonly toolCallId: string;
  readonly binding: ConversationBinding;
  readonly client: BusinessClient;
  readonly tasks: TaskCoordinator;
  readonly skills: ZRentSkillRegistry;
  readonly guard: RunGuardContext;
  readonly signal?: AbortSignal;
}

export interface ZRentToolDefinition {
  readonly name: string;
  readonly batch: 1 | 2 | 3;
  readonly category: "read" | "draft_write" | "runtime_skill";
  readonly timeoutMs: number;
  readonly codemode: false;
  readonly description: string;
  readonly inputSchema: Record<string, unknown>;
  readonly validateInput: (input: unknown) => string | null;
  readonly execute: (
    input: Record<string, unknown>,
    ctx: ZRentToolContext,
  ) => Promise<Record<string, unknown>>;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function checkAllowedKeys(obj: Record<string, unknown>, allowed: readonly string[]): string | null {
  const allowedSet = new Set(allowed);
  const extras = Object.keys(obj).filter((k) => !allowedSet.has(k));
  return extras.length > 0 ? `包含未声明字段: ${extras.join(", ")}` : null;
}

export function buildS1Tools(): readonly ZRentToolDefinition[] {
  const searchRoomsTool: ZRentToolDefinition = {
    name: "search_rooms",
    batch: 1,
    category: "read",
    timeoutMs: 5000,
    codemode: false,
    description:
      "用户需要按条件查找或比较试点社区房源时使用，返回公开房源列表、月租、公开收入门槛与分页游标。逐套展示返回的完整 roomId，不要只展示 unitNumber。户型使用 layout 7 选 1 枚举；未提供的筛选条件留空即可，精确收入试算由浏览器完成。",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        filters: {
          type: "object",
          additionalProperties: false,
          properties: {
            zoneId: { type: "string", enum: ["A", "B", "C", "D", "E"] },
            layout: {
              type: "string",
              enum: ["studio", "1br", "2br", "3br", "flat", "penthouse", "villa"],
            },
            floorMin: { type: "integer", minimum: 1 },
            floorMax: { type: "integer", minimum: 1 },
            rentMin: { type: "integer", minimum: 0 },
            rentMax: { type: "integer", minimum: 0 },
          },
        },
        cursor: { type: "string", maxLength: 128 },
        limit: { type: "integer", minimum: 1, maximum: 10, default: 5 },
      },
    },
    validateInput(input) {
      if (input === undefined) return null;
      if (!isPlainObject(input)) return "入参必须是对象。";
      const extra = checkAllowedKeys(input, ["filters", "cursor", "limit"]);
      if (extra) return extra;
      if (input.limit !== undefined) {
        if (!Number.isInteger(input.limit) || (input.limit as number) < 1 || (input.limit as number) > 10) {
          return "limit 必须为 1..10 的整数。";
        }
      }
      if (input.filters !== undefined) {
        if (!isPlainObject(input.filters)) return "filters 必须是对象。";
        const fExtra = checkAllowedKeys(input.filters, [
          "zoneId",
          "layout",
          "floorMin",
          "floorMax",
          "rentMin",
          "rentMax",
        ]);
        if (fExtra) return fExtra;
        const f = input.filters;
        if (f.zoneId !== undefined && !VALID_ZONES.has(String(f.zoneId))) {
          return "zoneId 必须是 A/B/C/D/E 之一。";
        }
        if (f.layout !== undefined && !VALID_LAYOUTS.has(String(f.layout))) {
          return "layout 必须是 studio/1br/2br/3br/flat/penthouse/villa 之一。";
        }
        if (
          typeof f.floorMin === "number" &&
          typeof f.floorMax === "number" &&
          f.floorMin > f.floorMax
        ) {
          return "floorMin 不能大于 floorMax。";
        }
        if (
          typeof f.rentMin === "number" &&
          typeof f.rentMax === "number" &&
          f.rentMin > f.rentMax
        ) {
          return "rentMin 不能大于 rentMax。";
        }
      }
      return null;
    },
    async execute(input, ctx) {
      const params = new URLSearchParams();
      const filters = isPlainObject(input.filters) ? input.filters : {};
      for (const key of ["zoneId", "layout", "floorMin", "floorMax", "rentMin", "rentMax"]) {
        if (filters[key] !== undefined && filters[key] !== null) {
          params.set(key, String(filters[key]));
        }
      }
      if (typeof input.cursor === "string" && input.cursor) {
        params.set("cursor", input.cursor);
      }
      const limit = typeof input.limit === "number" ? Math.min(input.limit, 10) : 5;
      params.set("limit", String(limit));

      const resp = await ctx.client.request({
        method: "GET",
        path: `/api/rooms?${params.toString()}`,
        binding: ctx.binding,
        timeoutMs: Math.min(this.timeoutMs, ctx.guard.remainingMs()),
        signal: ctx.signal,
      });
      return resp.body;
    },
  };

  const getRoomTool: ZRentToolDefinition = {
    name: "get_room",
    batch: 1,
    category: "read",
    timeoutMs: 5000,
    codemode: false,
    description:
      "根据唯一房源编号查询单套房源的完整公开信息，包括户型、面积、楼层、朝向、月租、公开收入门槛及规则版本。roomId 必须来自正式房源目录，回复中逐字展示，例如 C02-6A 或 B02。",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["roomId"],
      properties: {
        roomId: { type: "string", minLength: 1, maxLength: 32 },
      },
    },
    validateInput(input) {
      if (!isPlainObject(input)) return "入参必须是对象。";
      const extra = checkAllowedKeys(input, ["roomId"]);
      if (extra) return extra;
      if (typeof input.roomId !== "string" || !input.roomId.trim() || input.roomId.length > 32) {
        return "roomId 必须为 1..32 字符的非空字符串。";
      }
      return null;
    },
    async execute(input, ctx) {
      const roomId = String(input.roomId).trim();
      const resp = await ctx.client.request({
        method: "GET",
        path: `/api/rooms/${encodeURIComponent(roomId)}`,
        binding: ctx.binding,
        timeoutMs: Math.min(this.timeoutMs, ctx.guard.remainingMs()),
        signal: ctx.signal,
      });
      return resp.body;
    },
  };

  const createIncomeCheckDraftTool: ZRentToolDefinition = {
    name: "create_income_check_draft",
    batch: 1,
    category: "draft_write",
    timeoutMs: 5000,
    codemode: false,
    description:
      "当用户明确要求为某套已选定房源申请收入预检时使用。使用本轮目标在目录中的原始 roomId，不能用前一轮房源或简称。创建待确认草稿并冻结官方收入门槛，返回确认卡后立即结束本轮等待用户在页面确认与钱包出证。",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["roomId"],
      properties: {
        roomId: { type: "string", minLength: 1, maxLength: 32 },
      },
    },
    validateInput(input) {
      if (!isPlainObject(input)) return "入参必须是对象。";
      const extra = checkAllowedKeys(input, ["roomId"]);
      if (extra) return extra;
      if (typeof input.roomId !== "string" || !input.roomId.trim() || input.roomId.length > 32) {
        return "roomId 必须为 1..32 字符的非空字符串。";
      }
      return null;
    },
    async execute(input, ctx) {
      const roomId = String(input.roomId).trim();
      const task = ctx.tasks.getOrCreateTask(ctx.binding, "income_precheck", roomId);
      const operationId = ctx.tasks.resolveOperationId(task, "income_precheck");

      try {
        const resp = await ctx.client.request({
          method: "POST",
          path: "/api/requests",
          binding: ctx.binding,
          idempotencyKey: operationId,
          body: { action: "income_precheck", target: { roomId } },
          timeoutMs: Math.min(this.timeoutMs, ctx.guard.remainingMs()),
          signal: ctx.signal,
        });

        if (resp.ok && typeof resp.body.requestId === "string") {
          ctx.tasks.pauseTask(task, {
            requestId: resp.body.requestId,
            version: Number(resp.body.version ?? 1),
            waitReason: (resp.body.waitReason as WaitReason) ?? "waiting_user",
            resumeCondition: "consent_and_wallet_proof",
          });
        }
        return resp.body;
      } catch (err) {
        // Phase 03 §7.1: Write-unknown reconciliation before ever retrying creation
        if (err instanceof BusinessClientError && (err.code === "tool_timeout" || err.code === "service_error")) {
          const reconciled = await ctx.tasks.reconcileUnknownWrite(
            ctx.binding,
            ctx.client,
            operationId,
            "income_precheck",
          );
          if (reconciled.outcome === "committed") {
            ctx.tasks.pauseTask(task, {
              requestId: reconciled.requestId,
              version: Number(reconciled.freshState.version ?? 1),
              waitReason: (reconciled.freshState.waitReason as WaitReason) ?? "waiting_user",
              resumeCondition: "consent_and_wallet_proof",
            });
            return reconciled.freshState;
          }
          return makeToolError(
            "operation_outcome_unknown",
            "草稿创建请求超时且暂未确认写入结果，已保留原操作编号供核对。",
            false,
            "check_operation",
          );
        }
        throw err;
      }
    },
  };

  const getRequestStatusTool: ZRentToolDefinition = {
    name: "get_request_status",
    batch: 1,
    category: "read",
    timeoutMs: 5000,
    codemode: false,
    description:
      "按归属明确的申请编号读取一笔本人申请的最新状态、版本号、最小结果和下一步。严禁连续循环调用本工具等待钱包。",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["requestId"],
      properties: {
        requestId: { type: "string", minLength: 1, maxLength: 64 },
      },
    },
    validateInput(input) {
      if (!isPlainObject(input)) return "入参必须是对象。";
      const extra = checkAllowedKeys(input, ["requestId"]);
      if (extra) return extra;
      if (typeof input.requestId !== "string" || !input.requestId.trim() || input.requestId.length > 64) {
        return "requestId 必须为 1..64 字符的非空字符串。";
      }
      return null;
    },
    async execute(input, ctx) {
      const requestId = String(input.requestId).trim();
      const resp = await ctx.client.request({
        method: "GET",
        path: `/api/requests/${encodeURIComponent(requestId)}`,
        binding: ctx.binding,
        timeoutMs: Math.min(this.timeoutMs, ctx.guard.remainingMs()),
        signal: ctx.signal,
      });
      return resp.body;
    },
  };

  const skillLoaderTool: ZRentToolDefinition = {
    name: "skill",
    batch: 1,
    category: "runtime_skill",
    timeoutMs: 1000,
    codemode: false,
    description: "按需读取已内置注册的 ZRent 业务 Skill 操作规范（仅限白名单内的业务 Skill）。",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["id"],
      properties: {
        id: { type: "string", minLength: 1, maxLength: 64 },
      },
    },
    validateInput(input) {
      if (!isPlainObject(input)) return "入参必须是对象。";
      const extra = checkAllowedKeys(input, ["id"]);
      if (extra) return extra;
      if (typeof input.id !== "string" || !input.id.trim()) {
        return "skill id 不能为空。";
      }
      return null;
    },
    async execute(input, ctx) {
      const id = String(input.id).trim();
      const skill = ctx.skills.get(id);
      if (!skill) {
        return makeToolError("tool_not_available", `Skill "${id}" 不在 ZRent 白名单内。`);
      }
      return {
        ok: true,
        id: skill.id,
        name: skill.name,
        content: `<skill_content name="${skill.id}">\n${skill.content}\n</skill_content>`,
      };
    },
  };

  return Object.freeze([
    searchRoomsTool,
    getRoomTool,
    createIncomeCheckDraftTool,
    getRequestStatusTool,
    skillLoaderTool,
  ]);
}
