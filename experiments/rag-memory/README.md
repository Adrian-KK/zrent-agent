# ZRent 本地 RAG 与长期偏好原型

**状态：本地可运行，待评审。** 实验可独立于钱包原型运行，随 PR #8 一并评审。本文可作为后续 Phase 04 的起点。OpenCode、生产 API 和 GUI/CLI 的认证接入待实施。

参考文档建议将公共知识与个人记忆分开，采用分块、关键词和向量召回、融合、重排序、引用以及标注集评估。这个原型用 SQLite 和本地 BGE 实现小规模验证，文档及检索查询留在本机。

## 工作方式

| 数据 | 实验中的行为 |
| --- | --- |
| 公共知识 | 从受控的 `knowledge.json` 导入人工整理的段落。保存文档版本、链接和稳定 chunk ID。按句子与段落分块，过长段落加入有限重叠 |
| 关键词检索 | SQLite FTS5 + BM25，中文二元词和英文短语/标识，辅以少量领域别名。长查询只有偶然词项重合时不提供证据 |
| 语义检索 | 以 BGE 小型中文模型在 CPU 本地计算向量。采用余弦相似度、RRF 排名融合及基于词覆盖的轻量重排序。当前密集路线阈值 0.53 仅来自小型样例调试 |
| 回答与引用 | CLI 返回来源片段、引用编号、链接和版本。没有可靠候选时返回 `insufficient_evidence`。Phase 03 尚未生效的规则带草稿版本及“规划中”提示 |
| 短期记忆 | 按账号与会话保存最近四轮的检索状态、证据引用和有界主题摘要，闲置 24 小时失效。用上轮有效主题处理受支持的简短追问 |
| 长期偏好 | 显式保存五种找房偏好，按账号与字段覆盖。支持查看、删除、选填期限和清理过期记录。跨会话重新读取当前生效值 |
| 业务状态 | ZRent 现有设计继续由业务后端管理申请、授权、居住与预约。知识命中和个人偏好只供理解意图与解释规则，资格和写入仍由业务服务判断 |

引用段落是 OpenCode 可消费的证据，来源内容应作为数据传给模型。当前 CLI 用原文摘要片段回答，可以在不配置生成模型的情况下验证链路。后续接入 OpenCode 时统一为只读证据 Tool，输出结构包含 `status/sources/preferences`。生成层应核对引用确实来自本轮返回的证据，用户询问本人实时状态时直接用业务 Tool。

## 长短期记忆设计

参考文档的长短期分层、上下文预算、稳定键覆盖与遗忘机制。实验沿用 SQLite。短期记录采用受限结构，长期记录采用按字段查询的个人档案。公共知识继续走 BGE 向量与关键词检索。

- **短期**由 `chat` 入口使用。每轮将结果状态和首条证据的 ID、版本写入本地会话。旧主题进入滚动摘要，保留最近 4 轮和最多 6 个旧主题，整个快照最多 1,500 个字符。摘要供检查历史，追问只引用上轮仍有效的来源。原始聊天文本只参与本轮检索，会话库只保存上述最小引用。
- **并发与恢复**使用会话版本检查。推理或检索在短写事务之前完成。若另一轮先更新或用户先清理，旧轮结果不能覆盖新版本。每个有效轮续期 24 小时，过期读取为空。写入时清理同账号已到期会话，也可主动清空。
- **长期**沿用 `memory set/list/forget`。每个账号最多保存五种受控偏好。相同内容重复保存不增加版本，改值按字段更新并增加版本。默认保留至主动删除，也可设置 `--ttl-days`。到期后查询立即隐藏，`memory prune` 可移除本人已过期记录。
- **装配**从当前账号读偏好，`chat` 只在找房或询问本人偏好的场景加载。直接读偏好走结构化查询，无需请求公共知识库。GUI/CLI 未来使用已认证账号绑定；实验 `--user` 仅供模拟。

正式接入预计复用 OpenCode 的消息历史与裁剪能力，将这里的短期主题状态当补充，避免维护第二份聊天历史。若引入生成模型，词元预算由实际模型计数，保留完整的工具调用与结果，并在最终上下文验证来源、预算与用户归属。当前字符上限适用于本地结构化摘要。

## 本地运行

在本目录运行。仅关键词路径使用 Python 标准库及 SQLite FTS5：

