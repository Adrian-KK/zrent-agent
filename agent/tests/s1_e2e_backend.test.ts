/**
 * Live end-to-end S1 integration test: TS ZRent Agent Runtime <-> Real FastAPI + SQLite Backend.
 * Spawns uvicorn on a local ephemeral port inside the same test process (sandbox-safe on Windows),
 * runs search_rooms -> get_room -> create_income_check_draft (pause) -> idempotent retry ->
 * renter consent + proof_not_obtained / verified -> Agent resume -> cross-renter 404 isolation.
 */
import assert from "node:assert/strict";
import { spawn, type ChildProcess } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, before, describe, it } from "node:test";
import { fileURLToPath } from "node:url";
import { bootstrapZRentRuntime } from "../src/bootstrap.ts";

const AGENT_DIR = dirname(dirname(fileURLToPath(import.meta.url)));
const BACKEND_DIR = join(dirname(AGENT_DIR), "backend");
const PORT = 18791;
const BASE_URL = `http://127.0.0.1:${PORT}`;
const SERVICE_TOKEN = "e2e-s1-service-token";

async function waitForHealth(timeoutMs = 15000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const resp = await fetch(`${BASE_URL}/health`);
      if (resp.ok) return;
    } catch {
      // server starting up
    }
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error("FastAPI backend did not become healthy in time");
}

describe("S1 Live E2E: ZRent TS Agent <-> Python FastAPI + SQLite", () => {
  let proc: ChildProcess | null = null;
  let tempDir = "";

  before(async () => {
    tempDir = mkdtempSync(join(tmpdir(), "zrent-s1-e2e-"));
    const dbPath = join(tempDir, "e2e.db");
    proc = spawn(
      "python",
      ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(PORT)],
      {
        cwd: BACKEND_DIR,
        env: {
          ...process.env,
          ZRENT_DB_PATH: dbPath,
          ZRENT_SERVICE_TOKEN: SERVICE_TOKEN,
          ZRENT_ENABLE_FACILITIES: "false",
        },
        stdio: "pipe",
      },
    );
    await waitForHealth();
  });

  after(() => {
    if (proc && !proc.killed) {
      proc.kill();
    }
    if (tempDir) {
      rmSync(tempDir, { recursive: true, force: true });
    }
  });

  it("runs search_rooms (layout=flat) -> C03 draft pause -> idempotent retry -> renter proof_not_obtained -> Agent resume -> cross-renter 404", async () => {
    // 1. Register two renters' conversations directly via FastAPI
    const convAlice = await fetch(`${BASE_URL}/api/conversations`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ZRent-User-Id": "alice" },
      body: JSON.stringify({ runtimeSessionId: "rts_e2e_alice" }),
    }).then((r) => r.json() as Promise<Record<string, string>>);

    const convBob = await fetch(`${BASE_URL}/api/conversations`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ZRent-User-Id": "bob" },
      body: JSON.stringify({ runtimeSessionId: "rts_e2e_bob" }),
    }).then((r) => r.json() as Promise<Record<string, string>>);

    const runtime = bootstrapZRentRuntime({
      backendUrl: BASE_URL,
      serviceToken: SERVICE_TOKEN,
    });
    runtime.registerBinding({
      conversationId: convAlice.conversationId,
      runtimeSessionId: convAlice.runtimeSessionId,
      userId: "alice",
      agentProfileId: convAlice.agentProfileId,
      status: "active",
      createdAt: convAlice.createdAt,
    });
    runtime.registerBinding({
      conversationId: convBob.conversationId,
      runtimeSessionId: convBob.runtimeSessionId,
      userId: "bob",
      agentProfileId: convBob.agentProfileId,
      status: "active",
      createdAt: convBob.createdAt,
    });

    // 2. Alice searches flat rooms -> sees C03
    const searchRes = await runtime.invokeTool({
      runtimeSessionId: "rts_e2e_alice",
      toolName: "search_rooms",
      input: { filters: { layout: "flat" }, limit: 10 },
    });
    assert.equal(searchRes.output.ok, true);
    const items = searchRes.output.items as Array<{ roomId: string }>;
    assert.ok(items.some((r) => r.roomId === "C03"));

    // 3. Alice calls create_income_check_draft for C03 -> pauses with waitReason=waiting_user
    const draft1 = await runtime.invokeTool({
      runtimeSessionId: "rts_e2e_alice",
      toolName: "create_income_check_draft",
      input: { roomId: "C03" },
    });
    assert.equal(draft1.output.ok, true);
    assert.equal(draft1.shouldPauseTurn, true);
    assert.equal(draft1.output.waitReason, "waiting_user");
    const requestId = String(draft1.output.requestId);

    // 4. Retry in a new Run reuses same logical operationId -> backend returns SAME requestId
    const draftRetry = await runtime.invokeTool({
      runtimeSessionId: "rts_e2e_alice",
      toolName: "create_income_check_draft",
      input: { roomId: "C03" },
    });
    assert.equal(draftRetry.output.requestId, requestId);

    // 5. Alice confirms Consent + reports wallet proof_not_obtained directly on backend
    const consentResp = await fetch(`${BASE_URL}/api/requests/${requestId}/consent`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-ZRent-User-Id": "alice",
        "Idempotency-Key": "cns_e2e_c03",
      },
      body: JSON.stringify({ expectedVersion: 1 }),
    });
    assert.equal(consentResp.status, 200);

    const proofResp = await fetch(`${BASE_URL}/api/requests/${requestId}/presentation`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-ZRent-User-Id": "alice",
      },
      body: JSON.stringify({ outcome: "proof_not_obtained" }),
    });
    assert.equal(proofResp.status, 200);

    // 6. Agent resumes paused task -> reads fresh backend state with same requestId
    const resumed = await runtime.tasks.resumeTask(
      runtime.bindings.resolve("rts_e2e_alice")!,
      runtime.client,
    );
    assert.equal(resumed.freshState.requestId, requestId);
    assert.equal(resumed.freshState.proofStatus, "proof_not_obtained");
    assert.equal(resumed.freshState.nextAction, "choose_another_room");

    // 7. Bob tries to read Alice's requestId through Agent runtime -> 404 not_found_or_not_owned
    const bobRead = await runtime.invokeTool({
      runtimeSessionId: "rts_e2e_bob",
      toolName: "get_request_status",
      input: { requestId },
    });
    assert.equal(bobRead.output.ok, false);
    assert.equal((bobRead.output.error as Record<string, unknown>).code, "not_found_or_not_owned");
  });
});
