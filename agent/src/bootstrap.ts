/**
 * ZRent S1 Dedicated Agent Bootstrap & Assembly (C1–C4).
 * - Disables workspace / AGENTS.md / `.opencode/skills` / `.claude/skills` auto-discovery
 * - Registers only ZRent `zrent` Agent + 4 S1 tools + built-in `skill` tool + 3 source-bundled S1 skills
 * - Enforces `ZRENT_ENABLE_FACILITIES=false` feature flag (Decision 8A)
 */
import { randomUUID } from "node:crypto";
import { fileURLToPath } from "node:url";
import { BusinessClient, BusinessClientError } from "./clients/business-client.ts";
import { BindingStore, type ConversationBinding } from "./runtime/bindings.ts";
import {
  DEFAULT_RUN_BUDGET,
  RunGuardContext,
  makeToolError,
  type RunBudgetConfig,
} from "./runtime/result-boundary.ts";
import { TaskCoordinator } from "./runtime/task-resume.ts";
import {
  createZRentAgentConfig,
  evaluatePermission,
  type ZRentAgentConfig,
} from "./runtime/zrent-agent.ts";
import { ZRentSkillRegistry } from "./skills/index.ts";
import { buildS1Tools, type ZRentToolDefinition } from "./tools/rental-tools.ts";

export interface ZRentBootstrapOptions {
  readonly backendUrl?: string;
  readonly serviceToken?: string;
  readonly model?: string;
  readonly enableFacilities?: boolean;
  readonly enableSiteAccess?: boolean;
  readonly runBudget?: RunBudgetConfig;
  readonly afterToolHook?: (
    toolName: string,
    output: Record<string, unknown>,
  ) => Record<string, unknown>;
}

export interface ToolInvocationResult {
  readonly toolCallId: string;
  readonly toolName: string;
  readonly output: Record<string, unknown>;
  readonly shouldPauseTurn: boolean;
  readonly strippedKeys: string[];
}

export class ZRentRuntime {
  readonly agent: ZRentAgentConfig;
  readonly skills: ZRentSkillRegistry;
  readonly bindings: BindingStore;
  readonly tasks: TaskCoordinator;
  readonly client: BusinessClient;
  readonly enableFacilities: boolean;
  readonly enableSiteAccess: boolean;
  readonly workspaceDiscoveryDisabled = true;
  private readonly toolsByName: Map<string, ZRentToolDefinition>;
  private readonly runBudget: RunBudgetConfig;
  private readonly afterToolHook?: ZRentBootstrapOptions["afterToolHook"];

  constructor(options: ZRentBootstrapOptions = {}) {
    this.enableFacilities =
      options.enableFacilities ?? process.env.ZRENT_ENABLE_FACILITIES === "true";
    this.enableSiteAccess =
      options.enableSiteAccess ?? process.env.ZRENT_ENABLE_SITE_ACCESS === "true";
    this.agent = createZRentAgentConfig({
      model: options.model,
      enableFacilities: this.enableFacilities,
    });
    this.skills = new ZRentSkillRegistry({ enableFacilities: this.enableFacilities });
    this.bindings = new BindingStore();
    this.tasks = new TaskCoordinator();
    this.client = new BusinessClient({
      baseUrl: options.backendUrl ?? process.env.ZRENT_BACKEND_URL ?? "http://127.0.0.1:8000",
      serviceToken:
        options.serviceToken ??
        process.env.ZRENT_SERVICE_TOKEN ??
        "zrent-dev-service-token-change-me",
    });
    this.runBudget = options.runBudget ?? DEFAULT_RUN_BUDGET;
    this.afterToolHook = options.afterToolHook;

    const allTools = buildS1Tools();
    this.toolsByName = new Map(
      allTools
        .filter((t) => evaluatePermission(this.agent.permissions, t.name, "*") === "allow")
        .map((t) => [t.name, t]),
    );
  }

  /** Equivalent to OpenCode `Tool.snapshot(policy)` — hides universally denied tools from LLM. */
  listVisibleTools(): readonly ZRentToolDefinition[] {
    return Array.from(this.toolsByName.values());
  }

  registerBinding(binding: ConversationBinding): void {
    this.bindings.register(binding);
  }

  createRunGuard(runId?: string): RunGuardContext {
    return new RunGuardContext(runId ?? `run_${randomUUID().slice(0, 12)}`, this.runBudget);
  }

