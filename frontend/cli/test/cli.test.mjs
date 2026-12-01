import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { createServer } from "node:http";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const entry = fileURLToPath(new URL("../bin/zrent.mjs", import.meta.url));

async function runCLI(args, input = "") {
  const child = spawn(process.execPath, [entry, ...args], {
    env: { ...process.env, ZRENT_GUI_URL: "http://127.0.0.1:5173" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  const out = [];
  const err = [];
  child.stdout.on("data", (value) => out.push(value));
  child.stderr.on("data", (value) => err.push(value));
  child.stdin.end(input);
  const [status] = await once(child, "close");
  return { status, stdout: Buffer.concat(out).toString(), stderr: Buffer.concat(err).toString() };
}

test("interactive CLI keeps a conversation and can find its last application", async () => {
  const requestId = "req_b02";
  const routes = [];
  const prompts = [];
  const renterHeaders = [];
  const card = {
    requestId,
    businessStatus: "awaiting_confirmation",
    proofStatus: "not_started",
    verificationUrl: "/verify/req_b02",
    nextAction: "open_confirm_card",
  };
  const server = createServer(async (request, response) => {
    routes.push(request.url);
    renterHeaders.push(request.headers["x-zrent-user-id"]);
    if (request.url === "/api/conversations/conv_b02/runs") {
      const chunks = [];
      for await (const chunk of request) chunks.push(chunk);
      prompts.push(JSON.parse(Buffer.concat(chunks)));
      const event = (name, payload) => `event: ${name}\r\ndata: ${JSON.stringify(payload)}\r\n\r\n`;
      response.writeHead(200, { "Content-Type": "text/event-stream" });
      response.end(
        event("run.started", { runId: "run_test" }) +
        event("message.delta", { text: "\u001b[32m请查看" }) +
        event("message.delta", { text: "申请\u001b[0m\u0007" }) +
        event("card.updated", card) +
        event("run.completed", { status: "waiting" }),
      );
      return;
    }
    response.writeHead(200, { "Content-Type": "application/json" });
    response.end(JSON.stringify(request.url === "/api/conversations" ? { conversationId: "conv_b02" } : {
      ...card,
      businessStatus: "awaiting_proof",
      proofStatus: "awaiting_proof",
      nextAction: "open_wallet",
    }));
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const result = await runCLI(
      ["--api-url", `http://127.0.0.1:${server.address().port}`, "--dev-user", "test-renter"],
      "帮我给 B02 做预检\n继续查原申请\n/status\n/exit\n",
    );
    assert.equal(result.status, 0, result.stderr);
    assert.equal(result.stderr, "");
    assert.deepEqual(routes, [
      "/api/conversations",
      "/api/conversations/conv_b02/runs",
      "/api/conversations/conv_b02/runs",
      "/api/requests/req_b02",
    ]);
    assert.deepEqual(renterHeaders, Array(4).fill("test-renter"));
    assert.deepEqual(prompts.map((prompt) => prompt.text), ["帮我给 B02 做预检", "继续查原申请"]);
    assert.ok(prompts.every((prompt) => prompt.stream === true));
    assert.notEqual(prompts[0].clientMessageId, prompts[1].clientMessageId);
    assert.match(result.stdout, /会话 conv_b02/);
    assert.match(result.stdout, /请查看申请\n申请 req_b02/);
    assert.match(result.stdout, /办理 +等待确认/);
    assert.match(result.stdout, /证明 +尚未开始/);
    assert.match(result.stdout, /浏览器钱包 +http:\/\/127\.0\.0\.1:5173\/verify\/req_b02/);
    assert.match(result.stdout, /浏览器确认 +http:\/\/127\.0\.0\.1:5173\/verify\/req_b02/);
    assert.doesNotMatch(result.stdout, /[\u001b\u0007]/);
  } finally {
    await new Promise((resolve) => server.close(resolve));
  }
});

test("session and help commands work locally and unknown commands never reach chat", async () => {
  const result = await runCLI(["-r", "conv_example"], "/session\n/?\n/typo\n/new\n/session\n/status\n/quit\n");
  assert.equal(result.status, 0);
  assert.equal(result.stdout.match(/会话 conv_example/g)?.length, 2);
  assert.match(result.stdout, /交互命令/);
  assert.match(result.stdout, /Tab.*补全斜杠命令/);
  assert.match(result.stdout, /已开始新对话/);
  assert.match(result.stdout, /发送第一条消息后创建会话/);
  assert.equal(result.stderr.trim(),
    "未知命令 /typo。输入 /help 查看交互命令。\n请先发起一笔申请，或输入 /status <申请 ID>。");
});

test("help works without a service and dev identity stays on loopback", async () => {
  const help = await runCLI(["--help"]);
  assert.equal(help.status, 0);
  assert.match(help.stdout, /ZRent 租住助手/);
  const outside = await runCLI(["--api-url", "https://example.com"]);
  assert.equal(outside.status, 1);
  assert.match(outside.stderr, /只支持连接本机/);
});
