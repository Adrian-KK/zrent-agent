export * as ZRentPlugin from "./plugin.js"

import { define } from "@opencode/plugin/effect/plugin"
import { Tool as ToolSchema } from "@opencode/schema/tool"
import { Effect, Option, Schema } from "effect"
import { readFileSync } from "node:fs"
import path from "node:path"
import { fileURLToPath } from "node:url"
import { Agent } from "../agent.js"
import { AbsolutePath } from "../schema.js"
import { Skill } from "../skill.js"

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url))
// packages/core/src/zrent -> agent/src/skills
const ZRENT_SKILLS_DIR = path.resolve(THIS_DIR, "../../../../../../src/skills")

export const isZRentMode = () => process.env.ZRENT_MODE === "1"

export const ZRENT_S1_ALLOWED_TOOLS = new Set([
  "search_rooms",
  "get_room",
  "create_income_check_draft",
  "get_request_status",
  "skill",
])

const FORBIDDEN_INPUT_KEYS = new Set([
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
])

const SENSITIVE_OUTPUT_KEYS = new Set([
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
])

const ZRENT_SYSTEM_PROMPT = `你是 ZRent 河畔社区（zrent-harbor）的租住隐私验证助手。

核心职责：
1. 帮助租客浏览和筛选试点社区公开房源、解释公开收入门槛、创建收入预检草稿并跟进申请状态。
2. 遇到具体业务流程时，优先遵循已挂载或按需加载的业务 Skill 操作规范。

三条常驻硬红线（任何情况下不得违反）：
1. 【隐私零泄露】绝不向租客索要精确月薪、年薪、银行流水、钱包私钥或原始 ZK Proof；精确收入试算只在浏览器本地完成。
2. 【绝不编造结论】绝不凭口头对话宣布“符合/不符合收入门槛”或“核验通过”，绝不把 user_cancelled / expired / service_error 误报为“收入不足”，一切以 FastAPI 后端状态为准。
3. 【确认卡即暂停】调用 create_income_check_draft 返回确认卡（waitReason = waiting_user）后立即结束本轮并引导用户在认证页面确认和钱包出证，严禁把聊天文字当 Consent，严禁循环轮询钱包状态。`

function loadSkillText(filename: string): string {
  return readFileSync(path.join(ZRENT_SKILLS_DIR, filename), "utf-8").trim()
}

function findForbiddenKeys(value: unknown, prefix = ""): string[] {
  if (!value || typeof value !== "object") return []
  if (Array.isArray(value)) {
    return value.flatMap((item, idx) => findForbiddenKeys(item, `${prefix}[${idx}]`))
  }
  const found: string[] = []
  for (const [key, val] of Object.entries(value as Record<string, unknown>)) {
    const loc = prefix ? `${prefix}.${key}` : key
    if (FORBIDDEN_INPUT_KEYS.has(key)) found.push(loc)
    found.push(...findForbiddenKeys(val, loc))
  }
  return found
}

function redactObject(value: unknown): unknown {
  if (value === null || value === undefined || typeof value !== "object") return value
  if (Array.isArray(value)) return value.map((item) => redactObject(item))
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(value as Record<string, unknown>)) {
    if (SENSITIVE_OUTPUT_KEYS.has(k)) continue
    out[k] = redactObject(v)
  }
  return out
}

function backendConfig() {
  return {
    baseUrl: (process.env.ZRENT_BACKEND_URL ?? "http://127.0.0.1:8000").replace(/\/+$/, ""),
    serviceToken: process.env.ZRENT_SERVICE_TOKEN ?? "zrent-dev-service-token-change-me",
  }
}

