# Phase 03 · Tool、REST 与状态契约

**2026-11-28 · 修订版 6 配套设计，待实现。** 适用 [框架细化稿](phase03-zrent-agent-framework-draft.md)。既有收入接口路径沿用 Phase 02。正式业务接口以 FastAPI OpenAPI 和同版本示例为准。SSE 事件与 A2A 适配器各有独立契约。

## 1. 通用请求与身份

- 所有产品 API 路径均在 `/api` 下。GUI 使用浏览器会话与 CSRF 防护。CLI 使用受限用户凭据。OpenCode 运行时使用服务身份和后端可校验的 ConversationBinding。物业及现场终端分别使用受限角色。
- 模型参数不含 `userId/agentId/sessionId/issuer/network/threshold/challenge/consentConfirmed`。服务端拒绝额外字段，不接受模型自行声明的授权。
- 同一用户可拥有多条 conversation；列表与跨对话查询按可信 userId 归属过滤。`requestId`、`bookingId` 不作为访问令牌，未归属记录统一返回不可访问结果。
- `Idempotency-Key` 对所有创建、确认及业务写入必填，由前端操作或受控运行时生成，作用域为 `(principal, action, operationId)`。同键同 payload 返回原结果，不同 payload 返回 `idempotency_conflict`。
- `toolCallId` 是一次模型调用；`operationId` 是一次逻辑操作；`requestId` 是申请；`bookingId` 是正式预约。运行时按 `(taskId,intentVersion,action)` 持久化 operationId，技术重试复用，用户明确重新申请才提升 intentVersion。
- 更新与取消携带 `expectedVersion`，过期快照返回 `stale_version`。逻辑操作记录与业务写入在同一事务，不能先提交业务再补幂等记录。
- 业务确认只能来自认证用户页面。模型“我已确认”、聊天回复中的真假布尔值及工具重试均不能创建 Consent。

## 2. 返回结构与卡片

下例表示工具成功读取了一笔时段冲突的申请。外层 `ok` 描述调用是否成功，业务结果由 `businessStatus` 表达。分页返回列表和游标。工具执行失败时返回 `ok: false` 及 `error: {code, retryable, nextAction}`，说明文字从业务码映射。

```json
{
  "ok": true,
  "requestId": "req_example",
  "version": 3,
  "action": "facility_booking",
  "proofStatus": "verified",
  "businessStatus": "slot_conflict",
  "waitReason": "waiting_user",
  "nextAction": "choose_another_slot",
  "cardRef": {"kind": "request", "id": "req_example"},
  "data": {"facilityId": "gym", "bookingId": null}
}
```

前端根据 cardRef 和本人会话取卡，不使用模型拼写的 URL/HTML。`verificationUrl` 若为兼容旧示例保留，只能是受认证的同站路径，不能内含持有人键、原始证明或 bearer secret。钱包挑战与 statement 由前端直接读取 proof-request 端点，不返回模型。

卡片展示后端确认的房源门槛、正文版本、新旧时段和状态；允许按钮由后端给出受限枚举，禁止模型添加任意动作。`version` 是业务聚合单调版本，提交和状态变更时增加；晚到响应不得覆盖更新版本。

### 2.1 结构化结果与失败分支

- 工具入参、后端响应和 OpenCode 最终工具结果分别按版本化 schema 校验。结构化结果按接口区分成功与失败，申请卡必须有 `requestId/version/cardRef` 及该动作对应的状态枚举。FastAPI 根据持久化状态生成 `waitReason/nextAction`，OpenCode 和前端按枚举展示。聊天文本只用于解释和追问。
- 参数缺失时请用户补充。首次格式错误且执行尚未开始时，可在本轮预算内修正一次；修正后仍不合法则停止。核心状态字段缺失或互相矛盾时，返回安全错误并引导查询原申请。若写入已经发出，沿用原操作编号核对结果。
- 选填的展示文本缺失时可使用模板。必要证据缺失时停在当前阶段或按业务规则失败。钱包报告取消或未取得证明时显示对应结果。Badge 或验证服务不可用时保留申请供核对或重试，资格结果以实际验证记录为准。
- 列表工具首轮联调采用默认 5 条、单次送入模型最多 10 条。需要更多时用游标或收窄条件。房源返回选房所需公开字段，候选返回时区、时间、余位和可引用的 `slotOfferId`。长正文按字段限制送给模型，完整预览由认证页面读取。先裁剪列表和可选文本，再校验 DTO，保留版本、状态、引用及下一步。工具错误使用稳定码和安全说明，并按原 `toolCallId` 返回失败结果。

