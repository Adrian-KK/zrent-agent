# ZRent Agent · Stage Two 收尾

**当前任务**　[两天分工、最终交付和验收标准](docs/plans/phase04-stage-two-demo-handoff.md)

ZRent 用 Concordium 零知识证明核验租客是否满足房源收入门槛。第一阶段的交付覆盖 Agent 建单、网页钱包授权与出证、后端核验，以及回到原申请查结果。

## 第一阶段开发入口

第一阶段可从 `stage-one` 复现。第二阶段按上方分工推进，使用同一个候选版本联调。

1. **准备环境与凭证。** 依次启动 [OpenCode](agent/vendor/README.md)、[FastAPI 后端](backend/README.md#本地-agent-对话联调)，再打开[网页和 CLI](frontend/README.md#网页与-cli-联调)。CLI 与网页使用同一个联调租客。准备模拟月收入 **22,500 美元**的 Concordium 测试网凭证，后端登记号与钱包中的凭证保持一致。
2. **由 Agent 发起 B02 收入预检。** 在 CLI 发起申请，记下申请编号，打开 Agent 返回的 `/verify/<requestId>` 确认卡。后端从[共享房源数据](demo/rooms.json)读取 B02 的 **20,700 美元**门槛。
3. **在钱包确认并查回同一笔申请。** 租客确认用途后，在 Concordium 钱包授权出证。核验通过后，网页、CLI 和后端应显示同一笔申请的通过结果。原记录使用真实测试网钱包和脚本化测试模型。 [B02 完整联调记录](docs/evidence/2026-11-30-stage1-b02-integrated.md)
4. **验证 C03 反例。** 用同一张凭证测试 **33,600 美元**的门槛，确认钱包提示条件不满足。现有前端通过开发环境按钮记录「未取得合格证明」。 [真钱包正反例](docs/evidence/2026-11-30-stage1-c03-real-wallet.md) · [确认、取消与过期记录](docs/evidence/2026-11-30-stage1-c03-card.md)
5. **查看入住签发交接。** 签约和付款在 ZRent 平台外完成，可线上或线下办理。当前演示用预置 B02 测试租约承接。物业独立确认入住后进入居住凭证签发流程。 [物业操作](backend/README.md#b02-模拟入住联调) · [签发接口](backend/app/issuer/README.md) · [网页状态卡](frontend/README.md#b02-入住凭证卡本地联调)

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

Agent Badge、停车与评价、测试网租金支付和设施预约均已有后端代码。Stage Two 衔接网页与钱包，并按验收表记录实测结果。第一阶段换人复测时，记录使用的提交、登记合约和申请编号，并区分测试网实测、自动化测试与模拟数据。

[后续规划与历史资料](docs/plans/INDEX.md)