async function callBackendJson(params: {
  method: "GET" | "POST"
  path: string
  sessionID: string
  idempotencyKey?: string
  body?: unknown
  timeoutMs?: number
}): Promise<{ ok: boolean; status: number; body: Record<string, unknown> }> {
  const { baseUrl, serviceToken } = backendConfig()
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), params.timeoutMs ?? 5000)
  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-ZRent-Service-Token": serviceToken,
    "X-ZRent-Runtime-Session-Id": params.sessionID,
  }
  if (params.idempotencyKey) headers["Idempotency-Key"] = params.idempotencyKey
  if (params.body !== undefined) headers["Content-Type"] = "application/json"

  try {
    const resp = await fetch(`${baseUrl}${params.path}`, {
      method: params.method,
      headers,
      body: params.body !== undefined ? JSON.stringify(params.body) : undefined,
      signal: controller.signal,
    })
    const parsed = (await resp.json()) as Record<string, unknown>
    return { ok: resp.ok, status: resp.status, body: parsed }
  } finally {
    clearTimeout(timer)
  }
}

/** C1: Registers `zrent` as default primary agent with deny-all baseline + S1 tool allowlist. */
export const AgentPlugin = define({
  id: "zrent.agent",
  effect: Effect.fn("ZRent.AgentPlugin")(function* (ctx) {
    yield* ctx.agent.transform((editor) => {
      const zrentID = Agent.ID.make("zrent")
      editor.update(zrentID, (item) => {
        item.name = Agent.Name.make("ZRent")
        item.description = "ZRent privacy-preserving rental verification assistant (S1)."
        item.mode = "primary"
        item.system = ZRENT_SYSTEM_PROMPT
        item.permissions.push(
          { action: "*", resource: "*", effect: "deny" },
          { action: "search_rooms", resource: "*", effect: "allow" },
          { action: "get_room", resource: "*", effect: "allow" },
          { action: "create_income_check_draft", resource: "*", effect: "allow" },
          { action: "get_request_status", resource: "*", effect: "allow" },
          { action: "skill", resource: "*", effect: "allow" },
        )
      })
      editor.default(zrentID)

      // Internal hidden helper agents keep zero tool permissions
      for (const hiddenId of ["compaction", "title", "summary"] as const) {
        editor.update(Agent.ID.make(hiddenId), (item) => {
          item.name = Agent.Name.make(hiddenId[0]!.toUpperCase() + hiddenId.slice(1))
          item.mode = "primary"
          item.hidden = true
          item.permissions.push({ action: "*", resource: "*", effect: "deny" })
        })
      }
    })
  }),
})

/** C2: Explicit source-registered S1 Skills via Skill.Service (workspace scanning disabled). */
export const SkillsPlugin = define({
  id: "zrent.skills",
  effect: Effect.fn("ZRent.SkillsPlugin")(function* () {
    const skills = yield* Skill.Service
    yield* skills.transform((editor) => {
      editor.add(
        Skill.Info.make({
          id: Skill.ID.make("room_search"),
          name: Skill.Name.make("Room Search"),
          description: "当租客想浏览、筛选、比较试点社区房源，或查看某套房源详情与公开收入门槛时使用。",
          path: AbsolutePath.make("skill://zrent/room_search/SKILL.md"),
          content: loadSkillText("room_search.md"),
        }),
      )
      editor.add(
        Skill.Info.make({
          id: Skill.ID.make("income_precheck"),
          name: Skill.Name.make("Income Precheck"),
          description: "当租客明确要求为选定房源申请收入预检、准备预检确认卡，或跟进收入预检核验结果时使用。",
          path: AbsolutePath.make("skill://zrent/income_precheck/SKILL.md"),
          content: loadSkillText("income_precheck.md"),
        }),
      )
      editor.add(
        Skill.Info.make({
          id: Skill.ID.make("wallet_verification_guidance"),
          name: Skill.Name.make("Wallet Verification Guidance"),
          description: "当租客不清楚如何使用确认卡和 Concordium 钱包出证，或遇到钱包取消、过期、未取得合格证明、验证服务异常时需要排查下一步时使用。",
          path: AbsolutePath.make("skill://zrent/wallet_verification_guidance/SKILL.md"),
          content: loadSkillText("wallet_verification_guidance.md"),
        }),
      )
    })
  }),
})

