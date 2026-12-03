/**
 * Explicit source-registered S1 Skills (C2).
 * NEVER scans workspace directories, `.opencode/skills`, `.claude/skills`, or `AGENTS.md`.
 * Implements Finalized Decision 7A (Hybrid Loading):
 * - Explicit UI button / scene hint -> force-attached via `resolveSceneSkills()` (equiv. Session.skill)
 * - Free chat -> model may invoke built-in `skill` tool on demand within whitelist.
 */
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const SKILLS_DIR = dirname(fileURLToPath(import.meta.url));

export interface ZRentSkillInfo {
  readonly id: string;
  readonly name: string;
  readonly description: string;
  readonly path: string;
  readonly batch: 1 | 2 | 3;
  readonly content: string;
}

function loadPackagedSkill(filename: string): string {
  return readFileSync(join(SKILLS_DIR, filename), "utf-8").trim();
}

export function buildBuiltinSkills(options?: { enableFacilities?: boolean }): readonly ZRentSkillInfo[] {
  const s1Skills: ZRentSkillInfo[] = [
    {
      id: "room_search",
      name: "Room Search",
      description: "当租客想浏览、筛选、比较试点社区房源，或查看某套房源详情与公开收入门槛时使用。",
      path: "skill://zrent/room_search/SKILL.md",
      batch: 1,
      content: loadPackagedSkill("room_search.md"),
    },
    {
      id: "income_precheck",
      name: "Income Precheck",
      description: "当租客明确要求为选定房源申请收入预检、准备预检确认卡，或跟进收入预检核验结果时使用。",
      path: "skill://zrent/income_precheck/SKILL.md",
      batch: 1,
      content: loadPackagedSkill("income_precheck.md"),
    },
    {
      id: "wallet_verification_guidance",
      name: "Wallet Verification Guidance",
      description: "当租客不清楚如何使用确认卡和 Concordium 钱包出证，或遇到钱包取消、过期、未取得合格证明、验证服务异常时需要排查下一步时使用。",
      path: "skill://zrent/wallet_verification_guidance/SKILL.md",
      batch: 1,
      content: loadPackagedSkill("wallet_verification_guidance.md"),
    },
  ];

  // Decision 8A: Facilities skills stay completely unregistered when ZRENT_ENABLE_FACILITIES=false
  if (options?.enableFacilities) {
    // Batch 3 facility skills will be appended here once enabled and implemented.
  }

  return Object.freeze(s1Skills);
}

const SCENE_BUTTON_TO_SKILL: Record<string, string> = {
  room_search: "room_search",
  apply_income_precheck: "income_precheck",
  income_precheck: "income_precheck",
  troubleshoot_wallet: "wallet_verification_guidance",
  wallet_verification_guidance: "wallet_verification_guidance",
};

export class ZRentSkillRegistry {
  private readonly skillsById: Map<string, ZRentSkillInfo>;
  readonly workspaceDiscoveryEnabled = false;

  constructor(options?: { enableFacilities?: boolean }) {
    const items = buildBuiltinSkills(options);
    this.skillsById = new Map(items.map((s) => [s.id, s]));
  }

  list(): readonly ZRentSkillInfo[] {
    return Array.from(this.skillsById.values());
  }

  get(id: string): ZRentSkillInfo | undefined {
    return this.skillsById.get(id);
  }

  /** Hybrid loading (Decision 7A): force-attach exact skill when triggered from an explicit GUI button/scene. */
  resolveForScene(sceneHint?: string | null): ZRentSkillInfo | undefined {
    if (!sceneHint) return undefined;
    const skillId = SCENE_BUTTON_TO_SKILL[sceneHint];
    return skillId ? this.skillsById.get(skillId) : undefined;
  }

  /** Formats skill catalog metadata for model system prompt (on-demand loading). */
  catalogSummary(): string {
    return this.list()
      .map((s) => `- ${s.id}: ${s.description}`)
      .join("\n");
  }
}
