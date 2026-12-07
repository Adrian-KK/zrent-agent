# ZRent Agent 项目开发蓝图

> 创建日期：2026-11-24；最近更新：2026-12-01。范围与架构入口；业务状态与递进依赖见 [Phase 01](docs/plans/phase01-progressive-rental-flow.md)，OpenCode 专用 Agent 执行基线、分工排期与退出规则见 [Phase 02](docs/plans/phase02-opencode-dedicated-agent.md)，源码接入与预约扩展细化见 [Phase 03](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md)。
>
> 第一阶段实现与验收以 [Stage One 交接首页](README.md) 为准。以下内容保留总体设计和历史进度，供后续开发查阅。

## 一、决策点总览

### 已确认范围与当前执行基线

| 决策 | 内容 | 依据 |
| --- | --- | --- |
| 完整产品范围 | 收入预检、物业确认入住、居住凭证签发、普通停车、住户评价均属同一版本 | 2026-11-24 确认，2026-11-27 延续 |
| 实施方式 | 整体设计，按业务依赖逐步接通；框架专用化与真实钱包业务链并行推进，不将后续步骤拆成下一版本 | 2026-11-27 执行基线 |
| 居民服务关系 | 停车与评价依赖有效居住凭证，彼此独立，不以停车通过作为评价条件 | 原有 README 与业务测试 |
| 技术框架 | React / TypeScript / Vite（自有界面）；固定版本 OpenCode 轻改装运行层（TypeScript，C1–C5）；FastAPI / Python + SQLite（默认业务后端，首日最多 2 小时核对后冻结）；Concordium Web3 ID & Agent Registry | 2026-11-27 执行基线，正式代码待建设 |
| 隐私与安全边界 | 精确收入试算在浏览器；模型不接收原始证明；后端确定资格规则并强制校验 Agent Badge、身份与逐笔 Consent | 原有规划与 2026-11-27 细化 |

### 设计基线、功能取舍与待核对项

- **平台 Agent 与信任控制**：首期固定运营一个平台 Agent Profile，以测试网 Agent Registry / Agent Card / Badge 表达运营责任；租客保留自己的凭证并逐笔授权。Badge 核验由后端强制执行，不能做成模型可跳过的工具。未完成测试网注册前不宣称已有 Badge。
- **OpenCode 轻改装边界**：以固定提交的 OpenCode 源码建立 ZRent 专用启动入口、默认 Agent、源码内置业务工具、任务暂停恢复及执行校验（工作包 C1–C5）。Phase 02 的查房、建预检草稿、查状态三项业务入口，按 Phase 03 细化为列表、详情、建草稿、查状态四个工具。随后补齐凭证进度、停车和评价。保留稳定底层执行能力，赛期**延期**无关依赖全面裁剪、执行循环重写、中文 token 校准、复杂压缩、完整调试器、事件回放、多法律 MCP 与通用法律冲突引擎。
- **有条件加入项（按优先级）**：专属停车双条件（视早期真实钱包验证结果决定）→ 第二地区对比规则卡 → 最小审计时间线展示优化 → 独立可关闭的支付/手续费代付扩展。均不得阻塞主线状态机与 12 月 5 日冻结节点。
- **事实边界**：以上为设计与实施基线；真实收入来源、签发运营方和试点合作方仍待团队确定，不将模拟数据描述为现实认证。
- **2026-11-28 框架细化提议**：依据用户要求细化 Phase 03；核对 OpenCode 2.4.1 提交的 `packages/core` 注册与执行接入，保留原 C1–C5 与完整租住主线。新增设施与入场的赛期范围仍待确认，源码核对不等于运行时固定、构建或验收完成。
- **前端方向**：按 GUI 与 CLI 两端设计，React GUI 承载浏览器钱包和用户确认，独立 TypeScript CLI 支持查房、聊天和跨端跟进。两端共用业务与会话 API，CLI 登录方案待联调。[双端开发入口](frontend/README.md)

## 二、整体架构

### 同一版本内的业务递进

```text
准备收入凭证 → 选房与收入预检 → 物业独立确认租约及入住 → 签发居住凭证
                                                          ├→ 停车资格核验
                                                          └→ 在住核验与评价发布
```

预检通过不等于签约或入住。收入凭证是预检前置；居住凭证签发发生在物业确认之后。停车与评价分别创建申请、授权、挑战和结果，不能复用对方的证明回执。

### 模块与依赖

