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

## B02 模拟入住联调

在 `backend/` 用同一份本地 SQLite 数据库执行 `python -m app.db.seed_demo_residency`，然后启动 `uvicorn app.main:app --host 127.0.0.1 --port 8000`。在本地 `.env` 里配置单独的 `ZRENT_PROPERTY_SERVICE_TOKEN`，供物业测试调用使用。

1. 带 `X-ZRent-User-Id: renter-demo-b02` 请求 `GET /api/me/residency`，初始返回 `not_confirmed / not_started`。
2. 带 `X-ZRent-Property-Token` 和本次操作的 `Idempotency-Key` 请求 `POST /api/property/occupancies/occ-demo-b02/confirm`，请求体为 `{"expectedVersion":1}`。同一次操作重试复用原键。
3. 租客再次查询，返回 `confirmed / pending_issuance`。后端同一笔事务保存入住确认与签发任务，供后续 Concordium 签发对接。