## 3. 14 个业务 Tool

所有工具执行前均校验服务身份、会话绑定与工具白名单；写入类还检查 Agent Badge。公开读取的 Badge 失败策略由服务统一配置，不给模型跳过受理检查的路径。下表参数只列业务字段，分页大小最大 50，查询时限和字符串长度在 schema 固定。

| Tool | 模型入参 | 返回要点 | REST 映射与写入边界 |
| --- | --- | --- | --- |
| `search_rooms` | `filters:{zoneId?,bedrooms?,floorMin?,floorMax?,rentMin?,rentMax?},cursor?,limit?` | 房源 ID、公开字段、nextCursor | `GET /api/rooms`；无精确收入字段，不做资格结论 |
| `get_room` | `roomId` | 详情、月租、公开收入门槛、ruleVersion | `GET /api/rooms/{id}`；目标必须来自正式目录 |
| `create_income_check_draft` | `roomId` | draft request、用途和确认卡 | `POST /api/requests {action:income_precheck,target:{roomId}}`；只建草稿 |
| `get_request_status` | `requestId` | 三类状态、申请版本、最小结果、下一步。已关联本人预约时同时返回 `bookingId/bookingVersion` 与时段摘要 | `GET /api/requests/{id}`；查本人，证明不出模型 |
| `create_parking_request` | `zoneId?` | 选定区、普通停车规则、确认卡 | `POST /api/requests {action:parking_general,target:{zoneId}}`；缺省区由后端确定；专属停车未启用时拒绝，不悄悄降级 |
| `create_review_draft` | `communityId,body,tags[],draftId?,expectedVersion?` | draftId、draftVersion、对应 requestId、正文预览 | 新建 `POST /api/review-drafts`；修改 `PATCH /api/review-drafts/{id}`；保存并创建独立 resident_review 草稿申请，尚不发布 |
| `find_facility_slots` | `facilityIds[],timeMin,timeMax,durationMinutes,preferences?` | slotOfferId、场地、起止、剩余量、checkedAt、expiresAt、完整/未知查询状态 | `POST /api/facility-slot-queries`；只读业务数据，可记录查询结果；后端委派 A2A 并复算 |
| `create_facility_booking_request` | `slotOfferId` | 场地时段快照、单人/包场规则、确认卡 | `POST /api/requests {action:facility_booking,target:{slotOfferId}}`；不预占、不直接创建正式预约 |
| `get_residency_status` | 无 | 未入住/签发中/交付中/可用/失效及下一步 | `GET /api/me/residency`；不返回楼栋以外的精确地址或持有人标识 |
| `list_my_requests` | `type?,from?,to?,cursor?,limit?` | 本人历史与卡片引用 | `GET /api/requests`；不可用 userId 参数查询他人；type 限已支持枚举 |
| `list_public_reviews` | `communityId,cursor?,limit?` | 公开正文、标签、核验日期及历史标记 | `GET /api/communities/{id}/reviews`；不含内部 requestId/钱包标识 |
| `cancel_facility_booking` | `bookingId,expectedVersion` | 取消草稿 requestId、旧预约摘要、确认卡 | `POST /api/requests {action:facility_cancel,target:{bookingId,expectedVersion}}`；名称保留，语义是准备取消；真实确认才释放时段 |
| `reschedule_facility_booking` | `bookingId,expectedVersion,slotOfferId` | 新旧时段、独立改约申请与确认卡 | `POST /api/requests {action:facility_reschedule,target:{bookingId,expectedVersion,slotOfferId}}`；确认并重新出证后切换 |
| `list_facilities` | `type?,date?` | 设施、原子资源、开放时间、容量、时区、规则版本 | `GET /api/facilities`；只读，不能更改设施规则 |

`facilityIds` 最大 16；durationMinutes 必须符合设施规则，不能把上游日历通用的 15 分钟单位直接用于本项目。slotOffer 建议有效 120 秒，是候选快照而非预留票据，创建申请与最终提交仍重验。过期返回 slot_offer_expired，重新查询不直接继承旧 Consent。

`create_review_draft` 修改已确认内容时作废旧挑战并新建关联申请；已发布评价的编辑不在首版工具契约中，返回明确不支持。tags 去重并限制为配置中的类别，不信任模型任意分类键。

