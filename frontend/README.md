# GUI、CLI 与钱包交互

**负责岗位**　前端与钱包交互。

**文件放置**　React 页面放 `src/pages/`，确认和状态组件放 `src/components/`，浏览器 API 适配放 `src/api/`，钱包放 `src/wallet/`。Node.js CLI 放 `cli/`，两端共用的类型、请求客户端核心和状态映射放 `shared/`。现阶段以[共享房源](../demo/rooms.json)和[接口说明](../backend/app/api/README.md)联调。

## 双端职责

| 入口 | 首版体验 |
| --- | --- |
| GUI | React 网页。用户看房、聊天、确认用途、唤起钱包和查看结果。物业和入场各有独立页面 |
| CLI | ZRent 独立终端入口。登录、查房、聊天、查本人申请，遇到确认时打开 GUI。用户返回终端可查原申请 |

本地版已支持 `zrent` 交互聊天、`/status` 查看申请、按会话 ID 续接和 Ctrl+C 停止本轮。终端只连接 ZRent 产品 API，OpenCode 作为服务端内部运行时。正式登录、结构化输出和浏览器钱包交接沿用 [GUI/CLI 契约](../docs/plans/phase03-tool-api-contracts.md#45-guicli-接入契约)。

## 本地终端入口

用 Node.js 22 或更新版本，在仓库根目录执行以下命令，将 `zrent` 注册到当前用户的 npm 命令目录。

```powershell
Push-Location .\frontend\cli
npm link --offline
Pop-Location
zrent --help
```

按[本地对话服务启动步骤](../backend/README.md#本地-agent-对话联调)启动服务后，在任意目录输入 `zrent`。默认连接 `http://127.0.0.1:8000`，可用 `ZRENT_API_URL` 或 `--api-url` 指向另一个本机端口。默认联调账号为 `demo-renter`，可用 `--dev-user` 选择其他本地账号。

输入「帮我给 B02 发起收入预检」后，终端显示确认路径和申请编号。设置 `ZRENT_GUI_URL` 可显示网页完整链接。回到终端输入 `/status` 查当前申请，或用 `zrent --conversation <会话 ID>` 续接此前对话。

## 第一阶段

1. 做房源列表、详情、聊天入口、确认用途和结果页。用同一套流程覆盖 B02 和 C03。
2. 接浏览器测试钱包，展示等待、通过、未取得证明、用户取消和技术错误。收入试算保留在浏览器。
3. 联调时用同一 `requestId` 查询正式结果。交本地启动方法和一段可复现的页面操作步骤。
4. GUI 钱包链路接通后，用 CLI 发起或找回同一申请，在 GUI 确认并出证，再回 CLI 查看结果。记录同账号与不同账号各一次，并核对终端 JSON 输出。

北京时间 **11 月 29 日 21:00 目标交付，11 月 30 日 12:00 截止**。[阶段总表](../README.md#第一阶段开发入口)
