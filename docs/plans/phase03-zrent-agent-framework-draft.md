# ZRent 第一版 Agent 框架：OpenCode 实施细化稿

**2026-11-28 · 修订版 6 · 实施设计。** 源码核对基线为 ZRent `main` 提交 `2acf1a9aa3da5d2234ab04b074dfe3dff7a99171`、OpenCode `dev` 提交 `59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9`（2.4.1）和 Google Calendar Agent 提交 `d6a20cb9bfc26bb6802cdb34766e57f5b69703d3`。运行时导入、构建和联调待验证。

本稿细化 [Phase 02](phase02-opencode-dedicated-agent.md) 的 C1–C5，不替代其租住主线、期限及信任约束。设施预约和现场入场保留完整设计，按独占设施、容量设施、其他设施与入场逐项验收，是否纳入赛期交付仍由团队结合主线进度确认。详细字段、工具、接口及失败语义统一见 [Tool/API 契约](phase03-tool-api-contracts.md)。

## 1. 现有代码与本次新增设计

| 来源 | 已核实内容 | 复用方式与限制 |
| --- | --- | --- |
| `demo/rooms.json` | 34 套房源、18 栋楼、5 个停车区及公开门槛 | 继续作为房源与停车规则唯一数据源；不复制一份 Agent 专用目录 |
| `demo/verification-examples.json` | B02/C03 的首轮收入示例，开始状态使用 `pending` | 保留原样；新契约显式映射 `pending → draft`，新增版本化样例，不无声改变消费者 |
| `experiments/wallet-trial/trial.py` | `policy()` 构造范围/集合条件；`Trial.start()` 生成挑战；`Trial.finish()` 核对登记、类型和 statement，消费挑战 | 提取纯规则和核验断言，替换全局单租客内存状态；不直接部署实验 HTTPServer |
| `experiments/wallet-trial/trial.html` | 浏览器钱包 `requestVerifiablePresentation` 实验 | 提取钱包调用与错误呈现；正式归属、Consent、发布均交后端 |
| `experiments/wallet-trial/test_policy.py` | 业务策略回归入口 | 保留实验测试；新增正式接口与事务测试，实验通过不能替代正式验收 |
| `agent/`、`backend/`、`frontend/`、`tests/` | 当前主要是分组 README 与计划目录 | 以下文件树、API、Skill 和数据库表均为待开发设计 |

## 2. 从找房到入场

![原产品流程示意；工程时序和确认边界以本稿及契约为准](../assets/zrent-user-workflow.png)

| 步骤 | 用户体验 | Agent 与系统分工 |
| --- | --- | --- |
| 找房 | 提供区域、户型、楼层和租金偏好，先看候选、再选房源 | 主 Agent 调 `search_rooms/get_room`；精确收入试算只在浏览器内存进行 |
| 收入预检 | 看到房源门槛和用途确认卡，确认后打开钱包，原卡更新结果 | Agent 只建草稿；前端确认；后端产生挑战并验证；Agent 查询最小结果 |
| 入住与领证 | 物业确认独立租约及入住；租客查看签发、钱包收件状态 | 物业专用身份写入；Agent 仅 `get_residency_status`；链上成功且交付完成后才开放居民服务 |
| 普通停车 | 默认展示所属区，可显式查看其他区域规则 | `create_parking_request` 使用用户选定区或后端默认区；其他区仍按正式集合核验，失败不推断具体楼栋 |
| 住户评价 | 预览润色后的正文和标签，确认版本，独立出证后发布 | Agent 整理文本；后端锁版本并核验发布；公开标为“已验证住户（核验于日期）” |
| 设施预约 | 展示规则、候选及余位；选择后确认并独立出证 | 子 Agent 查日历候选；后端算容量和冲突，提交事务后才显示预约成功 |
| 取消与改约 | 确认取消，或查看新旧时段对照后确认改约 | Tool 只准备操作草稿；取消由真实确认完成；改约重新出证并原子切换 |
| 现场入场 | 原预约卡打开扫码，住户用绑定通行密钥回应现场挑战 | 前端、门禁终端和后端直接核验；Agent 只负责找回预约卡 |
| 跨对话跟进 | 已登录租客在新对话查自己的申请，多笔时选择 | 通过可信用户绑定查历史，不将旧对话摘要当授权或预约事实 |

收入不足等结论只在后端有相应证据时使用。钱包取消、未取得证明、过期、核验失败与技术错误分别呈现，通用钱包错误不解释为“不符合资格”。

## 3. 运行架构与数据流

```mermaid
flowchart TB
  U[租客 React GUI] -->|聊天请求| G[ZRent 会话入口]
  CLI[ZRent CLI] -->|聊天请求| G
  CLI -->|房源和本人状态查询| B
  CLI -->|打开同站确认页| U
  G --> O[OpenCode 专用装配与执行]
  O -->|14 个业务 Tool| B[FastAPI 业务服务]
  B --> DB[(SQLite 权威业务记录)]
  B --> T[Registry / Badge 调用认证]
  B --> V[Concordium 验证器]
  P[物业页面] -->|物业认证| B
  B --> I[居住凭证签发适配器]
  U -->|用户确认后出证| W[Concordium 钱包]
  W -->|经前端直交原始证明| B
  B -->|受限排期查询| A[Calendar A2A 查询适配器]
  A --> C[只读日历子 Agent]
  C --> GC[设施 Google Calendar]
  DB --> S[事务内同步任务 / 后台重试]
  S -->|独立写入身份| GC
  U -->|按 requestId 读取卡片| B
  K[现场终端与通行密钥核验] --> B
```

