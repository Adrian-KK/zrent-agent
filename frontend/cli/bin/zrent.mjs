#!/usr/bin/env node

import { randomUUID } from "node:crypto";
import { createInterface } from "node:readline";
import { parseArgs } from "node:util";
import { commandNames, createTerminalView, report, resolveCommand } from "../lib/terminal.mjs";

const usage = `ZRent 租住助手
用法
  zrent [--api-url <URL>] [--dev-user <账号>] [-r <会话 ID>]

选项
  -r, --resume <会话 ID>   续接已有对话（也可用 --conversation）
  -h, --help              查看启动选项

环境变量
  ZRENT_API_URL     本地产品后端，默认 http://127.0.0.1:8000
  ZRENT_DEV_USER    本地联调账号，默认 demo-renter
  ZRENT_GUI_URL     可选的网页源地址，用于显示浏览器确认链接
  NO_COLOR         关闭界面配色

启动后输入 /help 查看交互命令与快捷键。`;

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
      resume: { type: "string", short: "r" },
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
  if (values.resume !== undefined && values.conversation !== undefined && values.resume !== values.conversation) {
    throw new Error("--resume 和 --conversation 指向了不同的会话。请指定一个会话 ID。");
  }
  return { api, gui, user, conversationId: values.resume ?? values.conversation };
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

async function checkService(api) {
  try {
    const response = await fetch(new URL("/health", api), {
      redirect: "error",
      signal: AbortSignal.timeout(1200),
    });
    if (!response.ok) return false;
    const health = await response.json();
    return health?.ok === true && typeof health.service === "string" && health.service.startsWith("zrent-backend-");
  } catch {
    return false;
  }
}

async function chat({ api, gui, user, conversationId }) {
  const view = createTerminalView();
  const connected = view.interactive && await view.checkConnection(() => checkService(api));
  const terminal = createInterface({
    input: process.stdin,
    output: process.stdout,
    terminal: view.interactive,
    completer: (line) => [commandNames.filter((name) => line.startsWith("/") && name.startsWith(line)), line],
  });
  const restoreTitle = view.setTitle();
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
    view.card(card, gui);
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
      view.waiting();
      if (!conversationId) {
        const response = await request("/api/conversations", { body: {}, timeout: 8_000 });
        const session = await response.json();
        conversationId = session.conversationId;
        if (!conversationId) throw new Error("ZRent 后端未返回会话编号。");
        view.session(conversationId);
      }
      if (run.cancelRequested) {
        view.stopped();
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
            view.delta(data.text);
            break;
          case "card.updated":
            view.endResponse();
            showCard(data);
            break;
          case "run.completed":
            settled = true;
            view.endResponse();
            break;
          case "run.failed":
            settled = true;
            view.endResponse();
            report(`本轮失败（${data.errorCode ?? "runtime_unavailable"}）。`);
            break;
          case "run.cancelled":
            settled = true;
            view.endResponse();
            view.stopped();
            break;
        }
      }
      if (!settled) throw new Error("本轮对话连接已中断。");
    } finally {
      view.endResponse();
      await run.cancel;
      activeRun = undefined;
    }
  }

  function prompt() {
    if (!view.interactive) return;
    view.input();
    terminal.prompt();
  }

  try {
    view.welcome({ user, api, conversationId, connected });
    terminal.setPrompt(view.prompt);
    prompt();
    for await (const line of terminal) {
      const text = line.trim();
      try {
        if (text.startsWith("/")) {
          const input = text.split(/\s/, 1)[0];
          const command = resolveCommand(input);
          const argument = text.slice(input.length).trim();
          if (!command) throw new Error(`未知命令 ${input}。输入 /help 查看交互命令。`);
          if (argument && command !== "/status") throw new Error(`${command} 不接受参数。`);
          if (command === "/exit") break;
          switch (command) {
            case "/help":
              view.help();
              break;
            case "/status": {
              const requestId = argument || latestRequestId;
              if (!requestId) throw new Error("请先发起一笔申请，或输入 /status <申请 ID>。");
              const response = await request(`/api/requests/${encodeURIComponent(requestId)}`, { timeout: 8_000 });
              showCard(await response.json());
              break;
            }
            case "/session":
              view.session(conversationId);
              break;
            case "/new":
              conversationId = undefined;
              latestRequestId = undefined;
              view.newSession();
              break;
          }
        } else if (text) {
          await send(text);
        }
      } catch (error) {
        report(error);
      }
      prompt();
    }
  } finally {
    terminal.close();
    restoreTitle?.();
  }
}

try {
  const options = readOptions();
  if (options) await chat(options);
  else console.log(usage);
} catch (error) {
  report(error);
  process.exitCode = 1;
}
