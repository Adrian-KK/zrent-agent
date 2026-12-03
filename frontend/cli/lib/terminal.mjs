import { clearLine, cursorTo } from "node:readline";
import { stripVTControlCharacters } from "node:util";

export const commands = [
  ["/help", "", "查看命令与快捷键", ["/h", "/?"]],
  ["/status", " [申请 ID]", "查看最近一笔或指定申请", []],
  ["/session", "", "查看当前会话 ID", []],
  ["/new", "", "开始新对话", []],
  ["/exit", "", "退出", ["/quit"]],
];

export const commandNames = commands.flatMap(([name, , , aliases]) => [name, ...aliases]);

export function resolveCommand(input) {
  return commands.find(([name, , , aliases]) => name === input || aliases.includes(input))?.[0];
}

const businessLabels = {
  draft: "草稿",
  awaiting_confirmation: "等待确认",
  awaiting_proof: "等待提交证明",
  processing: "处理中",
  completed: "已完成",
  confirmed: "已确认",
  published: "已发布",
  cancelled: "已取消",
  slot_conflict: "时段冲突",
  stale_version: "申请版本已更新",
  expired: "已过期",
  failed: "处理失败",
};

const proofLabels = {
  not_required: "无需证明",
  not_started: "尚未开始",
  awaiting_proof: "等待提交",
  verifying: "验证中",
  verified: "已验证",
  proof_not_obtained: "未取得证明",
  user_cancelled: "用户已取消",
  expired: "已过期",
  verification_failed: "验证失败",
  service_error: "验证服务异常",
};

const house = [
  "   ╱╲   ",
  "  ╱  ╲  ",
  " ╱────╲ ",
  " │ ┌┐ │ ",
  " └─┘└─┘ ",
];

function safeText(value) {
  return stripVTControlCharacters(String(value)).replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
}

export function createTerminalView() {
  const interactive = Boolean(process.stdin.isTTY && process.stdout.isTTY);
  const styled = interactive && process.env.TERM !== "dumb";
  const color = styled && !Object.hasOwn(process.env, "NO_COLOR");
  const tone = (code, text) => color ? `\x1b[${code}m${text}\x1b[0m` : text;
  const accent = (text) => tone("1;33", text);
  const muted = (text) => tone("90", text);
  const write = (text) => process.stdout.write(text);
  const line = (text = "") => write(`${text}\n`);
  const indent = (text) => line(`${interactive ? "  " : ""}${muted("│")}  ${text}`);
  let responseOpen = false;
  let responseAtLineEnd = true;

  return {
    interactive,
    prompt: styled ? `  ${accent("›")} ` : "zrent> ",
    setTitle() {
      if (!styled || process.platform !== "win32") return;
      const previous = process.title;
      process.title = "ZRent · 租住助手";
      return () => { process.title = previous; };
    },
    async checkConnection(probe) {
      let showing = false;
      const timer = styled ? setTimeout(() => {
        showing = true;
        write(`  ${accent("◇")}  连接本地服务…`);
      }, 150) : undefined;
      try {
        return await probe();
      } finally {
        clearTimeout(timer);
        if (showing) {
          cursorTo(process.stdout, 0);
          clearLine(process.stdout, 0);
        }
      }
    },
    welcome({ user, api, conversationId, connected }) {
      if (!interactive) {
        line(`ZRent 租住助手 · 本地账号 ${safeText(user)}`);
        if (conversationId) line(`会话 ${safeText(conversationId)}`);
        line("输入租住问题开始，/help 查看命令。");
        return;
      }
      const columns = process.stdout.columns || 80;
      line();
      if (styled && columns >= 34) {
        const wordmark = ["", accent("ZRent"), "租住助手", "", ""];
        house.forEach((row, index) => line(`  ${accent(row)}  ${wordmark[index]}`.trimEnd()));
      } else {
        line(`  ${accent("⌂ ZRent")}  租住助手`);
      }
      line();
      line(connected ? `  ${tone("32", "●")}  本地接口在线` : `  ${accent("◇")}  本地接口未连通`);
      line(`     ${safeText(api.origin)}`);
      line(`     账号  ${safeText(user)}`);
      if (conversationId) line(`     会话  ${safeText(conversationId)}`);
      if (!connected) line("     启动本地后端后即可提问");
      line();
      line("  试问  帮我给 B02 发起收入预检");
      if (!styled) {
        line("  /help 查看命令");
        line();
      }
    },
    input() {
      if (!styled) return;
      line();
      const columns = Math.min(process.stdout.columns || 80, 58);
      if (columns >= 24) {
        line(`  ${accent("提问")}  ${muted("─".repeat(columns - 22))}  ${muted("/help · Tab")}`);
      }
    },
    help() {
      line(accent("交互命令"));
      for (const [name, syntax, description, aliases] of commands) {
        const label = [name + syntax, ...aliases].join(", ");
        const extraColumns = syntax ? 2 : 0; // The two Chinese characters in [申请 ID] each use two columns.
        line(`  ${label.padEnd(22 - extraColumns)}${description}`);
      }
      line();
      line(accent("快捷键"));
      if (styled || !interactive) {
        line("  Tab                   补全斜杠命令，连按两次列出候选");
        line("  ↑ / ↓                 浏览本次启动的输入历史");
      }
      line("  Ctrl+C                停止当前对话轮次，空闲时退出");
      line("  Ctrl+D                退出");
    },
    session(conversationId) {
      line(conversationId ? `会话 ${safeText(conversationId)}` : "发送第一条消息后创建会话。");
    },
    newSession() {
      line("已开始新对话。发送消息后创建会话。");
    },
    waiting() {
      if (interactive) line(`  ${accent("◇")}  正在处理…  ${muted("Ctrl+C 停止本轮")}`);
    },
    delta(value) {
      const text = safeText(value);
      if (!text) return;
      if (!responseOpen && interactive) {
        line();
        line(`  ${accent("⌂ ZRent")}`);
      }
      write(text);
      responseOpen = true;
      responseAtLineEnd = text.endsWith("\n");
    },
    endResponse() {
      if (responseOpen && !responseAtLineEnd) line();
      responseOpen = false;
    },
    card(card, gui) {
      if (interactive) line();
      const heading = `申请 ${safeText(card.requestId)}`;
      line(accent(interactive ? `  ▰  ${heading}` : heading));
      const business = Object.hasOwn(businessLabels, card.businessStatus) ? businessLabels[card.businessStatus] : card.businessStatus;
      const proof = Object.hasOwn(proofLabels, card.proofStatus) ? proofLabels[card.proofStatus] : card.proofStatus;
      indent(`办理  ${safeText(business)}`);
      indent(`证明  ${safeText(proof)}`);

      const wallet = card.nextAction === "open_wallet";
      if ((wallet || card.nextAction === "open_confirm_card") &&
          /^\/verify\/[A-Za-z0-9_-]+$/.test(card.verificationUrl)) {
        const url = gui ? new URL(card.verificationUrl, gui).href : card.verificationUrl;
        indent(`${wallet ? "浏览器钱包" : "浏览器确认"}  ${url}`);
        if (!gui && interactive) indent(muted("设置 ZRENT_GUI_URL 可显示完整链接"));
        indent(muted("完成后输入 /status 查看进度"));
      }
    },
    stopped() {
      line("已停止本轮。");
    },
  };
}

export function report(error) {
  console.error(safeText(error instanceof Error ? error.message : error));
}
