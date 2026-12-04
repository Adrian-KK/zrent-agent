# ZRent 第一阶段设计：后端 commitment 签名能力（设计文档）

状态：Claude 评审通过（APPROVE WITH CHANGES，2026-12-03 ~04:22，Opus）。
注：评审全文文件因 PC Claude 的写文件权限提示未能落盘，
以下修订依据评审返回的完整摘要（结论 + 3 个阻塞项 + 非阻塞项 + R1–R5 裁决）。
修订内容：B-1（D2 诚实化 + 辅助页 building 来源）、B-2（部分唯一索引 +
事务内 check-and-insert）、B-3（预注册过期/取代规则）、`attribute_scalar`
上限 31B、复用现有 `issuer_tracker` 依赖、双 tag 排序测试、日志不捕获
证明材料核查。

## 1. 研究结论摘要（已验证，不再论证）

- **签什么（字节精确）**：Ed25519 签名，消息 = `WEB3ID:COMMITMENTS`（18B ASCII）
  + 持有人公钥（32B 原始字节）+ registry index（u64 大端，13178 = `…337a`）
  + registry subindex（u64 大端，0）+ commitment-map 条数（u64 大端）
  + 每条：tag 长度（u64 大端）+ tag UTF-8 + 48B 压缩 BLS12-381 G1 承诺点，
  tag 按 `BTreeMap<String,…>` 升序。Residence 只有 `buildingId` 一条，
  消息共 140 字节。签名 64B 原始字节，proof 中为 128 hex，`type:
  Ed25519Signature2020`，`proofPurpose: assertionMethod`。
- **承诺构造**：`C = m·g + r·h`（BLS12-381 G1 Pedersen）。字符串属性编码：
  32B 缓冲，首字节为 UTF-8 长度，值贴右沿，中间补零，大端解释为域元素
  （`B02` → `03` + 28 零 + `42 30 32`）。随机数 `r` 为每属性独立的 32B
  大端域标量，钱包持有，绝不离钱包。基点 `g,h` 取自测试网
  `getCryptographicParameters` 的 `onChainCommitmentKey`。
- **钱包校验**：`addWeb3IdCredential(credential, metadataUrl, callback)`；
  钱包自己派生持有人密钥（HD），回调收到
  `did:ccd:testnet:pkc:<holderPubkeyHex>`，回调返回 `{proof, randomness}`；
  钱包调 registry 的 `credential_registry.issuer` 视图取签发方公钥验签，
  通过才入库。**入库不要求该 holder 已在链上注册**，但出示证明时要求
  credential 状态 `Active`（须已注册且在有效期内）。
- **13178:0 的签发方公钥（链上实测）**：
  `297640ad2440c6a0d82d83e8d95ff1eda856daf73ed8a3cfe63ca8b87054980c`。
  与发送账户 `3bVn…KEx5` 的账户公钥 `a844d93c…ba9d5` **不同**，
  不能互相替代。**私钥保管人/位置未查明**（仓库、DB、配置中都没有；
  疑似当初官方签发工具持有）。`signMessage`（钱包账户签名）**不能用**：
  签的是另一套摘要、另一把密钥。
- **关键结论 Q5：已签发的凭证 `fc25…66f9b` 无法导入钱包。**
  钱包不接受调用方提供的持有人密钥/私钥，持有人私钥只能由钱包自己派生。
  因此必须做**替换签发（replacement）**：钱包派生新持有人密钥 → 签发方
  对新承诺签名 → 钱包入库 → 再由授权账户对同一新公钥提交一次新的
  `registerCredential` → 后端写替换回执。原付款、原入住确认、原回执
  （issue_d50c21fcb5534f9c）保持有效历史记录，不动。
- **推荐方案 (c)+(a)**：钱包派生替换 + 后端持有预置的签发方签名能力。
  但签发能力能否启用，取决于**私钥托管问题是否解决**（见 §6 阻塞项）。

## 2. 设计决策

- **D1（授权模型）：签名端点走签发方内部授权（`X-ZRent-Issuer-Token`），
  不新开租客自助签名端点。** 理由：现有 `resolve_caller` 的租客路径
  只认客户端传的 `X-ZRent-User-Id` 请求头，无可信租客身份；新开自助
  签名端点等于新造一个无身份校验的签名预言机。现有签发流程
  （`/claim`、`/transaction`）本来就是签发方内部授权 + 操作员在场，
  本设计沿用同一信任模型：操作员核对租客绑定后持 token 调用。
  钱包辅助页沿用签发辅助页的先例：页内不放 token，显示可复制的
  签名请求 JSON，由操作员/Muse 持 token 调用后把 proof 贴回页内回调。
  （评审问题 R1：是否接受该取舍，抑或要求租客端点 + Schnorr 开口证明？）