```text
租客 → ZRent React 网页
          ↓
      应用入口 → 经轻改装的 OpenCode 专用运行时（TypeScript：产品装配 / 会话与任务 / 内置工具 / 执行校验）
          ↓（内置工具与网页确认共用同一业务入口）
      FastAPI 业务服务 → business → db / audit → SQLite
                           ├→ trust → Concordium Agent Registry / Agent Card / Badge（后端强制核验）
                           ├→ zk → 钱包证明条件 / 官方测试网验证器（两层校验）
                           └→ issuer → 官方签发与登记适配器
```

| 目标模块 | 职责与边界 | 当前状态 |
| --- | --- | --- |
| `frontend/src/pages/`、`frontend/src/wallet/` | 收入预检确认、钱包出证、B02 入住凭证状态 | 交接页已接入本地工作区 |
| `frontend/cli/`、`frontend/shared/` | 终端交互、GUI 跳转和共享类型、状态映射 | CLI 本地版已实现；共享客户端与类型待接入 |
| OpenCode 专用运行层（C1–C5） | ZRent 独立启动入口、默认 Agent、源码内置工具、任务暂停恢复、上下文与脱敏边界 | ⬜ 源码固定与改装待实现 |
| `backend/app/business/` | 房源规则与快照、授权、申请、租约、入住、居民服务、幂等与回执 | ⬜ 从实验提取 |
| `backend/app/trust/` | 登记状态、卡片完整性、Badge 后端强制核验与调用身份绑定 | ⬜ 待测试网联调 |
| `backend/app/zk/` | 范围/集合/双条件、挑战、可信登记、密码学+业务两层核对、防换门槛探测 | ⬜ 有实验逻辑可复用 |
| `backend/app/issuer/` | 收入凭证准备、物业确认后居住凭证现场签发、交易追踪与失效 | ⬜ 现场签发待接入 |
| `backend/app/db/`、`audit/` | 申请归属、事务、幂等去重、最小审计事件 | ⬜ 当前为单租客内存状态 |
| `demo/`、`experiments/wallet-trial/` | 共享数据、样例与实验 | ✅ 已存在；实验通过不等于正式应用完成 |

### 关键对象与首批接口契约

