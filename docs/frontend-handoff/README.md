# ZRent 前端联调包

水煮蛋，**先做 C03 收入预检卡**。一张能独立打开的卡就够了。先验「点确认 → 等待钱包 → 同一张卡显示结果 → 刷新后还在」。C03 跑通后，再接 B02 入住凭证卡。

## 我们俩直接对接

你已经把钱包账号建好了。你先用包里的样例把 C03 卡接起来，我来准备一张**模拟月收入 22,500 美元的测试收入凭证**。等发证请求准备好，你在自己的 Concordium Testnet 钱包里点添加。我会把这张凭证的登记号发给你，我们用匹配的后端配置跑一遍真钱包，看同一张 C03 卡能不能显示结果、刷新后还在。

[下载 ZIP](https://github.com/Adrian-KK/zrent-agent/raw/refs/heads/codex/frontend-zrent-handoff/docs/frontend-handoff/ZRent-Frontend-Handoff.zip) · [对应的后端提交 `60cd9a4`](https://github.com/Adrian-KK/zrent-agent/commit/60cd9a42bd32b71e2028c325e58a58076deb1377)

- [启动后端和创建测试申请](C03.md)
- [接 B02 入住凭证卡](B02.md)
- [验收标准和做完发我的东西](ACCEPTANCE.md)
- [用于页面开发的 JSON 样例](mock-responses.json)
- [创建 C03 草稿的 PowerShell 脚本](New-C03Request.ps1)

可以直接检出这个分支，也可以下载 ZIP 后解压。两种方式都包含同一版 `backend/`、共享房源 `demo/rooms.json`、接口样例、后端测试和钱包调用参考。解压后从 `START.md` 打开说明。

正式前端继续用你自己的代码和页面结构。