- **D2（开口证明暂缓，但不虚构安全性）**：研究 Q7 提议的 Schnorr 开口证明
  （页内证明 `C` 对应服务端授权的 building 值、而不泄露 `r`）**本阶段不实现**，
  列为后续加固项，协议写在 §7。**诚实声明（评审 B-1）：没有开口证明，
  签名端点按构造就是一个“值伪造预言机”**——它对调用方提供的任意 48B
  承诺点签名，无法把 `C` 绑定到授权的 building 值 `m`（`r` 在钱包里，
  钱包只校验 `C↔(m,r)` 一致，不校验 `m↔授权值`）。操作员授权只解决
  “谁可以请求签名”，不解决“签的值是否正确”。因此本设计**不声称**
  操作员授权覆盖了所签的值；所签值的正确性在本阶段依赖程序性保证：
  (i) 辅助页是操作员控制的代码；(ii) 页内 `buildingId` 必须取自后端
  签发 claim 任务返回的 `buildingId`（服务端下发），页面不得提供
  手工输入 building 的入口；(iii) 操作员在贴回 proof 前核对页内显示
  的楼栋。服务端仍用租约对应 room 的 building 做资格校验与记录
  （记入替换行备查），但明确说明该值在本阶段**未与 `C` 做密码学绑定**。
  端点只接受固定 tag `buildingId`、固定 registry 13178:0，绝不接受
  任意消息字节或调用方指定的 registry。
  （评审问题 R2：暂缓是否可接受？若否，指出必须补的最小证明形态。）
- **D3（零冲突改动）**：设施 D1/D2 正在改 `routes.py`、`main.py`、
  `config.py`、`contracts.py`、`database.py`、`requirements.txt` 等文件，
  **本阶段一个都不碰**。全部新代码放在新文件里；HTTP 接线（2 行
  `include_router` + Settings 字段 + requirements 一行）列为 §5 的
  跟进项，等 D2 落地后再做。本阶段用“独立 router + 测试内挂载”
  验证端点行为。
- **D4（签名器可插拔，密钥绝不进仓库/DB/日志）**：签名器是一个接口；
  本阶段实现 `cryptography` 库的 Ed25519 签名器（PC 环境已有
  `cryptography 49.0.0`；`requirements.txt` 的一行声明并入 §5 跟进），
  外加测试用内存签名器。密钥来源只支持环境变量/文件句柄两种
  （二选一，启动时校验公钥等于链上签发方公钥才启用，否则拒绝启动
  签名能力）；缺省未启用。任何密钥材料、随机数、证明原文不得写入
  日志、DB、审计事件（只记操作 id、结果码、holder 哈希摘要）。
- **D5（不碰验收流程）**：预检、支付、确认入住、原 `/claim` /
  `/transaction`、原回执、原 residency 状态语义全部不动。替换流程
  是附加的；原 issue 已 `issued`，替换不改其状态，只追加替换记录。

## 3. 新模块（只新增文件）

| 文件 | 内容 |
|---|---|
| `backend/app/issuer/sign_commitments.py` | 签名消息构造 + Ed25519 签名/验签 + proof 对象 + 签名器接口与配置加载。纯函数优先，可独立测试。 |
| `backend/app/issuer/replace_residence.py` | 替换流程服务层：建表（`CREATE TABLE IF NOT EXISTS`，首次使用时自建，避免改 `database.py`）、授权校验、操作绑定、幂等重试、交易上报、按需终态核对。 |
| `backend/app/api/commitment_routes.py` | 独立 `APIRouter`：签名端点 + 替换交易上报端点 + 替换查询端点。DTO 放本文件（不改 `business/contracts.py`）。 |
| `backend/tests/test_commitment_signing.py` | 新测试（见 §4）。 |
| `docs/commitment-signing-design.md` | 本文件（仓库内副本）。 |
| `D:\Codex\zrent-parking-review\commitment-helper.html`（新建，另见 §5） | 钱包导入辅助页（不覆盖 `issuance-helper.html`）。 |

### 3.1 `sign_commitments.py`（核心，必须字节精确）

- `build_signed_message(holder_public_key: bytes, registry_index: int,
  registry_subindex: int, commitments: dict[str, bytes]) -> bytes`
  按 §1 表格构造；tag 升序；校验：holder 32B、承诺点 48B、registry
  非负；错误一律 `ValueError`。
- `attribute_scalar(value: str) -> bytes`：§1 的字符串编码；
  拒绝空串与超长（UTF-8 长度 >31 字节，32B 缓冲含 1B 长度头；评审指出
  原 255B 上限错误）。
