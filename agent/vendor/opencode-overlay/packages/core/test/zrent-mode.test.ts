import { afterEach, describe, expect, spyOn } from "bun:test"
import { createServer } from "node:http"
import { Effect, Exit, Layer } from "effect"
import { Agent } from "@opencode/core/agent"
import { Bus } from "@opencode/core/bus"
import { AppNodeBuilder } from "@opencode/core/effect/app-node-builder"
import { Flag } from "@opencode/core/flag"
import { Location } from "@opencode/core/location"
import { Permission } from "@opencode/core/permission"
import { PermissionPolicy } from "@opencode/core/permission/policy"
import { PluginHooks } from "@opencode/core/plugin/hooks"
import { AbsolutePath } from "@opencode/core/schema"
import { Skill } from "@opencode/core/skill"
import { Tool } from "@opencode/core/tool"
import { ZRentPlugin } from "@opencode/core/zrent/plugin"
import { Tool as ToolSchema } from "@opencode/schema/tool"
import { Session } from "@opencode/schema/session"
import { SessionMessage } from "@opencode/schema/session-message"
import { LayerNode } from "@opencode/util/effect/layer-node"
import { Global } from "@opencode/util/global"
import { location } from "./fixture/location"
import { testEffect } from "./lib/effect"
import { host } from "./plugin/host"

const testLocation = location({ directory: AbsolutePath.make("/zrent-workspace") })
const locationLayer = Layer.succeed(Location.Service, Location.Service.of(testLocation))
const global = Global.make({ data: "/tmp/zrent-data", config: "/tmp/zrent-config", tmp: "/tmp/zrent-tmp" })
const globalLayer = Layer.succeed(Global.Service, Global.Service.of(global))

const it = testEffect(
  AppNodeBuilder.build(
    LayerNode.group([
      Agent.node,
      Bus.node,
      Flag.node,
      Location.node,
      Permission.node,
      PluginHooks.node,
      Skill.node,
      Tool.node,
    ]),
    [Global.node.replace(globalLayer), Location.node.replace(locationLayer)],
  ) as unknown as Layer.Layer<unknown, never>,
)