### 3.1 按场景提供工具并限制重复调用

每次模型请求的候选集取自已启用模块、可信会话权限和当前任务场景。模型对意图的判断仅用于缩小候选范围。实时数据须通过允许的读取获得，缺少信息时先澄清。用户询问规则、比较选项或仅提到“预约”“取消”时，可回答或读取规则，写入需要本轮明确的操作意图与可解析的目标。只有受认证页面上的确认能够推进业务。

| 场景 | 可提供的读取工具 | 开放草稿工具的条件 |
| --- | --- | --- |
| 找房与收入预检 | `search_rooms`、`get_room`、有本人申请引用时的 `get_request_status` | 用户明确要预检且选定目录内房源时开放 `create_income_check_draft` |
| 入住或跟进申请 | `get_residency_status`、`list_my_requests`、`get_request_status` | 跟进已等待确认、签名或物业的任务时只读原状态。已有草稿优先返回原卡 |
| 停车与评价 | `get_residency_status`、`list_public_reviews`、`get_request_status` | 相应能力已启用且满足后端草稿前置条件时，按明确意图开放 `create_parking_request` 或 `create_review_draft`。普通停车区域缺省值由后端确定 |
| 查设施、约场与管理预约 | `list_facilities`、`find_facility_slots`、`list_my_requests`、`get_request_status` | 设施开关启用后按意图开放新约、取消或改约中的一个草稿工具。新约使用有效候选引用，取消使用本人预约和当前版本，改约同时需要这两类引用 |

模型可见的工具描述写清用途、调用条件、结果与停止点。字段说明写格式、单位、必填关系、枚举和默认值。每个默认值在可执行 schema 中定义一次。模型参数使用具名字段和严格 schema，拒绝未声明字段。OpenCode 验结构和范围，FastAPI 验当前权限、目标归属与业务状态。房源 ID 来自目录结果，预约版本和候选引用来自已读取的业务结果。示例描述可直接用于首轮联调。

| 工具 | 描述示例 | 关键字段说明 |
| --- | --- | --- |
| `search_rooms` | 用户需要查询或比较当前房源时使用，返回公开列表与分页游标 | `rentMin/rentMax` 为月租，单位 USD，且下限不大于上限。精确收入试算由浏览器完成 |
| `create_income_check_draft` | 用户明确要求为已选房源做收入预检时使用。创建待确认草稿，返回确认卡后结束本轮 | `roomId` 必填，取自正式房源目录。预检门槛由服务端按房源规则确定 |
| `get_request_status` | 读取一笔本人申请的当前状态。等待时返回原卡和下一步 | `requestId` 必填，来自原卡或本人申请列表。存在多条符合条件的申请时先请用户选择 |
| `cancel_facility_booking` | 用户要求取消指定预约时准备取消确认卡。用户在页面确认后才释放时段 | `bookingId` 取自本人预约，`expectedVersion` 使用该预约的 `bookingVersion`，改约工具沿用同一映射 |

### 3.2 执行预算与错误语义

以下为联调起点，最终值按固定运行时与模型实测调整。Run 总预算包含模型、工具、自动重试和卡片结算。单次工具的全部下游请求和重试共用该次截止时间，实际截止时间取该工具预算与 Run 剩余预算中较早者。客户端连接和读响应分别设超时，取消信号传到下游。超时或取消后仍须按原 ID 结算已接收的调用。

| 项目 | 联调初值与行为 |
| --- | --- |
| Run | 30 秒、最多 4 个模型步骤，处理前 6 次工具调用请求。无效参数、被拦截的调用和 Skill 加载计入额度。超限调用结算为 `tool_budget_exceeded`，预算耗尽后结束模型循环。结束前预留时间保存 Run 与卡片，期限内查不清的写入留待恢复 |
| 工具 | 普通查询及草稿每次最多 5 秒，设施候选查询最多 10 秒，内层 A2A 保持最多 8 秒。独立临时读取错误可自动重试一次，限流需剩余时间足以遵守 `Retry-After` |
| 并发与停止 | 独立读取最多并发 2 个。每次模型响应按调用顺序至多受理一个合格的草稿写入，其余写入返回 `tool_batch_conflict`。草稿结果要求用户确认时，落盘并发送卡片，结算未完成的本轮调用并停止模型循环 |
| 失败次数 | 同一 Run 按工具名和规范化后的业务参数累计可恢复执行失败。两次失败后，同参请求在下游调用前返回 `tool_retry_exhausted`。计数排除成功的查询和业务结果，如无房源、等待钱包或时段冲突。权限拒绝、未知写入等按各自规则立即结束相关动作。校验未通过时沿用 §2.1 的一次格式修正 |