- `class CommitmentSigner`（Protocol）：`public_key: bytes`、
  `sign(message: bytes) -> bytes`。
- `class Ed25519CommitmentSigner`：`cryptography` 实现；由 32B seed
  构造；`sign` 返回 64B 原始签名。
- `create_credential_proof(signer, holder_public_key, registry_index,
  registry_subindex, commitments) -> dict`：返回钱包回调要的 proof
  对象 `{proofPurpose: assertionMethod, proofValue: <128 hex>,
  type: Ed25519Signature2020, verificationMethod:
  did:ccd:testnet:sci:<index>:<subindex>/issuer}`。
- `verify_credential_proof(expected_issuer_public_key, …) -> bool`：
  重建消息、Ed25519 验签；供端点返回前自检与测试使用。
- `load_signer_from_env() -> Ed25519CommitmentSigner | None`：
  读 `ZRENT_COMMITMENT_SIGNER_SEED_HEX`（64 hex）或
  `ZRENT_COMMITMENT_SIGNER_SEED_FILE`（文件只含 hex）；缺省返回
  `None`（能力关闭）；同时读 `ZRENT_COMMITMENT_ISSUER_PUBLIC_KEY`
 （64 hex，期望值），签名器公钥与期望值不一致时抛错拒绝启用。
  **seed 只进内存，绝不打印、不记日志。**
- 研究实测向量（回归测试用，throwaway 密钥，永不上链）：
  holder `1a45dab8…e3d7c8`、commitment
  `af7cbe14…97020d8`、消息 140B（`57454233…97020d8`）、
  throwaway issuer `4088b93f…9687c7`、签名
  `3f9dd138…58e53f3409`。测试须断言：构造消息与向量一致；
  用 SDK 侧逻辑验签通过；改任一字节（holder/registry/值/随机数）
  验签失败。

### 3.2 `replace_residence.py`（替换流程）

表 `credential_issuance_replacements`（自建）：
`replacement_id`（`rep_` + 32 hex）、`issue_id` FK、`operation_id`
唯一、`holder_key_hash`（sha256(holder pubkey)）、`commitment_digest`
（sha256(规范签名消息)）、`status`（`awaiting_registration` /
`pending` / `issued` / `rejected` / `expired`）、`transaction_hash`（唯一，可空）、
`valid_until`（可空）、`created_at`、`updated_at`。每原 issue 最多一个
在途替换、一个成功替换。**并发保证（评审 B-2）**：建两个部分唯一索引
`UNIQUE(issue_id) WHERE status IN ('awaiting_registration','pending')`
与 `UNIQUE(issue_id) WHERE status='issued'`，创建时在单次写事务内
先查后插，冲突返回 409（不依赖先查后插的竞态窗口）。DB 不存属性明文、
随机数、开口证明、私钥。

**过期、取代与迟到上报**：`awaiting_registration` 预留有效期为 10 分钟。
查询发现已到期且未上报，或同一 issue 创建新预留时取代到期且未上报的旧预留，
将旧行置为 `expired`。`expired` 表示后端尚未收到上报，交易仍可能已经广播。
同一 operation 和 holder 可用原交易哈希恢复上报。若同一 issue 已有更新的在途
（`awaiting_registration` 或 `pending`）或已签发替换，迟到上报返回 409。
已上报的 `pending` 行一直绑定至终态核对完成。

流程：
1. **创建替换并签名**（`create_replacement_and_sign`，内部端点调用）：
   校验原 issue 存在且 `issued`、occupancy 已确认、租约 `active` 且
   在有效期内、building 取自租约对应 room（做资格校验与记录，不谎称
   与承诺点 `C` 密码学绑定，见 D2）；`holderDid` 严格
   `did:ccd:testnet:pkc:` + 64 hex；`commitmentHex` 严格 96 hex
   （48B 压缩点，首字节压缩标志校验）；`operationId` 须符合
   `^[A-Za-z0-9][A-Za-z0-9_-]{7,127}$`，并拒绝 64、96、128 位纯十六进制字符串。
   同一 operationId 幂等：holder/承诺摘要一致则重算同一确定性签名
   返回原 `replacementId`；不一致则 409。签名后立即本地验签；
   失败不落库。返回 `{replacementId, proof}`。创建前先把同一 issue
   下已过期的 `awaiting_registration` 行置 `expired`（见 B-3 规则）。
