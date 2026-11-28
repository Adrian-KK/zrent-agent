# Phase 03 · Tool、REST 与状态契约

**2026-11-28 · 修订版 4 配套设计，待实现。** 适用 [框架细化稿](phase03-zrent-agent-framework-draft.md)。既有收入接口路径沿用 Phase 02。正式业务接口以 FastAPI OpenAPI 和同版本示例为准。SSE 事件与 A2A 适配器各有独立契约。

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

## 3. 14 个业务 Tool

所有工具执行前均校验服务身份、会话绑定与工具白名单；写入类还检查 Agent Badge。公开读取的 Badge 失败策略由服务统一配置，不给模型跳过受理检查的路径。下表参数只列业务字段，分页大小最大 50，查询时限和字符串长度在 schema 固定。

| Tool | 模型入参 | 返回要点 | REST 映射与写入边界 |
| --- | --- | --- | --- |
| `search_rooms` | `filters:{zoneId?,bedrooms?,floorMin?,floorMax?,rentMin?,rentMax?},cursor?,limit?` | 房源 ID、公开字段、nextCursor | `GET /api/rooms`；无精确收入字段，不做资格结论 |
| `get_room` | `roomId` | 详情、月租、公开收入门槛、ruleVersion | `GET /api/rooms/{id}`；目标必须来自正式目录 |
| `create_income_check_draft` | `roomId` | draft request、用途和确认卡 | `POST /api/requests {action:income_precheck,target:{roomId}}`；只建草稿 |
| `get_request_status` | `requestId` | 三类状态、版本、最小结果、下一步 | `GET /api/requests/{id}`；查本人，证明不出模型 |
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

四个收入主线工具先完成。居民和设施工具按功能开关、服务端角色及任务阶段加入当前请求的工具清单。意图不明确时只提供读取或请用户澄清，后端始终校验授权。工具描述明确用途、必填参数、结果和等待点。入参在 OpenCode executor 校验，业务约束在 FastAPI 校验，返回值用精简 DTO 并在最终发送前校验。

同一轮对同一工具与同一组规范化参数的相同失败累计两次后停止重复调用，交给卡片或用户下一步。计数可随单轮执行结束释放，跨轮次写操作由持久化幂等记录保护。独立只读工具可在受限并发下运行，写入类草稿按同一业务意图串行。每轮包含总期限、工具次数上限与单次调用期限，初值由联调配置，结果记录实际用量。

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
| AgentTask | 可信用户/对话绑定、requestId、operationId、waitReason、observedVersion；不保存证明副本 |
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

读请求在剩余预算充足时对暂时网络错误有限退避重试。遇到限流遵守 Retry-After，参数错误、权限拒绝和业务冲突直接返回。写请求结果不明时先按业务 ID 或幂等键查询。查询确认未提交后，才按原键重试。流式输出开始后遇到不可恢复的故障结束本轮，恢复由 Run 查询处理。

## 8. 契约验证交付

1. 在 `backend/app/api/examples/` 提供收入正反例、评价修改、预约成功/冲突、取消及改约失败 JSON，标明 `contractVersion`；原收入示例继续保留。
2. FastAPI 生成 OpenAPI；TS 工具与前端使用同版本生成类型，仍保留运行时校验，因为模型和外部服务不受静态类型约束。
3. `tests/contract/` 验额外身份字段被拒、状态/错误码稳定、DTO 无证明与密钥；`tests/e2e/` 验事务与人工真实钱包。
4. OpenCode 与日历 fork 分别记录固定提交、实际构建命令、客户端请求和限制测试；日历 mock 与真实查询结果分开记载。
5. 本稿未创建任何 API、表或新测试；只有实现并通过对应验收后，才将相应条目标为完成。