在运行时内存保存本轮计数，随 Run 结束释放。参数规范化只用于比较有相同业务语义的调用，例如展开默认值、固定对象键顺序，并按 schema 定义处理无序集合。已知参数错误、过期版本和业务冲突使用新的有效信息重新决策，原参重试直接结束。业务幂等由 SQLite 持久化，跨重启使用原逻辑操作。记录 `runId`、工具名、调用次数、耗时、结果码和预算耗尽原因，诊断信息使用字段白名单。

## 4. REST 补充契约

### 4.1 保持的证明主线

| 方法与路径 | 请求要点 | 响应与事务 |
| --- | --- | --- |
| `POST /api/requests` | action、target；请求头携带幂等键 | 冻结规则与目标快照；201 新建，200 幂等返回；不创建挑战 |
| `POST /api/requests/{id}/consent` | `expectedVersion,confirmedContentVersion` | 核对本人、目标、用途及版本；创建 Consent 与 32 字节随机单次挑战，TTL 600 秒；facility_cancel 在该事务直接执行取消 |
| `GET /api/requests/{id}/proof-request` | 无业务写入参数 | 只读当前有效挑战与 statement；禁止刷新延长授权或重生成；取消请求返回 proof_not_required |
| `POST /api/requests/{id}/presentation` | 原始钱包 presentation；仅前端直交 | 执行密码学与业务两层校验；资格结果与业务结果分别保存；200 表示已处理，并不代表预约成功；处理中返回 202 |
| `GET /api/requests/{id}` | 无 | 模型与前端均安全的最小结果、cardRef、version 与 nextAction |
| `GET /api/requests` | type、日期、cursor、limit | 当前用户的申请，包括取消和改约草稿；不暴露其他人的申请是否存在 |

Consent 有效期不得超过挑战有效期。已发布/确认的申请不能重复执行业务；请求过期需新建确认，不静默给旧 Consent 换 challenge。并发 presentation 只允许一个验证尝试 claim；进程崩溃时保存的 attempt 引用与状态用于恢复，不能留下永久 verifying。

验证尝试带租约与尝试编号，只有当前尝试可提交回执。重启后先查已持久化结果。租约已过期、结果未写入且原始证明未保留时，若原挑战仍有效且未消费，可由用户页面重新提交同一证明或重新出证。原挑战过期则重新确认。已提交结果按原幂等键读取。

示例（模型经工具只提交业务目标，身份与幂等键由运行时提供）：

```json
{
  "action": "facility_booking",
  "target": {"slotOfferId": "offer_example"}
}
```

服务端把 slotOffer 解析为 `facilityId/resourceIds/startAt/endAt/timezone/quantity/ruleVersion` 并冻结在申请中；钱包证明条件仍是有效住户资格，挑战通过服务端申请关联到本次场地与时段。模型不能提供自选 issuer 或替换证明条件。

候选的 120 秒有效期只约束创建草稿。草稿建成后的确认与出证受申请和挑战期限约束，最终提交检查当前规则、时间和真实余位。

### 4.2 居民服务、物业与入场

