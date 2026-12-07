# ZRent 实施方案索引

## 当前实施

| 文件名 | Phase | 范围 | 状态 |
| --- | --- | --- | --- |
| [phase06-zrent-agent-workspace.md](phase06-zrent-agent-workspace.md) | 06 | 浏览器 Agent 对话与五步租务页面 | 本地开发分支联调 |

## 基础设计参考

| 文件名 | Phase | 范围 | 状态 |
| --- | --- | --- | --- |
| [phase01-progressive-rental-flow.md](phase01-progressive-rental-flow.md) | 01 | 同一版本递进实现收入预检、物业入住、居住凭证、停车与评价的业务与状态基线 | 已规划，正式应用待实现；已有实验可复用 |
| [phase02-opencode-dedicated-agent.md](phase02-opencode-dedicated-agent.md) | 02 | 2026-11-27 建议执行基线：基于 OpenCode 源码轻改装的专用 Agent 工作包（C1–C5）、首批接口契约、分工排期（11/27–12/9）与超时退出规则 | 已规划，待启动验证与实现；文档更新不等于功能完成 |

## 历史设计与独立实验

| 文件名 | 范围 | 状态 |
| --- | --- | --- |
| [phase03-zrent-agent-framework-draft.md](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) | OpenCode 接入、工具选择与调度、GUI/CLI、业务工作流、断点恢复、只读 A2A 与预约验收。配套 [Tool/API 契约](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md) | 修订版 6，待实现与验收，新增设施赛期范围待确认 |

[早期 RAG 与会话记忆原型](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/experiments/rag-memory/README.md) 保留在旧版快照，可单独查阅。

## 旧联调版本

[整理前的第一阶段联调快照](https://github.com/Adrian-KK/zrent-agent/tree/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed) 保留当时的完整目录和说明。当前开发从 [Stage One 主线](../../README.md) 开始。

## 维护约定

1. 新方案使用 `phaseXX-description.md`，同时更新此索引和[项目蓝图](../../PROJECT_BLUEPRINT.md)。
2. 明确区分计划、分支实现、主线合并、验收与发布；文档更新不等于功能完成。
3. 不把实施步骤的先后解释为拆成不同产品版本；本版核心范围始终包含评价。
4. 如果启用 GitHub Issues / Projects，方案链接真实任务，避免另建一套冲突的实时状态。
