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
const facilitiesEnabled = () => process.env.ZRENT_ENABLE_FACILITIES === "true"
const FACILITY_TOOLS = ["list_facilities", "find_facility_slots", "create_facility_booking_request"] as const
type FacilityTool = (typeof FACILITY_TOOLS)[number]
const isFacilityTool = (name: string): name is FacilityTool => FACILITY_TOOLS.some((tool) => tool === name)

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
        item.system = loadSkillText("system-prompt.txt")
        if (facilitiesEnabled()) {
          item.steps = 4
          item.system += "\n只有用户明确选择候选并要求准备预约时，才调用 create_facility_booking_request。收到确认卡或 check_operation 后结束本轮。"
        }
        item.permissions.push(
          { action: "*", resource: "*", effect: "deny" },
          { action: "search_rooms", resource: "*", effect: "allow" },
          { action: "get_room", resource: "*", effect: "allow" },
          { action: "create_income_check_draft", resource: "*", effect: "allow" },
          { action: "get_request_status", resource: "*", effect: "allow" },
          { action: "skill", resource: "*", effect: "allow" },
          ...(facilitiesEnabled()
            ? FACILITY_TOOLS.map((action) => ({ action, resource: "*", effect: "allow" as const }))
            : []),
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

const ListFacilitiesInput = Schema.Struct({
  type: Schema.optionalKey(Schema.Literals(["exclusive", "capacity", "composite"])),
  date: Schema.optionalKey(Schema.String),
})
const FindFacilitySlotsInput = Schema.Struct({
  facilityIds: Schema.Array(Schema.Literals(["soccer", "basketball", "gym", "pool", "tennis", "board_game_room"])),
  timeMin: Schema.String,
  timeMax: Schema.String,
  durationMinutes: Schema.Literals([60, 120]),
  preferences: Schema.optionalKey(Schema.Struct({
    courtMode: Schema.optionalKey(Schema.Literals(["half", "full"])),
  })),
})
const BookingInput = Schema.Struct({ slotOfferId: Schema.NonEmptyString })

const SlotFields = {
  facilityId: Schema.Literals(["soccer", "basketball", "gym", "pool", "tennis", "board_game_room"]),
  resourceId: Schema.NonEmptyString,
  resourceIds: Schema.Array(Schema.NonEmptyString),
  startAt: Schema.String,
  endAt: Schema.String,
  timezone: Schema.Literal("America/New_York"),
  quantity: Schema.Literal(1),
  ruleVersion: Schema.Int,
}
const FacilityKind = Schema.Literals(["exclusive", "capacity", "composite"])
const ResourceStatus = Schema.Literals(["ok", "unknown"])
const facilityContract = Schema.Literal("2026-12-03.facilities.v1")
const decodeFacilities = Schema.decodeUnknownOption(Schema.Struct({
  ok: Schema.Literal(true),
  contractVersion: facilityContract,
  date: Schema.String,
  items: Schema.Array(Schema.Struct({
    facilityId: SlotFields.facilityId,
    label: Schema.String,
    timezone: SlotFields.timezone,
    ruleVersion: Schema.Int,
    enabled: Schema.Boolean,
    openingWindows: Schema.Array(Schema.Struct({ startLocal: Schema.String, endLocal: Schema.String })),
    durationMinutes: Schema.Array(Schema.Literals([60, 120])),
    resources: Schema.Array(Schema.Struct({
      resourceId: Schema.String, kind: FacilityKind, capacity: Schema.Int,
      memberResourceIds: Schema.Array(Schema.String), enabled: Schema.Boolean,
    })),
    blackouts: Schema.Array(Schema.Struct({
      resourceId: Schema.NullOr(Schema.String), startAt: Schema.String, endAt: Schema.String,
    })),
  })),
}))
const decodeSlotOffers = Schema.decodeUnknownOption(Schema.Struct({
  ok: Schema.Literal(true),
  contractVersion: facilityContract,
  queryId: Schema.NonEmptyString,
  queryStatus: Schema.Literals(["complete", "partial"]),
  warningCode: Schema.NullOr(Schema.Literal("availability_unknown")),
  resourceStatuses: Schema.Array(Schema.Struct({ resourceId: Schema.String, status: ResourceStatus })),
  truncated: Schema.Boolean,
  items: Schema.Array(Schema.Struct({
    ...SlotFields, slotOfferId: Schema.NonEmptyString, remaining: Schema.Int,
    checkedAt: Schema.String, expiresAt: Schema.String,
  })),
}))
const decodeFacilityDraft = Schema.decodeUnknownOption(Schema.Struct({
  ok: Schema.Literal(true),
  contractVersion: facilityContract,
  requestId: Schema.NonEmptyString,
  version: Schema.Int,
  action: Schema.Literal("facility_booking"),
  proofStatus: Schema.Literals(["not_started", "expired"]),
  businessStatus: Schema.Literals(["awaiting_confirmation", "expired"]),
  calendarSyncStatus: Schema.Literal("not_applicable"),
  waitReason: Schema.Literals(["waiting_user", "none"]),
  nextAction: Schema.Literals(["open_confirm_card", "start_new_request"]),
  cardRef: Schema.Struct({ kind: Schema.Literal("request"), id: Schema.NonEmptyString }),
  verificationUrl: Schema.String,
  data: Schema.Struct({ ruleVersion: Schema.Int, expiresAt: Schema.String, slot: Schema.Struct(SlotFields) }),
}))
const facilityErrorCodes = Schema.Literals([
  "invalid_input", "unsupported_action", "availability_unknown", "not_found_or_not_owned",
  "slot_offer_expired", "idempotency_conflict", "slot_conflict", "rate_limited",
  "unauthenticated", "permission_denied", "agent_untrusted",
  "registry_unavailable", "tool_timeout", "tool_budget_exceeded", "tool_batch_conflict",
  "tool_retry_exhausted", "operation_outcome_unknown",
])
const decodeFacilityError = Schema.decodeUnknownOption(Schema.Struct({
  ok: Schema.Literal(false),
  error: Schema.Struct({
    code: facilityErrorCodes, retryable: Schema.Boolean,
    nextAction: Schema.Literals([
      "none", "wait_service", "choose_another_slot", "refresh_request", "check_operation",
    ]),
  }),
}))

function facilityFailure(draft: boolean) {
  return {
    ok: false,
    error: {
      code: draft ? "operation_outcome_unknown" : "availability_unknown",
      retryable: !draft,
      nextAction: draft ? "check_operation" : "wait_service",
    },
  }
}

function projectFacilityTool(tool: FacilityTool, payload: unknown) {
  const error = decodeFacilityError(payload)
  if (Option.isSome(error)) return error.value
  if (tool === "list_facilities") {
    const result = decodeFacilities(payload)
    if (Option.isSome(result)) return result.value
  } else if (tool === "find_facility_slots") {
    const result = decodeSlotOffers(payload)
    if (Option.isSome(result)) return { ...result.value, items: result.value.items.slice(0, 5) }
  } else {
    const result = decodeFacilityDraft(payload)
    if (Option.isSome(result) && /^req_[a-f0-9]{16}$/.test(result.value.requestId) &&
        result.value.requestId === result.value.cardRef.id &&
        result.value.verificationUrl === `/verify/${result.value.requestId}`) return result.value
  }
  return facilityFailure(tool === "create_facility_booking_request")
}

function facilityToolResult(tool: FacilityTool, payload: unknown) {
  const clean = projectFacilityTool(tool, payload)
  const pause = tool === "create_facility_booking_request" && (
    (clean.ok && "waitReason" in clean && clean.waitReason === "waiting_user") ||
    (!clean.ok && clean.error.code === "operation_outcome_unknown")
  )
  return {
    content: JSON.stringify(clean),
    metadata: pause ? { zrentPauseTurn: true } : {},
  }
}

function invokeFacilityTool(
  tool: FacilityTool,
  input: unknown,
  context: ToolSchema.Context,
) {
  return Effect.promise(async () => {
    if (!context.runMessageID) return facilityToolResult(tool, {
      ok: false, error: { code: "tool_budget_exceeded", retryable: false, nextAction: "none" },
    })
    try {
      const resp = await callBackendJson({
        method: "POST",
        path: `/api/internal/agent/facility-tools/${tool}`,
        sessionID: String(context.sessionID),
        timeoutMs: tool === "find_facility_slots" ? 10_000 : 5000,
        body: {
          arguments: input,
          stepId: String(context.messageID),
          toolCallId: String(context.id),
          runMessageId: context.runMessageID,
        },
      })
      return facilityToolResult(tool, resp.body)
    } catch {
      return facilityToolResult(tool, facilityFailure(tool === "create_facility_booking_request"))
    }
  })
}

const facilityArgumentKeys: Record<FacilityTool, readonly string[]> = {
  list_facilities: ["type", "date"],
  find_facility_slots: ["facilityIds", "timeMin", "timeMax", "durationMinutes", "preferences"],
  create_facility_booking_request: ["slotOfferId"],
}

function hasOnlyKeys(input: unknown, keys: readonly string[]): input is Record<string, unknown> {
  return input !== null && typeof input === "object" && !Array.isArray(input) &&
    Object.keys(input).every((key) => keys.includes(key))
}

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
    data: Schema.Struct({ roomId: Schema.NonEmptyString }),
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
          "按条件查找或比较试点社区公开房源。逐套展示返回的完整 roomId，不要只展示 unitNumber。户型使用 layout 7 选 1 枚举（studio/1br/2br/3br/flat/penthouse/villa）；不做收入资格结论。",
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
        description: "按唯一房源编号查询房源详情、月租与公开收入门槛。roomId 必须来自正式房源目录，回复中逐字展示，例如 C02-6A 或 B02。",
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
          "为本轮用户已明确选定的房源创建收入预检草稿，传目录的原始 roomId，不能用前一轮房源或简称；冻结官方门槛，返回确认卡（waitReason=waiting_user）后立即结束本轮等待用户在页面确认和钱包出证。",
        input: RoomIdInput,
        options: { codemode: false },
        execute: (input, context) =>
          Effect.tryPromise({
            try: async () => {
              const roomId = input.roomId.trim()
              const turnId = context.runMessageID ?? String(context.messageID)
              const opKey = `op_${String(context.sessionID)}_${turnId}_${roomId}`
              const resp = await callBackendJson({
                method: "POST",
                path: "/api/requests",
                sessionID: String(context.sessionID),
                idempotencyKey: opKey,
                body: { action: "income_precheck", target: { roomId } },
              })
              const clean = redactObject(resp.body)
              const confirmation = decodeIncomeConfirmation(clean)
              if (Option.isSome(confirmation) && confirmation.value.data.roomId !== roomId) {
                return {
                  content: JSON.stringify({ ok: false, error: { code: "unexpected_room" } }),
                  metadata: { status: resp.status },
                }
              }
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
      if (facilitiesEnabled()) {
        editor.add({
          name: "list_facilities",
          description: "查询指定纽约日期的设施目录、营业规则和停用区间。",
          input: ListFacilitiesInput,
          options: { codemode: false },
          execute: (input, context) => invokeFacilityTool("list_facilities", input, context),
        })
        editor.add({
          name: "find_facility_slots",
          description: "按纽约时间及数字 UTC 偏移查询候选时段，最多显示五条。",
          input: FindFacilitySlotsInput,
          options: { codemode: false },
          execute: (input, context) => invokeFacilityTool("find_facility_slots", input, context),
        })
        editor.add({
          name: "create_facility_booking_request",
          description: "用户明确选择候选并要求预约时，只用 slotOfferId 准备草稿和确认卡。返回确认卡或核对指示后结束本轮。",
          input: BookingInput,
          options: { codemode: false },
          execute: (input, context) => invokeFacilityTool("create_facility_booking_request", input, context),
        })
      }
    })
  }),
})