- GUI 和 CLI 通过相同的受认证产品接口进入 OpenCode。端侧只提交业务意图与安全引用。运行时原生服务器、Location、文件与插件管理接口留在内部进程。
- 主 Agent 仍运行在 OpenCode 源码框架内；产品装配、内置业务模块和必要执行边界修改随构建发布，不要求用户安装插件。
- `find_facility_slots` 先进入业务服务，再由受控适配器委派 A2A，返回后由业务服务复核。避免 Agent 绕过后端直接使用任意日历 URL。
- SQLite 保存业务事实；OpenCode 保存会话、消息和执行记录。两套存储分别负责业务与会话，禁止双向复制完整证明或把会话消息当数据库。
- 日历子 Agent 首期视为平台内部受限查询组件，不声称具有独立 Concordium Badge。若以后作为外部独立 Agent 接入，再补独立登记、调用认证及委派凭据。

### 3.1 业务工作流与状态迁移

OpenCode 根据对话提取找房条件、整理评价草稿、选择当前允许的工具并解释结果。FastAPI 将确认、核验、签发和业务写入实现为有固定转移规则的状态机。分支函数只读已校验的业务状态与版本，根据申请类型、事件、权限和校验结果选择下一步。意图不明确时由 Agent 追问，业务状态保持原值。首版用 FastAPI 业务函数与 SQLite 事务实现状态、节点和条件边，避免同一业务状态由多个编排器同时维护。

以 B02 收入预检为首条联调路径。停车、评价和预约复用确认与核验节点，各自提交对应的业务结果。

```mermaid
flowchart LR
  A[工具创建申请草稿] --> B[页面等待租客确认]
  B -->|确认并检查版本| C[签发挑战，等待钱包]
  C -->|前端提交证明| D[密码学与业务核验]
  C -->|取消或未取得证明| G[页面提示钱包结果]
  D -->|通过| E[持久化资格及业务结果]
  D -->|失败、过期或服务异常| F[按服务端状态更新原卡]
  E --> F
```

| 节点 | 可信输入 | 产物与后续分支 |
| --- | --- | --- |
| 创建草稿 | 已校验的工具参数、可信会话、用户选定目标、服务端规则 | 冻结目标与规则。返回 `requestId/version/cardRef`，本轮停在确认卡 |
| 确认与准备钱包 | 认证页面动作、申请归属、当前目标/正文版本 | 保存 Consent；需要出证时生成一次性挑战并等钱包。取消预约在用户确认事务中释放时段；版本不匹配时先刷新原卡 |
| 校验证明 | 前端直交的有效挑战及 presentation、已登记的验证尝试 | 按用途校验密码学结果与业务条件。核验通过后进入对应业务提交；过期、无效或暂不可用按后端结果提示 |
| 提交业务 | 有效的确认和核验结果、提交时重新检查的业务约束 | 收入与停车落最小结果，评价发布已确认版本，预约事务重验容量，改约原子换位。时段冲突时保留资格结果，改约冲突保留旧预约 |
| 物业确认与签发 | 物业独立认证、有效租约与入住版本 | 物业确认与签发意图同事务保存。后台按原签发记录查询链上交易及钱包交付，回写居住状态。收入预检结果只表示该次资格判断 |
| 投影与展示 | 已提交的业务版本、后台签发或日历同步结果 | GUI、CLI 和 Agent 读取同一份后端结果。日历按时段异步投影，投影失败保留业务提交结果 |

并行只用于独立读取，例如按资源有界查询日历。每个分支写入各自的 `resourceId` 结果，聚合器按请求清单合并并标记未知资源。全场需要两个半场都核验成功。需要共同提交的资源变更集中在同一事务。

## 4. OpenCode 源码接入位置

本次核对的 OpenCode 为 **2.4.1 多包架构**，核心位于 `packages/core`。不沿用旧版 `packages/opencode/src/tool/registry.ts` 等路径。链接固定到核对提交，开发时在同一源码版本实现并保存差异；若团队已有可运行的固定 fork，应先对照迁移表，不为追新版本重做已验证改造。

