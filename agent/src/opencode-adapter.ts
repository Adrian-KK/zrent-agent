/**
 * OpenCode 2.4.1 (commit 59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9) Plugin Adapter Bridge.
 * Matches exact `packages/plugin/src/promise/plugin.ts` & `packages/core/src/plugin/skill.ts` contracts,
 * ready to mount in `packages/core/src/plugin/internal.ts` once `agent/vendor/opencode/` is vendored with Bun.
 */
import type { ZRentRuntime } from "./bootstrap.ts";
import { sanitizeToolOutput } from "./runtime/result-boundary.ts";

export interface OpenCodeToolEditorLike {
  add(tool: {
    readonly name: string;
    readonly description: string;
    readonly input: Record<string, unknown>;
    readonly options?: { readonly codemode?: boolean };
    readonly execute: (
      input: Record<string, unknown>,
      context: { readonly sessionID: string; readonly id: string },
    ) => Promise<{ readonly output?: unknown; readonly content: string; readonly metadata?: Record<string, unknown> }>;
  }): void;
}

export interface OpenCodeSkillEditorLike {
  add(skill: {
    readonly id: string;
    readonly name: string;
    readonly description: string;
    readonly path: string;
    readonly content: string;
  }): void;
}

export interface OpenCodePluginContextLike {
  readonly tool: {
    transform(fn: (editor: OpenCodeToolEditorLike) => void): Promise<void> | void;
  };
  readonly skill: {
    transform(fn: (editor: OpenCodeSkillEditorLike) => void): Promise<void> | void;
  };
}

/**
 * Exports a single ZRent plugin bundle targeting OpenCode 2.4.1's `Plugin.define` / `internal.ts` shape.
 * When `ZRENT_MODE=1`, `internal.ts` replaces default coding plugins and clears `post` auto-discovery plugins.
 */
export function createOpenCodePluginAdapter(runtime: ZRentRuntime) {
  return {
    id: "zrent.dedicated.s1",
    async setup(ctx: OpenCodePluginContextLike): Promise<void> {
      // 1. Register S1 built-in business tools via ctx.tool.transform
      await ctx.tool.transform((editor) => {
        for (const tool of runtime.listVisibleTools()) {
          if (tool.name === "skill") continue; // OpenCode provides its own built-in skill tool
          editor.add({
            name: tool.name,
            description: tool.description,
            input: tool.inputSchema,
            options: { codemode: false },
            async execute(input, context) {
              const res = await runtime.invokeTool({
                runtimeSessionId: context.sessionID,
                toolCallId: context.id,
                toolName: tool.name,
                input,
              });
              const { sanitized } = sanitizeToolOutput(res.output);
              return {
                output: sanitized,
                content: JSON.stringify(sanitized),
                metadata: { paused: res.shouldPauseTurn },
              };
            },
          });
        }
      });

      // 2. Register source-bundled S1 skills via ctx.skill.transform (workspace scanning disabled)
      await ctx.skill.transform((editor) => {
        for (const skill of runtime.skills.list()) {
          editor.add({
            id: skill.id,
            name: skill.name,
            description: skill.description,
            path: skill.path,
            content: skill.content,
          });
        }
      });
    },
  };
}
