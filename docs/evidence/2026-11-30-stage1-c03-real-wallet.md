# 2026-11-30 第一阶段 · C03 收入预检卡 · 真钱包联调记录

**结论：** C03 在真实 Concordium 浏览器钱包（Testnet）下跑通：钱包明确提示条件不满足，原卡随后更新为「未取得合格证明」，刷新后结果仍在。

「未取得合格证明」这一步由页面里仅开发环境显示的联调按钮提交，不是钱包自动触发（见「发现」）。B02 通过场景也已用同一张凭证在真钱包下测通，见下。

## 环境

- 前端分支 `frontend/c03-card`，页面 `http://127.0.0.1:5173/c03?requestId=<申请编号>`，后端 `127.0.0.1:8000`。
- 后端 `ZRENT_INCOME_REGISTRY_INDEX=13181`（新登记号，凭证已由对接方签发并领取）。
- 凭证：`Test Income`，`SimulatedMonthlyIncome`，月收入 22,500 美元。C03 门槛 33,600 美元 / 月。
- 钱包：Concordium 浏览器钱包，Testnet。测试身份 `X-ZRent-User-Id: c03-ui-test`。

## 用例：C03 未取得合格证明（申请 `req_e2b17f05a9d942b3`）

| 步骤 | 操作 | 结果 | 版本 |
| --- | --- | --- | --- |
| 1 | 点「确认并打开钱包」 | 钱包弹出 Proof of identity request，提示 "One or more attributes do not meet the requirements from the verifier"，USD 要求 33600 至 1000000，条件红色，只有 Reject | 2 |
| 2 | 点 Reject | 卡片停在「等待钱包」，提示「你刚刚取消了钱包出证」，可重新打开钱包 | 3 |
| 3 | 点联调操作「记录未取得合格证明」 | 同一张卡变为「未取得合格证明」，状态已完成 | 4 |
| 4 | 刷新页面 | 仍是「未取得合格证明」，版本 4 | 4 |

后端查询 `GET /api/requests/req_e2b17f05a9d942b3`：版本 4，`nextAction=choose_another_room`，与刷新后页面一致。

| 钱包提示 | 点 Reject 后 | 未取得合格证明 | 刷新后 |
| --- | --- | --- | --- |
| ![钱包提示](2026-11-30-stage1-c03-real-wallet/1-wallet-prompt.png) | ![点 Reject 后](2026-11-30-stage1-c03-real-wallet/2-after-reject.png) | ![未取得合格证明](2026-11-30-stage1-c03-real-wallet/3-not-obtained.png) | ![刷新后](2026-11-30-stage1-c03-real-wallet/4-not-obtained-after-reload.png) |

## 用例：B02 通过（申请 `req_b172640d958041f9`）

B02 月收入门槛 20,700 美元，同一张 22,500 凭证，登记号 13181。

| 步骤 | 操作 | 结果 | 版本 |
| --- | --- | --- | --- |
| 1 | 新建 B02 草稿，点「确认并打开钱包」，钱包里点 Approve | 钱包显示 "Proof of identity request successful" | 2 |
| 2 | 回到页面 | 原卡显示绿色「已通过验证」，下一步由物业确认，状态已完成 | 3 |
| 3 | 刷新页面 | 仍是「已通过验证」 | 3 |

后端查询 `GET /api/requests/req_b172640d958041f9`：版本 3，`proofStatus=verified`，`businessStatus=completed`，`nextAction=wait_property`。证明经后端交给测试网验证器核验。

| 钱包确认 | 原卡通过 | 刷新后 |
| --- | --- | --- |
| ![钱包成功](2026-11-30-stage1-c03-real-wallet/5-b02-wallet-success.png) | ![已通过验证](2026-11-30-stage1-c03-real-wallet/6-b02-verified.png) | ![刷新后](2026-11-30-stage1-c03-real-wallet/7-b02-verified-after-reload.png) |

**说明：** 通过后卡片文案是「已通过验证」。钱包 Approve 前的确认屏没有截图，只有 Approve 之后的成功页。

## 发现

- 钱包的「条件不满足」提示是钱包自己的界面，页面拿不到。用户点 Reject 时页面只收到一个拒绝错误，按「取消」处理，所以不会自动变成「未取得合格证明」。真钱包里 Reject 已被识别为取消（这是第一次真机确认）。
- 要落到「未取得合格证明」，目前靠开发环境的联调按钮；产品上如何触发，待和对接方确认。
- 「选择其他房源」按钮暂为禁用，房源列表页未做。

## 仍未验证

- 503 验证器不可用分支（真环境未复现）。
- 「选择其他房源」跳转目标。
