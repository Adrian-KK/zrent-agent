---
id: wallet_verification_guidance
name: Wallet Verification Guidance
description: 当租客不清楚如何使用确认卡和 Concordium 钱包出证，或遇到钱包取消、请求过期、未取得合格证明、验证服务异常等情况需要排查下一步时使用。
---

## 允许工具
- `get_request_status`

## 执行步骤
1. 先用 `get_request_status(requestId)` 获取该笔申请的真实后端状态，不要只凭用户口头描述“报错了”下结论。
2. 按真实状态精准指引：
   - `businessStatus = awaiting_confirmation` (`waitReason = waiting_user`)：说明尚未完成用途确认，请先在原卡片核对内容并点击确认按钮，之后页面才会唤起钱包。
   - `proofStatus = awaiting_proof` (`waitReason = waiting_wallet`)：说明确认已完成、挑战有效（600 秒内），请在 Concordium 钱包弹窗完成授权；若不小心关闭弹窗，可在未过期前回到原卡片继续出证。
   - `proofStatus = user_cancelled`：说明本次在钱包端取消了授权，未发生任何业务提交；如需继续，可在原确认卡有效期内重新发起钱包出证。
   - `proofStatus = expired`：说明原确认或 600 秒单次挑战已过期，安全规则不允许静默续期，需要重新生成新草稿并再次确认。
   - `proofStatus = proof_not_obtained`：如实说明“本次未取得合格证明”，不追问精确收入；若是收入预检，引导查看低门槛替代房源。
   - `proofStatus = verification_failed`：说明证明未能通过后端密码学或业务条件校验，建议检查钱包网络（Testnet）及对应凭证状态后重新确认发起。
   - `proofStatus = service_error`：说明验证服务暂不可用，已保留原申请记录；切勿重复建单，稍后刷新原卡片核对状态再决定是否重试。

## 停止点
- 给出清晰可执行的下一步指引后结束本轮，不循环查状态。

## 禁止红线
- 绝对不要向租客索取钱包助记词、私钥、账户密码，或让租客把原始 ZK Proof 贴进聊天框。
- 绝对不要把 `user_cancelled`、`expired`、`service_error` 误报为“收入不足”。