| 方法与路径 | 调用方 | 关键约束 |
| --- | --- | --- |
| `GET /api/me/residency` | 租客/受控运行时 | 只读本人入住、签发与凭证交付状态 |
| `POST /api/review-drafts`、`PATCH /api/review-drafts/{id}` | 租客/受控运行时 | 正文上限 4000 字符、标签最多 8 个；后端关联版本化 resident_review 申请 |
| `GET /api/communities/{id}/reviews` | 公开读取 | 最小公开 DTO，分页与频率限制 |
| `GET /api/facilities` | 租客/运行时 | 目录和规则，不返回日历凭据 |
| `POST /api/facility-slot-queries` | 租客/运行时 | 查询边界、资源白名单；返回候选或明确未知 |
| `GET /api/bookings/{id}` | 本人/受限物业 | 预约、版本和可执行动作；原始证明不回显 |
| `POST /api/property/occupancies/{id}/confirm` | 物业 | 独立租约依据、匹配持有人与版本；触发签发任务，不能由租客 Agent 调用 |
| `GET /api/property/credential-issues/{id}` | 物业 | 查交易和钱包交付，未知结果先查后重试 |
| `POST /api/property/occupancies/{id}/revoke` | 物业 | 退租失效、阻止新服务与后续入场；记录撤销状态，不伪造链上完成 |
| `POST /api/access/passkeys/options`、`POST /api/access/passkeys` | 已认证租客 | WebAuthn 注册选择与响应，挑战防重放，密钥从不交模型 |
| `POST /api/access/terminal-challenges` | 已认证终端 | 生成终端/设施绑定的一次性扫码请求 |
| `POST /api/bookings/{id}/entry-options` | 租客 | 输入 terminalChallengeId 与预约版本，返回绑定预约的 WebAuthn 请求 |
| `POST /api/bookings/{id}/entry` | 租客 | assertion + entryChallengeId；验证并原子消费，返回最小结果 |
| `GET /api/access/terminal-challenges/{id}/result` | 对应终端 | 仅场地、时段与放行结果，无个人信息 |

`/api/access/*`、`/api/property/*`、钱包 proof-request/presentation 不注册为模型工具。所有新接口都是目标契约，不表示现有 trial.py 已实现。

### 4.3 对话 Run 契约

| 方法与路径 | 行为 |
| --- | --- |
| `POST /api/conversations` | 按认证用户建立共享会话，服务端关联 OpenCode session，返回可用于两端的 `conversationId` |
| `POST /api/conversations/{id}/runs` | 以已认证会话提交 `{clientMessageId, text, stream}`，`stream` 默认 true。同一 ID 和消息正文复用原 run，切换传输模式不新建执行。不同正文复用同一 ID 返回 409 |
| `GET /api/conversations/{id}/runs/{runId}` | 返回本人 run 的状态、已有最终文本、结构化卡片引用与错误码。用于断线与刷新后的恢复 |
| `POST /api/conversations/{id}/runs/{runId}/cancel` | 幂等请求停止当前轮，校验归属。停止模型和可取消读取，保留已提交业务与独立签发任务 |

服务端按 `(conversationId, clientMessageId)` 去重并原子登记活跃 run。该会话已运行其他轮次时返回 409 `run_in_progress`。同 ID 重试若原 run 仍在执行，返回 202 加 `runId/statusUrl` 供查询。原 run 已结束时，JSON 返回保存结果，SSE 返回保存的最终卡片与终态。两个模式都使用同一 OpenCode 会话执行与持久化结果。

流式响应使用 `text/event-stream`，事件名为 `run.started`、`message.delta`、`card.updated` 和一个终态 `run.completed/run.failed/run.cancelled`。每条事件的 JSON 都含 `runId/seq`，卡片事件增加 `cardRef/version`。身份校验和会话冲突等入口错误走 HTTP 状态码，响应开始后的失败走终态事件。心跳可以发 SSE 注释，代理关闭缓冲。连接丢失后查询 Run 与业务版本，首版无需存储每个 token 或重放事件流。

run 状态为 `running` 或终态 `completed`、`waiting`、`failed`、`cancelled`。进入钱包或物业等待时，用 `run.completed` 发送 `status: waiting`、具体 `waitReason` 和卡片，释放该轮的并发占位。重复连接或取消按原 run 处理，新的用户消息开启下一轮。

### 4.4 A2A 查询契约

固定内部连接按实际 Agent Card 与选定部署核对 A2A 1.0 JSON-RPC、端点与认证。首轮联调记录支持的方法、同步响应、task 获取及取消行为。ZRent 应用只暴露业务查询接口，A2A 传输字段由适配器封装。

| 内容 | 约束 |
| --- | --- |
| 请求 | `queryId, resourceIds, timeMin, timeMax, durationMinutes, timezone`。后端校验范围和白名单，按查询预算控制等待和并发 |
| 响应 | `queryId, checkedAt, results[]`，每项含 `resourceId, status, intervals[]`。status 为 `ok` 或 `unknown`。区间须有效且位于查询范围内，忽略未请求资源，缺失或无法校验的资源标为 unknown |
| 任务 | 即时结果或任务分别处理。有 taskId 时在原期限内查询，保留 taskId/contextId 与脱敏调用摘要。终态或期限到达后结束查询 |
| 降级 | 全部未知用 503。部分失败返回 200 和逐资源状态，GUI 与 CLI 标明未核对的部分，仅提供已验证候选。容量来自 SQLite，日历投影中的旧事件只用于提示同步差异 |

