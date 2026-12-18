# F12 — GraphMem 分层关系召回

**日期**：2026-12-18
**影响域**：api / storage / jiuwen_memory_adapter.idxmem
**状态**：已实现，默认关闭

## 1. 使用场景

一条记忆提到 Alice 的航班，另一条提到 Alice 在柏林的照片。问题只命中航班时，
可先从命中单元读取实体 Alice，再查找带有同一实体的摘要，沿父子引用取回照片描述。
关联证据仍由现有融合、排序和披露流程决定是否返回。

## 2. 接入与配置

在 KV 数据面的现有配置中加入布尔开关。下例同时启用两个图召回器。

```yaml
globals:
  graph_enabled: true
  graphmem_enabled: true
```

也可在 `store_manager.<name>.params.domain_stores.<domain>` 内覆盖开关。
使用多套数据面时，按域启用。沿用该域的关键词和向量端口选择，以及真源 KV。
关闭 `graph_enabled` 可以只使用 GraphMem 的关系召回。未启用完整模式时关闭 `graphmem_enabled`
即撤销扩展，无数据迁移。显式指定 channels 时须包含 GRAPH 才会调度。

## 3. 索引与查询决策

复用已提交单元上的实体、场景标签、事件时间和层次引用。索引由原生写入和
演进流程维护。轻量模式只在查询时投影关系，无独立持久化边或摘要生成任务。

1. 使用已有查询向量取最多 6 个种子，向量缺席或真源复核后无可见种子时使用关键词。
2. 从真源读取种子，先检查生命周期、时间窗、层次与过滤条件。取至多 4 个实体或标签，
   两侧实体和场景均去掉首尾空白、空串和场景来源标记。问题中出现的优先。每个词查最多 8 个候选，另取每个种子的前 8 个子引用。
3. 用真源校验共同实体、场景与父子关系。实体、场景分别计 0.55、0.30，
   时间差按天衰减，最多加 0.10。直接父子得 1。仅时间邻近不会产生关系。
   前 6 个关联父节点各向下再取至多 8 个子引用，子节点继承父分的 95%。
   父子关系要求同一结构维度、状态有效、双向 ID 与归属均一致。
4. 种子回读最多两次，每次最多 6 个 ID。关联和子节点回读上限依次为 80、48 个 ID，不代表后端物理读取次数。
   沿用 get_for_recall 的归属校验和同 ID 歧义排除。按最高分去重，排除已有种子，
   返回至多 top_k 个 GRAPH 候选。轨迹中通过 GraphMemRecaller 区分来源。

## 4. 方案取舍

重复调用 add 并强制 infer=False 会改变写入语义、可见单元数量和删除责任。
单独落库的关系表还需要协调更新失败和版本发布。本方案复用存量索引，增量修改
跟随原生索引可见性，查询会再核对真源。代价是额外检索与回读，关键词或向量
种子查询可能与并行的原生通道重复。

## 5. 验证与限制

运行 `pytest -m unit --durations=20 tests/unit/storage/test_graphmem_recaller.py tests/unit/api/test_graphmem_assembly.py`。
覆盖四种开关组合、两种 infer 路径、向量与关键词入口、跨会话同 ID、失效和删除。

跨会话依赖调用方授权范围及后端对非限定 session 的支持。严格按 session 分区的
内存全文后端不会主动跨分区查词。实体和标签需能由全文命中，层次下钻依赖既有树。
查询的层次约束仍适用于子节点。文档模式拒绝启用，显式分片查询只走原生通道，不使用未分片的扩展索引。原生通道仍校验分片能力。
候选命中不保证通过最终排序。当前验证只覆盖功能行为，尚未评测端到端准确率和开销。

## 6. 复用 Jiuwen KV 的完整 IdxMem 模式

需要递归摘要、跨会话边和原文证据时，安装可选依赖。默认装配不导入 IdxMem。

```bash
python -m pip install --no-index --only-binary=:all: --no-deps --require-hashes \
  --find-links /path/to/approved-wheels -r jiuwen_memory_adapter/idxmem/requirements.txt
python -m pip check
```

安装只接受已审核的本地 idxmem 0.1.0 wheel，哈希见 requirements.txt。
宿主预先提供已锁定的 NumPy（至少 1.26，运行时唯一必需依赖）和计数器。
不启用 tokenizer 或 neo4j 可选依赖。缺少制品或哈希不符时安装终止。

制品负责人可在隔离的 Linux 构建环境复现该 wheel。使用经审核的 IdxMem 源码快照
`99ddc7939167d11cf86e7682b1f590c09d7ec510` 中的 src/idxmem、LICENSE、README.md、
pyproject.toml，保留 Git 文件模式，构建工具为 setuptools 78.1.1 和 wheel 0.45.1。
在干净快照根目录执行以下命令，确认 SHA-256 与锁文件一致后再分发给宿主。

