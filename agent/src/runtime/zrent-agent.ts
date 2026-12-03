/**
 * Default ZRent Agent Profile & Minimum-Privilege Permission Policy (C1 / C2).
 * Follows OpenCode 2.4.1 `explore` allowlist pattern: `* -> deny` first, then explicit allowlist.
 */

export interface PermissionRule {
  readonly action: string;
  readonly resource: string;
  readonly effect: "allow" | "deny" | "ask";
}

export interface ZRentAgentConfig {
  readonly id: "zrent";
  readonly name: string;
  readonly model: string;
  readonly promptVersion: string;
  readonly systemPrompt: string;
  readonly permissions: readonly PermissionRule[];
  readonly allowedTools: readonly string[];
  readonly workspaceDiscoveryDisabled: true;
  readonly codeModeDisabled: true;
}

export const ZRENT_BASE_SYSTEM_PROMPT = `你是 ZRent 河畔社区（zrent-harbor）的租住隐私验证助手。

核心职责：
1. 帮助租客浏览和筛选试点社区公开房源、解释公开收入门槛、创建收入预检草稿并跟进申请状态。
2. 遇到具体业务流程时，优先遵循已挂载或按需加载的业务 Skill 操作规范。

三条常驻硬红线（任何情况下不得违反）：
1. 【隐私零泄露】绝不向租客索要精确月薪、年薪、银行流水、钱包私钥或原始 ZK Proof；精确收入试算只在浏览器本地完成。
2. 【绝不编造结论】绝不凭口头对话宣布“符合/不符合收入门槛”或“核验通过”，绝不把 user_cancelled / expired / service_error 误报为“收入不足”，一切以 FastAPI 后端状态为准。
3. 【确认卡即暂停】调用 create_income_check_draft 返回确认卡（waitReason = waiting_user）后立即结束本轮并引导用户在认证页面确认和钱包出证，严禁把聊天文字当 Consent，严禁循环轮询钱包状态。`;

export function createZRentAgentConfig(options?: {
  model?: string;
  enableFacilities?: boolean;
}): ZRentAgentConfig {
  const s1Tools = [
    "search_rooms",
    "get_room",
    "create_income_check_draft",
    "get_request_status",
  ] as const;

  const allowedTools: string[] = [...s1Tools, "skill"];
  if (options?.enableFacilities) {
    // Batch 3 facility tools only become eligible when ZRENT_ENABLE_FACILITIES=true
    allowedTools.push(
      "list_facilities",
      "find_facility_slots",
      "create_facility_booking_request",
      "cancel_facility_booking",
      "reschedule_facility_booking",
    );
  }

  const permissions: PermissionRule[] = [
    // Deny-all default blocks shell, read, write, edit, patch, glob, grep, webfetch, subagent, codemode
    { action: "*", resource: "*", effect: "deny" },
    ...allowedTools.map((toolName) => ({
      action: toolName,
      resource: "*",
      effect: "allow" as const,
    })),
  ];

  return Object.freeze({
    id: "zrent",
    name: "ZRent Rental Assistant",
    model: options?.model ?? process.env.ZRENT_MODEL ?? "gpt-6-luna",
    promptVersion: "zrent-s1-2026-11-28",
    systemPrompt: ZRENT_BASE_SYSTEM_PROMPT,
    permissions: Object.freeze(permissions),
    allowedTools: Object.freeze(allowedTools),
    workspaceDiscoveryDisabled: true,
    codeModeDisabled: true,
  });
}

/** Matches OpenCode `PermissionPolicy.evaluate` last-rule-wins semantics. */
export function evaluatePermission(
  permissions: readonly PermissionRule[],
  action: string,
  resource = "*",
): "allow" | "deny" | "ask" {
  for (let i = permissions.length - 1; i >= 0; i--) {
    const rule = permissions[i];
    const actionMatch = rule.action === "*" || rule.action === action;
    const resourceMatch = rule.resource === "*" || rule.resource === resource;
    if (actionMatch && resourceMatch) {
      return rule.effect;
    }
  }
  return "deny";
}