```powershell
python -B rag.py index
python -B rag.py ask "健身房每小时可以预约几个人"
python -B rag.py memory set --user demo-alice zone B
python -B rag.py memory set --user demo-alice floor_preference high
python -B rag.py ask "普通停车资格怎么核验" --user demo-alice
python -B rag.py memory list --user demo-bob
python -B rag.py memory forget --user demo-alice --key floor_preference
```

本地混合检索从 `.local/bge/` 加载模型，可从 `.local/deps/` 加载依赖。推荐用独立数据库运行混合检索，避免切换模式时重建另一份索引：

```powershell
python -B rag.py --db .local/hybrid.sqlite3 --model-dir .local/bge index
python -B rag.py --db .local/hybrid.sqlite3 --model-dir .local/bge ask "想把订场换个钟点，换不成还能按原计划去吗"
python -B evaluate.py --model-dir .local/bge
python -B -m unittest -v test_rag
```

### 验证会话续接与跨会话偏好

以下命令使用已建好的混合索引。从另一个 PowerShell 运行第二条 `chat` 命令也能续接：

```powershell
$ragArgs = @('-B', 'rag.py', '--db', '.local/hybrid.sqlite3')
python @ragArgs chat --user demo-alice --session Booking '改约冲突时会保留原预约吗'
python @ragArgs chat --user demo-alice --session Booking '那如果失败呢'
python @ragArgs chat --user demo-bob --session Booking '那如果失败呢'
python @ragArgs memory set --user demo-alice --ttl-days=30 floor_preference high
python @ragArgs chat --user demo-alice --session HouseSearch '你记得我的楼层偏好吗'
```

Alice 的追问应返回 `continued_from: reschedule.1`。Bob 使用相同会话名也会收到 `clarification_needed`。Alice 在新会话 `HouseSearch` 可读到 `high`。给 `chat` 增加前置参数 `--model-dir .local/bge` 可同时启用语义检索。可用 `session show` 查看快照，`session clear` 清理指定会话，两者都需要 `--user` 和 `--session`。

在其他机器准备模型时，使用 Python 3.11+、NumPy、ONNX Runtime 和 tokenizers。将 Hugging Face 对应提交的 `tokenizer.json`、`onnx/model_quantized.onnx`（保存为 `model_quantized.onnx`）放到模型目录，并把提交号写入 `revision.txt`。索引记录向量 profile，查询发现模型版本不符时要求重新入库。[固定 ONNX 模型文件](https://huggingface.co/Xenova/bge-small-zh-v1.5/tree/75c43b069aac4d136ba6bc1122f995fedcfd2781) · [BGE 原始模型说明](https://huggingface.co/BAAI/bge-small-zh-v1.5)

`--user` 是实验的模拟账号选择器，适合用合成数据核对隔离行为。正式服务须由认证会话注入 owner，用户和模型都不能自行指定。保存偏好须经明确用户动作，并提供查看、修改和删除入口。个人偏好只在相关找房或明确询问偏好时加载。应用层删除后读取不到该偏好，正式部署的备份保留周期需另行定义。

## 本地验证与接入顺序

原型验证了 10 个公共知识片段。13 个标注问题中，关键词命中 12 个首位，混合检索命中 13 个首位。3 个范围外问题在两种模式下均返回无证据。样例用于功能验证和阈值调试，正式验收需补独立问题集和扩大语料。单元测试覆盖引用、空答案、短期续接及切断、跨账号隔离、原有偏好数据库迁移、覆盖、到期和删除。

1. 核对公共来源所有者、生效版本与撤销机制，再决定是否把 Phase 03 草稿语料开放给用户。密集扫描适合当前小语料，扩容时按召回、延迟和维护成本评估向量数据库。
2. 将原型的检索函数放入 FastAPI 内部服务，定义受认证的检索、保存、查询和删除契约。Agent 的证据 Tool 可读取公共知识及已选中的当前用户偏好，写入由 GUI/CLI 的明确用户操作触发。
3. 将两类证据独立注入 OpenCode 上下文。以两租客、两会话、刷新和跨端场景核验归属。配置、模型版本、检索权重和评估样例随实现进入同一 PR。

源码试验基于 [PR #8 的 Phase 03 框架](https://github.com/Adrian-KK/zrent-agent/blob/74653a9d81573c8d3c78d9cbfae896f3e0204fb6/docs/plans/phase03-zrent-agent-framework-draft.md)。本目录的 `.local/` 仅用于模型、依赖和试验数据库。