- **核心对象**：`ConversationBinding`（会话绑定）、`AgentProfile`、`VerificationRequest`（保存 `action`、`target`、规则快照与状态）、`Consent`、`ProofRequest`、`VerificationReceipt`、`Lease / Occupancy / CredentialIssue`、`ReviewDraft / Review` 及脱敏审计事件；不同业务不共用同一个 `verified` 状态，`operationId` 用于逻辑操作幂等防重。
- **首批接口契约**（详见 [Phase 02 第六章](docs/plans/phase02-opencode-dedicated-agent.md#六最小数据与接口契约)）：`GET /api/rooms`、`GET /api/rooms/{id}`、`POST /api/requests`、`POST /api/requests/{id}/consent`、`GET /api/requests/{id}/proof-request`、`POST /api/requests/{id}/presentation`、`GET /api/requests/{id}`，外加物业受限确认/签发接口及评价草稿/发布接口。

现有 `demo/verification-examples.json` 只覆盖第一步的收入预检样例；全部接口是目标契约，不能把文档中的目标路径当作已实现 API。

## 三、实施进度

2026-11-28 已完成框架文档细化，详见 [Phase 03](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) 和 [Tool/API 契约](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md)：目标采用 SQLite 权威预约、日历异步投影、资格/业务/同步状态分离，以及真实用户确认和入场持有人绑定。均为待实现设计，不改变下表的主线状态。

Phase 03 的 [业务工作流](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md#31-业务工作流与状态迁移) 由 OpenCode 处理对话、草稿和工具调用，FastAPI 按已校验状态推进业务，从 SQLite 的申请、验证尝试和操作记录恢复。修订版 6 补充[工具选择与调度](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md#43-工具注册选择与调度)、调用预算及草稿写入核对，联调后确定配置初值是否适用。

已完成正式应用 Phase：暂无。现有成果是范围与集合证明实验、共享房源和业务规则测试；历史真实钱包记录保留在 [README](README.md)。

| 递进步骤 | 当前证据 | 状态 |
| --- | --- | --- |
| OpenCode 专用运行层（C1–C5） | 已确立轻改装工作包与验收标准，源码分支与启动入口待建立 | ⬜ 待实现 |
| 业务对象、接口契约与授权骨架 | 有接口样例和内存原型，正式后端未建立 | ⬜ 待实现 |
| 收入预检与 Agent 信任控制 | 有旧价目钱包记录，新版 22,500 价目与 Agent 登记/Badge 核验待联调 | ⬜ 待集成 |
| 物业确认与居住凭证现场签发 | 原型确认入住，事先签发凭证；未贯通现场签发 | ⬜ 待集成 |
| 普通停车与在住评价 | 有普通停车及固定正文评价原型；新字段和 18 栋名单待钱包复验 | ⬜ 待集成 |
| 专属停车（有条件加入） | README 记录本地密码学库实验，真实钱包双条件待早期验证 | ⬜ 待联调 |

当前活跃方案：[Phase 01 同版递进租住流程](docs/plans/phase01-progressive-rental-flow.md)（业务基线）与 [Phase 02 ZRent 专用 Agent 改造与实施方案](docs/plans/phase02-opencode-dedicated-agent.md)（最新执行基线，11 月 27 日 – 12 月 9 日）。

### Phase 06 · 浏览器租务工作台

浏览器提供对话与办理情况两个入口。对话可恢复租客已有会话并打开独立确认卡，办理情况集中展示申请历史、付款、入住等状态。当前开发状态与验收范围见 [Phase 06](docs/plans/phase06-zrent-agent-workspace.md)。

## 四、技术选型详情

- **页面**：React、TypeScript、Vite、CSS Modules；Concordium 浏览器钱包。
- **源码核对基线（未导入）**：OpenCode `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9` / 2.4.1，Calendar Agent `d6a20cb9bfc26bb6802cdb34766e57f5b69703d3`；详细注册位置、只读裁剪和目标目录见 Phase 03。构建版本与部署证据待开发补齐。
- **Agent 运行层**：基于固定提交的 OpenCode 源码（TypeScript）做轻改装（C1–C5），独立启动并禁用开发工具，不要求用户安装扩展；首期固定一个模型与提示版本。
- **业务与数据**：默认 Python、FastAPI、SQLite（启动时最多 2 小时核对团队能力，除非业务后端尚无可复用实现且负责人熟 TS 并能当场跑通接口样例，否则锁死 FastAPI）；页面与 Agent 工具调用同一业务服务。
- **证明**：Concordium Web3 ID 与官方测试网验证器；从实验复用规则与回执核对，执行密码学 + 业务两层校验，不自研密码学。
- **签发**：官方 Issuer 与凭证登记组件；先固定楼栋、有效期和受限持有人关联等最小字段，再实现现场签发、停车和评价消费者。
- **Agent 身份**：依据[官方 Badge 文档](https://docs.concordium.com/en/mainnet/technical-reference/agent-registry/concordium-badge.html)与 Agent Registry MCP 核对登记、Active 状态、卡片完整性，由后端强制执行；测试网配置另行确认，不直接复制主网地址。
- **支付**：独立可关闭扩展，不改主线状态机，不阻塞主流程；区分手续费代付（Sponsored Tx）与 Agent 支付（x402）。

## 五、使用指南

当前可运行入口，须在仓库根目录执行：

```sh
python -B experiments/wallet-trial/test_policy.py
python -B experiments/wallet-trial/trial.py
```

页面：`http://127.0.0.1:8773`；共享数据：`/catalog`。需要匹配的测试凭证和 Concordium 钱包才能进行真实证明。业务测试使用模拟验证响应；此处不新增未实现的 React / OpenCode / FastAPI 启动命令。

## 六、更新日志

### 2026-12-08

- 浏览器主导航收敛为对话与办理情况。确认卡使用独立渐变样式；后端提供按租客隔离的历史会话与轮次分页。

### 2026-12-07

- 本地分支接入浏览器租务工作台。预检交接、对话恢复和钱包取消已用本地 FastAPI 验证，模型与钱包采用测试替身。用原草图的黑金暖白统一页面，桌面将申请详情与对话并排，移动端保留返回位置和未发送的草稿。详见 [Phase 06](docs/plans/phase06-zrent-agent-workspace.md)。

### 2026-12-01

- 核对团队 11 月 30 日 B02 真实 Testnet 钱包验收记录。同一申请在浏览器、原 OpenCode 对话和 FastAPI 查单中均验证通过，后端为 `d39b11b`，收入凭证登记合约为 `13139:0`。本轮使用原生 OpenCode 和脚本化测试模型。浏览器 `/verify/<requestId>` 路径适配已提交到前端交接分支，统一交付版本与真实模型工具选择待联调。[验收记录及前端适配](https://github.com/Adrian-KK/zrent-agent/commit/96d85e8ce845a4b05cb6d3960c8bec8da4fba12d)
- 将前端交接分支 `96d85e8` 的确认页、入住凭证页及验收记录接入现有 Agent、CLI 与 FastAPI 工作区。网页版确认页和 CLI 默认同用 `demo-renter`，保留按环境变量指定联调账号。已验证 CLI 发起 B02 后可用同一编号从前端 API 读取，跨租客查询仍返回 404，网页构建与后端、CLI 回归通过。[网页与 CLI 联调](frontend/README.md#网页与-cli-联调)

### 2026-11-30

- 以共同 S1 基线 `0a98fb1` 为起点，将 `d39b11b` 的业务后端与本地 OpenCode 会话执行接入同一个 FastAPI 应用。保留收入凭证登记配置、证明过期处理、物业确认与入住凭证签发进度，以及会话 Run、SSE 和确认卡。19 项后端测试及 3 项 CLI 测试通过。用实际 CLI、原生 OpenCode 和脚本化测试模型发起 B02 预检，收到确认卡并按同一编号查回等待确认状态。当前为本地工作区集成。[后端联调说明](backend/README.md#本地-agent-对话联调)

### 2026-11-29

- 在 PR #9 的 S1 基础上补齐原生 OpenCode 确认卡停轮。运行时持久化有效确认卡后结束本轮，后续查询按原申请编号读取后端。见 [OpenCode Overlay 与验证入口](agent/vendor/README.md)。当前为分支实现，真实测试网钱包联调待补。
- 接入产品 Run 与 OpenCode 原生会话。后端建立可信会话绑定，保存终态和确认卡，支持 JSON、SSE、重试与取消。分支已用原生 OpenCode、FastAPI 和本机脚本化模型验证 B02 草稿停轮、确认后等待钱包、模拟钱包取消后查回同一申请。[本地联调入口](backend/README.md#本地-agent-对话联调)
- 确认 ZRent 采用独立的产品和终端入口，OpenCode 暂负责内部执行。本地分支提供 `zrent` 交互式入口，消费产品 Run、确认卡和申请状态接口。[终端使用说明](frontend/README.md#本地终端入口)
- 本地工作区更新 CLI 品牌欢迎页、启动连通提示、提问区、命令补全和会话操作。申请卡显示中文办理与证明状态，以及确认或提交证明的浏览器入口。[终端使用说明](frontend/README.md#本地终端入口)

### 2026-11-28

- 修订 [第一版 Agent 框架](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) 与 [Tool/API 契约](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md)。基于 OpenCode 2.4.1 与日历 Agent 源码核对 C1–C5 接入，参考生产级 Agent 开发文档补充对话 Run、SSE、会话并发、工具限时重试、A2A 任务生命周期和分层验收。预约同步按设施时段投影。当前为设计，正式应用待实现。
- Phase 03 修订版 4 将开发习惯落实为分模块评审约定，补充 GUI、CLI 的认证、接口复用、钱包确认交接与跨端验收。
- Phase 03 修订版 5 补齐工作流节点、结构化结果、等待与幂等恢复契约，新增崩溃窗口、旧验证结果和签发响应丢失的验收场景。
- Phase 03 修订版 6 根据工具开发章节细化场景注册、参数与输出、并发与重试预算、调用事件脱敏及未知写入核对，新增工具误选与批量调用的验收场景。远程项目状态本次未核对。

### 2026-11-27

- 新增 [Phase 02 ZRent 专用 Agent 改造与实施方案](docs/plans/phase02-opencode-dedicated-agent.md)，确立基于 OpenCode 源码轻改装（C1–C5）的专用 Agent 执行基线、首批 REST 接口契约、A–E 分工与 11 月 27 日 – 12 月 9 日冲刺排期。
- 明确赛期功能取舍与六类超时退出规则：聚焦主线闭环与真实钱包/签发/Badge 核验，将全面裁剪依赖、重写执行循环、中文 token 校准、多法律 MCP 与通用法律冲突引擎等重工程明确延期。
- 同步更新本蓝图、[方案索引](docs/plans/INDEX.md) 与 [README](README.md)；所有正式应用能力继续标为待实现。

### 2026-11-24

- 明确本版完整范围包含评价，按预检、入住签发、停车与评价递进接通；停车与评价互不依赖。
- 首次建立蓝图、编号实施方案、方案索引与归档目录；局部更新 README，保留既有实验事实和团队分工。
- 补充平台 Agent 信任、逐笔授权、评价正文绑定与凭证生命周期的设计边界；均未标为已实现。
- 按公开赛事介绍核对方向与提交材料；未获得主办方对项目的单独资格或评分确认。

## 七、已知问题与修复记录

本项目尚未为这些规划项创建 Issues，暂在方案中维护；不虚构远程任务链接。

| 编号 | 问题与依据 | 下一步 | 状态 |
| --- | --- | --- | --- |
| B01 | 正式应用目录已有 README 骨架，尚无正式实现；实验为单租客状态 | 建立共用业务服务、持久化、幂等与会话归属 | ⬜ 待处理 |
| B02 | 现价目要求 22,500 收入凭证，旧钱包记录使用旧金额 | 复验 B02 20,700 与 C03 33,600 门槛 | ⬜ 待处理 |
| B03 | 现场签发与退租失效未贯通 | 固定居住字段与持有人绑定，接物业确认与现场签发结果 | ⬜ 待处理 |
| B04 | Agent 未登记；公开标识本身不能认证调用者 | 核对测试网入口，接登记、卡片及后端强制 Badge 核验 | ⬜ 待处理 |
| B05 | 评价原型为固定正文，新版 18 栋名单未完成钱包复验 | 固定评价草稿版本后独立核验，再持久化发布 | ⬜ 待处理 |
| B06 | 公开提交代码与真实试点反馈尚未落实 | 提交前准备可公开版本、干净复现说明与少量真实用户反馈 | ⬜ 待处理 |
| B07 | OpenCode 专用运行时（C1–C5）尚未固定分支与启动验证 | 固定上游提交，建立 ZRent 入口、禁用开发工具并接通首批四个收入主线工具 | ⬜ 待处理 |
| B08 | 新增预约与入场仅完成设计，日历多资源与持有人关联待验证 | 按 Phase 03 核对固定 fork、14 工具契约、容量事务和入场协议；明确赛期范围 | ⬜ 待实现/确认 |

## 八、当前活跃 Phase

| Phase | 范围 | 实现状态 | 方案 |
| --- | --- | --- | --- |
| 01 | 同版递进接通预检、物业入住、签发、停车、评价及 Agent 信任（业务基线） | 已规划，功能待实现；不因文档提交标为完成 | [Phase 01](docs/plans/phase01-progressive-rental-flow.md) |
| 02 | 基于 OpenCode 轻改装的专用 Agent（C1–C5）、首批接口契约、11/27–12/9 排期与退出规则（执行基线） | 已规划，待启动验证与实现；不因文档提交标为完成 | [Phase 02](docs/plans/phase02-opencode-dedicated-agent.md) |
| 03（细化稿） | 源码接入、工具选择与调度、业务工作流、Tool/API、只读 A2A、预约与入场扩展 | 修订版 6，待实现与验收，新增赛期范围待确认 | [Phase 03](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) |

| 06 | 浏览器 Agent 对话与五步租务工作台 | 本地开发分支联调 | [Phase 06](docs/plans/phase06-zrent-agent-workspace.md) |

## 九、文档导航

| 文档 | 说明 |
| --- | --- |
| [README](README.md) | 产品介绍、最新方向速览、分工排期、现有实验与启动入口 |
| [方案索引](docs/plans/INDEX.md) | 活跃与归档方案 |
| [Phase 01](docs/plans/phase01-progressive-rental-flow.md) | 完整产品的业务模块、状态机与依赖基线 |
| [Phase 02](docs/plans/phase02-opencode-dedicated-agent.md) | 2026-11-27 专用 Agent 改造与实施方案（最新执行基线） |
| [Phase 03](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-zrent-agent-framework-draft.md) | OpenCode 源码接入与预约、入场框架细化；待实现 |
| [Phase 03 Tool/API](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md) | 工具参数、REST、状态、事务对象与错误码目标契约 |
| [Phase 06](docs/plans/phase06-zrent-agent-workspace.md) | 浏览器 Agent 工作台设计和联调范围 |
| [共享数据说明](demo/README.md) | 房源字段与第一步用例 |
| [历史方案目录](docs/archive/) | 完成后原名归档；当前暂无已完成方案 |

蓝图维护范围和架构摘要；详细步骤维护在编号方案。方案完成后原名移入 `docs/archive/` 并更新索引，归档只读；未来启用 Issues / Projects 时以远程任务作为实时状态来源。