2. **上报替换交易**（`report_replacement_transaction`，内部端点）：
   校验 `replacementId` + `operationId` + 64 hex 交易哈希 +
   64 hex 持有人公钥；`sha256(公钥)` 必须等于预留的 holder 哈希；
   原 issue 须仍有效。在写事务内检查现有替换和原始上报、原始回执的交易哈希归属。
   首次有效上报把 `awaiting_registration` 或可恢复的 `expired` 行置为 `pending`，
   返回 202。钱包广播后应立即上报。签发方授权仍由操作员在页面外使用。
3. **按需终态核对**（`GET` 查询时触发，不另起后台 worker）：
   对 `pending` 的替换调 wallet-proxy `submissionStatus`（只读）；
   `finalized` + `success` 时复用 `track_residence.py` 的匹配规则
   （import `_is_residence_registration` 与 `_registration_expiry`，
   以替换行的 registry/holder 哈希构造同形 row）核对
   `registerCredential` + 13178:0 + `Residence` 事件 + 有效期。
   `trackingStatus: issued` 表示已匹配最终确认的登记，且 `validUntil` 在未来。
   此阶段查询省略实时 `credentialEntry` 和 `credentialStatus` 读取，
   链上当前凭证状态仍待核验。结构完整的最终结果若被拒绝、缺少匹配的登记证据
   或有效期已过，则置 `rejected`。非终态、请求失败或结构异常的结果保持 `pending`。
4. 审计：只记 `replacement.created / signed / reported /
   finalized / rejected` + operation/replacement id 与结果码，
   不记请求体与证明材料。

### 3.3 `commitment_routes.py`（端点，挂在独立 router 上）

| 端点 | 授权 | 请求 / 响应（严格 DTO，`extra=forbid`） |
|---|---|---|
| `POST /api/internal/issuer/credential-issues/{issue_id}/replacement/commitment-proof` | `X-ZRent-Issuer-Token`（复用现有 `issuer_tracker` 依赖：从 `app.api.routes` import，不改 `routes.py`；评审建议 import ≠ edit） | 请求 `{operationId, holderDid, commitmentHex}`；响应 `{replacementId, proof}`。能力未启用（无签名器）返回 503 `commitment_signer_unavailable`；校验失败 409/422。 |
| `POST /api/internal/issuer/credential-issues/{issue_id}/replacement/transaction` | 同上 | 请求 `{replacementId, operationId, transactionHash, credentialPublicKey}`；响应 202 `{credentialIssueId, replacementId, trackingStatus}`。 |
| `GET /api/internal/issuer/credential-issues/{issue_id}/replacement/{replacement_id}` | 同上 | 响应 `{replacementId, trackingStatus, transactionHash?, validUntil?}`；查询时做 §3.2(3) 的按需核对。`trackingStatus` 取值 `awaiting_registration` / `pending` / `issued` / `rejected` / `expired`。 |

错误信封沿用现有 `ErrorEnvelope`（`ok:false, error:{code,
retryable, nextAction, message}`），`nextAction` 用 `none`。

## 4. 测试计划（新文件 `test_commitment_signing.py`）

- 研究向量测试：消息构造 == 140B 向量；Ed25519 验签通过；逐项篡改
  （holder / registry index / subindex / tag / 承诺点 / 签名）验签失败。
  双 tag 排序测试：两条属性时消息按 tag 升序排列，与单 tag 向量一致
  的编码规则。
- `attribute_scalar`：`B02` 编码正确；空串与 >31B 拒绝。
- 签名器：seed→公钥正确；同一消息签名确定（Ed25519 确定性）；
  公钥与期望值不符时 `load_signer_from_env` 拒绝；无配置时返回 None。
- 替换流程（内存 DB + 假签名器）：创建→幂等重放→换 holder/承诺
  409；未 issued 的 issue / 过期租约 / 错误 holderDid / 错误承诺点
  拒绝；上报交易 holder 哈希不符拒绝；同一交易重复上报幂等。
  并发/过期：两行部分唯一索引生效（第二行在途创建报 409）；
  `awaiting_registration` 超 10 分钟后可被新 operation 取代（旧行
  `expired`），`pending` 不过期。
- 终态核对：用 `test_s1_backend.py` 既有夹具风格的伪造
  submissionStatus 响应（成功/拒绝/有效期缺失/事件不符）驱动
  状态机；网络失败保持 pending。
- 端点测试：把新 router 挂到测试专用的最小 FastAPI app 上
  （`TestClient`），覆盖授权（无 token 403、错 token 403）、
  请求体严格校验（多余字段 422）、503 未启用、端到端创建→上报→查询。
- 日志核查：确认日志/审计中不出现 `commitmentHex`、`proof`、
  随机数、seed 或私钥材料（代码检查 + 失败路径断言）。