// Decision 1A: `layout` 7-way enum replaces `bedrooms`
const SearchRoomsInput = Schema.Struct({
  filters: Schema.optionalKey(
    Schema.Struct({
      zoneId: Schema.optionalKey(Schema.Literals(["A", "B", "C", "D", "E"])),
      layout: Schema.optionalKey(Schema.Literals(["studio", "1br", "2br", "3br", "flat", "penthouse", "villa"])),
      floorMin: Schema.optionalKey(Schema.Number),
      floorMax: Schema.optionalKey(Schema.Number),
      rentMin: Schema.optionalKey(Schema.Number),
      rentMax: Schema.optionalKey(Schema.Number),
    }),
  ),
  cursor: Schema.optionalKey(Schema.String),
  limit: Schema.optionalKey(Schema.Number),
})

const RoomIdInput = Schema.Struct({
  roomId: Schema.String,
})

const RequestIdInput = Schema.Struct({
  requestId: Schema.String,
})

const decodeIncomeConfirmation = Schema.decodeUnknownOption(
  Schema.Struct({
    ok: Schema.Literal(true),
    action: Schema.Literal("income_precheck"),
    requestId: Schema.NonEmptyString,
    version: Schema.Int.check(Schema.isGreaterThanOrEqualTo(1)),
    proofStatus: Schema.Literal("not_started"),
    businessStatus: Schema.Literal("awaiting_confirmation"),
    waitReason: Schema.Literal("waiting_user"),
    nextAction: Schema.Literal("open_confirm_card"),
    cardRef: Schema.Struct({ kind: Schema.Literal("request"), id: Schema.NonEmptyString }),
  }),
)

/** C2: Registers the 4 S1 business tools directly via ctx.tool.transform (codemode: false). */
export const ToolsPlugin = define({
  id: "zrent.tools",
  effect: Effect.fn("ZRent.ToolsPlugin")(function* (ctx) {
    yield* ctx.tool.transform((editor) => {
      editor.add({
        name: "search_rooms",
        description:
          "按条件查找或比较试点社区公开房源。户型使用 layout 7 选 1 枚举（studio/1br/2br/3br/flat/penthouse/villa）；不做收入资格结论。",
        input: SearchRoomsInput,
        options: { codemode: false },
        execute: (input, context) =>
          Effect.tryPromise({
            try: async () => {
              const params = new URLSearchParams()
              const f = input.filters ?? {}
              if (f.zoneId) params.set("zoneId", f.zoneId)
              if (f.layout) params.set("layout", f.layout)
              if (f.floorMin !== undefined) params.set("floorMin", String(f.floorMin))
              if (f.floorMax !== undefined) params.set("floorMax", String(f.floorMax))
              if (f.rentMin !== undefined) params.set("rentMin", String(f.rentMin))
              if (f.rentMax !== undefined) params.set("rentMax", String(f.rentMax))
              if (input.cursor) params.set("cursor", input.cursor)
              params.set("limit", String(Math.min(input.limit ?? 5, 10)))
              const resp = await callBackendJson({
                method: "GET",
                path: `/api/rooms?${params.toString()}`,
                sessionID: String(context.sessionID),
              })
              const clean = redactObject(resp.body)
              return { content: JSON.stringify(clean), metadata: { status: resp.status } }
            },
            catch: (err) => new ToolSchema.Error({ message: `房源查询失败: ${String(err)}` }),
          }),
      })

      editor.add({
        name: "get_room",
        description: "按唯一房源编号查询房源详情、月租与公开收入门槛。roomId 必须来自正式房源目录。",
        input: RoomIdInput,
        options: { codemode: false },
        execute: (input, context) =>
          Effect.tryPromise({
            try: async () => {
              const resp = await callBackendJson({
                method: "GET",
                path: `/api/rooms/${encodeURIComponent(input.roomId)}`,
                sessionID: String(context.sessionID),
              })
              const clean = redactObject(resp.body)
              return { content: JSON.stringify(clean), metadata: { status: resp.status } }
            },
            catch: (err) => new ToolSchema.Error({ message: `房源详情查询失败: ${String(err)}` }),
          }),
      })

      editor.add({
        name: "create_income_check_draft",
        description:
          "为已选定房源创建收入预检草稿并冻结官方门槛，返回确认卡（waitReason=waiting_user）后立即结束本轮等待用户在页面确认和钱包出证。",
        input: RoomIdInput,
        options: { codemode: false },
        execute: (input, context) =>
          Effect.tryPromise({
            try: async () => {
              const opKey = `op_${String(context.sessionID)}_${input.roomId}`
              const resp = await callBackendJson({
                method: "POST",
                path: "/api/requests",
                sessionID: String(context.sessionID),
                idempotencyKey: opKey,
                body: { action: "income_precheck", target: { roomId: input.roomId } },
              })
              const clean = redactObject(resp.body)
              const confirmation = decodeIncomeConfirmation(clean)
              const pause =
                (resp.status === 200 || resp.status === 201) &&
                Option.isSome(confirmation) &&
                confirmation.value.requestId === confirmation.value.cardRef.id
              return {
                content: JSON.stringify(clean),
                metadata: {
                  status: resp.status,
                  ...(pause ? { waitReason: "waiting_user", zrentPauseTurn: true } : {}),
                },
              }
            },
            catch: (err) => new ToolSchema.Error({ message: `创建收入预检草稿失败: ${String(err)}` }),
          }),
      })

      editor.add({
        name: "get_request_status",
        description: "按本人申请编号查询申请状态、版本号、最小结果和下一步；严禁循环轮询等待钱包。",
        input: RequestIdInput,
        options: { codemode: false },
        execute: (input, context) =>
          Effect.tryPromise({
            try: async () => {
              const resp = await callBackendJson({
                method: "GET",
                path: `/api/requests/${encodeURIComponent(input.requestId)}`,
                sessionID: String(context.sessionID),
              })
              const clean = redactObject(resp.body)
              return { content: JSON.stringify(clean), metadata: { status: resp.status } }
            },
            catch: (err) => new ToolSchema.Error({ message: `查询申请状态失败: ${String(err)}` }),
          }),
      })
    })
  }),
})