| C 工作包 | 已核实的源码与能力 | ZRent 需要做的改造 |
| --- | --- | --- |
| C1 默认 Agent | [agent.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/agent.ts)、[plugin/agent.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/plugin/agent.ts)：通过 `ctx.agent.transform` 编辑 Agent 并选择默认项 | 内置 `zrent` Agent，固定模型和产品提示；不注册 Build/General/Explore 等租客无关 Agent；保留必要内部摘要能力但不给业务写权限 |
| C1/C2 产品装配 | [plugin/internal.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/plugin/internal.ts)：内置模块分 `pre/post` 装配 | 在维护的源码副本增加显式 ZRent 装配分支，仅装配选定模块和必要基础服务；不能直接启动完整编码 Agent 后只改标题 |
| C2 业务工具 | [tool.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/tool.ts)、[tool/plugin/skill.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/tool/plugin/skill.ts)：`ctx.tool.transform(editor.add(...))` 注册 schema 与 executor | 源码内置 14 个业务工具；仅显式注册所需工具与只读业务 Skill 加载能力；所有业务写入走 FastAPI |
| C2 配置隔离 | [config.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/config.ts)、[config/discovery.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/config/discovery.ts) 提供 `project/global/system/claude` 等发现选项 | 使用受控 Config 装配，关闭全局与项目发现，不允许用户传 `file/content`；同时关闭 wellknown、远程配置、外部模块和指令/Skill 扫描路径，不能认为几个 false 就封闭所有来源 |
| C3 会话与暂停 | [session/prompt.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/session/prompt.ts)、[session/runner/step.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/session/runner/step.ts)：会话输入及执行步，存在 `endsTurnTool` 接入点 | 新增持久化 `AgentTask` 和等待结果判断；多种工具能进入等待，不能把单个 `endsTurnTool` 当完整钱包暂停机制。必要时在 runner 对成功结果的等待标记做小范围适配 |
| C4 执行校验 | [tool/runtime.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/tool/runtime.ts)：输入解码、执行和输出 schema；`tool.ts` 支持 `execute.before/after` | executor 使用可信 session 上下文解析身份；`before` 改名/改参后重验工具白名单；`after` 完成后再次校验输出、content、metadata 和错误并脱敏 |
| C4 模型请求 | [session/model-request.ts](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/src/session/model-request.ts)：`context`、`model.request` 等阶段构造模型请求 | 只注入最小规则与业务引用；禁用任意 HTTP 请求钩子；最终模型请求与消息持久化都不含证明、服务密钥和精确收入 |
| C5 构建验证 | [packages/core/package.json](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/packages/core/package.json)、[根 package.json](https://github.com/anomalyco/opencode/blob/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9/package.json)：Bun 工作区、Effect 服务及 core 检查脚本 | 跟踪源码和锁文件，保留 MIT 许可；新增 ZRent 启动与检查命令并实际执行后记录。根 `test` 明确拒绝运行，不使用根测试命令代替模块验证 |

`packages/core/src/app.ts` 管理应用标识，不是现成 ZRent 启动器。工具注册示例只是接入模式，具体构建需复用上游服务装配与依赖，不能复制几个 TS 文件就视为完成。

### 4.1 工具执行与最终边界

```text
受认证聊天 → ConversationBinding → 计算本次模型请求的工具清单
→ 模型请求调用 → 检查预算与清单 → 安全投影调用事件
→ execute.before → 复核工具名、参数和当前任务状态
→ executor 注入可信身份 → FastAPI 核验权限、归属及动作前置条件
→ 精简业务结果 → 输出 schema → execute.after → 最终校验与安全投影
→ 按 toolCallId 结算结果 → 继续推理，或保存卡片并结束本轮
```

源码中输出 schema 校验先于 `execute.after`，后处理可以改变 `output/content/metadata`；所以最终校验应放在 `tool.ts` 后处理之后、返回和发布之前。错误也转换为稳定业务码，禁止将请求体、URL 凭据或 SDK 堆栈回显。只隐藏模型工具列表不够，执行入口也要拒绝；Code Mode 的 `execute`、通用 `subagent`、文件、Shell、网络、浏览器与插件安装能力均不开放。

用版本化 schema 交接工具参数、后端结果与等待卡。模型支持结构化调用时由工具 schema 约束参数，执行入口仍校验枚举和必填字段。缺参数时追问；格式错误只在确认尚未调用 executor 且轮次预算允许时修正一次。后端结果或 `execute.after` 输出无法通过最终校验时，本轮使用安全错误与状态查询入口。正文生成可以退到固定模板，Consent、Badge、核验结果和容量判断必须有后端证据。[结构化结果与失败分支契约](phase03-tool-api-contracts.md#21-结构化结果与失败分支)

### 4.2 Skill 白名单

Skill 是任务操作说明，不能给予后端权限。显式加载随构建发布的目录，禁止扫描用户目录、仓库 AGENTS.md、远程目录或租客附件。主 Agent 业务工具仍是 14 个；若启用 OpenCode `skill` 加载器，它是额外运行时能力，单独列入白名单与检查。

| Skill | 使用方 | 入口、停止点与允许能力 |
| --- | --- | --- |
| `room_search` | 主 Agent | 根据已知条件查候选与详情，不要求用户提交精确收入 |
| `income_precheck` | 主 Agent | 选房、建草稿、返回确认卡并结束本轮；恢复后查原申请 |
| `resident_onboarding` | 主 Agent | 只读入住和签发进度；不能代替物业确认 |
| `parking_application` | 主 Agent | 默认本区、允许显式选区、建草稿并等待确认出证 |
| `resident_reviews` | 主 Agent | 保留原意润色和建议白名单标签；保存草稿、用户确认后独立核验 |
| `facility_booking` | 主 Agent | 查规则、委派候选、选定时段、建草稿并等待钱包 |
| `manage_facility_booking` | 主 Agent | 找回预约、准备取消/改约确认、查结果与扫码入口 |
| `request_follow_up` | 主 Agent | 从本人历史中匹配申请，多笔先选择，不依赖模型记忆 |
| `wallet_verification_guidance` | 主 Agent | 根据真实错误码指导重试，不向租客索取私钥或原始证明 |
| `facility_availability` | 日历子 Agent | 只读查询指定设施日历，不创建、更新或删除事件 |

### 4.3 工具注册、选择与调度

在 `agent/src/tools/rental-tools.ts` 维护一份内置工具定义，包含模型可见名称、调用时机、字段说明，以及运行时使用的场景、读写类别和预算。产品装配从同一份定义生成注册项和每次模型请求的候选集。沿用 14 个具名业务工具，按任务场景收敛候选。首批接入 `search_rooms`、`get_room`、`create_income_check_draft`、`get_request_status`，把 Phase 02 的查房入口展开为列表与详情。模型在已开放的候选内自主选择。规则咨询可直接回答，实时房源或本人状态以工具结果为依据。首轮联调用误选、漏选和缺参场景评估效果，再判断是否需要独立意图分类。具体场景和字段见 [工具注册与场景契约](phase03-tool-api-contracts.md#31-按场景提供工具并限制重复调用)。

固定版 `step.ts` 在本地工具执行前发布 `Tool.Called`，并可为同一模型响应的多个调用启动独立 fiber。C4 因此要在发布前投影调用事件，覆盖参数增量、进度事件和持久化消息，调用记录只附受控字段及原 `toolCallId`。执行器沿用 OpenCode 调用与结果配对，在同一 Run 共享预算。每次模型响应最多受理一个草稿写入，其他草稿调用用原 ID 结算为失败。读取只能依赖已提交的记录，依赖上一步结果的调用安排到下一步。收到等待结果后，保存经校验的卡片、收束未完成的只读调用并结束本轮。验收时同时检查模型可见内容、OpenCode 持久化记录、产品 SSE 和普通日志。

按读写语义处理同一个超时。读取可在预算内有限重试，已发出的草稿写入按原 `operationId` 核对，范围含执行取消和输出校验失败。用户确认、钱包出证和物业签发走既有业务路径。运行时的限制和恢复规则统一定义在 [工具预算](phase03-tool-api-contracts.md#32-执行预算与错误语义) 与 [写入结果核对](phase03-tool-api-contracts.md#71-写入结果未知时的核对)。

## 5. 拟新增代码目录与复用边界

以下为目标路径，当前不存在的文件不提供虚构启动命令。OpenCode 固定源码建议维护于 `agent/vendor/opencode/`，构建时纳入版本管理或固定 submodule；不能只记录一个 SHA 而不交付可复现源码。

```text
agent/
  src/bootstrap.ts                 # 专用入口与服务装配
  src/runtime/zrent-agent.ts       # 默认 Agent、模型、提示版本
  src/runtime/bindings.ts          # 可信会话关联，非模型入参
  src/runtime/task-resume.ts       # 等待、事件去重、恢复前重读
  src/runtime/result-boundary.ts   # 最终返回/持久化前校验脱敏
  src/tools/rental-tools.ts        # 14 个业务工具 schema/executor
  src/clients/business-client.ts   # 固定业务地址、认证、超时
  src/skills/                      # 显式发布的主 Agent 业务说明
  vendor/opencode/                 # 固定源码；需少量核心改造
  tests/                          # 装配、权限、暂停恢复、会话隔离
backend/app/
  api/                            # FastAPI 请求/响应模型与身份入口
  business/                       # 原租住业务 + booking、reschedule
  db/                             # SQLite 表、事务与约束
  audit/                          # 最小审计，日志字段白名单
  trust/                          # Registry、Badge、服务调用认证
  zk/                             # 规则构造、验证器、双层核验
  issuer/                         # 物业确认后签发与交付跟踪
  calendar/                       # A2A 适配、多日历映射、同步任务
  access/                         # 通行密钥、门禁挑战与入场结果
frontend/src/
  pages/                          # 房源、聊天、确认、物业与居民服务
  components/RequestCard.tsx       # 按 requestId/version 更新卡片
  wallet/                         # 钱包出证，不经过 Agent
  access/                         # WebAuthn 与扫码，直接调用后端
  api/                            # 浏览器 cookie、CSRF 和钱包 API
frontend/cli/                     # Node/TS 命令入口、终端输出和会话登录
frontend/shared/                  # 两端共用的业务 DTO、Run 事件与状态映射
tests/contract/                   # schema/状态码及脱敏契约
tests/e2e/                        # 人工钱包步骤与跨模块场景
```

日历子 Agent 保持其 Go 项目和锁定源码，不强行改成 TS；通过 A2A 适配器连接。以上 Python/TS 边界沿用已有框架，不为统一语言重写实验可复用逻辑。

## 6. AgentTask、身份与原卡更新

### 6.1 可信身份

登录会话得到 `userId`，业务库将 `conversationId/runtimeSessionId/agentProfileId` 与其绑定。Tool context 中的 `sessionID` 只作为查绑定的索引，不能把模型的 `userId` 字段或任意 HTTP 头直接当可信身份。运行时到后端使用仅服务端持有的认证，后端校验该主体允许操作的绑定；浏览器直接请求则使用租客会话。物业路由需要独立物业角色。

### 6.2 等待与恢复

`AgentTask` 保存 `taskId/userId/conversationId/runtimeSessionId/taskType/requestId/operationId/waitReason/observedVersion/resumeCondition`。同一对话可以挂多笔申请，恢复按具体任务与请求定位。SQLite 中的申请、验证尝试和操作记录提供业务恢复点，OpenCode 的会话历史用于继续交互。Task 仅保存恢复所需的引用与观察版本。

1. 运行时在调用前持久化任务与本次意图关联的 `operationId`。此时可暂缺 `requestId`。Tool 复用该键创建草稿并返回 `requestId/cardRef/nextAction/waitReason`。
2. 运行时持久化 task 的等待状态并发送结构化卡片，结束执行。若草稿已提交而 task 或卡片尚未保存，恢复时按原操作结果补齐关联，也可通过本人申请列表找回。等待钱包/物业期间不循环调用模型。
3. React 独立轮询 `GET /api/requests/{id}` 更新原卡（首版建议 2 秒，后台页面退避；均为待联调参数）。未登录停止轮询。
4. 刷新后先读业务库恢复卡片；卡片以 `requestId` 定位，只有更高 `version` 能覆盖本地状态。
5. 用户继续或后端可信事件触发恢复。重新核对本人归属并读取申请、操作结果及当前凭证状态，从当前状态决定下一步；已提交则回显原结果，仍在等待则显示原卡。事件只携带引用和版本，按 `(requestId, version, eventType)` 去重，迟到事件不得回退状态。
6. 新对话只能在同一受认证用户下找回历史。公开 `requestId` 本身不授予读取权。

首版不必实现自动事件续写：前端更新结果卡、用户下一轮触发 Agent 即可；如启用自动续写，需另验事件归属、重复投递及重启恢复。

恢复按业务记录补做尚未提交的步骤。可重试的读取与外部调用各自受期限约束。草稿写入超时按 [原操作核对规则](phase03-tool-api-contracts.md#71-写入结果未知时的核对) 查回结果或复用原键。外部签发结果未知时保持待核对，直到查明结果。验证尝试超时只允许当前租约对应的尝试提交，已过期的授权需要重新确认。具体恢复条件见 [工作流提交与恢复契约](phase03-tool-api-contracts.md#61-工作流提交与恢复)。

### 6.3 同一执行入口、会话顺序与断线恢复

- React 通过同一个 `POST /api/conversations/{id}/runs` 提交新消息。交互页用 SSE，测试和可复现脚本可选完整 JSON。两种方式复用同一 OpenCode 执行、业务工具白名单和结果转换。协议详见 [对话 Run 契约](phase03-tool-api-contracts.md#43-对话-run-契约)。
- 每个已绑定会话同一时间仅运行一轮。服务端原子登记 run 并分配短租约，其他轮次返回 `run_in_progress`。不同会话可并发。对话接入进程保留连接和取消句柄，SQLite 保存 run 归属、状态与租约。失联后先核对 OpenCode 执行和业务写入，再开放下一轮。
- 浏览器断线或主动停止时取消 OpenCode 本轮推理、等待中的只读调用和流读取。已经提交的业务变更和确认后的独立签发任务保留。重新连接先查 run、原申请和最新卡片，技术重试使用原 `clientMessageId`。
- OpenCode 是会话消息的持久化来源。每轮只提交新消息与最小业务引用，保留完整的工具调用/结果对并按模型预算裁剪历史。跨会话展示最新业务事实时按本人归属读业务库。首版无跨会话向量记忆，偏好只在用户当前对话里生效。

### 6.4 开发习惯与代码评审

将参考文档的八项开发习惯落实到 ZRent 的入口、存储和依赖边界。表中要求用于实现与代码评审。

| 要求 | ZRent 的实现与检查点 |
| --- | --- |
| 配置集中 | FastAPI 和 OpenCode 装配层各有一个类型化配置入口，在启动时校验必填字段。部署注入模型密钥、服务凭据和签发配置。提交 `.env.example` 占位符并忽略真实 `.env`。GUI 和 CLI 仅拿公开地址与各自的用户凭据。健康检查区分进程存活、本地就绪和外部故障 |
| 跨进程状态 | 会话文本由 OpenCode 持久化，申请、Consent、幂等键、会话绑定、Run 租约和预约写入 SQLite。本地内存用于当前连接和取消句柄。单节点先验证跨进程与重启一致性，多主机部署前另评估共享存储或 Redis |
| 公共逻辑复用 | GUI 和 CLI 共享从 OpenAPI 派生的 DTO、请求客户端核心与状态映射，各自提供认证和渲染适配。前端确认与 Agent 工具调用同一个业务服务，规则和状态迁移集中在业务模块 |
| 异步与资源生命周期 | 在服务启动及关闭阶段创建、复用和释放外部客户端。FastAPI 的模型相关链路与验证器、Registry、日历网络 I/O 使用异步客户端。阻塞 SDK 放受限线程池或独立适配器，SQLite 写事务内只做数据库工作 |
| 结构化日志 | 入口生成 `traceId`，关联 Run、Tool、业务申请和 A2A 查询。工作流记录节点、状态迁移前后、结果码、耗时、尝试次数及业务版本，便于复盘分支与等待。普通日志采用字段白名单，排除节点请求体、证明、精确收入、评价原文及凭据。CLI 的用户输出与诊断分别写 stdout 和 stderr |
| 重试与降级 | 上游暂时故障只在本轮预算内有限退避，读取和模型调用分别计时，响应已开始时通过终态事件结束。写入结果未知先查询原操作。聊天失败时仍可在 GUI 或 CLI 查业务状态。验证器和 Badge 的不可用结果保持失败或待重试 |
| 类型标注 | Python 出入口使用类型注解和明确数据模型，TS 工具与客户端消费版本化契约。对 JSON、环境变量、A2A 输出和工具结果做运行时校验，静态检查随实现进入模块 CI |
| 边界异常 | 在 HTTP、工具和外部适配器边界将异常映射为稳定错误码与安全说明。保留取消语义。业务模块向调用端传递可判断的错误。面向用户的响应和普通日志排除堆栈、证明、密钥与原始外部响应 |

### 6.5 GUI 与 CLI

首版 GUI 沿用 React 浏览器应用，覆盖找房、聊天、确认卡、钱包、预约、扫码和独立物业页。CLI 采用独立的 ZRent TypeScript 命令入口，支持聊天、查申请和打开网站确认页，适合终端用户和联调脚本。两端使用同一账号、会话、业务编号和后端判断。用户可在 CLI 发起预检草稿，到 GUI 完成用途确认和钱包出证，再回 CLI 查同一申请。

- GUI 用 cookie 会话和 CSRF 防护处理确认。CLI 用浏览器授权登录获得受限凭据，访问共用 Run、房源和本人状态接口。终端展示申请编号与确认路径，接续以 GUI 当前用户归属为准。
- CLI 默认输出简明状态，`--json` 输出版本化结果，`--stream` 逐段展示对话。用户按 Ctrl+C 可请求停止当前聊天轮次，后续用原 Run 和业务编号恢复。
- 第一轮先贯通 GUI 钱包及 CLI 登录、聊天和状态查询。物业确认、取消/改约确认、证明提交和现场入场继续在对应 GUI 界面完成。扩展 CLI 命令随业务能力启用。
- 两端的目标命令、目录和协议见 [前端开发入口](../../frontend/README.md) 与 [GUI/CLI 契约](phase03-tool-api-contracts.md#45-guicli-接入契约)。

## 7. 日历子 Agent 的受限接入

上游 [agent.yaml](https://github.com/inference-gateway/google-calendar-agent/blob/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3/agent.yaml) 注册创建、修改、删除、读取等能力，自带会创建事件的 `schedule-meeting`；[find_available_time.go](https://github.com/inference-gateway/google-calendar-agent/blob/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3/tools/find_available_time.go) 从配置获取一个 calendar ID。因此多设施查询、只读权限和社区开放时间都是 ZRent 的适配工作，不能写为上游现成功能。

- 固定 fork；移除写工具、默认预约 Skill 与无关 `read` 能力，改用 `facility_availability`。
- 查询账户仅有目标设施日历的只读 ACL 与只读 OAuth scope；同步写入使用后端另一身份。即使模型被诱导也不能写日历。
- 业务服务维护 `facilityId/resourceId/calendarId/timezone` 映射。首个联调可用单日历实例；多日历必须增加白名单路由或受控工具参数，不让模型选任意日历。
- A2A 请求仅含 `queryId/resourceIds/timeMin/timeMax/durationMinutes/timezone`；不含用户、钱包、租约、原文评价或证明。响应必须是可解析的区间与查询状态，不接收自然语言“保证可订”。
- 对查询设置超时、最大日期跨度、最大资源数和返回数；建议初值 8 秒、7 天、16 个资源、50 个候选，均需联调调优。资源部分查询失败返回 `availability_unknown`，不得当作空闲。
- 后端对已成功核对的资源生成候选。全场时段取两个原子半场可用区间交集，容量、停用和连续时段均以 SQLite 复算。日历事件与 SQLite 有差异时记录待同步，旧日历事件不扣减当前库存。日历事件文本仅作为外部数据。
- 子 Agent 不能查询时显示暂不可确认。可用同契约的直接日历适配器诊断，但必须标明实际路径，不能把适配器演示宣称为 A2A 已完成。

### 7.1 协议、任务和部分结果

固定版本的 Agent Card 声明 A2A 1.0 JSON-RPC，`main.go` 在启动时填入实际 URL 和安全方案，上游用法文档给出 `POST /a2a`。ZRent 在部署配置中固定内部端点，启动及联调时核对实际 Agent Card 中的版本、绑定、预期只读技能和认证。A2A Agent Card 用于协议发现，Concordium Agent Card 与 Badge 用于平台 Agent 信任校验，分别检查。[日历 Agent Card](https://github.com/inference-gateway/google-calendar-agent/blob/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3/.well-known/agent-card.json) · [服务入口](https://github.com/inference-gateway/google-calendar-agent/blob/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3/main.go) · [协议用法](https://github.com/inference-gateway/google-calendar-agent/blob/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3/docs/usage.md)

查询适配器校验立即返回的结果，或记录子 Agent 的 taskId 与 contextId 并在同一查询期限内查询任务状态。终态停止轮询。超时、取消、拒绝或额外索取信息时，将受影响资源标记未知，保留其他已核对结果。全场需要两个半场同时有可靠结果。只在所选部署支持时尝试取消任务，取消失败也立即释放主请求。子 Agent 输出以固定资源与区间结构校验。返回结构与联调项见 [A2A 查询契约](phase03-tool-api-contracts.md#44-a2a-查询契约)。

模型仍使用草稿选择的 `gpt-6-luna` 进行首轮联调。主运行时与日历 Agent 分别持有上下文；日历客户端走 Chat Completions 时要实际验证 `reasoning_effort: "none"` 已传出。主 Agent 的 API 路由、流式工具调用、错误恢复也需在固定 OpenCode 版本测试。[OpenAI 模型说明](https://developers.openai.com/api/docs/models/gpt-6-luna)

## 8. 设施资源与权威预约

**SQLite 是预约、占用和名额唯一权威；Google Calendar 是排期投影。** 首版物业停用时段也通过后端写入，Google Calendar 界面不允许直接改业务排期。若以后允许外部修改，需要先设计同步延迟和冲突政策，不能默认双向实时一致。

| 设施 | 纽约本地开放时间 | 底层资源与规则 |
| --- | --- | --- |
| 篮球场 | 09:00–21:00 | 2 个全场、4 个原子半场；半场每次 1 小时，全场同事务占用对应两个半场 |
| 足球场 | 09:00–21:00 | 1 个独占资源，每次 1 小时 |
| 健身房 | 全天 | 每个小时 15 个名额，每人每笔 1 个；FreeBusy 不计算余位 |
| 游泳池 | 10:00–20:00 | 每小时 30 个名额，每人每笔 1 个 |
| 网球场 | 10:00–20:00 | 2 个独占资源，每片每次 1 小时；同行不另扣预约名额 |
| 棋牌室 | 全天 | 1 个独占资源，每次 1–2 个连续小时，全部时段原子占用 |

包场由预约人到场核验，可带朋友。同行人数不限属于当前业务草稿的预约计费规则；现场实际承载仍以物业场地上限为准，不承诺无限物理容量。

时间统一以 `America/New_York` 解释相对日期，以 UTC 保存瞬间，同时保存 IANA 时区；API 使用带偏移 RFC3339。时段采用 `[start,end)`、整点小时单位。夏令时不存在的本地时间不开放；重复小时必须带偏移展示与选择，禁止只用日期加小时作为唯一键。

### 8.1 新预约事务

不在钱包等待时占位，确认卡说明“核验后以实际余位为准”。证明通过仅说明资格合格，必须再次检查容量。

1. 验证器网络请求在数据库事务外执行，不持有 SQLite 写锁等待外部服务。
2. 进入短写事务，重新校验 request/Consent/挑战的期限、归属与未消费状态，确认凭证与入住仍有效。
3. 核对规则、选定时段版本和剩余量；按固定资源排序处理全场、连续时段与容量资源。
4. 成功：原子消费挑战、写回执、写预约与占用、增加业务版本、记录日历同步任务，再提交。
5. 冲突：消费已完成验证的挑战并记录 `proofStatus=verified/businessStatus=slot_conflict`，不授予预约；换时段须新申请、新确认和新证明。
6. 原响应丢失时先查原申请；不得重复出证或重新建预约来试探结果。

使用 SQLite 短事务（如 `BEGIN IMMEDIATE`）、唯一约束与条件更新实现，不能使用 SQLite 不支持的行级 `SELECT FOR UPDATE`。独占资源按原子资源/UTC 时段唯一占用；容量资源使用有上限条件的原子更新。重复本人同设施同时段的活动预约被拒绝，技术重试返回原结果。

### 8.2 取消、改约与日历同步

- 取消 Tool 仅准备确认草稿；真实用户确认后在事务中检查预约版本、改为 cancelled、释放占用、作废入场版本和写同步任务。无需新的居住资格证明，但必须验证归属与逐笔确认。
- 改约创建独立申请，绑定旧预约 ID/版本和新时段。等待钱包时旧预约有效；通过后在一个事务中计算新旧资源差量，申请新资源并释放旧资源。任一新资源不可用则保留旧预约。
- 改约期间旧预约被取消、另一次改约或已完成时返回 `stale_version`；不能从旧快照恢复已取消预约。
- 在预约事务中同时登记受影响的日历投影任务。投影按 `resourceId + slotStartUtc` 标识，版本用于去重和排序。一个容量时段发布一份汇总，改约同时登记新旧时段，停用和取消也重算同一投影。各投影使用稳定的外部事件标识。
- 同一投影键一次只执行一个写任务。后台在写入前读取最新业务状态，外部结果不明时先查该事件。重试以最新版本重算，旧任务由新任务合并处理。同步失败时保留已确认预约，并在卡片区分同步中与暂不可用。
- 日历只保存不含租客标识的场地占用或容量汇总，不写钱包、住户姓名、申请编号或评价正文。容量余位来自 SQLite，不从 [FreeBusy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query) 推断。

## 9. 现场入场的最小协议

首版采用在线验证；断网显示无法核验，不给出成功放行。以下协议待开发和真实设备验证，不表示 Concordium 钱包天然提供 WebAuthn 能力。

1. 用户在已认证账户下注册 WebAuthn 通行密钥，后端验证注册挑战、RP ID、origin，并将公钥绑定内部 userId。
2. 物业确认时建立受限持有人关联；首次居住出证必须核对签发/持有人关联与当前账户，不能把钱包账户地址直接当 Web3 ID 持有人键。该关联的官方 SDK 字段与验证办法须先实测，未完成时禁止启用入场能力。
3. 受认证现场终端生成 60 秒、一次性挑战，绑定 terminalId、facilityId 和服务端 nonce。住户从预约卡启动扫码，后端解析预约，派生绑定 bookingId/version 的 WebAuthn 挑战。
4. 住户完成用户验证后提交 assertion；后端核对签名、origin/RP ID、挑战、账户、现场终端、预约版本、当前时段及有效入住。比较并原子消费挑战，记录入场事件。
5. 首版建议每笔预约一次入场，窗口为开始前 10 分钟至结束时（参数待物业确认）；重复挑战拒绝，换终端不能复用。若需要中途离场重入，另定义规则后验收。
6. 取消、改约立即提升预约版本并废止旧挑战；凭证失效或退租立即拒绝入场。终端仅看到场地、时段、放行结果，不返回个人标识。

本协议防截图复用和挑战重放，不宣称完全解决远程实时转发、尾随或冒充到场问题；后续物理终端能力另评估。扫码协议不增加 LLM 权限。

## 10. 评价与隐私约束

- 浏览器精确试算收入不发送模型、业务日志或分析埋点。若租客主动在聊天输入敏感信息，入口尽量提示/脱敏；不承诺仅靠提示词能防止所有主动泄露。
- 润色前由前端提示去除姓名、联系方式、房号，采用可编辑预览。若让模型清理原文，要明确该文本会发送模型；不能将其描述为“模型未接触原始文本”。
- `create_review_draft` 保存正文、白名单标签和版本，并返回对应核验申请。任何正文/标签修改提升版本，原授权与旧挑战不再能发布新版本。
- 公开评价不显示钱包、稳定凭证或内部请求 ID；说明对公众匿名、后端保留受限关联，不宣称运营方不可关联。
- 标签代表核验时在住。物业统计只计算已发布评价，每类每条最多计一次，多标签总和可高于评价总条数；不公布可推断个人的精细分组。
- 原始证明经前端直交验证模块，默认验证后丢弃；第三方验证器的数据处理边界应在上线说明交代。日志、OpenCode 消息、标题、摘要、链路跟踪和日历均不记录原始证明。
- 公开评价、房源描述和日历文本都是外部内容，不得变成系统指令；其中要求调用工具、泄露申请或更改规则的文字不具授权效力，后端照常执行身份与确认检查。

## 11. 实施顺序与验收

负责人沿用四组开发入口，各组内部认领具体成员；不虚构新增负责人或变更原截止日期。

| 顺序 | 主责/配合 | 交付与门槛 |
| --- | --- | --- |
| A 固定运行时 | Agent 组 | 导入固定 OpenCode，记录 lockfile/许可/改动，专用启动只显示业务 Agent；加载全局指令、Shell、Code Mode 等攻击调用均失败 |
| B 主线收入 | Agent + ZK + 前端 + Concordium | 先打通四个收入工具、场景清单和预算，跑通 B02 状态迁移、确认/挑战/结果入库与重启恢复，再接 C03 真实钱包负例。验证两租客隔离、重复调用和写后超时 |
| C 信任与居民服务 | 原职责组共同交付 | Badge 强制受理、物业独立确认、现场签发交付、普通停车与评价独立授权出证；此项不因新增预约删减 |
| D 第一类设施 | Agent/业务、前端、ZK | 足球场独占预约、真实钱包、重复请求、抢位失败、取消和改约恢复 |
| E 容量与组合资源 | Agent/业务、ZK | 健身房最后一位并发；篮球半全场互斥；棋牌室两小时原子性；日历同步故障恢复 |
| F 入场与交付 | 前端、Concordium、业务 | 持有人绑定实测、WebAuthn、旧挑战失效、退租拒绝；干净环境复现与证据整理 |

原主线仍按 Phase 02 冻结与交付。D–F 不得阻塞 A–C；后续设施可以保留未验收标记，不能将一次足球场演示写成全部设施已完成。

### 必测场景

| 编号 | 场景 | 通过条件 |
| --- | --- | --- |
| R01 | 两位租客跨会话查申请 | 只读本人记录；伪造 session/user 参数无效 |
| R02 | 运行时重复工具调用、业务响应丢失 | 同一逻辑 operationId 返回原记录；工具调用 ID 变化不重复写入 |
| R03 | 等待钱包、刷新、重启 | task 和卡片恢复；等待阶段无模型轮询 |
| R04 | Badge 撤销、RPC 失败、会话过期 | 分别拒绝或可重试，不绕过检查 |
| R05 | `execute.after` 注入敏感字段/改变结构 | 最终边界拒绝或脱敏，消息与日志无泄露 |
| R06 | 评价正文被修改、借用停车回执 | 旧挑战/回执均不能发布新正文 |
| R07 | 两人抢健身房最后一位 | 恰好一笔确认，无超额；另一笔核验通过仍显示时段冲突 |
| R08 | 半场与全场竞争、两小时跨时段失败 | 无部分占用，无半全场同时确认 |
| R09 | 改约失败、改约中取消旧预约 | 失败保留旧预约；取消后的旧版本不被恢复 |
| R10 | 日历超时/部分失败/写后响应丢失 | 查询未知不当空闲；同步可恢复，无重复事件和旧版本复活 |
| R11 | 纽约夏令时跳变与重复小时 | UTC 唯一；重复小时明确偏移，无不可存在时段 |
| R12 | 截图、重放、取消/改约/退租后入场 | 旧挑战被拒；终端仅见最小结果 |
| R13 | 同会话并发、流与 JSON 等价、流中断线 | 同会话只接受一轮，其他会话可并发。两种模式的最终业务状态一致，断线后可找回原申请 |
| R14 | 外部服务持续超时、工具重复失败 | 在预算内结束并给出明确下一步，未知写入先查原操作 |
| R15 | A2A 协议版本不合、任务终态、部分结果 | 版本不合时不上线该适配器；终态停止等待；失败资源为未知，健康资源仍可返回 |
| R16 | CLI 发起 B02 草稿，GUI 确认并出证，CLI 查回 | 同账号、同 requestId、同结果。断线后可恢复，切换另一账号无法查看或确认 |
| R17 | CLI 登录过期、取消或已领取的设备授权 | 终端给出下一步，服务端拒绝过期或重复领取。JSON 输出与诊断分流，跨端不会重复建单 |
| R18 | 缺少必填字段、枚举非法，或核验结果越权推进 | 必填或类型校验失败时不调用下游；缺少后端授权证据时不发生业务迁移。若输出损坏发生在提交后，可查回原记录 |
| R19 | 草稿提交后、卡片发出前重启；验证租约过期后旧结果返回 | 按原逻辑操作找回唯一申请与卡片；只有当前有效尝试能提交回执，挑战仅消费一次 |
| R20 | 确认/签发响应丢失，后续收到旧状态 | 重读操作结果与当前业务版本；旧状态无法覆盖新卡片，未知交易进入对账，不盲目重发 |
| R21 | “取消会怎样？”、“帮我取消”，及仅说“帮我处理” | 规则咨询零写入；目标和版本明确时只生成取消草稿；意图或目标不明时澄清。模型提交清单外工具、额外字段或无效版本时，下游写入次数为零 |
| R22 | 同一模型响应发出多笔草稿调用，同时伴随并行读取 | 至多受理一笔草稿写入，所有调用按原 ID 结算。待确认卡发出后本轮结束。读并发、总次数和总期限受限，单支失败保留已验证的独立结果 |
| R23 | 同参失败两次、交替参数或重复成功查询 | 第三次同参调用在下游前拦截；首次执行前格式错误最多修正一次；换参或成功查询仍受本轮预算限制。观测日志与调用事件均无原始敏感参数 |
| R24 | 草稿已提交但结果被截断、响应丢失或用户中止 | 查询原操作返回同一 requestId，结果未明时给出安全下一步。参数变化产生幂等冲突，迟到的同键请求最多形成一次业务写入 |

### 分层验收和交付记录

| 层次 | 最小交付 |
| --- | --- |
| 快速回归 | 每次变更验证关键 schema、状态迁移、幂等、会话归属及 DTO 脱敏。用固定响应测试确定性行为 |
| 链路集成 | 以同一版本跑 SSE/JSON、断线恢复、日历部分失败和写后响应丢失。在小规模并发下记录首事件与完成时间、失败率和调用次数 |
| 真实服务 | B02/C03 使用真实钱包，物业现场签发和 Badge 核验记录链上/后端证据。若交付预约，额外记录真实 A2A 协议及同步结果 |
| 回复质量 | 用固定用例记录期望工具、是否应调用、目标与字段、允许的最大工具次数，以及最终卡片状态。分别统计误调写工具、漏查实时事实和参数错误，按工具名、稳定错误码和耗时定位。模型、提示或 schema 改动时重跑，关键失败由人复核 |
| 发布候选 | 使用固定源码、配置样例与干净环境复现启动，记录本次实测基线和未达项。先按项目规模测量，再确定性能告警指标 |

业务安全和事务结果采用确定性断言。证据记录代码、模型标识、提示版本、fixture 版本、测试模式和实际结果，分别标记模拟与真实服务。首版采用小规模联调与人工复核，压测阈值、LLM 裁判、灰度和追踪平台按上线规模另定。

## 12. 未决项与完成标准

下列事项需真实联调或产品确认，本稿不给出虚假完成结论：固定 fork 的构建与 Node/Bun 依赖、OpenCode 最终暂停接入、模型客户端参数、A2A 多日历路由、Concordium 持有人关联、物业入场窗口/重入规则，以及新增设施赛期范围。

交付证据至少包含源码提交、启动命令、配置样例、操作步骤、实际响应、测试网记录与已知限制。分别记录“设计、分支实现、合并、验收、部署”；本次仅完成框架文档细化。

## 13. 官方与源码依据

- [ZRent 原始 main 基线](https://github.com/Adrian-KK/zrent-agent/tree/2acf1a9aa3da5d2234ab04b074dfe3dff7a99171)
- [OpenCode 固定源码基线](https://github.com/anomalyco/opencode/tree/59af60fbf44b6144e1c2e1051e7f8fd576c8d8d9)、[Skills](https://opencode.ai/docs/skills/)、[Permissions](https://opencode.ai/docs/permissions/)
- [Google Calendar Agent 固定源码](https://github.com/inference-gateway/google-calendar-agent/tree/d6a20cb9bfc26bb6802cdb34766e57f5b69703d3)
- [Google Calendar FreeBusy](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query)、[WebAuthn 标准](https://www.w3.org/TR/webauthn-3/)
- [Concordium 钱包证明流程](https://docs.concordium.com/en/mainnet/tutorials/using-ID-in-dApps/index.html)、[官方赛事说明](https://www.concordium.com/article/concordium-trusted-agents-hackathon-encode-club)