- 回归：完整后端套件 105/105（D1 后以实际基数为准，须零回归）+
  本文件新测试全过。

## 5. 跟进项（本阶段不做，D2 落地后做，逐项列清）

1. `main.py`：`app.include_router(commitment_router)`（2 行）与
   `app.state` 挂载签名器。
2. `config.py`：把 `ZRENT_COMMITMENT_*` 收进 `Settings`（期望签发方
   公钥、启用开关、seed 来源二选一），删本阶段的 env 直读。
3. `requirements.txt`：加 `cryptography` 一行（已在环境中实测可用）。
4. `database.py`：把替换表移入 `_init_schema`，删自建逻辑。
5. `business/contracts.py`：DTO 移入正式 contracts（本阶段 DTO 留在
   `commitment_routes.py` 内）。
6. 钱包辅助页 `commitment-helper.html`（新建，不覆盖签发辅助页）：
   `addWeb3IdCredential` + web-sdk 计算承诺 + 显示签名请求 JSON
   （操作员持 token 调签名端点后贴回 proof）→ 入库成功后，
   用钱包派生的 holder 公钥走 `sendTransaction` 提交
   `registerCredential`（复用签发辅助页已验证的参数构造，
   holder 密钥改为钱包派生值）→ 显示上报 JSON（操作员持 token
   调替换交易端点）。有效期默认沿用原回执的 validUntil
   （2026-12-17T15:59:59Z），操作员可改。**本阶段只准备页面内容与
   精确操作步骤（见汇报），不由子代理提交任何交易。**
7. 真实钱包验收（需浏览器任务/用户操作，见汇报）。
8. 接线时让原始签发与替换流程在写事务内统一执行交易哈希归属检查，
   同一归属方的完全一致重试保留幂等性。

## 6. 阻塞项（实现前必须向用户/上层确认，本设计不绕过）

- **B1（决定性阻塞）：13178:0 签发方私钥托管未解决。** 后端签名
  能力可以先行实现并用 throwaway 测试密钥验证，但**没有真实签发
  方私钥就签不出钱包能接受的 proof**，端到端钱包导入无法完成。
  需私钥保管人出示控制证明（对约定好的离线挑战签名，公钥验证通过
  即可，无需透露私钥），或提供合规的签名服务句柄。若私钥已丢失，
  需另立项做 registry 迁移/新部署（本阶段不做；`upgrade` 入口的
  存在不等于可安全轮换密钥）。
- **B2**：用户已装钱包的版本未核对（研究按 Browser Wallet 2.12.2
  源码；若版本不同，导入行为以实测为准）。
- **B3**：注册 AuxData `83 fe 0d` 含义与首笔被拒 `-16` 仍未知；
  替换交易沿用签发辅助页已验证的成功参数，不新编。

## 7. 后续加固（不在本阶段）

- Schnorr 开口证明（研究 Q7 步骤 2）：页内对 `D = C − m·g`
  证明知道 `r`：新鲜 nonce `k`，`A = k·h`，Fiat–Shamir 挑战
  `e = H(版本化 transcript: network / registry / issue / operation /
  holder key / tag / 参数 / C / D / A)`，响应 `z = k + e·r mod q`；
  服务端验 `z·h = A + e·D`。需 BLS12-381 G1 纯 Python 实现
  （点解压、子群校验、标量乘）+ 页内 web-sdk 证明端 + 独立评审。
- 签名器改为远端签名服务句柄（密钥不出签发方 custody）。
- 替换流程接入后台轮询（替代按需核对）。

## 评审问题（Claude 2026-12-03 ~04:22 裁决，已据此修订）

- R1：D1 的操作员授权 + 页内贴回 proof 是否可接受？还是必须
  做租客自助端点？——**接受，带修改**（B-1：修正安全声明 + 辅助页
  building 取自 claim 任务）。
- R2：D2 暂缓 Schnorr 开口证明是否可接受？若否，最小补救是什么？
  ——**接受，带修改**（B-1：明确声明预言机性质与程序性保证）。
- R3：`sign_commitments.py` 的消息构造与 §1 是否有任何出入？
  ——**接受**（字节精确，无阻塞项）。
- R4：替换表自建、按需核对、DTO 留在新文件这三处最小改动取舍
  是否有隐藏风险（并发、重放、状态机漏洞）？——**接受，带修改**
  （B-2 部分唯一索引 + 事务内插入；B-3 过期/取代规则；重放其余部分已处理）。
- R5：有无遗漏的隐私泄露面（随机数/属性/私钥进日志或 DB）？
  ——**接受**（隐私控制恰当；另加日志核查测试项）。
