# F16 — multi-channel 检索方案

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-06 |
| 状态 | 当前源码已实现；Retriever 与 QMD recaller 均为显式选择 / opt-in，普通 pipeline 默认行为不变 |
| 影响范围 | `jiuwen_memory/retrieval/`、`jiuwen_memory/storage/`、`jiuwen_memory/common/`、API 请求内层级策略快照 |
| 关联规约 | [S04-retrieval.md](../../specs/S04-retrieval.md)、[S06-storage.md](../../specs/S06-storage.md)、[S07-common.md](../../specs/S07-common.md) |
| 关联特性 | [F10-staged-retriever-and-selectable-pipelines.md](F10-staged-retriever-and-selectable-pipelines.md)、[F06-composite-recaller-assembly.md](../storage/F06-composite-recaller-assembly.md) |

## 1. 目标与边界

本方案在既有分阶段检索生命周期上增加一个固定编排的 multi-channel 变体：

- 保留 KEYWORD、VECTOR 两路原生召回，并增加可选的 QMD 全文 / 结构路线。
- 三个来源分别提供候选与名次，在来源层独立做 RRF；不把同一通道的 L0/L1/L2
  或其他层级入口重复计算成额外来源。
- 只围绕本次请求实际读到的候选、父根和子边构造局部文本特征，不建立全库词法或
  向量影子索引，也不把请求状态挂到共享插件。
- 以请求 `top_k` 和结果上限计算 discovery、precut、head、tail 预算，再由固定的
  rearrangement 与 dual-stage Selector 完成选择。
- 保留 Scope、生命周期、双时间轴、标量 filters、结构可见性和最终叶复核等既有边界。

非目标：

- 不新增 `MemoryAPI.search` 的公开查询参数，不改变普通 pipeline 的默认 Reranker、
  threshold、secondary rank 或 experience Selector。
- 不支持该变体执行 `rollup`、`expand_depth>0` 或显式 shards；这些请求明确报错，
  不静默退化成语义不完整的普通检索。
- 不把父节点当作普通最终叶直接参与最终排名；父根用于准入、物化可见叶和保留来源根。
- 不在本期声称完成真实远端后端、全量回归或检索质量评测。

## 2. 注册与公共兼容增量

### 2.1 具名实现

| Producer | 注册 target | 实现位置 |
|---|---|---|
| `RetrieverProducer` | `multi_channel_scheme_v1` | `retrieval/retriever_impl/multi_channel_scheme_retriever.py` |
| `RecallerProducer` | `multi_channel_qmd` | `storage/domain_store_impl/multi_channel_qmd_recaller.py` |
| `RerankerProducer` | `multi_channel_rearrangement` | `common/reranker/reranker_impl/multi_channel_rearrangement_reranker.py` |
| `SelectorProducer` | `multi_channel_dual_stage` | `retrieval/selector_impl/multi_channel_dual_stage_selector.py` |

上述四个实现均随当前源码提供，各实现包的 `__init__.py` import 对应模块并触发注册，
不是规划中的 target。target 是工厂注册名；不表示调用方可以在一次请求中任意拼接这些阶段。

### 2.2 请求与候选字段

为保留旧位置参数和序列化兼容，新增字段均追加在末尾并带默认值：

| 类型 | 字段 / 枚举 | 默认 | 用途 |
|---|---|---|---|
| `RetrievalQuery` | `hierarchy_policy_enabled: bool \| None` | `None` | API 按可信 `hierarchy.enabled`（缺省 false）写入的请求内策略快照；False 表示树策略关闭 |
| `ParsedQuery` | `hierarchy_policy_enabled: bool \| None` | `None` | Parser 从请求原样复制，供数据面和父根准入判断 |
| `ScoredUnit` | `route_roots: tuple[str, ...]` | `()` | 产生候选的 QMD / 树路线根 id，按首次出现顺序去重 |
| `ScoredMemoryUnit` | `route_roots: tuple[str, ...]` | `()` | 物化时保留的同一路线根信息，供请求局部 parent 特征使用 |
| `RecallChannel` | `QMD = "qmd"` | 新增枚举值 | QMD 数据面召回通道 |
| `RetrieveState` | `multi_channel_state: Any` | `None` | 仅本变体使用的请求局部算法状态；普通 pipeline 保持 None |

`RetrieveState.property_recall` 保存已经启动的 Schema Temporal Property Future。
`evidence` 继续保存逐来源融合证据，不因新增 `route_roots` 改变原有含义。

`hierarchy_policy_enabled` 是内部请求字段，不是新的公开 `MemoryAPI.search` 参数。
API 在树策略关闭时仍按既有逻辑清除 hierarchy kind/role/span、展开深度和 rollup；
该快照只额外区分“可信策略明确关闭”和“直接内部调用未提供快照”。

