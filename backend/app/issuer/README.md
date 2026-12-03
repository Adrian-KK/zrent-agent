# Concordium 凭证签发

**负责岗位**　Concordium 测试网接入与验收。

**文件放置**　收入与居住凭证签发适配、交易查询和脱敏字段说明放这里。签发交易及钱包到账记录放[证据目录](../../../docs/evidence/README.md)。

## 第一阶段

1. 核实测试签发权限，准备一张 22,500 美元的模拟月收入凭证。
2. 试发一张居住凭证，记录对应测试网交易和测试钱包收到凭证的结果，配合 ZK 组验证一条楼栋证明。
3. 给 Agent 组和前端提供凭证字段及交易查询方式。第二阶段再验收物业入口触发的签发及交易恢复。

[第一阶段目标与截止](../../../README.md#第一阶段开发入口)

## 第二阶段测试网签发回写

配置 `ZRENT_ISSUER_SERVICE_TOKEN` 和 `ZRENT_RESIDENCE_REGISTRY_INDEX`。合约子索引默认是 0。
物业确认入住后，后端在原事务中生成待领取的签发任务。签发服务用 `X-ZRent-Issuer-Token` 调用
`POST /api/internal/issuer/credential-issues/claim`，提交受限持有人引用 `holderRef` 和稳定的 `operationId`。
响应中的 `job` 提供原 `credentialIssueId`、楼栋和签发合约。未确认入住时返回空任务。
同一操作可复用已领取任务，其他操作须等领取期限结束。
完成钱包登记后，在以下交易报告中附带同一个 `operationId`。

签发服务提交交易后，用 `X-ZRent-Issuer-Token` 调用
`POST /api/internal/issuer/credential-issues/{credentialIssueId}/transaction`。
请求体包含 `transactionHash`、该签发任务绑定的 `holderRef` 和链上登记用的 `credentialPublicKey`。
签发服务负责从签发任务得到持有人绑定，房源和可信合约由后端读取。

同一请求可重试，返回 `trackingStatus`（`pending`、`issued` 或 `rejected`）。
后端在交易最终成功且匹配配置的 Residence 合约和凭证公钥时写入有效期与签发回执。
已拒绝的交易保留结果，原入住记录仍为待签发，可提交新的交易重试。
租客通过 `GET /api/me/residency` 查状态。后台查询期间无需租客重复打开钱包。
