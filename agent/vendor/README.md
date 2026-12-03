# OpenCode 2.4.1 固定源码接入说明（可一键复现）

- **固定上游提交**：`anomalyco/opencode` `dev` 分支 `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9`（OpenCode 2.4.1，MIT 许可）。
- **固定源码与 Overlay**。脚本检查提交号、应用补丁并使用上游锁文件安装依赖。Windows 仅安装 CLI、Core 及其依赖。已应用的补丁支持重复运行。
- **`opencode-overlay/internal.patch`** 在 `ZRENT_MODE=1` 时选择 ZRent 插件、模型 Provider 及业务 Skill，关闭编码工具和工作区指令扫描。
- **`opencode-overlay/confirmation-stop.patch`** 在原生 OpenCode runner 中根据有效确认卡结束本轮，并覆盖正常完成、模型输出达到上限、失败和非 ZRent 会话的执行行为。
- **`opencode-overlay/runtime-provider.patch`** 为 ZRent 模式加载服务端提供的模型配置。ZRent CLI 服务只读取进程的 `OPENCODE_CONFIG_CONTENT`，并关闭全局、系统及工作区配置发现。
- **`opencode-overlay/packages/core/src/zrent/plugin.ts`** 注册四个 S1 工具和三个内置 Skill。建单响应通过确认卡校验后才标记停轮。后续的 `get_request_status` 按原申请编号读取后端状态。

## 一键复现与验证（上游锁定 Bun 1.4.4）

```powershell
# Windows PowerShell
.\agent\vendor\setup-opencode.ps1
```

```bash
# macOS / Linux
bash ./agent/vendor/setup-opencode.sh
```

脚本运行 OpenCode 的 `zrent-mode.test.ts` 和 `session-step.test.ts`。B02 用例用本机 HTTP 样例核对确认卡、停轮信号与按原编号查回的状态。另需在已有会话绑定的开发环境中用测试网钱包确认并出证，记录真实申请编号及结果。

在 ZRent 仓库根目录用 PowerShell 检查原生入口。返回列表中唯一的用户可见主 Agent 应为 `zrent`。

```powershell
$env:ZRENT_MODE = "1"
Push-Location .\agent\vendor\opencode\packages\cli
bun src/index.ts debug agents --standalone
Pop-Location
```

使用私有 OpenCode 服务连接 FastAPI 的步骤见[本地 Agent 对话联调](../../backend/README.md#本地-agent-对话联调)。
