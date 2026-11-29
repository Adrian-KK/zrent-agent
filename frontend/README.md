# GUI、CLI 与钱包交互

**负责岗位**　前端与钱包交互。

**文件放置**　React 页面放 `src/pages/`，确认和状态组件放 `src/components/`，浏览器 API 适配放 `src/api/`，钱包放 `src/wallet/`。TypeScript CLI 放 `cli/`，两端共用的类型、请求客户端核心和状态映射放 `shared/`。现阶段以[共享房源](../demo/rooms.json)和[接口说明](../backend/app/api/README.md)联调。

## 双端职责

| 入口 | 首版体验 |
| --- | --- |
| GUI | React 网页。用户看房、聊天、确认用途、唤起钱包和查看结果。物业和入场各有独立页面 |
| CLI | ZRent 独立终端入口。登录、查房、聊天、查本人申请，遇到确认时打开 GUI。用户返回终端可查原申请 |

拟定命令为 `zrent login`、`zrent chat`、`zrent rooms`、`zrent request status <requestId>` 和 `zrent request open <requestId>`。联调脚本使用 `--json`。交互聊天可用 `--stream`。命令与同账号续接流程待实现，认证和输出规则见 [GUI/CLI 契约](../docs/plans/phase03-tool-api-contracts.md#45-guicli-接入契约)。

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
if (-not (Test-Path -LiteralPath .env)) { Set-Content -LiteralPath .env -Value 'ZRENT_INCOME_REGISTRY_INDEX=13139' -Encoding ascii }
& $venvPython -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

   已有 `backend/.env` 时，确认其中 `ZRENT_INCOME_REGISTRY_INDEX=13139`。`backend/.env.example` 里是旧值 `13117`，不要直接复制。
2. 在另一个 PowerShell 窗口启动前端：

```powershell
cd frontend
npm install
npm run dev
```

页面跑在 `http://127.0.0.1:5173`，接口地址默认 `http://127.0.0.1:8000`，可用环境变量 `VITE_ZRENT_API` 改。所有请求都带本地测试身份 `X-ZRent-User-Id: c03-ui-test`。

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

- 真钱包出证（33,600 美元以上凭证通过）尚未联调，原因是测试凭证未到位；上表中「未取得合格证明」用联调按钮样例联调。
- 「选择其他房源」按钮暂为禁用，房源列表页未做。
- 钱包「用户取消」按错误消息关键词判断，真钱包的实际措辞待核对。