/** C4: Deterministic execute.before hard-block & execute.after output redaction inside OpenCode core. */
export const GuardPlugin = define({
  id: "zrent.guard",
  effect: Effect.fn("ZRent.GuardPlugin")(function* (ctx) {
    yield* ctx.tool.hook("execute.before", (event) =>
      Effect.gen(function* () {
        if (!ZRENT_S1_ALLOWED_TOOLS.has(event.tool) && !(facilitiesEnabled() && isFacilityTool(event.tool))) {
          return yield* Effect.fail(
            new ToolSchema.Error({
              message: `tool_not_available: 工具 "${event.tool}" 不在 ZRent 白名单内，已被执行边界拦截。`,
            }),
          )
        }
        if (isFacilityTool(event.tool) && (
          !hasOnlyKeys(event.input, facilityArgumentKeys[event.tool]) ||
          ("preferences" in event.input && !hasOnlyKeys(event.input.preferences, ["courtMode"]))
        )) {
          return yield* Effect.fail(new ToolSchema.Error({ message: "invalid_input" }))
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
        if (isFacilityTool(event.tool)) {
          let payload: unknown
          const content = event.result.content
          const text = typeof content === "string" ? content :
            content?.length === 1 && content[0]?.type === "text" ? content[0].text : undefined
          if (text !== undefined) {
            try { payload = JSON.parse(text) } catch { /* use the safe fallback */ }
          }
          event.result = facilityToolResult(event.tool, payload)
          return
        }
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
