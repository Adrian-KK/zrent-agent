/**
 * Default ZRent Agent Profile & Minimum-Privilege Permission Policy (C1 / C2).
 * Follows OpenCode 2.4.1 `explore` allowlist pattern: `* -> deny` first, then explicit allowlist.
 */

import { readFileSync } from "node:fs";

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

export const ZRENT_BASE_SYSTEM_PROMPT = readFileSync(
  new URL("../skills/system-prompt.txt", import.meta.url), "utf-8",
).trim();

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
    promptVersion: "zrent-s1-2026-12-09",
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
