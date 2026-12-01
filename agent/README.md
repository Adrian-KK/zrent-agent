# Agent 运行时

**负责组**　Agent 组两人共同交付，组内自行分配。

**文件放置**　ZRent 的 OpenCode 启动入口、工具注册和会话逻辑放 `src/`，运行时单测放 `tests/`。把固定的上游版本和启动方法写在本目录。工具背后的 HTTP 接口、业务规则和数据写入见[后端目录](../backend/README.md)。

## 框架接入细化（2026-11-28）

见 [Phase 03 源码接入与目标目录](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) 和 [14 个 Tool/API 契约](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md)。按 [OpenCode 源码复现步骤](vendor/README.md) 安装固定的 2.4.1 提交 `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9`、应用 Overlay 并运行测试，核心路径为 `packages/core/src/`。

按 C1–C5 增加专用装配、`ctx.tool.transform` 内置工具、业务 Skill 白名单、可信会话绑定与任务暂停恢复；关闭编码工具、配置/指令自动发现和任意插件。工具最终校验/脱敏覆盖 `execute.after` 之后的返回及持久化边界。业务状态以 FastAPI/SQLite 为准，不以聊天记录代替授权。原第一阶段目标与截止保持。

## 第一阶段

1. 固定 OpenCode 版本，启动 ZRent 专用 Agent。开放查房、房源详情、发起预检和查状态的工具。
2. Agent 发起申请后返回确认入口。OpenCode runner 在有效确认卡保存后结束本轮；建单失败时保留后续解释机会。下一次主动跟进查回原 `requestId`，并确认另一租客的会话无法读取。
3. 交启动步骤、一次可复现的会话测试，以及同网页、后端的联调记录。

北京时间 **11 月 29 日 21:00 目标交付，11 月 30 日 12:00 截止**。[阶段总表与合并方式](../README.md#第一阶段开发入口)
