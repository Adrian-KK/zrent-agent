# Stage Two 联调指南（第二阶段演示流程）

基线：`main` 最新提交（2026-12-04，后端已合入 main；写本指南时为 `566a1fe`，含前端联调补丁：Badge 门禁兜底、足球场日历默认、设施接口文档）。本指南按演示顺序写：先把后端和前端跑起来，再按顺序走通整条流程。验收标准见 [phase04-stage-two-demo-handoff.md](./phase04-stage-two-demo-handoff.md)。

## 一、启动

### 后端

```sh
cd backend/
# 1. 配 .env（参考 backend/.env.example）
# 2. 写入演示种子数据（B02 租约 lease-demo-b02、入住记录 occ-demo-b02、34 间房）
python -m app.db.seed_demo_residency
# 3. 启动（单进程开发后端）
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`.env` 里演示必须设的项：

| 变量 | 值 | 说明 |
| --- | --- | --- |
| `ZRENT_RESIDENCE_REGISTRY_INDEX` | `13234` | 新居住凭证签发方（替代 13178:0，见下表）。承诺签名端点只认这个注册表。 |
| `ZRENT_INCOME_REGISTRY_INDEX` | `13139` | B02 用的 $22,500 收入凭证在 13139:0（不要用默认的 13117，它的签发密钥已丢失；13181 是 C03 真钱包测试用的另一个登记号，B02 演示不用）。13235:0 是新的收入签发方（见下表），供以后发新收入凭证用，演示仍用 13139。 |
| `ZRENT_ENABLE_PAYMENTS` | `true` | 打开付款，否则入住确认不查付款。默认关闭，`.env.example` 里已有该项。 |
| `ZRENT_CONCORDIUM_NETWORK` | `testnet` | 强制测试网 |
| `ZRENT_ENABLE_FACILITIES` | `true` | 打开设施接口（查目录、查时段、预约）。默认关闭，演示必须显式设为 `true`（`.env.example` 里已写 `true`，照抄就行）。 |
| `ZRENT_PROPERTY_SERVICE_TOKEN` | 自行生成一个随机值 | 物业确认入住用的 token，调用时放请求头 `X-ZRent-Property-Token` |
| `ZRENT_ISSUER_SERVICE_TOKEN` | 自行生成一个随机值 | 签发回写用的 token，调用时放请求头 `X-ZRent-Issuer-Token` |

### 注册表对照（哪个编号负责什么）

2026-12-04 新部署了两个注册表，替代密钥丢失/状态不明的旧注册表。**新签发一律用新注册表，旧注册表不再用于新签发。**

| 注册表 | 凭证种类 | 状态 | 说明 |
| --- | --- | --- | --- |
| `13234:0` | Residence（居住凭证） | **新，当前使用** | 替代 13178:0。签发方公钥 `e4b887bd…57f58f`。任意房子、任意租客都能发（buildingId 按房子来）。后端承诺签名端点只认这个注册表。 |
| `13235:0` | SimulatedMonthlyIncome（收入凭证） | **新，备用** | 替代 13139:0。schema 与 13139 完全一致（monthlyIncome）。供以后发新收入凭证用；演示仍用 13139（见下）。 |
| `13139:0` | SimulatedMonthlyIncome（收入凭证） | 旧，演示仍在用 | B02 的 $22,500 收入凭证已在钱包里，收入预检就靠它。签发方密钥状态不明——不要用它发新凭证，新收入凭证从 13235 发。 |
| `13178:0` | Residence（居住凭证） | 旧，已停用 | 签发方私钥已丢失（B1），发不出能进钱包的新凭证。钱包里那张旧居住凭证（有效期到 12 月 15 日）仍可用于演示。 |
| `13117:0` | SimulatedMonthlyIncome（收入凭证） | 旧，已停用 | 最早的默认签发方，签发密钥 2026-11-22 已丢失。 |

为什么演示的收入预检仍用 13139 而不用 13235：B02 的 $22,500 收入凭证已经在钱包里且预检已通过，换成 13235 会让这张现成凭证失效、预检直接失败。后端目前只认单个收入注册表（多注册表同时接受要改核验逻辑，提交前不动）。等团队从 13235 发出新收入凭证并放进钱包后，再把配置切到 13235。

`ZRENT_ENABLE_SITE_ACCESS` 保持 `false` 即可（入场核验 WebAuthn 才需要，订场演示不需要）。`ZRENT_PAYMENT_RECIPIENT` 默认已是演示物业账户（`3bybdfgUt9QXP35kotmTnhb7wzQA255SepqqzUm4qmCFo1iGpK`），不用改。

测试网 CCD：演示付款 6.9 CCD 由租客钱包出。用户的测试钱包里有约 19,609 CCD，联调和录演示时用该钱包付款。其他人本地测试需要测试网 CCD 时，从 Concordium 测试网水龙头领取。

以下两项**不用设**，已有默认值：

- Badge 门禁：没有配 `ZRENT_AGENT_REGISTRY_INDEX` 时，后端自动用简单版 Badge 门禁（不再 503）。配了真实 CIS-8004 Registry 才走 Registry 门禁。真实 Registry 目前没有，演示不用配。
- 足球场日历：`ZRENT_FACILITY_CALENDAR_MAP` 默认已含 `soccer-field-1` → `ZRent Soccer Field` 真实日历，不用再设。

### 前端

```sh
cd frontend/
npm run dev
# 打开 http://127.0.0.1:5173
```

### 日历 Agent（仅足球场排期需要）

足球场查可用时段要读日历。读只读 fork 在 PC 的 `D:\Codex\zrent-calendar-agent-fork`（不在仓库内），默认接 `http://127.0.0.1:8080/a2a`。没跑起来时，查时段返回 `partial` + `availability_unknown`，不要把未知当作空闲；预订本身以 SQLite 为准，不会被日历阻塞（日历只是排期投影）。

