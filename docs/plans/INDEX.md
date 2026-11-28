# ZRent 实施方案索引

## 活跃方案

| 文件名 | Phase | 范围 | 状态 |
| --- | --- | --- | --- |
| [phase01-progressive-rental-flow.md](phase01-progressive-rental-flow.md) | 01 | 同一版本递进实现收入预检、物业入住、居住凭证、停车与评价的业务与状态基线 | 已规划，正式应用待实现；已有实验可复用 |
| [phase02-opencode-dedicated-agent.md](phase02-opencode-dedicated-agent.md) | 02 | 2026-11-27 建议执行基线：基于 OpenCode 源码轻改装的专用 Agent 工作包（C1–C5）、首批接口契约、分工排期（11/27–12/9）与超时退出规则 | 已规划，待启动验证与实现；文档更新不等于功能完成 |
| [phase03-six-person-delivery.md](phase03-six-person-delivery.md) | 03 | Agent、ZK 各两人共同交付，Concordium 测试网接入与验收、前端各一人；首阶段任务和联调 | 执行方案，待认领和实施 |

## 讨论稿

| 文件名 | 范围 | 状态 |
| --- | --- | --- |
| [phase03-zrent-agent-framework-draft.md](phase03-zrent-agent-framework-draft.md) | OpenAI、主 Agent、只读预约子 Agent、14 个 Tool、10 个 Skill、设施预约与隐私入场 | 待团队确认及联调 |

## 归档方案

暂无。完成的方案原名移入 [../archive/](../archive/)，归档只读。

## 维护约定

1. 新方案使用 `phaseXX-description.md`，同时更新此索引和[项目蓝图](../../PROJECT_BLUEPRINT.md)。
2. 明确区分计划、分支实现、主线合并、验收与发布；文档更新不等于功能完成。
3. 不把实施步骤的先后解释为拆成不同产品版本；本版核心范围始终包含评价。
4. 如果启用 GitHub Issues / Projects，方案链接真实任务，避免另建一套冲突的实时状态。