## 3. 装配与配置

### 3.1 Retriever

选择 `multi_channel_scheme_v1` 后，builder 构造固定的 rearrangement 和
dual-stage Selector，并调用公共
`build_pipeline_retriever(config, retriever_type=MultiChannelSchemeRetriever,
reranker_override=..., selector_override=..., extra_init=...)`。

| 参数 | 默认 | 约束 |
|---|---|---|
| `result_limit` | `24` | 正整数；当前策略的基础结果上限 |
| `discovery_limit` | `None` | None 表示取基础 `result_limit`；显式值必须是大于等于基础 `result_limit` 的整数 |
| `scale_to_request_top_k` | `false` | 布尔值；为 true 且请求 `top_k` 大于当前结果上限时，按请求 `top_k` 放大本次策略 |

`MultiChannelPolicy` 还定义 `dense_head_weight=3.0`、`dense_tail_weight=8.0`、
`traditional_features_enabled=true`、`parent_features_enabled=true`。当前 scheme
builder 只从实例配置读取上表三个键；其余字段是策略数据类的代码级默认 / 变体构造项，
不应写成已由 YAML 暴露的调优键。

公共 builder 的 override 是普通变体可复用的构造接缝：未提供 override 时保持
普通 `rerank_enabled` / `selector_enabled` 行为；显式提供时使用调用方给定实例。
本变体通过 `extra_init` 传入 `multi_channel_policy` 和 `discovery_limit`。

### 3.2 QMD recaller

QMD 不随基础七路默认组装。在目标 `domain_stores.<name>` 下：

- 设置 `multi_channel_qmd_enabled=true`；
- 可通过 `multi_channel_qmd_recaller` 选择键指定具名实现，缺省 target 为
  `multi_channel_qmd`；
- builder 经 `fulltext_store` / `kv_store` 选择受管端口。

QMD 参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `route_limit` | `None` | 正整数或 None；限制该 recaller 的输出上界。请求扩展中的 route limit 存在时取更小值 |
| `tree_root_limit` | `8` | 正整数；初始树路线根上限 |
| `tree_novel_limit` | `40` | 正整数或 None；tree novel 结果上限，None 关闭数量截断 |

该 opt-in 分支属于非文档 Composite 数据面。文档模式在 shadow / graph 装配后提前
返回，不会仅因设置此开关而组装 QMD。

## 4. 请求执行流程

### 4.1 校验、通道与预算

1. 复用普通 `validate`，随后拒绝：
   - `expand_depth>0` 或 `rollup=true`：
     `UnsupportedCapabilityError(capability="hierarchy_composition")`；
   - 显式 shards：
     `UnsupportedCapabilityError(capability="sharded_multi_channel_reads")`。
2. 显式空 `channels=[]` 仍为非法输入；其他 channels 覆盖会被替换为固定的
   KEYWORD、VECTOR、QMD 三路。
3. 根据请求 `top_k` 得到本次 policy 和 budget，并初始化
   `state.multi_channel_state`。
4. 在三路召回前启动 Property 直达召回，将 Future 保存到 state。

### 4.2 三路原生召回与有界物化

三个 worker 分别执行 KEYWORD、VECTOR、QMD 召回，并复制 ContextVar 上下文。
候选 id 去重后通过 `DomainStore.get(scope, ids)` 有界点读；不调用全 Scope list/scan。
`RequestUnitIndex` 缓存已读单元和缺失 id，`ProjectionDocuments` 按需读取单元及其
`child_ids`，`VisibleFinalLeaves` 只接受没有 `child_ids` 且通过
`is_retrieval_candidate` 的最终叶。

父根复核有一个明确的局部例外：

- 仅 KEYWORD 且 `parsed.hierarchy_policy_enabled is not False`，同时
  `state.hierarchy` 存在但本次 hierarchy 未启用时，允许父根使用
  `_passes_keyword_root_recheck`；该检查仍执行 lifecycle、事件窗和普通 filters，
  只省略普通 TIME 生成父排除。
- hierarchy 策略明确为 false 时，带 `child_ids` 的 KEYWORD 候选被移除。
- VECTOR / QMD 不享受该例外，始终执行完整 `is_retrieval_candidate`。
- 父根经原生子边物化叶节点；`materialize_parents` 在叶数限制前应用可见性，
  保留 route root，并具有环、深度 64 和节点数 10000 等保护。点读确认缺失的 root
  或 child 不再中止整次检索：缺失 root 累计 `missing_root_count` 并缓存空展开，
  缺失 child 累计 `missing_child_count` 后只跳过该边，其他兄弟分支继续物化。
  共享 descendants cache 命中不重复计数；只有完整结束的遍历才写缓存，包括跳过
  缺失边后得到的部分叶列表，因环、深度或节点上限失败的遍历不写缓存。真实点读
  异常（含 `PlaintextDataError`）不按缺失节点吞掉。