```bash
SOURCE_DATE_EPOCH=1704067200 python -m pip wheel --no-index --no-deps --no-build-isolation -w dist .
sha256sum dist/idxmem-0.1.0-py3-none-any.whl
```

宿主在 Python 装配阶段注入模型、计数器和已配置的 KV。下例使用已认证的本人
security、具备原子批写能力的 kv 和独立的模型提供方。每个 API 使用一个 runtime。

```python
from idxmem import SearchConfig
from jiuwen_memory.api import Context, Scope, assemble
from jiuwen_memory_adapter.idxmem import IdxMemRuntime, ValidatedWriter

runtime = IdxMemRuntime(embedder=embedder, writer=ValidatedWriter(writer), counter=counter)
api = assemble(kv=kv, config={"globals": {
    "graph_enabled": False,
    "idxmem_enabled": True,
    "idxmem_factory": runtime.factory,
}})
owner = Scope(org="example", user="alice")
for infer, text in [(False, "My ticket is for Berlin."), (True, "I will travel by train.")]:
    api.add(text, owner, security=security, system_metadata={"infer": infer},
            user_metadata={"idxmem_session": "trip"})
result = api.search("How will I travel?", Context(owner), security=security)
client = runtime.client(owner)
client.refresh(security=security)
evidence = client.search("Where will I go?", security=security,
                         config=SearchConfig(strategy="graph", budget=2048))
```

- `idxmem_enabled` 独立于原生 `graph_enabled` 和第 2 节的轻量投影。启用后复用
  GraphMemRecaller，候选 ID 通过 `Context.extensions["idxmem_candidates"]` 下推。
  原生查询复核真源、过滤、排序后返回 RetrievalResult。原生图可同时开启。
- 单条文本 add / add_async 在原生写入成功后登记。infer 的语义和原始返回值保持不变。
  直存单元与原文完全一致时保存引用。抽取可能改写或拆分原文，启用前须允许保留原始文本。
  可提供 idxmem_session、idxmem_speaker 和 idxmem_turn_id。Scope 自带 session 时优先使用。
  未指定会话时归入 default。跨会话检索请使用一致的用户 Scope 和不同的 idxmem_session。
- 结构化对话可用 client.add(turn, security=security, infer=True) 传入 Turn。
  复用 operation_id 重试原生已提交、索引登记失败的写入。去重未生成单元时，
  仅在显式提供操作和 Turn ID 时保留对话，原生候选列表不会虚构单元。
- 普通 search 按需刷新待建会话。也可在批量写入后主动调用 client.refresh。
  client.search 使用已发布的树和当前对话，默认 hierarchical，可选 dense 和 graph。
  它按 IdxMem 顺序打包证据，再在剩余预算内补充原生结果。native_budget 默认为 0。
  client.ask 可在同一证据包上调用 reader。

## 7. 存储、一致性与边界

在现有 KV 的完整 Scope 中使用 `/idxmem/v1/`。head 记录配置签名、顺序和会话版本。
turn 保存向量、来源摘要及引用或原文，tree 保存会话树，pair 保存会话对的边。
仅重建有变更的会话并复用未变节点，按源点和关系类型选取邻居。使用
compare_and_swap_many 同时发布索引数据和 head，冲突时重读重试。
原生提交与索引发布是两个操作，失败不会回滚原生写入。无需独立 SQLite 文件。
旧的外部索引需要从获准保留的对话重建。向量和边在本模式中仍作为 KV 记录保存。

仅覆盖本人、无委托、普通 KV 单条文本写入和单作用域检索。批量、连续性、多来源写入
不自动登记。文档或隐私模式拒绝装配。原文回读通过公开 API 分页复核来源。刷新与本地检索使用同一用户锁，原生召回和拼接使用锁内取得的来源快照，在锁外执行。
来源被修改或删除时，普通查询跳过过期候选，增强查询拒绝输出，需要重建。
原生查询遇到索引冲突、配置不匹配或模型调用失败时跳过扩展候选。增强客户端保留错误。
宿主清空该作用域的完整索引后，下次同步丢弃本地缓存，无需重启即可重新登记。
原生删除不自动清理索引副本，宿主应将该命名空间纳入删除和保留策略。
目前读取会核对来源列表，冷加载按会话对读取关系，需评估大库成本。

运行 `pytest -m unit tests/unit/adapter/test_idxmem.py tests/unit/storage/test_graphmem_recaller.py`，
覆盖原生图与 infer 组合、索引关闭、跨作用域拒绝、发布冲突、重启恢复和三种策略与独立实现的一致性。
