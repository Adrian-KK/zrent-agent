---
id: income_precheck
name: Income Precheck
description: 当租客明确要求为选定房源申请收入预检、准备预检确认卡，或跟进收入预检核验结果时使用。
---

## 允许工具
- `get_room`
- `search_rooms`（仅用于未通过门槛后推荐低门槛替代房源）
- `create_income_check_draft`
- `get_request_status`

## 执行步骤
1. 确认本轮唯一目标 `roomId`，本轮明确的完整 ID 优先于上轮房源：
   - 若租客只说“帮我做预检”但未指定房源，先请租客确认目标房源（或先回 `room_search` 选房）。
   - 若尚未核对本轮房源，先调 `get_room`，使用结果中的原始 `roomId`（B02 楼 6A 是 `B02`），同时获取月租和公开收入门槛。
2. 明确告知该房源的公开收入门槛，调用 `create_income_check_draft(roomId)` 生成待确认草稿与确认卡。
3. **强制暂停**：拿到 `waitReason = waiting_user` 后，清楚说明“请在原确认卡核对房源与门槛，点击确认并在 Concordium 钱包完成零知识证明”，随后**立即结束本轮**。
4. 恢复/跟进结果时，调用 `get_request_status(requestId)` 读取后端真实状态：
   - `proofStatus = verified` 且 `businessStatus = completed`：祝贺预检通过，**明确说明预检通过不等于已签约或已入住**，后续需由物业核对租约并确认入住。
   - `proofStatus = proof_not_obtained`：如实说明本次未取得满足该房源门槛的合格证明，**不追问真实工资**，主动调用 `search_rooms` 寻找门槛更低的替代房源（如 C03 未通过时可查 B02 等更低门槛候选）供租客选择。
   - `user_cancelled` / `expired` / `service_error`：转交 `wallet_verification_guidance` 按真实错误码解释下一步。

## 停止点
- `create_income_check_draft` 返回确认卡后立即结束本轮；严禁循环调用 `get_request_status` 轮询钱包状态。

## 禁止红线
- 绝对不能把用户聊天里的“我确认了”当作 Consent；授权只能在认证页面点击完成。
- 绝对不能尝试更改房源门槛，或连续替同一租客批量发起多套房源探测其真实收入。
- 绝对不能将 `user_cancelled`、`expired` 或 `service_error` 说成“收入不足”。
