# API 与接口样例

**负责组**　Agent 组。

**文件放置**　FastAPI 路由、请求和响应模型放在这里。接口样例放 `examples/`，跨模块的接口测试放[仓库测试目录](../../../tests/README.md)。

## 第一阶段

1. 提供房源列表、详情、创建申请、用户确认、读取证明请求、提交钱包证明和查询状态的接口样例，沿用既有 API 路径。
2. 对齐 `requestId`、`operationId` 及通过、未取得证明、取消和技术错误等状态。准备前端和 Agent 都能读取的响应。
3. 同一申请能查回原记录。另一租客的会话无法读取。原始钱包证明只提交给验证端点。

[第一阶段目标、截止与接口契约](../../../README.md#第一阶段开发入口)

## 核心接口（演示共用）

以下接口是演示流程 1–6 共用的契约。所有接口挂在 `/api` 下。租客身份用 `X-ZRent-User-Id`；受信 Agent 调用用 `X-ZRent-Service-Token`（后端 `ZRENT_SERVICE_TOKEN`）；物业调用用 `X-ZRent-Property-Token`（后端 `ZRENT_PROPERTY_SERVICE_TOKEN`）；签发内部调用用 `X-ZRent-Issuer-Token`（后端 `ZRENT_ISSUER_SERVICE_TOKEN`）。令牌缺失或错误返回 `403 permission_denied`。

| 接口 | 行为 |
| --- | --- |
| `GET /api/rooms` | 房源列表（`demo/rooms.json`，34 间房，18 栋楼）。 |
| `GET /api/rooms/{roomId}` | 房源详情与公开的收入/停车规则。 |
| `POST /api/requests` | 创建申请（`action` + `target`），冻结 `PolicySnapshot`。需 `Idempotency-Key`。`action` 包括 `income_precheck`、`parking_general`、`resident_review`（设施预约走 Agent 工具，见下）。创建示例：`{"action":"income_precheck","target":{"roomId":"B02"}}`。服务端定用户、Agent、门槛与受信签发方。 |
| `GET /api/requests/{requestId}` | 查询申请状态、回执摘要、`waitReason` 与下一步（UI 与 Agent 共用）。 |
| `GET /api/me/residency` | 当前租客的居住凭证状态（B02 卡每 3 秒轮询，读到 `issued` 停止）。 |
| `POST /api/property/occupancies/{occupancyId}/confirm` | 物业确认入住，需 `X-ZRent-Property-Token`。付款开关打开时，须先有该租约的 `confirmed` 付款，否则 `409 payment_required`。确认后触发居住凭证签发流程。 |
| `POST /api/internal/issuer/credential-issues/claim` | 签发内部认领，需 `X-ZRent-Issuer-Token`。 |

申请的标准流程：创建申请 → 租客确认 Consent → 生成一次性挑战（`GET /api/requests/{id}/proof-request` 读取）→ 钱包提交证明（`POST /api/requests/{id}/presentation`，原始证明只提交给验证端点，不进 LLM 提示词、日志或公开评论）→ 后端双层核验后写入回执。同一申请能查回原记录，另一租客的会话无法读取。

## 测试网房租付款

`ZRENT_ENABLE_PAYMENTS=true` 且 `ZRENT_CONCORDIUM_NETWORK=testnet` 时开放付款 API。付款默认关闭。启用付款后，物业确认入住前必须查到该租约的 `confirmed` 付款，否则返回 `409 payment_required`。关闭开关时入住沿用原流程。

演示按 **1 CCD = 1,000 美元房租**换算。B02 月租 $6,900，意向金额为 **6.9 CCD（6,900,000 micro-CCD）**。这一比例仅用于模拟。收款账户通过服务端 `ZRENT_PAYMENT_RECIPIENT` 配置。付款金额和双方账户在链上公开，收入资格和居住资格仍由 ZK 证明。

| 接口 | 行为 |
| --- | --- |
| `POST /api/payments` | 需要 `Idempotency-Key`、有效租约和已通过的同房源收入预检，以及后端 Badge 核验。首次创建返回 `201`，同一租客以相同幂等键和意向参数重试返回 `200` 及原意向。同一租约同一 UTC 月份已有 `pending` 或 `confirmed` 意向时，新键返回 `409 payment_already_exists`。 |
| `GET /api/payments/{paymentId}` | 查询本人付款，返回状态与回执字段。 |
| `GET /api/payments?leaseId=...` | 返回本人该租约的付款记录 `items`，按创建时间倒序。 |
| `POST /api/payments/{paymentId}/transaction` | 租客本人确认钱包转账后上报 `transactionHash` 和钱包签名账户 `payerAddress`。等待测试网核验时返回 `202`。同一哈希与账户可安全重报，已进入终态时返回 `200`。 |
| `POST /api/payments/{paymentId}/cancel` | 租客本人明确在钱包中拒绝，且尚未上报哈希时，发送无请求体的 POST。返回 `cancelled`，可用新幂等键重新创建意向。 |

创建示例（使用当前 B02 预检申请 ID）：

```json
{"roomId":"B02","leaseId":"lease-demo-b02","requestId":"req_example"}
```

服务器从目录和配置确定金额及收款方。可选的 `amountCcd` 和 `recipient` 用于校验客户端报价，传入不匹配的值返回 `409`。创建或上报请求中的未声明字段返回 `422`。租客身份沿用 S1 的本地集成认证。Agent 可在 Badge 校验后创建意向，钱包上报和取消接口仅对租客开放。

钱包使用 `TransferWithMemo`，按返回的 `amountMicroCcd`、`recipient` 和 `memo` 构造转账。将 `memo` 按 `0x78 || len(70) || ("zrent-" + sha256hex(payment_id))` 编码为 CBOR 文本字符串。`0x78` 后接一个长度字节 `0x46`（十进制 70），再接 70 字节 ASCII，即 `zrent-` 和 `payment_id` 的 64 位小写 SHA-256 十六进制摘要。后端轮询 Concordium 测试网，核对最终交易的哈希、付款账户、收款账户、micro-CCD 金额与专属 memo。收到匹配且最终成功的交易后返回 `confirmed`，此时回执提供 `transactionHash`、`amountCcd`、`confirmedAt` 和 `explorerUrl`。链上拒绝或意向不匹配返回 `failed`。交易尚未最终确认或查询暂时不可用时保持 `pending`，继续查原意向。钱包返回结果不明确时，先查原钱包交易状态和原意向，再决定下一步，避免重复转账。

## 普通停车和住户评价

两个动作分别创建申请、记录租客 Consent、生成挑战和写入回执。申请需要当前有效租约、物业确认入住，以及已确认签发且能绑定持有人的测试网 `Residence`。服务端使用 `ZRENT_RESIDENCE_REGISTRY_INDEX` 和 `ZRENT_RESIDENCE_REGISTRY_SUBINDEX`。租客身份沿用 S1 本地集成使用的 `X-ZRent-User-Id`。受信 Agent 使用已有的服务端认证和会话绑定，创建申请或保存草稿时必须通过 Agent Badge 检查。

### 申请和证明

`POST /api/requests` 需要 `Idempotency-Key`。普通停车可明确选择区域，或省略 `zoneId`，由后端从当前可用的 Residence 签发记录解析唯一的区。

```json
{"action":"parking_general","target":{"zoneId":"B"}}
```

创建返回 `201`，响应包含 `action: "parking_general"`、`data.zoneId` 和 `nextAction: "open_confirm_card"`。以相同参数和幂等键重试返回 `200` 及原申请。显式申请异区时依然按该区生成证明条件。请求 `parking_exclusive` 返回 `422 unsupported_action`。

评价草稿已关联独立申请。以下入口返回该草稿版本的已有申请（`200`）。

```json
{"action":"resident_review","target":{"draftId":"drf_example","draftVersion":1}}
```

1. 租客向 `POST /api/requests/{requestId}/consent` 发送 `Idempotency-Key` 及 `{"expectedVersion":1}`。评价还需要 `"confirmedContentVersion":1`，应使用草稿响应中的 `draftVersion`。
2. 租客向 `GET /api/requests/{requestId}/proof-request` 读取 `challenge`、`registryIndex`、`registrySubindex`、`network`、`credentialType`、`statement`、`expiresAt`。证明条件为 `{"type":"AttributeInSet","attributeTag":"buildingId","set":["B01","B02","B03","B04"]}`（B 区示例）。评价使用整个社区的 18 栋楼。挑战最长 600 秒，重复读取使用原挑战。
3. 租客向 `POST /api/requests/{requestId}/presentation` 提交 `{"outcome":"presentation","presentation":{...}}` 或钱包实际结果 `{"outcome":"proof_not_obtained"}` / `{"outcome":"user_cancelled"}`。成功状态为停车 `verified/completed`、评价 `verified/published`，两者的 `nextAction` 均为 `none`。若收到 `503 verifier_unavailable`，原挑战在有效期内可以重试。
4. `GET /api/requests/{requestId}` 和 `GET /api/requests?type=parking_general&type=resident_review` 读取本人状态和摘要。正文预览通过草稿接口返回。

### 评价草稿与公开列表

`POST /api/review-drafts` 新建草稿并返回 `201`。允许标签为 `property_service`、`facility_maintenance`、`living_environment`、`safety_parking`、`other`。重复标签按首次出现去重。

```json
{"communityId":"zrent-harbor","body":"Lobby maintenance requests were handled promptly.","tags":["property_service"]}
```

```json
{"ok":true,"draftId":"drf_example","draftVersion":1,"requestId":"req_example","bodyPreview":"Lobby maintenance requests were handled promptly."}
```

租客可以用 `PATCH /api/review-drafts/{draftId}` 提交 `{"expectedVersion":1,"body":"Updated review.","tags":["other"]}`。也可在 `POST /api/review-drafts` 配对传入 `draftId` 和 `expectedVersion`，连同社区、正文及标签一起保存。草稿保存可加 `Idempotency-Key`；改稿后重复提交已被替换的保存请求会收到 `409 stale_version`。正文或标签发生变化时，响应返回新版本和独立申请，旧版未完成申请的挑战作废。旧版已发布内容保留当时确认的正文和标签。

`GET /api/communities/zrent-harbor/reviews?limit=5` 可匿名读取。按发布时间由新到旧，后续页传回响应中的 `nextCursor`，例如 `?limit=5&cursor=12`。

```json
{
  "ok": true,
  "items": [
    {
      "body": "Lobby maintenance requests were handled promptly.",
      "tags": ["property_service"],
      "verifiedAt": "2026-12-02T04:00:00+00:00",
      "validUntil": "2027-01-01T04:00:00+00:00",
      "historical": false
    }
  ],
  "nextCursor": null
}
```

`validUntil` 使用核验当时的租约和凭证到期时间中较早的一个。到达该时点后，`historical` 变为 `true`。状态表达核验时点及其记录的有效期。

## 娱乐设施预订

设施共 6 个：`basketball`（篮球场）、`soccer`（足球场）、`gym`（健身房）、`pool`（游泳池）、`tennis`（网球场）、`board_game_room`（棋牌室）。时区固定为 `America/New_York`，时段按整小时切分，`[start, end)`。合约版本 `2026-12-03.facilities.v1`。SQLite 是预订的唯一权威来源；Google 日历只是排期投影。

| 接口 | 行为 |
| --- | --- |
| `GET /api/facilities` | 列出设施目录。查询参数 `type` 和 `date` 各只能提供一次，不接受请求体。 |
| `POST /api/facility-slot-queries` | 查可用时段。只接受 JSON 请求体，不接受查询参数。`facilityIds` 1–16 个且不重复；`timeMin`/`timeMax` 为正区间且不超过 7 天；`durationMinutes` 只能是 60 或 120；`preferences.courtMode`（`half`/`full`）仅用于篮球场。返回 `queryId`、`queryStatus`（`complete`/`partial`）、`warningCode`（日历不可用时为 `availability_unknown`）、各资源状态，以及带 `slotOfferId` 的时段报价。报价有效期 120 秒（`expiresAt`），过期需重新查询。 |
| `GET /api/bookings/{bookingId}` | 查询预约详情，返回状态（`confirmed`/`cancelled`/`superseded`/`completed`）、`calendarSyncStatus`、时段、可执行操作（`prepare_cancel`/`prepare_reschedule`/`start_entry`）和替补预约 ID。 |
| `POST /api/property/facilities/{facility_id}/blackouts` | 物业设置黑名单时段，需 `Idempotency-Key` 和物业认证。 |
| `POST /api/property/facilities/{facility_id}/blackouts/{blackout_id}/lift` | 物业解除黑名单时段。 |

预约本身走标准的申请 → 同意 → 证明 → 业务 → 收据流程，与停车/评价一致：Agent 用 `create_facility_booking_request` 工具创建预约申请（带上查到的 `slotOfferId`），租客确认 Consent 后用钱包出示居住证明，后端核验通过后写入预约。预约申请需要当前有效租约、物业确认入住，以及已确认签发的测试网 `Residence`。报价过期（120 秒）或时段被占时，创建预约返回 `410 slot_offer_expired` 或 `409 slot_conflict`，需重新查询时段。

在 `GET /api/facilities` 目录中，`facilityId: "gym"` 表示健身房，`resourceId: "gym-pool-1"` 表示具体可预订资源。查时段用 `facilityIds: ["gym"]`，报价中的 `resourceId` 用于识别资源，创建预约草稿使用 `slotOfferId`。

查时段示例：

```json
{"facilityIds":["gym"],"timeMin":"2026-12-09T12:00:00Z","timeMax":"2026-12-09T13:00:00Z","durationMinutes":60}
```

时间字段接受带 `Z` 或 `+00:00` 的 RFC3339 UTC 时间，也接受带正确偏移的纽约本地时间。示例中的 UTC 区间等同于纽约 `2026-12-09T07:00:00-05:00` 到 `2026-12-09T08:00:00-05:00`。夏令时使用当日纽约偏移，查询结果仍以纽约时间返回。缺少时区或偏移与纽约时间不符时返回 `422 invalid_input`，`error.message` 指明字段（例如 `body.timeMin`）和所需格式。

足球场已配置真实 Google 日历（`ZRent Soccer Field`，默认写在 `ZRENT_FACILITY_CALENDAR_MAP` 里）。日历不可用（包括没有配置日历映射的设施）时，返回 `partial` + `warningCode: availability_unknown`，不要把未知当作空闲。
