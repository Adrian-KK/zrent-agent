# ZRent 第一版 Agent 框架草稿

**2026-11-28 · 供团队讨论。** 本草稿汇总已确认的聊天流程、设施规则和接口职责。组件接入与全链路效果待实现和联调。

## 从找房到入场的流程草图

![ZRent 从找房到扫码入场的流程图，包含每一步的界面、负责角色、Skill 和 Tool](../assets/zrent-user-workflow.png)

| 步骤 | 用户看到的页面或卡片 | 谁负责、用哪个 Skill | 调用的 Tool |
| --- | --- | --- | --- |
| 1 找房 | 聊天筛选选项、候选卡、房源详情卡。详情卡显示收入门槛。 | 主 Agent · `room_search` | `search_rooms`、`get_room` |
| 2 收入预检 | 写明门槛的确认卡、钱包授权、原卡片显示核验结果。 | 主 Agent · `income_precheck` | `create_income_check_draft`、`get_request_status` |
| 3 物业确认入住 | 物业待办和租约确认页。 | 物业核对租约，后端确认入住并触发居住凭证签发。 | 物业页面调用后端接口。 |
| 4 居住凭证可用 | 欢迎卡随签发进度更新。凭证可用后展示停车、评价、预约三个入口。 | 主 Agent · `resident_onboarding` | `get_residency_status` |
| 5A 本区停车 | 本区停车资格核验卡，钱包完成后在原卡显示结果。 | 主 Agent · `parking_application` | `create_parking_request`、`get_request_status` |
| 5B 匿名评价 | 正文预览卡、钱包授权、署名为「已验证住户」的公开评价。 | 主 Agent · `resident_reviews` | `create_review_draft`、`list_public_reviews`、`get_request_status` |
| 5C 设施预约 | 设施规则、可选时段和余位。例如健身房某时段显示「已约 12/15，剩余 3 位」。选好后出现确认卡。 | 主 Agent · `facility_booking`。预约子 Agent · `facility_availability`。后端核验资格后写入预约。 | `list_facilities`、`find_facility_slots`、`create_facility_booking_request` |
| 6 管理预约 | 原预约卡、取消确认或改约时的前后时段对照。 | 主 Agent · `manage_facility_booking` | `list_my_requests`、`get_request_status`、`find_facility_slots`、`cancel_facility_booking`、`reschedule_facility_booking` |
| 7 现场入场 | 住户从原预约卡启动扫码。现场查看场地、时段和放行结果。 | 主 Agent 用 `manage_facility_booking` 找回卡片。住户和后端完成现场核验。 | `list_my_requests`、`get_request_status` |
| 通用跟进 | 跨对话找回原申请，展示最新状态和钱包异常时可做的下一步。 | 主 Agent · `request_follow_up`、`wallet_verification_guidance` | `list_my_requests`、`get_request_status` |

## 运行架构

| 组件 | 职责 |
| --- | --- |
| OpenCode 主 Agent | 理解租客意图，按 Skill 调用业务 Tool，展示房源、选项和申请卡，按原申请编号找回进度。负责评价润色和标签建议。 |
| 预约子 Agent | 复用现成 Google Calendar A2A Agent。根据指定设施、日期范围和时长，以只读权限查询设施日历，返回场地和时段。 |
| OpenAI | 两个 Agent 共用一个模型型号，各自维护调用上下文。草稿选用 `gpt-6-luna` 作为首个联调型号。主 Agent 可走 Responses API，日历 Agent 的 Chat Completions 工具调用需要显式设置 `reasoning_effort: "none"`。 |
| ZRent 后端 | 统一管理规则、会话归属、申请状态及写入。强制核对 Agent 身份、逐笔授权和适用的证明条件。负责正式预约与容量、物业确认、凭证签发、发布评价、评价统计和入场核验。 |
| 租客聊天和 Concordium 钱包 | 聊天展示供用户确认的卡片并自动更新原卡。用户确认后在钱包授权，钱包为本次请求生成证明并提交至验证后端。 |
| 物业专用页面 | 查看待办并核对租约，确认入住和查看反馈分类计数。 |

