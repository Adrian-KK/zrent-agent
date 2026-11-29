#!/usr/bin/env node

import { randomUUID } from "node:crypto";
import { createInterface } from "node:readline";
import { parseArgs, stripVTControlCharacters } from "node:util";

const usage = `ZRent 租住助手
用法
  zrent [--api-url <URL>] [--dev-user <账号>] [--conversation <会话 ID>]

环境变量
  ZRENT_API_URL     本地产品后端，默认 http://127.0.0.1:8000
  ZRENT_DEV_USER    本地联调账号，默认 demo-renter
  ZRENT_GUI_URL     可选的网页源地址，用于显示浏览器确认链接

交互命令
  /status [申请 ID]   查询最近一笔或指定申请
  /help              显示命令
  /exit              退出
  Ctrl+C             停止当前轮次，空闲时退出
`;

function print(value = "") {
  console.log(stripVTControlCharacters(String(value)));
}

function report(error) {
  console.error(stripVTControlCharacters(error instanceof Error ? error.message : String(error)));
}

function origin(value, setting) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error(`${setting} 需要有效的 HTTP 地址。`);
  }
  if (!["http:", "https:"].includes(url.protocol) || url.username || url.password ||
      url.pathname !== "/" || url.search || url.hash) {
    throw new Error(`${setting} 需要 HTTP 源地址，例如 http://127.0.0.1:8000。`);
  }
  return url;
}

function readOptions() {
  const { values } = parseArgs({
    options: {
      help: { type: "boolean", short: "h" },
      "api-url": { type: "string" },
      "dev-user": { type: "string" },
      conversation: { type: "string" },
    },
  });
  if (values.help) return null;

  const api = origin(values["api-url"] ?? process.env.ZRENT_API_URL ?? "http://127.0.0.1:8000", "ZRENT_API_URL");
  if (!["127.0.0.1", "localhost", "[::1]"].includes(api.hostname)) {
    throw new Error("本地联调身份只支持连接本机 ZRent 后端。");
  }
  const user = (values["dev-user"] ?? process.env.ZRENT_DEV_USER ?? "demo-renter").trim();
  if (!/^[A-Za-z0-9._-]{1,128}$/.test(user)) {
    throw new Error("本地账号可使用字母、数字、点、下划线和短横线。");
  }
  const gui = process.env.ZRENT_GUI_URL ? origin(process.env.ZRENT_GUI_URL, "ZRENT_GUI_URL") : null;
  return { api, gui, user, conversationId: values.conversation };
}

async function* readEvents(body) {
  let buffer = "";
  for await (const text of body.pipeThrough(new TextDecoderStream())) {
    buffer += text;
    for (let delimiter = /\r?\n\r?\n/.exec(buffer); delimiter; delimiter = /\r?\n\r?\n/.exec(buffer)) {
      const block = buffer.slice(0, delimiter.index);
      buffer = buffer.slice(delimiter.index + delimiter[0].length);
      const lines = block.split(/\r?\n/);
      const event = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
      const data = lines.filter((line) => line.startsWith("data:")).map((line) => line.slice(5).trimStart());
      if (event && data.length) {
        let payload;
        try {
          payload = JSON.parse(data.join("\n"));
        } catch {
          throw new Error("ZRent 后端返回的对话事件格式异常。");
        }
        yield { event, data: payload };
      }
    }
    if (buffer.length > 64 * 1024) throw new Error("ZRent 后端返回的事件过大。");
  }
}