请求局部 BM25 索引只覆盖本次有界读取的叶文本；parent features 只读取候选叶关联的
根，计算局部父文本 BM25、覆盖率、邻近度和排名特征。它们不是全库索引，也不在请求间
共享。

### 4.3 三来源独立 RRF

进入初始排名的批次固定为：

| 来源 id | 通道 |
|---|---|
| `memory_page_bm25` | `RecallChannel.KEYWORD` |
| `qmd_consensus` | `RecallChannel.QMD` |
| `dense_leaf` | `RecallChannel.VECTOR` |

`rank_initial` 要求恰好这三个批次及对应通道。每个来源的名次都从 1 开始，
独立贡献 `1 / (60 + rank)`；同一 unit id 的贡献累加，evidence 与 route roots 合并。
这不是把所有来源先混在一起再统一编号，也不是同通道层级 MaxP 的替代。

### 4.4 rearrangement、threshold 与 dual-stage 选择

`rerank` 基于请求局部候选、父根和文本特征准备 head/tail 分数，并在
`use_multi_channel_selection(...)` 上下文中调用
`multi_channel_rearrangement`：

- 返回分数必须与输入单元等长且全部有限；
- Retriever 不用这些分数重新排序候选；
- 不调用普通 `Reranker.resolve`；
- `state.calibrated=False`，因此后续普通绝对 / 相对阈值语义不被误用。

`threshold` 和 `secondary_rank` 在本变体中都是记录跳过原因的 no-op。
`multi_channel_dual_stage` 从同一份请求局部准备状态读取预算：

1. 先选择 head；
2. 再从尚未选择的 id 中选择 tail；
3. 两阶段不得重复；
4. survivor id 集合必须与准备阶段的候选 id 集合完全一致，Selector 不原地修改输入。

最终仍经 `cut_to_top_k`、disclose、build result 和继承的 `finalize`。Property Future
在 Schema Temporal 收尾时 join；本变体没有另写 `finalize`。

## 5. 预算公式

设本次策略的 `result_limit` 为 `R`，请求 `top_k` 为 `K`：

```text
route_limit = R
precut_limit = ceil(2.5 * R)
target = min(K, R)
head = min(10, target)
tail = target - head
discovery = max(configured_discovery_limit, route_limit)
```

`budget_n` 为 precut 上限，`recall_k` 为当前 discovery。`top_k` 必须是正整数。
当 `scale_to_request_top_k=true` 且 `K>R` 时，本次请求的 `R` 放大为 `K`；否则使用
实例基础值。默认 `R=24`，不能把它表述成默认返回 10 条或固定 100 条。

此前评估运行点曾使用 100；该运行点不是当前源码默认值 24，也不构成质量结论。

## 6. QMD flat / tree 路线

QMD 初始全文搜索使用请求 discovery 作为 seed 上限；最终输出还受构造 `route_limit`
和请求 route limit 约束。scheme 通过共同常量
`MULTI_CHANNEL_ROUTE_LIMIT_EXTENSION = "_multi_channel_route_limit"` 传递本次
route limit；该内部扩展在调用全文后端前从 `TextQuery.extensions` 中移除，不直接
透传给后端。

以下情况只返回 flat 候选：

- `hierarchy_policy_enabled is False`；
- 没有 KV 端口；
- 选不出根；
- `_has_reachable_tree` 未发现真实双向父子关系。

flat 候选保留正 BM25 分和原顺序，通道改为 QMD，`route_roots=(hit.unit_id,)`。
当 hierarchy 策略明确为 false 时，初始 `TextQuery.filters=query.scalar_filters`，
标量过滤在全文搜索阶段下推。策略未关闭时，初始父导向搜索不把叶级谓词强加给父根；
树展开后的可见叶必须重新经过完整真源复核。

存在可达树时，实现以默认最多 8 个选中根进行有界 bridge、兄弟 / 次父扩展和子边遍历。
tree 结果在 novel 数量截断前先移除全部 BM25 seed id：

```text
seed_ids = {seed.unit_id for seed in seeds}
tree = [hit for hit in tree if hit.unit_id not in seed_ids][:tree_novel_limit]
```

随后 flat 与 tree 分别去重、按各自名次做 k=60 等权 RRF；同 id 的 route roots 合并。
因此 tree novel 截断不会删除 flat 中已保留的 seed。

