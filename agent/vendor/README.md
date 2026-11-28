# OpenCode 2.4.1 固定源码接入说明（可一键复现）

- **固定上游提交**：`anomalyco/opencode` `dev` 分支 `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9`（OpenCode 2.4.1，MIT 许可）。
- **为什么用 Overlay + 一键脚本而不是直接提交上游 14,369 个文件**：保持 PR 差异极小、可读性强，同时任何队友执行一条脚本即可在本地 100% 复现完全一致的固定源码构建与测试。
- **ZRent 专用源码改动（保存在 `opencode-overlay/`，上游仅改 1 个文件 +24 行）**：
  1. `opencode-overlay/internal.patch`：对 `packages/core/src/plugin/internal.ts` 增加 `ZRENT_MODE=1` 分支——`pre` 仅加载 ZRent 插件与模型 Provider，`post` 仅保留 `DynamicProviderPlugin`（彻底禁用 Coding 工具及 `ConfigInstructionPlugin` / `ConfigSkillPlugin` / `ConfigCompatibilityPlugin` 工作区自动扫描）。
  2. `opencode-overlay/packages/core/src/zrent/plugin.ts`：原生 Effect-TS 插件包（`AgentPlugin` 注册 `zrent` 为默认 Primary Agent、`SkillsPlugin` 源码注册 3 份 S1 Skill、`ToolsPlugin` 注册 4 个 S1 工具、`GuardPlugin` 注册 `execute.before/after` 护栏与脱敏）。
  3. `opencode-overlay/packages/core/test/zrent-mode.test.ts`：在 OpenCode 2.4.1 核心服务上运行的 Bun 验收测试（2 / 2 通过，15 个断言）。

## 一键复现与验证（需安装 Bun >= 1.4）

```powershell
# Windows PowerShell
.\agent\vendor\setup-opencode.ps1
```

```bash
# macOS / Linux
bash ./agent/vendor/setup-opencode.sh
```