### 4.5 GUI/CLI 接入契约

| 场景 | GUI | CLI |
| --- | --- | --- |
| 登录 | 同站账号会话 | 建议用 RFC 8628 设备授权。在浏览器登录并确认终端设备，终端通过受限令牌访问产品接口。[设备授权规范](https://www.rfc-editor.org/rfc/rfc8628.html) |
| 聊天与恢复 | 使用 Run 的 SSE 与状态查询 | 用同一 Run 接口，默认 JSON，按需 SSE。可按 `conversationId/runId` 恢复 |
| 查房与申请 | 读房源及本人卡片，展示规则和下一步 | 同一房源及本人状态接口，输出 `requestId`、业务状态和可用确认路径 |
| 用户确认与出证 | 验证登录归属、版本及 CSRF。用户操作后调用钱包并提交证明 | 打开同站页面并等待结果。CLI 令牌可读本人状态，调用确认、钱包、物业和入场路径时由后端拒绝 |

CLI 登录由认证服务实现。设备授权端点返回 `device_code/user_code/verification_uri/expires_in/interval`，CLI 以 `device_code` 向令牌端点查询并遵守 `interval` 和 `slow_down`。为浏览器确认、过期、拒绝和凭据领取保存服务端状态。设备码和令牌留在认证流程内，终端仅显示用户码和登录地址。凭据只含聊天、房源及本人申请读取权限，使用操作系统凭据存储或本次进程内存。通过 CLI 触发的草稿继续走服务端工具身份与权限检查。

跨端确认链接由后端根据 `cardRef` 生成同站相对路径。CLI 将路径与已配置 GUI 源地址结合，校验路径及目标域后打开。链接携带业务编号，不传 Cookie、Bearer token 或钱包证明。GUI 按当前登录用户读取最新版本，重新展示用途并由用户点击确认。CLI 之后用原 `requestId` 查询，重新连接或换端不会重复提交。

CLI 的 `--json` 输出一个终态 JSON 对象。stderr 用于诊断。业务状态如 `proof_not_obtained` 是已成功读取的结果，保留业务状态和下一步。鉴权、网络和参数故障用非零退出码报告。首版的 `--json` 与 `--stream` 互斥，以保持机器输出稳定。

## 5. 业务对象与数据库约束

保留 Phase 02 的租约、Occupancy、CredentialIssue、AgentProfile、ConversationBinding 与审计对象。收入样例中的 `B02` 是现有目录目标 ID，不能将它擅自替换为新格式或与用户标识混用。

| 对象 | 最小字段与约束 |
| --- | --- |
| Request | requestId、userId、agentProfileId、action、targetSnapshot、policySnapshot、version、proofStatus、businessStatus、expiresAt；作为统一申请外层，ProofRequest 是可选子对象 |
| Consent | requestId、userId、purpose、targetVersion、contentVersion、confirmedAt、expiresAt；真实确认才创建 |
| ProofRequest/Attempt/Receipt | 单次 challenge、期望 statement/issuer/network、attemptId、验证状态、leaseUntil、最小结果、consumedAt。一个成功申请执行一次业务，原始证明只在验证期间使用 |
| Facility/Resource/Slot | facilityId、resourceId、kind、capacity、timezone、ruleVersion、UTC 起止；全场引用两个原子半场；时段边界后端生成 |
| SlotOffer | offerId、查询归属、选项快照、checkedAt、expiresAt；不构成资源占用 |
| Booking | bookingId、userId、requestId、资源集合、起止、quantity、status、version、credential/occupancy 受限关联；requestId 唯一 |
| ExclusiveAllocation | resourceId、slotStartUtc、bookingId；活动占用唯一，释放时删除当前占用行，历史通过预约/审计保留 |
| CapacitySlot/Allocation | capacity、reserved、quantity；条件更新保证 `0 <= reserved <= capacity`；分配与 booking 同事务 |
| Operation | principal、action、operationId、规范化 payload、结果引用；唯一作用域，参数不一致拒绝 |
| CalendarSyncJob | projectionKey、projectionVersion、稳定 eventId、status、attempts、nextRetryAt。与占用更新同事务登记，按投影键串行写入，将结果关联回受影响的预约版本 |
| ConversationRun | conversationId、clientMessageId、runId、状态、请求摘要、租约与安全结果引用。原子约束一会话一活跃轮，终态结果可重读 |
| AgentTask | 可信用户/对话绑定、请求关联、逻辑操作、观察版本及等待条件，详细字段见 [等待与恢复](phase03-zrent-agent-framework-draft.md#62-等待与恢复) |
| EntryChallenge/EntryEvent | terminalId、facilityId、bookingId/version、nonce、expiresAt、consumedAt、outcome；消费与入场计数原子提交 |

单人容量预约还需本人同时段去重。全场与连续两小时的资源集合在一笔事务获得，不能由模型分别调用两次预约再组合。相邻 `[09:00,10:00)` 与 `[10:00,11:00)` 不冲突。

## 6. 三类状态分离

| 维度 | 状态与含义 |
| --- | --- |
| `proofStatus` | `not_required`（取消）/ `not_started` / `awaiting_proof` / `verifying` / `verified` / `proof_not_obtained` / `user_cancelled` / `expired` / `verification_failed` / `service_error` |
| `businessStatus` | `draft` / `awaiting_confirmation` / `awaiting_proof` / `processing` / `completed` / `confirmed`（预约）/ `published`（评价）/ `cancelled` / `slot_conflict` / `stale_version` / `expired` / `failed` |
| `calendarSyncStatus` | `not_applicable` / `pending` / `synced` / `retrying` / `failed`；只影响排期投影，不回滚确认预约 |
| `waitReason` | `none` / `waiting_user` / `waiting_wallet` / `waiting_property` / `waiting_service`；决定卡片下一步与 task 暂停，不自动触发模型轮询 |

验证申请遵循原有主路径；新增字段让统一申请也能表达不需证明的取消动作。ProofRequest 不必为取消生成空挑战。前端展示状态使用明确映射，不能把所有 HTTP 200 或 proofStatus=verified 映射成预约成功。

```text
新预约：draft → awaiting_confirmation → awaiting_proof → processing
        → confirmed 或 slot_conflict / expired / failed
正式预约：confirmed → cancelled / superseded（改约成功）/ completed
改约申请：draft → 用户确认 → 独立出证 → 原子换资源
          新选项冲突：申请 slot_conflict，旧 booking 仍 confirmed
取消申请：draft → 用户确认 → completed，目标 booking 变 cancelled
```

service_error 是否可恢复取决于 challenge 是否已消费、Consent 是否到期和业务是否已提交。规则是先查原记录；已消费挑战不复用，已成功写入不再次执行，过期需重新确认。用户取消钱包只关闭当前尝试，不凭模型指令恢复授权。

### 6.1 工作流提交与恢复

收入预检的可确认草稿返回 `proofStatus=not_started`、`businessStatus=awaiting_confirmation`、`waitReason=waiting_user`。确认后两个状态均为 `awaiting_proof`，等待原因为 `waiting_wallet`。有效提交进入 `verifying/processing`。B02 通过后返回 `verified/completed`，`waitReason=none`。钱包取消或未取得证明且没有提交 presentation 时，页面即时提示钱包结果，服务端申请依原状态和有效期管理。

| 入口事件 | 接受条件与确定性分支 | 恢复依据 |
| --- | --- | --- |
| 草稿请求重复、响应丢失 | 校验身份并按原键比对参数；已有业务记录时返回其结果引用 | `Operation` 与草稿同事务提交。返回原申请后按最新版本取卡 |
| 用户确认与挑战创建 | 归属和版本匹配才受理；同一确认操作复用原记录，过期前按原挑战出证 | Consent、挑战与状态同事务保存，取消动作的确认与资源释放也同事务 |
| 证明提交及验证结果 | 先登记单个有效尝试，网络验证完成后检查 `attemptId`、租约、挑战与当前业务条件。迟到或已失效的尝试不能提交 | 回执、挑战消费与对应业务更新同事务。重启时查已有结果，仍有效且未消费的挑战按 §4.1 由用户重新提交 |
| 物业确认及外部签发 | 独立物业身份和入住版本通过后登记签发意图。交易结果未知则查询原签发记录与外部状态 | 入住变更与签发意图同事务。外部结果尚未核实时保留待核对状态。确认前次未生效且没有在途交易后才能重试 |
| 原卡刷新或可信事件 | 重查归属与版本，按后端当前状态给出下一步。重复事件或旧版本不能再次执行已提交操作 | 业务对象的 `version` 与 `AgentTask.observedVersion`，已有结果使用原引用 |

同一幂等键的已提交写入先按可信操作归属查原结果。版本、授权与业务前置条件用于校验尚未提交的新写入，避免同一确认因上次提交已提升版本而被误报为冲突。

## 7. 错误码与重试

| HTTP / code | 处理与用户呈现 |
| --- | --- |
| 401 `unauthenticated` | 重新登录，不重新提交业务 |
| 403 `agent_untrusted` / `permission_denied` | 停止受理，不能绕过 Badge 或角色限制 |
| 404 `not_found_or_not_owned` | 不可访问；不透露他人记录存在性 |
| 409 `stale_version` / `idempotency_conflict` / `run_in_progress` | 重读申请、预约或对话 Run。现有轮次完成后再提交新消息 |
| 409 `slot_conflict` | 不显示预约成功，提供重新查询入口；若已有资格结果保留最小回执 |
| 410 `request_expired` / `slot_offer_expired` | 重新准备草稿并确认，不静默续期 |
| 422 `invalid_input` / `unsupported_action` | 指明可改业务字段，不回显原始敏感值 |
| 429 `rate_limited` | 遵守 Retry-After；收入换门槛探测由业务端限流 |
| 503 `availability_unknown` / `registry_unavailable` / `verifier_unavailable` | 显示暂不可确认，保留原申请与旧预约，有限重试 |

钱包报告“未取得证明”属于业务结果，不伪装成服务器验证已失败。已处理 presentation 可返回 200 + slot_conflict；直接提交时发现资源冲突可返回 409，两种情况共用稳定 code，前端以业务结果解释。

读请求按 [执行预算](#32-执行预算与错误语义) 处理。运行时拒绝使用稳定的工具错误码 `tool_not_available`、`tool_batch_conflict`、`tool_retry_exhausted`、`tool_budget_exceeded` 或 `tool_timeout`，保留其与 HTTP 业务错误的区别。取消单独记录为中止。流式输出开始后遇到不可恢复的故障结束本轮，恢复由 Run 查询处理。

### 7.1 写入结果未知时的核对

草稿写入已经发出后遇到超时、中止或结果失效时，保留原 `operationId` 并停住该动作。运行时用受控服务身份调用拟新增的内部只读接口 `GET /api/internal/agent/operations/{operationId}?action=…`。后端根据可信会话绑定解析主体，并按 `(principal, action, operationId)` 查操作记录。接口只返回该次操作的最小结果引用及可判断的状态，由运行时使用，模型、GUI 和 CLI 均走原有申请或 Run 查询入口。

| 核对结果 | 运行时行为 |
| --- | --- |
| 已提交 | 使用结果引用重新读取当前申请版本并补齐原卡。同键同参调用复用原结果 |
| 暂未查到记录 | SQLite 草稿处理可在预算和权限有效时按原键、原规范化参数重放一次。后端唯一键与业务写入同事务，原请求迟到时仍只有一笔写入。其他副作用按各自的对账规则核实 |
| 无法确认 | 返回 `operation_outcome_unknown`、`retryable: false` 和下一步 `check_operation`，保留任务与原 Run 引用。用户回来查看时重新核对，继续关联同一逻辑操作 |

新业务意图与技术重试的区分见 §1。相同键收到不同业务参数返回 `idempotency_conflict`。外部签发继续通过既有交易记录对账。

## 8. 契约验证交付

1. 在 `backend/app/api/examples/` 提供收入正反例、评价修改、预约成功/冲突、取消及改约失败 JSON，标明 `contractVersion`；原收入示例继续保留。
2. FastAPI 生成 OpenAPI；TS 工具与前端使用同版本生成类型，仍保留运行时校验，因为模型和外部服务不受静态类型约束。
3. `tests/contract/` 验额外身份字段被拒、状态/错误码稳定、DTO 无证明与密钥；`tests/e2e/` 验事务与人工真实钱包。
4. OpenCode 与日历 fork 分别记录固定提交、实际构建命令、客户端请求和限制测试；日历 mock 与真实查询结果分开记载。
5. 本稿未创建任何 API、表或新测试；只有实现并通过对应验收后，才将相应条目标为完成。
