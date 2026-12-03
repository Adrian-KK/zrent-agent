# ZRent Agent · Stage One 主线

> 当前状态（2026-12-04）：后端已合入 main——收入预检、测试网 CCD 付款、入住确认与签发、普通停车、住户评价、娱乐设施预订、Agent Registry/Badge 门禁均已实现（测试 425/425）。第二阶段（前端 + 联调）见 [stage-two 分工](./docs/plans/phase04-stage-two-demo-handoff.md) 与 [联调指南](./docs/plans/stage-two-integration-guide.md)。

ZRent 用 Concordium 零知识证明核验租客是否满足房源收入门槛。第一阶段的交付覆盖 Agent 建单、网页钱包授权与出证、后端核验，以及回到原申请查结果。

## 第一阶段开发入口

团队从 `stage-one` 获取第一阶段代码。第二阶段的工作从这里开新分支。按以下顺序启动和验收。

1. **准备环境与凭证。** 依次启动 [OpenCode](agent/vendor/README.md)、[FastAPI 后端](backend/README.md#本地-agent-对话联调)，再打开[网页和 CLI](frontend/README.md#网页与-cli-联调)。CLI 与网页使用同一个联调租客。准备模拟月收入 **22,500 美元**的 Concordium 测试网凭证，后端登记号与钱包中的凭证保持一致。
2. **由 Agent 发起 B02 收入预检。** 在 CLI 发起申请，记下申请编号，打开 Agent 返回的 `/verify/<requestId>` 确认卡。后端从[共享房源数据](demo/rooms.json)读取 B02 的 **20,700 美元**门槛。
3. **在钱包确认并查回同一笔申请。** 租客确认用途后，在 Concordium 钱包授权出证。核验通过后，网页、CLI 和后端应显示同一笔申请的通过结果。原记录使用真实测试网钱包和脚本化测试模型。 [B02 完整联调记录](docs/evidence/2026-11-30-stage1-b02-integrated.md)
4. **验证 C03 反例。** 用同一张凭证测试 **33,600 美元**的门槛，确认钱包提示条件不满足。现有前端通过开发环境按钮记录「未取得合格证明」。 [真钱包正反例](docs/evidence/2026-11-30-stage1-c03-real-wallet.md) · [确认、取消与过期记录](docs/evidence/2026-11-30-stage1-c03-card.md)
5. **查看入住签发交接。** 签约在 ZRent 平台外完成，可线上或线下办理；首月租金用测试网 CCD 在平台内支付。当前演示用预置 B02 测试租约承接。物业独立确认入住后进入居住凭证签发流程。 [物业操作](backend/README.md#b02-模拟入住联调) · [签发接口](backend/app/issuer/README.md) · [网页状态卡](frontend/README.md#b02-入住凭证卡本地联调)

## 关键文件

| 路径 | 用途 |
| --- | --- |
| [agent/](agent/README.md) | OpenCode 装配、租房工具和会话执行 |
| [backend/](backend/README.md) | FastAPI 与 SQLite、授权和证明核验、入住和签发接口 |
| [frontend/](frontend/README.md) | 浏览器钱包确认卡和独立 CLI |
| [demo/](demo/README.md) | 共享房源、模拟收入与验收条件 |
| [docs/evidence/](docs/evidence/README.md) | 第一阶段测试网记录、截图和已知限制 |
| [tests/](tests/README.md) | 跨模块测试入口 |

## 交接状态

真实 Agent Badge 查询（Registry 门禁）、正式停车和评价、链上租金支付、娱乐设施预订均已实现并合入 main。第一阶段换人复测时，记录使用的提交、登记合约和申请编号，并区分测试网实测、自动化测试与模拟数据。

[后续规划与历史资料](docs/plans/INDEX.md)
