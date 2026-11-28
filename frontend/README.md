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