async function chat({ api, gui, user, conversationId }) {
  const terminal = createInterface({ input: process.stdin, output: process.stdout });
  let activeRun;
  let latestRequestId;

  async function request(path, { body, timeout = 45_000 } = {}) {
    let response;
    try {
      response = await fetch(new URL(path, api), {
        method: body === undefined ? "GET" : "POST",
        headers: { "X-ZRent-User-Id": user, "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
        redirect: "error",
        signal: AbortSignal.timeout(timeout),
      });
    } catch (error) {
      const message = error.name === "TimeoutError"
        ? "ZRent 后端响应超时。"
        : `无法连接 ZRent 后端 ${api.origin}。请先启动本地服务。`;
      throw new Error(message, { cause: error });
    }
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      throw new Error(payload?.error?.message ?? `ZRent 后端返回 HTTP ${response.status}。`);
    }
    return response;
  }

  function showCard(card) {
    latestRequestId = card.requestId;
    print(`申请 ${card.requestId} · ${card.businessStatus} · ${card.proofStatus}`);
    if (card.nextAction === "open_confirm_card" && /^\/verify\/[A-Za-z0-9_-]+$/.test(card.verificationUrl)) {
      const url = gui ? new URL(card.verificationUrl, gui).href : card.verificationUrl;
      print(`浏览器确认 ${url}`);
    }
  }

  function cancelWhenReady(run) {
    if (!run.cancelRequested || !run.id || run.cancel) return;
    const path = `/api/conversations/${encodeURIComponent(conversationId)}/runs/${encodeURIComponent(run.id)}/cancel`;
    run.cancel = request(path, { body: {}, timeout: 8_000 }).then((response) => response.json()).catch(report);
  }

  terminal.on("SIGINT", () => {
    if (activeRun) {
      activeRun.cancelRequested = true;
      cancelWhenReady(activeRun);
    } else {
      terminal.close();
    }
  });

  async function send(text) {
    const run = { id: null, cancel: null, cancelRequested: false };
    activeRun = run;
    try {
      if (!conversationId) {
        const response = await request("/api/conversations", { body: {}, timeout: 8_000 });
        const session = await response.json();
        conversationId = session.conversationId;
        if (!conversationId) throw new Error("ZRent 后端未返回会话编号。");
        print(`会话 ${conversationId}`);
      }
      if (run.cancelRequested) {
        print("已停止本轮。");
        return;
      }
      const path = `/api/conversations/${encodeURIComponent(conversationId)}/runs`;
      const response = await request(path, { body: { clientMessageId: randomUUID(), text, stream: true } });
      if (!response.headers.get("content-type")?.includes("text/event-stream") || !response.body) {
        throw new Error("ZRent 后端未返回对话事件流。请检查本地 Agent 对话服务是否已接通。");
      }
      let settled = false;
      for await (const { event, data } of readEvents(response.body)) {
        switch (event) {
          case "run.started":
            run.id = data.runId;
            cancelWhenReady(run);
            break;
          case "message.delta":
            print(data.text);
            break;
          case "card.updated":
            showCard(data);
            break;
          case "run.completed":
            settled = true;
            break;
          case "run.failed":
            settled = true;
            report(`本轮失败（${data.errorCode ?? "runtime_unavailable"}）。`);
            break;
          case "run.cancelled":
            settled = true;
            print("已停止本轮。");
            break;
        }
      }
      if (!settled) throw new Error("本轮对话连接已中断。");
    } finally {
      await run.cancel;
      activeRun = undefined;
    }
  }

  print(`ZRent 租住助手 · 本地账号 ${user}`);
  if (conversationId) print(`会话 ${conversationId}`);
  print("输入租住问题开始，/help 查看命令。");
  terminal.setPrompt("zrent> ");
  if (process.stdin.isTTY) terminal.prompt();
  try {
    for await (const line of terminal) {
      const text = line.trim();
      if (text === "/exit") break;
      try {
        if (text === "/help") {
          print(usage);
        } else if (/^\/status(?:\s|$)/.test(text)) {
          const requestId = text.slice("/status".length).trim() || latestRequestId;
          if (!requestId) throw new Error("请先发起一笔申请，或输入 /status <申请 ID>。");
          const response = await request(`/api/requests/${encodeURIComponent(requestId)}`, { timeout: 8_000 });
          showCard(await response.json());
        } else if (text) {
          await send(text);
        }
      } catch (error) {
        report(error);
      }
      if (process.stdin.isTTY) terminal.prompt();
    }
  } finally {
    terminal.close();
  }
}

try {
  const options = readOptions();
  if (options) await chat(options);
  else print(usage);
} catch (error) {
  report(error);
  process.exitCode = 1;
}