## 二、演示流程（按顺序）

全程用同一笔 B02 业务记录。租客身份默认 `renter-demo-b02`。

### 1. 收入预检（Agent 发起）

- Agent 发起收入预检，创建申请（`POST /api/requests`，`action: income_precheck`，`target: B02`）。
- 租客在页面上确认 Consent，钱包出示 $22,500 模拟月收入凭证（登记号 13139:0）。
- 后端双层核验：通过 $20,700 门槛，`proofStatus=verified`，`businessStatus=completed`。记下申请编号 `requestId`，后面付款和入住都要关联它。
- 页面和后端查到的申请编号、状态要一致。

### 2. 首月租金付款（网页发起）

- 前端用 `POST /api/payments` 创建付款意向（带 `Idempotency-Key`，`roomId: B02`，`leaseId: lease-demo-b02`，`requestId` 为上一步的申请编号）。金额 6.9 CCD（B02 月租 $6,900，1 CCD = $1,000），收款方由后端配置决定。
- 租客在钱包里用 `TransferWithMemo` 转账，按返回的 `amountMicroCcd`、`recipient`、`memo` 构造。`memo` 按 `0x78 || len(70) || ("zrent-" + sha256hex(payment_id))` 编码。
- 转账后用 `POST /api/payments/{paymentId}/transaction` 上报 `transactionHash` 和钱包签名账户 `payerAddress`，后端轮询测试网核对，最终成功后变 `confirmed`，回执含 `transactionHash`、`amountCcd`、`confirmedAt`、`explorerUrl`。
- 刷新页面仍能查到相同状态和回执。记下交易哈希和 CCDExplorer 链接（提交材料要用）。
- 如果付款在联调时受阻，记录该项待复测，用关闭付款的演示配置继续后面步骤（入住确认跳过付款检查），验收记录里分别标明测试网实测、离线测试、演示数据。

### 3. 物业确认入住 + 领取居住凭证

