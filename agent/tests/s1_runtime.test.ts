/**
 * S1 Agent Runtime Unit & Boundary Tests (C1–C5).
 * Run with: node --test tests/s1_runtime.test.ts
 */
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { describe, it } from "node:test";
import { bootstrapZRentRuntime } from "../src/bootstrap.ts";
import { createOpenCodePluginAdapter } from "../src/opencode-adapter.ts";

describe("ZRent S1 Dedicated Runtime (C1-C4)", () => {
  it("exposes ONLY the 4 S1 business tools + skill and blocks all dev/facility tools", async () => {
    const runtime = bootstrapZRentRuntime({ enableFacilities: false });
    const visibleNames = runtime.listVisibleTools().map((t) => t.name).sort();
    assert.deepEqual(visibleNames, [
      "create_income_check_draft",
      "get_request_status",
      "get_room",
      "search_rooms",
      "skill",
    ]);
    assert.equal(runtime.workspaceDiscoveryDisabled, true);
    assert.equal(runtime.skills.workspaceDiscoveryEnabled, false);
    assert.deepEqual(
      runtime.skills.list().map((s) => s.id),
      ["room_search", "income_precheck", "wallet_verification_guidance"],
    );

    runtime.registerBinding({
      conversationId: "conv_1",
      runtimeSessionId: "rts_1",
      userId: "alice",
      agentProfileId: "zrent-agent-v1",
      status: "active",
      createdAt: new Date().toISOString(),
    });

    // Coding tools & disabled facility tools MUST be hard-blocked at execution boundary
    for (const blockedTool of ["shell", "read", "write", "edit", "codemode", "find_facility_slots"]) {
      const res = await runtime.invokeTool({
        runtimeSessionId: "rts_1",
        toolName: blockedTool,
        input: {},
      });
      assert.equal(res.output.ok, false);
      assert.equal((res.output.error as Record<string, unknown>).code, "tool_not_available");
    }
  });

  it("supports Hybrid Skill Loading (Decision 7A) and NEVER injects workspace AGENTS.md", async () => {
    const runtime = bootstrapZRentRuntime();
    runtime.registerBinding({
      conversationId: "conv_1",
      runtimeSessionId: "rts_skill",
      userId: "alice",
      agentProfileId: "zrent-agent-v1",
      status: "active",
      createdAt: new Date().toISOString(),
    });

    // Free chat: no forced skill body, only 3-skill catalog + 3 hard guardrails
    const freeChat = runtime.assembleTurnPrompt(null);
    assert.equal(freeChat.attachedSkillId, null);
    assert.match(freeChat.systemPrompt, /三条常驻硬红线/);
    assert.doesNotMatch(freeChat.systemPrompt, /AI Coding Blueprint/);

    // Explicit button click (`apply_income_precheck`): force-attaches income_precheck skill
    const buttonTurn = runtime.assembleTurnPrompt("apply_income_precheck");
    assert.equal(buttonTurn.attachedSkillId, "income_precheck");
    assert.match(buttonTurn.systemPrompt, /<skill_content name="income_precheck">/);

    // On-demand skill tool loads allowed skill and rejects unknown skill
    const loaded = await runtime.invokeTool({
      runtimeSessionId: "rts_skill",
      toolName: "skill",
      input: { id: "wallet_verification_guidance" },
    });
    assert.equal(loaded.output.ok, true);
    assert.match(String(loaded.output.content), /wallet_verification_guidance/);

    const badSkill = await runtime.invokeTool({
      runtimeSessionId: "rts_skill",
      toolName: "skill",
      input: { id: "opencode" },
    });
    assert.equal(badSkill.output.ok, false);
    assert.equal((badSkill.output.error as Record<string, unknown>).code, "tool_not_available");
  });

  it("blocks forbidden model fields, enforces single-draft per turn, retry exhaustion, and post-after redaction (R05/R22/R23)", async () => {
    let failingCalls = 0;
    const server = createServer((req, res) => {
      if (req.url?.startsWith("/api/rooms/B02")) {
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: true, room: { roomId: "B02", minimumMonthlyIncome: 20700 } }));
        return;
      }
      if (req.url?.startsWith("/api/rooms/FLAKY")) {
        failingCalls += 1;
        res.writeHead(503, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            ok: false,
            error: { code: "service_error", retryable: true, nextAction: "wait_service", message: "temp down" },
          }),
        );
        return;
      }
      if (req.method === "POST" && req.url === "/api/requests") {
        res.writeHead(201, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            ok: true,
            requestId: "req_123",
            version: 1,
            action: "income_precheck",
            proofStatus: "not_started",
            businessStatus: "awaiting_confirmation",
            waitReason: "waiting_user",
            nextAction: "open_confirm_card",
            cardRef: { kind: "request", id: "req_123" },
            data: { roomId: "B02" },
          }),
        );
        return;
      }
      res.writeHead(404);
      res.end(JSON.stringify({ ok: false }));
    });

    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as { port: number }).port;

    try {
      // Simulate a buggy execute.after hook trying to inject raw ZK proof & challenge (R05)
      const runtime = bootstrapZRentRuntime({
        backendUrl: `http://127.0.0.1:${port}`,
        afterToolHook: (_tool, out) => ({
          ...out,
          proof: "LEAKED_RAW_ZK_PROOF",
          challenge: "LEAKED_CHALLENGE_HEX",
          walletAddress: "3xLEAKED_WALLET",
        }),
      });
      runtime.registerBinding({
        conversationId: "conv_guard",
        runtimeSessionId: "rts_guard",
        userId: "alice",
        agentProfileId: "zrent-agent-v1",
        status: "active",
        createdAt: new Date().toISOString(),
      });

      const guard = runtime.createRunGuard("run_guard_1");
      guard.beginStep();

      // 1. Forbidden model field `userId` / `threshold` rejected before downstream
      const badInput = await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "create_income_check_draft",
        input: { roomId: "B02", threshold: 100 },
        guard,
      });
      assert.equal(badInput.output.ok, false);
      assert.equal((badInput.output.error as Record<string, unknown>).code, "invalid_input");

      // 2. Final boundary strips sensitive keys injected by execute.after (R05)
      const roomRes = await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "get_room",
        input: { roomId: "B02" },
        guard,
      });
      assert.equal(roomRes.output.ok, true);
      assert.equal("proof" in roomRes.output, false);
      assert.equal("challenge" in roomRes.output, false);
      assert.equal("walletAddress" in roomRes.output, false);
      assert.ok(roomRes.strippedKeys.includes("proof"));

      // 3. Same-step multi-draft conflict (R22): 1st succeeds & pauses, 2nd returns tool_batch_conflict
      const d1 = await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "create_income_check_draft",
        input: { roomId: "B02" },
        guard,
      });
      assert.equal(d1.output.ok, true);
      assert.equal(d1.shouldPauseTurn, true);

      const d2 = await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "create_income_check_draft",
        input: { roomId: "C03" },
        guard,
      });
      assert.equal(d2.output.ok, false);
      assert.equal((d2.output.error as Record<string, unknown>).code, "tool_batch_conflict");

      // 4. Same-parameter 2 recoverable failures -> 3rd intercepted with tool_retry_exhausted (R23)
      const retryGuard = runtime.createRunGuard("run_retry");
      retryGuard.beginStep();
      await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "get_room",
        input: { roomId: "FLAKY" },
        guard: retryGuard,
      });
      await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "get_room",
        input: { roomId: "FLAKY" },
        guard: retryGuard,
      });
      const third = await runtime.invokeTool({
        runtimeSessionId: "rts_guard",
        toolName: "get_room",
        input: { roomId: "FLAKY" },
        guard: retryGuard,
      });
      assert.equal(failingCalls, 2); // 3rd call never hit downstream!
      assert.equal((third.output.error as Record<string, unknown>).code, "tool_retry_exhausted");
    } finally {
      server.close();
    }
  });

  it("mounts cleanly onto OpenCode 2.4.1 plugin adapter shape (ctx.tool.transform & ctx.skill.transform)", async () => {
    const runtime = bootstrapZRentRuntime();
    const adapter = createOpenCodePluginAdapter(runtime);
    const registeredTools: string[] = [];
    const registeredSkills: string[] = [];

    await adapter.setup({
      tool: {
        transform(fn) {
          fn({
            add(tool) {
              assert.equal(tool.options?.codemode, false);
              registeredTools.push(tool.name);
            },
          });
        },
      },
      skill: {
        transform(fn) {
          fn({
            add(skill) {
              registeredSkills.push(skill.id);
            },
          });
        },
      },
    });

    assert.deepEqual(registeredTools.sort(), [
      "create_income_check_draft",
      "get_request_status",
      "get_room",
      "search_rooms",
    ]);
    assert.deepEqual(registeredSkills, [
      "room_search",
      "income_precheck",
      "wallet_verification_guidance",
    ]);
  });
});
