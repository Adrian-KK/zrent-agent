# GUI、CLI 与钱包交互

> 第二阶段（演示流程：预检 → 付款 → 入住 → 停车/评论/订场）见 [stage-two 分工](../docs/plans/phase04-stage-two-demo-handoff.md) 与 [联调指南](../docs/plans/stage-two-integration-guide.md)。本文件的前端页面说明仍以第一阶段（/b02、/c03、/verify）为主，第二阶段页面（付款、停车、评论、设施）按联调指南接入。

**负责岗位**　前端与钱包交互。

**文件放置**　React 页面放 `src/pages/`，确认和状态组件放 `src/components/`，浏览器 API 适配放 `src/api/`，钱包放 `src/wallet/`。Node.js CLI 放 `cli/`，两端共用的类型、请求客户端核心和状态映射放 `shared/`。现阶段以[共享房源](../demo/rooms.json)和[接口说明](../backend/app/api/README.md)联调。

## 浏览器租务工作台

启动 [本地 Agent 对话服务](../backend/README.md#本地-agent-对话联调)，再运行前端的 `npm ci` 和 `npm run dev`，打开 `http://127.0.0.1:5173/`。工作台、预检卡和二阶段页面使用同一个本地租客，默认 `renter-demo-b02`。如需调整，设置 `VITE_ZRENT_B02_USER`。直接从 CLI 打开的确认链接使用 `VITE_ZRENT_DEV_USER`，默认 `demo-renter`。

开发环境下，原 CLI 确认页仍提供联调操作。停车和评价页面可通过 `?dev=1` 显示原有联调控件。

顶部「对话」可打开自己的历史会话、恢复 Agent 回复和申请卡，然后继续发送。原始输入保留在当前页面内存。「办理情况」集中查看申请历史、付款和入住状态，也可打开停车与评价详情。付款和凭证签发的环境配置见 [二阶段联调指南](../docs/plans/stage-two-integration-guide.md)。

## 双端职责

| 入口 | 首版体验 |
| --- | --- |
| GUI | React 网页。用户看房、聊天、确认用途、唤起钱包和查看结果。物业和入场各有独立页面 |
| CLI | ZRent 独立终端入口。登录、查房、聊天、查本人申请，遇到确认时打开 GUI。用户返回终端可查原申请 |

本地版已支持 `zrent` 交互聊天、`/status` 查看申请、按会话 ID 续接和 Ctrl+C 停止本轮。终端显示独立的办理状态与证明状态，并在需要确认或提交证明时显示浏览器入口。终端只连接 ZRent 产品 API，OpenCode 作为服务端内部运行时。正式登录、结构化输出和浏览器钱包交接沿用 [GUI/CLI 契约](https://github.com/Adrian-KK/zrent-agent/blob/1e0c7035b90ad7f641ddf027cc44d9ec468c18ed/docs/plans/phase03-tool-api-contracts.md#45-guicli-接入契约)。

## 本地终端入口

用 Node.js 22 或更新版本，在仓库根目录执行以下命令，将 `zrent` 注册到当前用户的 npm 命令目录。

```powershell
Push-Location .\frontend\cli
npm link --offline
Pop-Location
zrent --help
```

按[本地对话服务启动步骤](../backend/README.md#本地-agent-对话联调)启动服务后，在任意目录输入 `zrent`。默认连接 `http://127.0.0.1:8000`，可用 `ZRENT_API_URL` 或 `--api-url` 指向另一个本机端口。默认联调账号为 `demo-renter`，可用 `--dev-user` 选择其他本地账号。

交互启动时，欢迎页会显示本地接口的连通结果、服务地址和当前账号。终端进入「提问」区后，可以输入租住问题或斜杠命令。

输入「帮我给 B02 发起收入预检」后，终端显示确认路径和申请编号。设置 `ZRENT_GUI_URL` 可显示网页完整链接。浏览器确认或提交证明后，回终端输入 `/status` 查进度。

| 交互命令 | 用途 |
| --- | --- |
| `/help` | 查看命令与快捷键 |
| `/status [申请 ID]` | 查看最近一笔或指定申请 |
| `/session` | 查看当前会话 ID |
| `/new` | 开始新对话，下次发送消息时创建会话 |
| `/exit` 或 `/quit` | 退出 |

输入 `/` 后连按两次 Tab 查看命令候选，输入命令前缀后按一次 Tab 补全。方向键 ↑ / ↓ 浏览本次启动的输入历史。Ctrl+C 停止当前对话轮次，空闲时退出。可用 `zrent -r <会话 ID>`、`zrent --resume <会话 ID>` 或原有的 `zrent --conversation <会话 ID>` 续接对话。设置 `NO_COLOR` 可关闭配色。

## 网页与 CLI 联调

按[本地 Agent 对话联调](../backend/README.md#本地-agent-对话联调)启动共用后端。在 `frontend/` 中启动确认网页。

```powershell
npm ci
npm run dev
```

另开 PowerShell，让 CLI 显示完整的确认链接。

```powershell
$env:ZRENT_GUI_URL = 'http://127.0.0.1:5173'
zrent
```

从 CLI 发起收入预检后打开返回的 `/verify/<requestId>`，在浏览器确认和出证，再用 CLI 的 `/status` 查回同一笔申请。网页和 CLI 默认都用 `demo-renter`，后端默认地址均为 `http://127.0.0.1:8000`。若另用账号或端口，在启动网页前设置 `VITE_ZRENT_DEV_USER` 和 `VITE_ZRENT_API`，并用同样的值启动 CLI（`--dev-user` 和 `--api-url`）。

复测交接记录里的真实 Testnet B02 正例时，在启动后端前设置 `ZRENT_INCOME_REGISTRY_INDEX=13139` 并使用该登记合约的测试收入凭证；使用其他凭证时按实际登记号配置。[B02 真实 Testnet 验收记录](../docs/evidence/2026-11-30-stage1-b02-integrated.md)

## 第一阶段

1. 做房源列表、详情、聊天入口、确认用途和结果页。用同一套流程覆盖 B02 和 C03。
2. 接浏览器测试钱包，展示等待、通过、未取得证明、用户取消和技术错误。收入试算保留在浏览器。
3. 联调时用同一 `requestId` 查询正式结果。交本地启动方法和一段可复现的页面操作步骤。
4. GUI 钱包链路接通后，用 CLI 发起或找回同一申请，在 GUI 确认并出证，再回 CLI 查看结果。记录同账号与不同账号各一次，并核对终端 JSON 输出。

北京时间 **11 月 29 日 21:00 目标交付，11 月 30 日 12:00 截止**。[阶段总表](../README.md#第一阶段开发入口)

## C03 确认卡本地联调

独立页面 `/c03?requestId=...`：加载原申请，点确认、唤起 Concordium 钱包，在同一张卡上显示等待、通过、未取得合格证明、用户取消、过期和技术错误。刷新后用同一个申请编号仍能查回。技术栈为 React + TypeScript + Vite + CSS Modules。

### 启动

1. 启动后端（`127.0.0.1:8000`）。在仓库根目录的 PowerShell 里运行：

```powershell
cd backend
$venvPath = Join-Path $env:LOCALAPPDATA 'ZRent/c03-venv'
python -m venv $venvPath
$venvPython = Join-Path $venvPath 'Scripts/python.exe'
& $venvPython -m pip install -r requirements.txt
$env:ZRENT_INCOME_REGISTRY_INDEX = '13139'
& $venvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

   上面的 `13139` 对应交接联调中的测试凭证。如果你的凭证由其他登记合约签发，请填实际登记号。
2. 在另一个 PowerShell 窗口启动前端：

```powershell
cd frontend
npm ci
$env:VITE_ZRENT_DEV_USER = 'c03-ui-test'
npm run dev
```

这样启动时，确认页会用下面创建 C03 草稿的同一个本地账号 `c03-ui-test`。

### 页面入口

先创建一笔 C03 草稿（每次执行得到一笔新的）：

```powershell
$api = 'http://127.0.0.1:8000'
$headers = @{ 'X-ZRent-User-Id' = 'c03-ui-test'; 'Idempotency-Key' = 'c03-draft-' + [guid]::NewGuid().ToString('N') }
$body = @{ action = 'income_precheck'; target = @{ roomId = 'C03' } } | ConvertTo-Json -Depth 3 -Compress
(Invoke-RestMethod -Uri "$api/api/requests" -Method Post -Headers $headers -ContentType 'application/json' -Body $body).requestId
```

再打开 `http://127.0.0.1:5173/c03?requestId=<上面返回的编号>`。

### 页面操作步骤

| 用例 | 操作 | 预期 |
| --- | --- | --- |
| 确认并打开钱包 | 点「确认并打开钱包」 | `POST /consent` 返回 200，卡片显示「等待钱包」，随后唤起钱包。未装钱包会提示「没有检测到 Concordium 浏览器钱包」 |
| 未取得合格证明 | 在「等待钱包」展开「联调操作」，点「记录未取得合格证明」（仅 `npm run dev` 显示）。真钱包场景：用 22,500 美元凭证，看到钱包提示条件不满足后关闭弹窗，再点该按钮 | `POST /presentation` 返回 200、`proofStatus=proof_not_obtained`，原卡显示「未取得合格证明」，下一步「选择其他房源」。刷新后结果仍在 |
| 钱包请求过期 | 后端 `.env` 临时设 `ZRENT_CHALLENGE_TTL_SECONDS=20` 并重启，创建草稿、点确认，等待到期 | 原卡自动显示「本次证明请求已过期，请重新发起申请」，`proofStatus=expired`、`nextAction=start_new_request`。刷新后仍是这张卡。点「重新发起申请」得到新的申请编号。测完把 TTL 恢复 `600` 并重启 |
| 用户取消 | 钱包拒绝，或点「记录用户取消」 | 上报 `user_cancelled`，卡片提示可重新打开钱包 |

### 当前状态

- 真钱包（Testnet，登记号 13181，22,500 美元凭证）已联调：C03 未取得合格证明、B02 通过，刷新后结果都在。过程和截图见 [真钱包联调记录](../docs/evidence/2026-11-30-stage1-c03-real-wallet.md)。
- 真钱包里点 Reject 会被当作「取消」，卡停在「等待钱包」。落到「未取得合格证明」要用联调按钮，因为钱包的「条件不满足」提示页面拿不到。
- 「选择其他房源」按钮暂为禁用，房源列表页未做。

## B02 入住凭证卡本地联调

入口 `http://127.0.0.1:5173/b02`，不需要申请编号。页面每 3 秒查一次 `GET /api/me/residency`，读到 `issued` 就停止；查询失败时保留原卡并提示，继续重试。租客身份默认 `renter-demo-b02`，可用环境变量 `VITE_ZRENT_B02_USER` 改。

| `credentialStatus` | 卡片显示 |
| --- | --- |
| `not_started` | 等待物业确认入住 |
| `pending_issuance` | 入住已确认，居住凭证待签发 |
| `issued` | 居住凭证已签发 |

### 只看页面（样例）

仅 `npm run dev` 可用：`/b02?mock=before`、`?mock=pending`、`?mock=issued`，页面上的按钮可切换三种状态，不请求后端。

### 对着后端看自动更新

当前工作区的共用后端提供 `/api/me/residency`。在 `backend/` 下，用同一个 `ZRENT_DB_PATH` 先创建测试入住记录。启动后端时设本地 `ZRENT_PROPERTY_SERVICE_TOKEN`，执行确认时使用同一个令牌。

```powershell
python -m app.db.seed_demo_residency
$h = @{ 'X-ZRent-Property-Token' = '<本地令牌>'; 'Idempotency-Key' = 'b02-confirm-' + [guid]::NewGuid().ToString('N') }
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/property/occupancies/occ-demo-b02/confirm -Headers $h -ContentType 'application/json' -Body '{"expectedVersion":1}'
```

确认后打开着的 `/b02` 会在几秒内自动从「等待」变成「待签发」，不用刷新。

### 当前状态

- 已用本地后端验证：物业确认后自动变成「待签发」；把本地测试库的签发状态手改成 `issued` 后，不刷新自动变成「已签发」，刷新后结果仍在。
- **真签发已联调通过**（对接方用 `d39b11b` 后端测的，签发编号 `issue_99b4ceb259494db1`）：原卡先显示「待签发」，钱包确认后不刷新自动变成「已签发」，手动刷新后结果仍在。这次真签发的过程我这边没有截图，结果以对接方的实测为准。

## Stage Two 页面入口（付款、普通停车、匿名住户评价）

所有页面通过顶部导航串接，默认使用 `renter-demo-b02`（可通过 `VITE_ZRENT_B02_USER` 或 `VITE_ZRENT_DEV_USER` 覆盖）：

| 路由 | 对应流程 | 说明 |
| --- | --- | --- |
| `/payment` | 首月测试租金付款（6.9 CCD） | 支持 `?paymentId=...` 与 `?requestId=...&roomId=B02`；唤起钱包 `TransferWithMemo`（CBOR memo `0x78 \|\| 0x46 \|\| memo`），轮询至 `confirmed`，支持用户取消与手动补交哈希恢复 |
| `/parking` | 普通停车资格核验（A–E 区，默认 B 区） | 支持 `?requestId=...` 刷新恢复；走 `/api/requests`（`parking_general`）+ Consent + 钱包 `AttributeInSet` 居住证明 |
| `/reviews` | 匿名住户评价（草稿、18 栋证明、公开列表） | 支持 `?requestId=...&draftId=...` 刷新恢复；支持改稿递增 `draftVersion`、Consent 锁定版本、18 栋 `AttributeInSet` 居住证明与匿名公开列表 |

钱包适配器单元测试：`node --test frontend/tests/stage2_wallet.test.ts`（验证 CBOR memo 编码、`TransferWithMemo` 载荷与 `AttributeInRange` / `AttributeInSet` 构造；真钱包测试网转账与居住证明仍需在装有 Concordium 浏览器钱包的环境实测）。
