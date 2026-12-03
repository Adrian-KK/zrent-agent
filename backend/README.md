# 业务后端

**负责组**　Agent 组维护共用服务。ZK 组维护证明相关模块，Concordium 岗位维护登记和签发模块。

## 文件放置

- [接口](app/api/README.md)放 FastAPI 路由、OpenAPI 样例和状态约定。
- [业务](app/business/README.md)放授权、申请、物业流程和写入事务。数据库迁移随 `app/db/` 中的实现提交。
- [ZK](app/zk/README.md)放证明条件与验证器接入。[登记](app/trust/README.md)和[签发](app/issuer/README.md)放对应的 Concordium 适配器。
- 本模块单测放 `tests/`，全链路测试放[仓库根目录的 tests](../tests/README.md)。

## 第一阶段

交一个可启动的 FastAPI 和 SQLite 骨架，开放查房、申请、确认和查进度。用同一申请贯穿授权、核验和回执。用 `operationId` 验证建单重试只保存一笔。给前端、ZK 搭配成功及未取得证明的示例响应。

北京时间 **11 月 29 日 21:00 目标交付，11 月 30 日 12:00 截止**。[阶段总表与合并方式](../README.md#第一阶段开发入口)

## 本地 Agent 对话联调

1. 在独立的本机 OpenCode 服务中启用 `ZRENT_MODE=1`。为服务配置 `OPENCODE_PASSWORD` 和由运维注入的 `OPENCODE_CONFIG_CONTENT`，其中指定模型和供应方。在 `agent/vendor/opencode/packages/cli` 内运行 `bun src/index.ts serve --hostname 127.0.0.1 --port 4096`。[OpenCode 装配步骤](../agent/vendor/README.md)
2. 在本目录的 `.env` 设置 `ZRENT_OPENCODE_URL=http://127.0.0.1:4096` 和与 OpenCode 服务相同的 `ZRENT_OPENCODE_PASSWORD`。两端的 `ZRENT_SERVICE_TOKEN` 保持一致。用 `python -m uvicorn app.main:app --host 127.0.0.1 --port 8000` 启动单进程开发后端。
3. 用本地演示租客请求 `POST /api/conversations`，请求体为 `{}`。取返回的 `conversationId`，向其 `/runs` 发送 `{"clientMessageId":"b02-1","text":"帮我给 B02 发起收入预检","stream":false}`。有效草稿返回 `status: "waiting"` 和 `result.cards`。收到卡片后到租客确认入口完成授权与出证，再发新一轮消息查询原申请。

JSON 和 SSE 共用一次执行。SSE 先返回开始事件，等待期间发送心跳，在原生 OpenCode 停轮后输出文本和卡片，再发送终态。刷新按 `statusUrl` 重读结果。后端重启时，可用原 `clientMessageId` 和相同正文重新连接执行，OpenCode 复用同一个消息 ID。本地演示使用开发身份头与 Badge 模式，正式租客登录和测试网身份接入待联调。

## B02 模拟入住联调

在 `backend/` 用同一份本地 SQLite 数据库执行 `python -m app.db.seed_demo_residency`，然后启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`。在本地 `.env` 里配置单独的 `ZRENT_PROPERTY_SERVICE_TOKEN`，供物业测试调用使用。

1. 带 `X-ZRent-User-Id: renter-demo-b02` 请求 `GET /api/me/residency`，初始返回 `not_confirmed / not_started`。
2. 带 `X-ZRent-Property-Token` 和本次操作的 `Idempotency-Key` 请求 `POST /api/property/occupancies/occ-demo-b02/confirm`，请求体为 `{"expectedVersion":1}`。同一次操作重试复用原键。
3. 租客再次查询，返回 `confirmed / pending_issuance`。后端同一笔事务保存入住确认与签发任务，供后续 Concordium 签发对接。
