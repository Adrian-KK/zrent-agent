# 2026-11-30 第一阶段 · B02 收入预检端到端验收

**结果已通过。** 从 ZRent 聊天建单、打开浏览器确认卡、在 Concordium Testnet 钱包出证，再回原对话查结果。页面、Agent 和后端始终使用同一笔申请 `req_c6890985533d4a02`。

## 测试环境

- 后端 `d39b11b`，本地 FastAPI 和 SQLite，使用 Testnet 验证服务。收入凭证登记合约为 `13139:0`，模拟月收入为 22,500 美元，B02 门槛为 20,700 美元/月。
- 前端以 `frontend/c03-card` 的 `1fc8426` 为基线，加入本提交的 `/verify/<requestId>` 路径适配。实际联调时，前端指向同一后端，OpenCode 会话绑定前端使用的测试租客 `c03-ui-test`。
- ZRent OpenCode 使用仓库固定的源码版本 `59af60fb` 和本地脚本化测试模型，调用真实业务接口。钱包出证和后端核验使用 Concordium Testnet。

## 操作和结果

| 步骤 | 验收结果 |
| --- | --- |
| 在 ZRent 对话输入「帮我做 B02 收入预检」 | `create_income_check_draft` 返回 HTTP 201、版本 1、`awaiting_confirmation`。Agent 给出 `/verify/req_c6890985533d4a02` 确认入口。 |
| 打开该链接，在原卡确认后在钱包点 Approve | 卡片显示 B02 及原申请编号，先进入「等待钱包」（版本 2），核验后显示「已通过验证」（版本 3）。 |
| 回到原 OpenCode 对话问「刚才那笔申请怎么样了？」 | `get_request_status` 用原编号查询，返回 HTTP 200。Agent 回复这笔 B02 申请已通过验证，下一步由物业确认。 |
| 独立查询后端 `GET /api/requests/req_c6890985533d4a02` | `requestId` 和 `cardRef.id` 都等于原编号，`proofStatus=verified`、`version=3`、`nextAction=wait_property`。核验回执 `rcpt_ae7a6a972cb54a4f` 与 Agent 查到的一致。 |

复测时先从 Agent 建一笔新申请，用该申请编号完成整轮。真实模型的工具选择和最终发布环境留待团队联调。