/** C4: Deterministic execute.before hard-block & execute.after output redaction inside OpenCode core. */
export const GuardPlugin = define({
  id: "zrent.guard",
  effect: Effect.fn("ZRent.GuardPlugin")(function* (ctx) {
    yield* ctx.tool.hook("execute.before", (event) =>
      Effect.gen(function* () {
        if (!ZRENT_S1_ALLOWED_TOOLS.has(event.tool)) {
          return yield* Effect.fail(
            new ToolSchema.Error({
              message: `tool_not_available: 工具 "${event.tool}" 不在 ZRent 白名单内，已被执行边界拦截。`,
            }),
          )
        }
        const forbidden = findForbiddenKeys(event.input)
        if (forbidden.length > 0) {
          return yield* Effect.fail(
            new ToolSchema.Error({
              message: `invalid_input: 禁止模型传入受控身份或密码学字段: ${forbidden.join(", ")}`,
            }),
          )
        }
      }),
    )

    yield* ctx.tool.hook("execute.after", (event) =>
      Effect.sync(() => {
        if (event.status !== "completed") return
        if (event.result.output !== undefined) {
          event.result = {
            ...event.result,
            output: redactObject(event.result.output),
          }
        }
        if (event.result.metadata !== undefined) {
          event.result = {
            ...event.result,
            metadata: redactObject(event.result.metadata) as Record<string, unknown>,
          }
        }
        if (typeof event.result.content === "string") {
          try {
            const parsed = JSON.parse(event.result.content)
            event.result = {
              ...event.result,
              content: JSON.stringify(redactObject(parsed)),
            }
          } catch {
            // non-JSON content left intact
          }
        }
      }),
    )
  }),
})