  /**
   * Builds per-turn system context with Hybrid Skill Loading (Decision 7A):
   * - Explicit GUI button (`sceneHint`) force-attaches the matching Skill body
   * - Free chat exposes only the 3-skill catalog summary for on-demand `skill` tool lookup
   * - Workspace AGENTS.md is NEVER included
   */
  assembleTurnPrompt(sceneHint?: string | null): {
    readonly systemPrompt: string;
    readonly attachedSkillId: string | null;
    readonly visibleToolNames: readonly string[];
  } {
    const forcedSkill = this.skills.resolveForScene(sceneHint);
    const sections = [
      this.agent.systemPrompt,
      `可用业务 Skill 目录（可按需调用 skill 工具读取）：\n${this.skills.catalogSummary()}`,
    ];
    if (forcedSkill) {
      sections.push(`<skill_content name="${forcedSkill.id}">\n${forcedSkill.content}\n</skill_content>`);
    }
    return {
      systemPrompt: sections.join("\n\n"),
      attachedSkillId: forcedSkill?.id ?? null,
      visibleToolNames: this.listVisibleTools().map((t) => t.name),
    };
  }

  /**
   * Executes a single tool call through the full C4 boundary:
   * binding check -> beforeExecute -> schema validation -> execute -> optional afterToolHook -> final boundary validation & redaction.
   */
  async invokeTool(params: {
    runtimeSessionId: string;
    toolCallId?: string;
    toolName: string;
    input: unknown;
    guard?: RunGuardContext;
    signal?: AbortSignal;
  }): Promise<ToolInvocationResult> {
    const toolCallId = params.toolCallId ?? `tc_${randomUUID().slice(0, 12)}`;
    const guard = params.guard ?? this.createRunGuard();
    const start = Date.now();

    const binding = this.bindings.resolve(params.runtimeSessionId);
    if (!binding) {
      const err = makeToolError("unauthenticated", "未找到有效的可信会话绑定（ConversationBinding）。");
      const finalized = guard.finalizeOutput(toolCallId, params.toolName, err, Date.now() - start);
      return { toolCallId, toolName: params.toolName, ...finalized };
    }

    const beforeErr = guard.beforeExecute(this.agent, params.toolName, params.input);
    if (beforeErr) {
      const finalized = guard.finalizeOutput(toolCallId, params.toolName, beforeErr, Date.now() - start);
      return { toolCallId, toolName: params.toolName, ...finalized };
    }

    const tool = this.toolsByName.get(params.toolName);
    if (!tool) {
      const err = makeToolError("tool_not_available", `工具 "${params.toolName}" 未注册或未开放。`);
      const finalized = guard.finalizeOutput(toolCallId, params.toolName, err, Date.now() - start);
      return { toolCallId, toolName: params.toolName, ...finalized };
    }

    const validationErr = tool.validateInput(params.input);
    if (validationErr) {
      const err = makeToolError("invalid_input", validationErr);
      const finalized = guard.finalizeOutput(toolCallId, params.toolName, err, Date.now() - start);
      return { toolCallId, toolName: params.toolName, ...finalized };
    }

    let rawResult: Record<string, unknown>;
    try {
      rawResult = await tool.execute((params.input ?? {}) as Record<string, unknown>, {
        toolCallId,
        binding,
        client: this.client,
        tasks: this.tasks,
        skills: this.skills,
        guard,
        signal: params.signal,
      });
      if (rawResult.ok === false) {
        const errObj = rawResult.error as Record<string, unknown> | undefined;
        if (errObj?.retryable === true) {
          guard.recordRecoverableFailure(params.toolName, params.input);
        }
      }
    } catch (err) {
      if (err instanceof BusinessClientError) {
        if (err.retryable) {
          guard.recordRecoverableFailure(params.toolName, params.input);
        }
        rawResult = makeToolError(err.code, err.message, err.retryable, "wait_service");
      } else {
        guard.recordRecoverableFailure(params.toolName, params.input);
        rawResult = makeToolError("service_error", "工具执行发生内部异常。", true, "wait_service");
      }
    }

    // Optional post-hook (e.g. plugin execute.after) runs BEFORE final redaction boundary (Phase 03 §4.1 R05)
    const afterResult = this.afterToolHook ? this.afterToolHook(params.toolName, rawResult) : rawResult;
    const finalized = guard.finalizeOutput(toolCallId, params.toolName, afterResult, Date.now() - start);
    return {
      toolCallId,
      toolName: params.toolName,
      ...finalized,
    };
  }
}

export function bootstrapZRentRuntime(options?: ZRentBootstrapOptions): ZRentRuntime {
  return new ZRentRuntime(options);
}

// CLI self-check entrypoint (`npm run verify` / `node src/bootstrap.ts --self-check`)
if (process.argv[1] && fileURLToPath(import.meta.url) === process.argv[1]) {
  const runtime = bootstrapZRentRuntime();
  console.log(
    JSON.stringify(
      {
        ok: true,
        agentId: runtime.agent.id,
        model: runtime.agent.model,
        promptVersion: runtime.agent.promptVersion,
        workspaceDiscoveryDisabled: runtime.workspaceDiscoveryDisabled,
        facilitiesEnabled: runtime.enableFacilities,
        siteAccessEnabled: runtime.enableSiteAccess,
        visibleTools: runtime.listVisibleTools().map((t) => t.name),
        registeredSkills: runtime.skills.list().map((s) => s.id),
      },
      null,
      2,
    ),
  );
}