缺少 fulltext 端口时 QMD 返回空列表，而不是扫描 KV 伪造 BM25。
`supports_shards()` 固定为 false；普通 `DomainStore.get_in_shards` 的分片契约不因此改变。

## 7. 错误、降级与生命周期

- 单路异常转换为对应通道的 `ChannelError`，其他成功路线继续；三路全部失败时抛
  `StorageRetrievalError`。`PlaintextDataError` 不降级、不吞掉，继续沿既有边界传播。
  树物化中的缺失 root/child 按 §4.2 局部跳过并计数；环、超深、超节点和真实后端
  读失败不属于可跳过的缺失节点，不做整树静默降级。scheme 将 warmup 与正式物化的
  计数汇总到请求 diagnostics 的 `keyword_missing_root_count` /
  `keyword_missing_child_count`；QMD 将 anchor、scoped、secondary 三条路线的计数
  汇总到现有完成日志的 `missing_roots` / `missing_children` 字段。
- 如果 QMD 没有产生 batch、QMD 本身没有报错，且
  `hierarchy_policy_enabled is not False`，方案显式抛 `ValidationError`，要求配置
  `multi_channel_qmd` 并开启 `multi_channel_qmd_enabled=true`，避免把“漏装 QMD”
  静默当成正常空路。hierarchy 策略明确为 false 时不触发该缺少 batch 的专门错误。
- 显式不支持的能力在召回前拒绝，不把 shard、rollup 或 expand 语义偷偷丢弃。
- 请求状态、文本缓存和 ContextVar 均受单次请求作用域约束；ContextVar 在 `finally`
  中恢复，线程池中的 worker 只获得复制后的上下文。
- 普通 pipeline 的请求状态、树展开、上卷、次级排序、Schema Temporal 和分片路径
  不被本变体改写。

## 8. 验证记录

以下为当前源码的验证基线：

- `tests/unit/storage/test_multi_channel_tree_degradation.py` 覆盖缺失 root/child、
  兄弟分支保留、完整树的遍历顺序/分数/route roots、缓存不重复计数、环/深度/节点
  上限继续报错，以及 `BackendError` 不被吞掉。
- `tests/unit/retrieval/test_multi_channel_scheme_wiring.py` 通过真实工厂按 target
  构建 QMD recaller、rearrangement reranker 和 dual-stage selector，并验证
  `typing.get_type_hints(RetrieveState)` 可解析 `Any`。
- 上述新增用例、`tests/unit/retrieval/`、QMD/composite/KV 相关既有 storage 用例及
  `tests/unit/common/test_import_isolation.py` 均以退出码 0 完成；另有 QMD、scheme
  编排、完整 retrieve、部分失败和公共 builder 的历史临时 smoke 验证。
- `compileall -q jiuwen_memory`、四个 multi-channel 实现模块直接 import、
  `get_type_hints(RetrieveState)` 和 `git diff --check` 均通过。

不声称全量 pytest、Ruff、openlibing CodeCheck 重扫、真实远端后端或完整检索评测已经
完成；Ruff 在当前环境不可用，CodeCheck 与 PR 评论状态需由远端重扫和人工 resolve 确认。

## 9. 已知限制与评测口径

1. **dense 特征限制**：当前 `dense_scores` 为空，选择准备允许 dense 分数缺失；
   缺失值不提供 dense 加权。该路径没有读取全部存储向量，也没有执行完整 chunk→unit
   余弦 MaxP。原生 VECTOR ANN 召回仍存在，但不能据此声称 dense 特征已完整实现。
2. **结构依赖**：QMD tree 路线依赖 KV 中的真实父子边；完全选不出根或没有可达树时
   整体退化为 flat BM25。已进入树物化后若只有部分 root/child 缺失，则按 §4.2 保留
   其余分支，不等同于整棵树完整。父根存在不等于树路线可用。
3. **文档模式未接入**：当前 QMD opt-in 组装不覆盖文档模式提前返回的数据面。
4. **能力边界**：不支持本变体的 expand、rollup 和显式 shards；需要这些能力的请求
   应使用普通 pipeline 或后续单独设计的组合实现。
5. **请求局部成本**：文本分析和父特征只覆盖有界读取集合，避免全库索引，但每次请求
   仍需支付点读、子边遍历和局部打分成本；本文不给出未经测量的延迟结论。
6. **五个 `top_k` 必须是独立请求**：`10 / 20 / 50 / 100 / 200` 应分别以对应请求
   `top_k` 运行并记录当次策略、discovery、precut 和最终候选。把一次较大窗口的
   排名离线截取前 N 条，不能冒充这五个独立请求的检索结果，也不能反映各请求不同的
   预算与选择过程。