describe("OpenCode 2.4.1 ZRENT_MODE=1 Integration (C1-C4)", () => {
  afterEach(() => {
    delete process.env.ZRENT_MODE
    delete process.env.ZRENT_BACKEND_URL
    delete process.env.ZRENT_ENABLE_FACILITIES
  })

  it.effect("registers the three D2 facility tools and filters the model projection when enabled", () =>
    Effect.gen(function* () {
      process.env.ZRENT_ENABLE_FACILITIES = "true"
      const agentSvc = yield* Agent.Service
      const toolSvc = yield* Tool.Service
      const hooks = yield* PluginHooks.Service
      const pluginHost = host({
        agent: {
          get: (id) => agentSvc.get(id),
          list: () => agentSvc.list(),
          transform: (fn) => agentSvc.transform(fn),
          reload: () => Effect.void,
        },
        tool: {
          list: () => Effect.succeed([]),
          transform: (fn) => toolSvc.transform(fn),
          reload: () => Effect.void,
          hook: (name, cb) => hooks.register("tool", name, cb),
        },
      })
      yield* ZRentPlugin.AgentPlugin.effect(pluginHost)
      yield* ZRentPlugin.ToolsPlugin.effect(pluginHost)
      yield* ZRentPlugin.GuardPlugin.effect(pluginHost)
      const selected = yield* agentSvc.select()
      const snap = yield* toolSvc.snapshot(PermissionPolicy.fromRules(selected.info!.permissions))
      expect(snap.definitions.map((definition) => definition.name).sort()).toEqual([
        "create_facility_booking_request", "create_income_check_draft", "find_facility_slots",
        "get_request_status", "get_room", "list_facilities", "search_rooms",
      ])
      expect(selected.info?.steps).toBe(4)

      const fakeFetch = spyOn(globalThis, "fetch").mockResolvedValue(
        Response.json({
          ok: true, contractVersion: "2026-12-03.facilities.v1",
          date: "2026-12-04", items: [], unexpectedField: "omit-me",
        }),
      )
      try {
        const base = {
          sessionID: Session.ID.make("ses_zrent_mock"),
          agent: Agent.ID.make("zrent"),
          messageID: SessionMessage.ID.make("msg_assistant"),
          runMessageID: "msg_zrent_mock",
        }
        const result = yield* snap.execute({
          ...base, call: { type: "tool-call", id: "call_d2", name: "list_facilities", input: {} },
        })
        expect(JSON.stringify(result)).not.toContain("omit-me")
        expect(JSON.stringify(result)).toContain("2026-12-04")
        expect(fakeFetch).toHaveBeenCalledTimes(1)
        expect(String(fakeFetch.mock.calls[0]?.[0])).toContain("/api/internal/agent/facility-tools/list_facilities")
      } finally {
        fakeFetch.mockRestore()
      }
    }),
  )

  it.effect("registers zrent as default primary agent, 3 S1 skills, 4 S1 tools, and hides coding tools", () =>
    Effect.gen(function* () {
      const agentSvc = yield* Agent.Service
      const skillSvc = yield* Skill.Service
      const toolSvc = yield* Tool.Service
      const hooks = yield* PluginHooks.Service

      const pluginHost = host({
        agent: {
          get: (id) => agentSvc.get(id),
          list: () => agentSvc.list(),
          transform: (fn) => agentSvc.transform(fn),
          reload: () => Effect.void,
        },
        tool: {
          list: () => Effect.succeed([]),
          transform: (fn) => toolSvc.transform(fn),
          reload: () => Effect.void,
          hook: (name, cb) => hooks.register("tool", name, cb),
        },
      })

      // Activate ZRent built-in plugins inside real OpenCode 2.4.1 core services
      yield* ZRentPlugin.AgentPlugin.effect(pluginHost)
      yield* ZRentPlugin.SkillsPlugin.effect(pluginHost)
      yield* ZRentPlugin.ToolsPlugin.effect(pluginHost)
      yield* ZRentPlugin.GuardPlugin.effect(pluginHost)

      // 1. Default agent is `zrent`, and Build/Explore/General do not exist
      const selected = yield* agentSvc.select()
      expect(String(selected.id)).toBe("zrent")
      expect(selected.info?.mode).toBe("primary")
      for (const link of ["/payment", "/b02", "/parking", "/reviews", "/status"]) {
        expect(selected.info?.system).toContain(`](${link})`)
      }
      expect(selected.info?.system).toContain("7.22 CCD")
      expect(yield* agentSvc.get(Agent.ID.make("build"))).toBeUndefined()
      expect(yield* agentSvc.get(Agent.ID.make("explore"))).toBeUndefined()

      // 2. Skills contain ONLY the 3 source-registered S1 skills (no opencode/report/AGENTS.md)
      const skillIds = (yield* skillSvc.list()).map((s) => String(s.id))
      expect(skillIds).toEqual(["room_search", "income_precheck", "wallet_verification_guidance"])

      // 3. Tool.snapshot(policy) exposes ONLY the 4 S1 tools and hides any unauthorized tool
      yield* toolSvc.transform((editor) =>
        editor.add({
          name: "shell",
          description: "Forbidden coding shell",
          input: {},
          options: { codemode: false },
          execute: () => Effect.succeed({ content: "should never run" }),
        }),
      )
      const policy = PermissionPolicy.fromRules(selected.info!.permissions)
      const snap = yield* toolSvc.snapshot(policy)
      const advertisedNames = snap.definitions.map((d) => d.name).sort()
      expect(advertisedNames).toEqual([
        "create_income_check_draft",
        "get_request_status",
        "get_room",
        "search_rooms",
      ])
      expect(advertisedNames).not.toContain("shell")

      // 4. execute.before hook hard-blocks forbidden model fields and unauthorized tools
      const baseEvent = {
        codemode: false,
        sessionID: Session.ID.make("ses_zrent_1"),
        agent: Agent.ID.make("zrent"),
        messageID: SessionMessage.ID.make("msg_1"),
        id: ToolSchema.CallID.make("call_1"),
      }
      const blockedShell = yield* Effect.exit(
        hooks.trigger("tool", "execute.before", { ...baseEvent, tool: "shell", input: {} }),
      )
      expect(Exit.isFailure(blockedShell)).toBe(true)

      const blockedField = yield* Effect.exit(
        hooks.trigger("tool", "execute.before", {
          ...baseEvent,
          tool: "create_income_check_draft",
          input: { roomId: "B02", threshold: 1 },
        }),
      )
      expect(Exit.isFailure(blockedField)).toBe(true)

      // 5. execute.after hook strips sensitive keys (proof/challenge/walletAddress)
      const afterEvent = yield* hooks.trigger("tool", "execute.after", {
        ...baseEvent,
        tool: "get_request_status",
        input: { requestId: "req_1" },
        status: "completed",
        result: {
          content: JSON.stringify({
            ok: true,
            requestId: "req_1",
            proof: "RAW_ZK_SECRET",
            challenge: "LEAKED_CHALLENGE",
          }),
          metadata: { walletAddress: "3xLEAK", status: 200 },
        },
      })
      if (afterEvent.status === "completed") {
        expect(String(afterEvent.result.content)).not.toContain("RAW_ZK_SECRET")
        expect(String(afterEvent.result.content)).not.toContain("LEAKED_CHALLENGE")
        expect(afterEvent.result.metadata).toEqual({ status: 200 })
      }
    }),
  )

  it.effect("uses OpenCode tools to read rooms, prepare B02 confirmation, and re-read the same request", () =>
    Effect.gen(function* () {
      const requestId = "req_b02"
      const confirmation = {
        ok: true,
        action: "income_precheck",
        requestId,
        version: 1,
        proofStatus: "not_started",
        businessStatus: "awaiting_confirmation",
        waitReason: "waiting_user",
        nextAction: "open_confirm_card",
        cardRef: { kind: "request", id: requestId },
        data: { roomId: "B02" },
      }
      let draftReply: { status: number; body: object } = { status: 201, body: confirmation }
      const server = createServer((req, res) => {
        if (req.method === "POST" && req.url === "/api/requests") {
          res.writeHead(draftReply.status, { "Content-Type": "application/json" })
          res.end(JSON.stringify(draftReply.body))
          return
        }
        if (req.url === `/api/requests/${requestId}`) {
          res.writeHead(200, { "Content-Type": "application/json" })
          res.end(
            JSON.stringify({
              ...confirmation,
              version: 4,
              proofStatus: "verified",
              businessStatus: "completed",
              waitReason: "none",
              nextAction: "none",
            }),
          )
          return
        }
        res.writeHead(200, { "Content-Type": "application/json" })
        res.end(
          JSON.stringify({
            ok: true,
            items: [{ roomId: "C03", layout: "flat", minimumMonthlyIncome: 33600 }],
            proof: "SHOULD_BE_STRIPPED",
          }),
        )
      })
      yield* Effect.promise(() => new Promise<void>((r) => server.listen(0, "127.0.0.1", r)))
      const port = (server.address() as { port: number }).port
      process.env.ZRENT_BACKEND_URL = `http://127.0.0.1:${port}`

      try {
        const toolSvc = yield* Tool.Service
        const hooks = yield* PluginHooks.Service
        const pluginHost = host({
          tool: {
            list: () => Effect.succeed([]),
            transform: (fn) => toolSvc.transform(fn),
            reload: () => Effect.void,
            hook: (name, cb) => hooks.register("tool", name, cb),
          },
        })
        yield* ZRentPlugin.ToolsPlugin.effect(pluginHost)
        yield* ZRentPlugin.GuardPlugin.effect(pluginHost)

        const snap = yield* toolSvc.snapshot(
          PermissionPolicy.fromRules(
            ["search_rooms", "create_income_check_draft", "get_request_status"].map((action) => ({
              action, resource: "*", effect: "allow",
            })),
          ),
        )
        const result = yield* snap.execute({
          sessionID: Session.ID.make("ses_zrent_http"),
          agent: Agent.ID.make("zrent"),
          messageID: SessionMessage.ID.make("msg_http"),
          call: {
            type: "tool-call",
            id: "call_http",
            name: "search_rooms",
            input: { filters: { layout: "flat" }, limit: 5 },
          },
        })
        const textOut = JSON.stringify(result.content)
        expect(textOut).toContain("C03")
        expect(textOut).not.toContain("SHOULD_BE_STRIPPED")

        const callInSession = (id: string, name: string, input: Record<string, unknown>) =>
          snap.execute({
            sessionID: Session.ID.make("ses_zrent_http"),
            agent: Agent.ID.make("zrent"),
            messageID: SessionMessage.ID.make(`msg_${id}`),
            call: { type: "tool-call", id, name, input },
          })

        for (const [index, reply] of [
          { status: 201, body: confirmation, shouldPause: true },
          { status: 200, body: confirmation, shouldPause: true },
          { status: 403, body: { ...confirmation, ok: false }, shouldPause: false },
          { status: 201, body: { ...confirmation, data: { roomId: "C02-6A" } }, shouldPause: false },
          {
            status: 201,
            body: { ...confirmation, cardRef: { kind: "request", id: "req_other" } },
            shouldPause: false,
          },
        ].entries()) {
          draftReply = reply
          const draft = yield* callInSession(`draft_${index}`, "create_income_check_draft", { roomId: "B02" })
          expect(draft.metadata?.zrentPauseTurn === true).toBe(reply.shouldPause)
          if (reply.shouldPause) expect(JSON.stringify(draft.content)).toContain(requestId)
        }

        const fresh = yield* callInSession("resume", "get_request_status", { requestId })
        expect(JSON.stringify(fresh.content)).toContain(requestId)
        expect(JSON.stringify(fresh.content)).toContain("verified")
        expect(fresh.metadata?.zrentPauseTurn).toBeUndefined()

        // Also prove snap.execute rejects forbidden input via GuardPlugin execute.before
        const forbiddenRun = yield* Effect.exit(
          snap.execute({
            sessionID: Session.ID.make("ses_zrent_http"),
            agent: Agent.ID.make("zrent"),
            messageID: SessionMessage.ID.make("msg_http_2"),
            call: {
              type: "tool-call",
              id: "call_bad",
              name: "search_rooms",
              input: { userId: "spoofed_bob" },
            },
          }),
        )
        expect(Exit.isFailure(forbiddenRun)).toBe(true)
      } finally {
        server.close()
      }
    }),
  )
})