- 物业用 `ZRENT_PROPERTY_SERVICE_TOKEN` 调入住确认接口（租约 `lease-demo-b02`，入住记录 `occ-demo-b02`）。前提是付款已 `confirmed`（付款开关打开时是硬性门槛）。
- 确认后签发流程启动，凭证签发记录生成。页面显示“待签发”，签发完成后显示“已签发”。
- **居住凭证现在从新注册表 13234:0 签发**（替代密钥丢失的 13178:0）。后端已合入承诺签名能力：钱包派生新持有人密钥 → 后端对新承诺签名（`POST /api/internal/issuer/credential-issues/{issue_id}/replacement/commitment-proof`，签发方 token）→ 钱包入库 → 再由授权账户提交一次新的 `registerCredential`。**钱包导入新凭证仍需真机验证**（需要用户在钱包里操作），验证通过前，演示先用钱包里已有的那张旧居住凭证（有效期到 12 月 15 日），它覆盖停车、评论、订设施三个服务，之前验收 1–3 项就是用它过的。
- B02 凭证卡入口：`http://127.0.0.1:5173/b02`，页面每 3 秒查 `GET /api/me/residency`，读到 `issued` 就停止。

### 4. 普通停车（B 区）

- 用领到的居住凭证申请 B 区普通停车（`POST /api/requests`，`action: parking_general`，`zoneId: B`）。
- 租客确认 Consent，钱包出示居住证明，后端核验 `buildingId` 在 B 区内，`proofStatus=verified`。
- 原申请显示 ZK 核验结果和资格。注意：有资格不等于已分配车位。

### 5. 匿名住户评论

- 先写评论草稿（`POST /api/review-drafts`），确认草稿版本（`draftVersion`），再创建 `resident_review` 申请并出示居住证明。
- 核验通过后发布**同一份已确认的草稿**，公开列表（`GET /api/communities/zrent-harbor/reviews`）能查到正文和“已验证住户”标签，租客身份对其他浏览者隐藏。
- 改稿后要重新确认版本、重新走证明流程；停车的回执不能用来发评论。

### 6. 娱乐设施预约

- 查时段：`POST /api/facility-slot-queries`，例如 `{"facilityIds":["soccer"],"timeMin":"2026-12-05T09:00:00-05:00","timeMax":"2026-12-05T21:00:00-05:00","durationMinutes":60}`。时区固定 `America/New_York`，时段按整小时，`durationMinutes` 只能是 60 或 120。
- 报价（`slotOfferId`）有效期 120 秒，过期要重新查。
- Agent 用 `create_facility_booking_request` 创建预约申请（带上 `slotOfferId`），租客确认 Consent 并出示居住证明，后端核验通过后写入预约。注意：创建预约没有前端直接调的 HTTP 接口，走 Agent 工具（前端通过 Agent 对话/CLI 触发，见前端 README“网页与 CLI 联调”）；前端直接调的只有查时段（`POST /api/facility-slot-queries`）和查预约（`GET /api/bookings/{bookingId}`）。
- 原预约（`GET /api/bookings/{bookingId}`）显示设施、时段和确认状态。

### 7. 失败用例（至少做一个）

- C03 未取得合格证明：用同一张 $22,500 凭证对 C03（门槛 $33,600）发起预检，钱包提示条件不满足，`proofStatus=proof_not_obtained`，业务保持未通过；或
- 租客取消付款：在钱包里拒绝转账后调 `POST /api/payments/{paymentId}/cancel`，意向变 `cancelled`，业务保持未付款。
- 页面保留实际结果，不要伪造成功状态。

## 三、联调问题记录

联调发现的问题按这格式记：复现步骤、期望结果、实际结果、处理人、复测结果。验收记录随候选版本同步，写明候选提交、登记号、测试申请编号、脱敏截图和测试网交易链接。

## 四、接口文档

- 业务 API：[backend/app/api/README.md](../../backend/app/api/README.md)（含付款、停车/评价、设施预订）
- 签发接口：[backend/app/issuer/README.md](../../backend/app/issuer/README.md)
- 前端启动与 CLI 联调：[frontend/README.md](../../frontend/README.md#网页与-cli-联调)
- 第一阶段验收记录：[docs/evidence/README.md](../evidence/README.md)