[OpenAI 模型和接口说明](https://developers.openai.com/api/docs/models/gpt-6-luna) · [OpenCode 模型配置](https://opencode.ai/docs/models/) · [Google Calendar Agent 配置](https://github.com/inference-gateway/google-calendar-agent/blob/main/docs/configuration.md)

```mermaid
flowchart LR
    R["租客聊天"] --> M["OpenCode 主 Agent"]
    M -->|"业务 Tool"| B["ZRent 后端与业务记录"]
    M -->|"查询设施空档"| C["预约子 Agent"]
    C -->|"只读"| D["设施 Google Calendar"]
    R -->|"确认后打开"| W["Concordium 钱包"]
    W -->|"为本次申请出证"| B
    B -->|"核验通过后写入预约"| D
    B -->|"更新原卡片"| R
    P["物业专用页面"] -->|"确认入住 / 查看统计"| B
    R -->|"从预约卡扫码"| G["现场入场核验"]
    G --> B
```

### 预约子 Agent 的作用

**预约子 Agent 专门负责查日历和整理候选时段。** 主 Agent 通过 `find_facility_slots` 把场地、日期范围、预约时长和时间偏好交给它。预约子 Agent 按 `facility_availability` 查询对应日历，把场地和空档返回给 ZRent。新预约和改约都可以复用这一步。

例如，住户说「周六下午三点帮我找一个篮球全场」。预约子 Agent 查每个全场对应的两个半场。假设三点两个全场都各有一个半场已被占用，ZRent 后端就根据两个半场的空档找出当天可订的全场时段。主 Agent 在原聊天里说明三点已满，并展示符合时长的备选时段。

住户选定时段后，主 Agent 展示确认卡。住户在钱包里出具 ZK 住户资格证明，后端核验通过且时段仍可用时写入预约。预约子 Agent 的日历权限为只读。

## 租客和物业的流程

- **找房和收入预检。** 租客可直接说需求或填写区域、户型、楼层和月租选项。主 Agent 用已给条件先展示候选，后续补充条件继续筛选。选中房源后显示面积、楼层、朝向、月租和收入门槛，附「申请收入预检」入口。明确的聊天指令与按钮都打开同一确认卡。租客确认后打开钱包，结果自动更新到原卡片。
- **入住和凭证。** 物业在专用页核对租约后确认入住，聊天欢迎卡随居住凭证签发状态更新。凭证可用时，卡片给出申请停车、匿名写评价和预约社区设施三个入口。租客也可以在聊天主动查入住和凭证进度。
- **停车。** 后端从入住记录确定本区。聊天展示本区停车资格申请入口。租客确认后用钱包证明所属楼栋符合该停车区的规则，原卡片显示资格核验结果。
- **匿名评价。** 主 Agent 保留原意，润色正文并移除姓名、房号等识别信息，再归入一个或多个问题类别，后端保存草稿。租客确认正文后出示在住证明。发布时绑定确认版本，公开署名统一为「已验证住户」。租客可在聊天中查已发布评价。物业端按分类统计已发布评价，一条多标签评价对涉及的每一类各计一条。
- **跨对话跟进。** 收入预检、停车、匿名评价和设施预约按各自的申请编号查进度。租客可在新对话里查自己的申请，匹配多笔时先选择。聊天用后端状态解释下一步。
- **钱包异常。** 依据后端状态区分等待授权、用户取消、请求过期、服务错误和未取得合格证明。通用出证失败显示「本次未取得合格证明」。

[Phase 02 的现有授权和数据边界](phase02-opencode-dedicated-agent.md#六最小数据与接口契约) · [Concordium 钱包和证明流程](https://docs.concordium.com/en/mainnet/tutorials/using-ID-in-dApps/index.html)

## 设施预约与入场

| 设施 | 开放时间 | 预约单位 |
| --- | --- | --- |
| 篮球场 | 09:00–21:00 | 2 个全场，共 4 个半场。半场可按 1 小时独立预约。全场要求其两个半场在同一小时都空闲，订成后同时占用两半场。 |
| 足球场 | 09:00–21:00 | 1 个全场，每次 1 小时。 |
| 健身房 | 全天 | 每小时 15 个名额，住户本人每笔预约 1 个名额。 |
| 游泳池 | 10:00–20:00 | 每小时 30 个名额，住户本人每笔预约 1 个名额。 |
| 网球场 | 10:00–20:00 | 2 片全场，按片包场，每次 1 小时。同行人数不限。 |
| 棋牌室 | 全天 | 1 间，按 1 小时计，可一次连订两个时段。同行人数不限，由预约人到场核验。 |

住户本人预约。球场包场时，预约人到场核验后可带朋友。草稿按纽约试点社区的本地时区 `America/New_York` 解释「今晚」和「周六」，具体时段以带时区的时间戳在系统间传递。

1. **查规则和空档。** 住户可以同时问多类设施的空档。预约子 Agent 按条件查日历，后端合并开放时间、场地占用和剩余名额。目标时段满时，告知住户并列出当天符合时长的其他选项。
2. **完成新预约。** 选定场地和时段后在原对话确认，钱包出示住户资格证明。后端把核验结果绑定到本次选定的场地和时段，复核可用性后写入，更新原卡片并提供扫码入口。
3. **取消和改约。** 对取消先确认对应预约，后端释放时段。改时间和换场地在同一张卡片显示旧预约和新选项，新预约核验并写入成功后才释放旧时段。新选项被抢订时保留旧预约，并返回可选空档。
4. **现场核验。** 从原预约卡启动扫码核验。使用预约账户绑定的通行密钥响应现场一次性请求，后端核对预约归属、场地、时段和状态。现场只显示场地、时段和放行结果。取消或改约后的旧预约随业务状态失效。聊天可复用申请历史和状态 Tool 找回这张卡片。

优先以 ZRent 后端的预约记录处理时段、半场互斥和名额，按申请编号对重试去重。Google Calendar 作为排期查询和同步来源，设施和日历的映射、查询失败和写入结果需要在联调中验证。送到预约子 Agent 的内容限于排期查询所需字段。

[Google Calendar 多日历空闲接口](https://developers.google.com/workspace/calendar/api/v3/reference/freebusy/query) · [持有人核验与防重放](https://www.w3.org/TR/vc-data-model-threat-model/)

## 主 Agent 的 14 个 Tool

| # | Tool | 用途 |
| --- | --- | --- |
| 1 | `search_rooms` | 按已有筛选条件返回候选房源。 |
| 2 | `get_room` | 按唯一房源编号取详情、月租和公开收入门槛。 |
| 3 | `create_income_check_draft` | 建收入预检草稿并返回确认卡。 |
| 4 | `get_request_status` | 按归属明确的申请编号查询四类业务的状态、结果和下一步。 |
| 5 | `create_parking_request` | 根据后端确定的所属区建停车资格申请。 |
| 6 | `create_review_draft` | 保存主 Agent 提供的已润色正文和标签，返回草稿预览。 |
| 7 | `find_facility_slots` | 委派预约子 Agent 查日历并返回符合业务规则的候选时段。 |
| 8 | `create_facility_booking_request` | 对选中的设施和时段建申请并返回确认卡。 |
| 9 | `get_residency_status` | 依据当前租客的会话查询入住和居住凭证状态。 |
| 10 | `list_my_requests` | 按类型和时间查当前租客的申请记录，支持跨对话找回。 |
| 11 | `list_public_reviews` | 读取已发布的匿名社区评价。 |
| 12 | `cancel_facility_booking` | 在确认对应预约后取消并释放其时段。 |
| 13 | `reschedule_facility_booking` | 按确认的新选项发起改时间或换设施，并返回改约进度。 |
| 14 | `list_facilities` | 读取设施目录、开放时间、预约单位和规则。 |

## 10 个 Skill

| # | Skill | 使用方 | 适用流程 |
| --- | --- | --- | --- |
| 1 | `room_search` | 主 Agent | 提取已知条件、先给候选、追加筛选、展示详情卡。 |
| 2 | `income_precheck` | 主 Agent | 确定房源、建草稿、聊天确认、钱包核验、跟进结果。 |
| 3 | `resident_onboarding` | 主 Agent | 解释入住和凭证进度，凭证可用后引导三项住户服务。 |
| 4 | `parking_application` | 主 Agent | 本区申请、聊天确认、钱包核验、显示资格状态。 |
| 5 | `resident_reviews` | 主 Agent | 润色和打标签、确认正文、核验发布、查看已发布评价。 |
| 6 | `facility_booking` | 主 Agent | 查设施规则、委派查询空档、完成新预约。 |
| 7 | `manage_facility_booking` | 主 Agent | 找回预约、取消、改时间或换场地、找回带扫码入口的预约卡。 |
| 8 | `request_follow_up` | 主 Agent | 按申请编号或历史记录找回四类申请、查看进度和下一步。 |
| 9 | `facility_availability` | 预约子 Agent | 按任务给定的场地和时间只读查日历、返回时段。 |
| 10 | `wallet_verification_guidance` | 主 Agent | 引导使用确认卡和钱包，依据真实状态解释出证异常。 |
