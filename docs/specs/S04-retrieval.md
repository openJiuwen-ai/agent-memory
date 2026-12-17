# S04 — 检索层（Retrieval Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/retrieval/ |
| 最近一次修订日期 | 2026-12-16 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md |
| 关联特性文档 | docs/features/F01-system-spec-design.md、docs/features/construction/F04-cc-memory-compat.md、docs/features/construction/F05-construction-spec-multimodal-design.md、docs/features/construction/F16-dialogue-message-roles.md、docs/features/retrieval/F02-retrieval-threshold-topk-design.md、docs/features/retrieval/F03-metadata-filtering.md、docs/features/retrieval/F04-score-max-fusion.md、docs/features/retrieval/F05-storage-retrieval-pipelines.md、docs/features/retrieval/F08-schema-temporal-entity.md、docs/features/retrieval/F09-query-rewrite.md、docs/features/retrieval/F11-recency-importance-secondary-rank.md、docs/features/retrieval/F14-experience-retrieval.md、docs/features/retrieval/F15-content-pack.md、docs/features/common/F01-memory-layer.md、docs/features/common/F08-memory-tree.md、docs/features/common/F10-llm-reranker.md、docs/features/storage/F06-composite-recaller-assembly.md、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md)，docs/features/common/F11-new-trace.md |

## 明文拒绝的传播边界

明文拒绝属于不得降级的失败：可选扩展、rollup、多模态及时间视图继续传播 PlaintextDataError，沿已有 BackendError 异常契约向调用方报错。索引未命中而未实际读取明文时不额外扫描真源；不在检索中迁移或回退明文。

## Metadata 检索契约

FilterExpr 以 `user_metadata.<key>` 表示用户字段，以 `system_metadata.<key>` 表示
内部系统谓词，两者不 fallback。`RetrievedItem` 同时返回两个命名空间；接入层可按
信任边界裁剪 `system_metadata`，但 Core API 的检索结果保留完整字段。

## 对话原话的角色检索

按对话消息角色检索不新增接口参数或检索旁路，直接复用标准过滤路径 `filters={"system_metadata.message_role": ...}`（或对应 `FilterClause`），完整复用混合检索（向量 + BM25）、重排、阈值、渐进式披露、逻辑分片、跨空间检索、权限隔离、隐私脱敏与 `as_of` 时间回溯；`RetrievedItem` 返回结构不变。按角色召回原话适用于写入后进入主索引的原文路径（直写原文、中期 `WORKING` 原文归档前、Schema `source_evidence` 原文）；普通/动态路径的纯 `infer=true` 写入沿用既有语义，原文不建索引且派生事实剥离 `message_role`。

KV / PG / ES / Milvus / 内存后端沿用既有 `system_metadata.<key>` 编译器与真源复核；文档模式的 SQLite 影子索引在系统谓词列映射中增加可空 `system_metadata.message_role`（基于 `unit_json` 的 `json_extract`，不套 `COALESCE`，仅编译 `EQ`/`NE`/`IN`/`NOT_IN` 且在 `NE`/`NOT_IN` 时补 `IS NULL OR`，范围算子交后置复核）并纳入向量预过滤字段集，在 SQL `WHERE` 与 `vec0` 召回前直接生效，无需新建表。未写入 `message_role` 的记忆不含该键（真源复核视为 `None`），对 `EQ`/`IN` 不命中、对 `NE`/`NOT_IN` 命中（注：Milvus 既有 JSON 缺键过滤不命中 `!=`/`not in`）。因每条消息独立落为 1 条 `MemoryUnit`，命中指定角色消息时天然不泄露同轮其他角色原话。无查询词按角色列出最近消息同样走 `list(scope, filters={"system_metadata.message_role": ...})`。写入契约见 [S02](S02-memory-api.md#对话消息角色)，设计决策与验收见 [F16](../features/construction/F16-dialogue-message-roles.md)。

## 检索作用域透传与物化口径

检索层与存储层在作用域隔离上职责清晰：

1. **检索层忠实透传调用方 `Scope`（不隐式改写）**：`Retriever`（`PipelineRetriever` / `MultimodalRetriever` / `SchemaTemporalPipelineExtension`）始终按调用方传入、且已通过 API 入口 PEP 鉴权的 `scope` 执行召回与物化，不在检索管线内部隐式放宽或改写 `scope`；跨主体空间级检索由上层调用方显式传入 `Scope(org, space)` 并接受标准入口 PEP 鉴权、审计与 Continuity `source_quarantine` 校验。
2. **存储后端按 `scope_dims` 口径解释下传的 `Scope`**：非文档后端按各自 `scope_dims`/命名空间契约执行；SQLite 文档影子索引在召回与 `get_for_recall` 中默认执行四段等值（`org`/`space`/`user`/`agent`，仅放宽 `session`），**仅当收到的 `Scope` 为非空 `space` 且完整 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空**时对齐全库 `scope_dims` 按硬分区 `(org, space)` 放宽主体维（详见 S06）。
3. **严格五维隔离的适用范围与物化边界**：公开点读 `DomainStore.get`、列表 `list`、写入去重 `ShadowDedup`（`strict_scope=True`）及空 `space` 下的全部召回均保持严格隔离。`DomainStore.get_for_recall` 为检索物化提供同口径批量回读（默认委托 `get`，`CompositeDomainStore` 在文档模式下走 `get_units(..., relax_session=True)`），检索层直接调用 `domain.get_for_recall`（不再 `getattr` 探测），统一覆盖 `RECALL_AND_GET_RANK`、`RECALL_GET_RANK`、`schema_temporal`（`SchemaTemporalReader.load_units`）及 `continuity.mode == "role"` 语义发现（回读后再经 `read(MemoryRef.of(unit))` 逐条做 PEP 与状态复核）；非文档模式 KV `UnitReader` 仍按完整五维分桶，若需跨维物化须另行扩展召回回传真实 Scope。

## 当前交付边界

显式层级检索、祖先准入/MaxP、向下展开与共享预算已实现；ensure 和自动修复
未接入。接口默认预设、父优先和已召回后代补位已经接入。结构索引字段为 tree_parent_id/tree_span_start/tree_span_end，模型字段保持原名。

## 范围 / 边界

**管什么**：
- 混合检索的完整链路编排（查询理解 → 并行多路召回 → 融合 → 精排 → 去重/冲突消解 → 相关性阈值 → 渐进式披露 → 返回 + 检索轨迹）
- 查询理解：去噪/改写/分词/实体/向量化/时间解析
- 多路召回：按配置启用的通道并行检索（向量/关键词/图/文档/时序）
- 融合：多路候选合并去重、归一化打分、取最大值/RRF/加权排序
- 精排（可选）：调用 Reranker 做 cross-encoder 精排
- 去重/冲突消解（可选）：调用 `Reranker.resolve` 对精排后候选做语义去重与冲突消解
- 相关性阈值：绝对/相对阈值裁剪低相关候选（结果数可 < top_k），min_results 兜底回填
- 次级排序（可选，默认关闭）：阈值之后、top_k 之前，在相关性相近的带内按重要度/时效性 tie-break
- 渐进式披露：L0 摘要/L1 片段/L2 全文 按需加载
- 检索轨迹：可观测的非黑盒调试信息
- 可选 Schema TemporalEntity 视图：实体/Property 双路选择、实体内裁剪与双时间轴过滤

**不管什么**：
- 不做鉴权（由 `jiuwen_memory/api` 层负责）
- 不做记忆写入/演进/落盘
- 不直接操作存储写入（只做存储读取/检索）
- 不实现 Embedder/Tokenizer/Reranker 等共享插件（消费 `jiuwen_memory/common` 注入的实例）

## 不变量

1. **scope 是独立轴**：`scope: Scope` 作为 `Retriever.retrieve` / `Recaller.recall` 的显式第一入参贯穿全链路，不随 `RetrievalQuery` 携带、也不混进 `filters`。
2. **query 是「找什么」，scope 是「在谁的范围内找」**：两条轴分开传。
3. **接口与实现严格分离**：接口、共享状态及契约辅助逻辑不 import `*_impl/`；具体算法留在实现模块。
4. **通道到物理 Store 非 1:1**：一路可对应一个 Store，也可多路合到一个 Store（如 FusionStore），TEMPORAL 通常是叠加在其他通道上的时间过滤。
5. **读写同一套共享插件**：QueryParser 必须与构建侧使用同一套 Tokenizer/Embedder/FeatureExtractor，保证同词表/同向量空间。
6. **所有算子必须实现 `operator_type()` 和 `health()`**：继承自 `RetrievalOperator`。
7. **scalar_filters 与软召回信号分离**：ParsedQuery 中 `scalar_filters`（硬前置过滤）与 `tokens/keywords/entities/vector`（软召回信号）不能互相折叠。
8. **双时间轴独立**：`as_of`（valid-time 回溯点）与 `time_from/time_to`（event-time 范围）是两条独立时间轴。
9. **召回分数高分优先**：chunk→unit MaxP、分层归并与融合排序统一按「分越大越相关」处理；向量 Recaller（存储层数据面）不接受 L2 等 lower-is-better 度量。
10. **生产过滤先于 top-k**：Milvus / Elasticsearch / pgvector / openGauss 必须在
    `limit/top_k` 前完整下推 `FilterExpr`；UnitReader 的真源复核只做纵深防御，
    不能补回已被截断的候选。
11. **系统谓词不可被用户逻辑稀释**：lifecycle / valid-time / event-time 谓词与用户
    `filters` 以外层 `AND` 合并，用户表达式内部的 `OR` / `NOT` 不能绕过系统约束。
    系统侧的事件窗以 `OR(AND(GTE from, LT to), EQ T_EVENT_UNKNOWN)` 子树表达
    「窗内命中 OR 未知放行」，整棵 OR 子树作为外层 AND 的一个 child 不摊平——
    安全谓词不被稀释，同时 `t_event=None` 的派生不被窗下推清空（见过滤表达式段）。
12. **rank 只包含 Fuser**：Fuser 在物化候选上做分层归并和跨通道融合；Reranker 保持后续
    独立阶段，不下沉到 DomainStore 的 retrieve 入口。
13. **部分失败显式返回**：部分召回入口失败时继续处理成功候选并返回 `ChannelError`；全部选中
    入口失败抛 `StorageRetrievalError`。显式空 channels 是无效输入。
14. **结构轴正交**：`ContentLayers`/`DisclosureLevel` 是 unit 内披露，`HierarchyRef` 是跨 unit 结构；CLM/ELM、`MemoryUnit.temporal` 与 `RecallChannel.TEMPORAL` 均不替代 `HierarchyKind.TIME`。
15. **单 kind 层级请求**：一次层级请求只处理一个 `HierarchyKind.TIME|TOPIC|DIRECTORY|CLUSTER|CUSTOM`，不隐式跨 kind。
16. **类型默认与接口预设分离**：内部 SearchOptions/RetrievalQuery 默认 expand_depth=0、rollup=False；
    公开 search 签名预设 TIME/time_span/rollup=True/expand_depth=1，树开关决定是否生效。
    显式传入 0/False 原样生效；关闭开关清除树参数，普通行为保持。
17. **展开顺序与隔离**：Expander 只沿直接 `child_ids` 向下，且必须保持父节点声明的稳定顺序；跨 org/space 引用不可见；同租户内跨 session/user 的子节点按 `child_scopes`（或缺省父 Scope）解析。
18. **展开共用既有 token 预算**：`expand_depth>0` 时选子与主披露级分配消耗同一 `RetrievalQuery.max_tokens`（来自 `context.extensions["max_tokens"]`），不另设独立树预算参数；Discloser 仍只负责单个 unit 的内容塑形。`span_start/span_end` 是结构覆盖区间，与 `as_of` 的 valid-time 回溯及 `time_from/time_to` 的 event-time 范围独立。
19. **可选精排失败可降级**：已配置的 Reranker 在 `rerank` 阶段抛出 `BackendError` 时，
    Retriever 必须继续使用未精排候选，按未校准阈值路径处理，并在轨迹中记录
    `skipped=reranker_unavailable` 与脱敏后的 `error`。其他异常不得被该降级路径吞掉。
20. **去重/冲突消解是锦上添花**：`resolve` 阶段失败（LLM 异常/非法 JSON/引用不存在下标等
    任何异常）Retriever 必须保留原候选（`keep_all`），轨迹记 `resolve` 步的
    `skipped=degraded` + 脱敏 `error`，不得因去重失败影响检索可用性。`resolve` 只做选择
    （返回保留候选的稳定子序列），不合成/改写内容——内容变更的单一真相源是写侧 Evolver。
    复用精排已算好的相关性分（`scores` 入参），不在读路径二次打分；送 LLM 的候选受
    「条数上限 + 总字符预算」双重约束，被截断/未完整送审的候选只保留不丢——截断适合
    相关性评分，不足以支撑整条删除。
20. **TemporalEntity 不是记忆真源**：Schema 时序检索在读取期组装临时实体视图，
    Property/Source 必须先完成点读与有效性复核。正式结果可把每个实体格式化为
    一个 `RetrievedItem`，其 id 是 Entity id；该项不是 synthetic MemoryUnit，
    不支持按 MemoryUnit id 点读。结构化结果仅由
    `SchemaTemporalRetrievalResult.schema_temporal` 返回；普通结果无此字段。
21. **Schema 时序两轴先后有序**：`knowledge_as_of` 仅过滤
    `[t_valid, t_invalid)` 知识版本，`event_at/event_from/event_to` 仅选择
    事件时间。年/月精度通过半开区间运算，不补造 `t_event`。

## 接口契约

### RetrievalOperator（基类，`base.py`）

```python
class RetrievalOperatorType(str, Enum):
    QUERY_PARSER / FUSER / DISCLOSER / RETRIEVER / EXPANDER / SECONDARY_SCORER

class RetrievalOperator(ABC):
    def operator_type(self) -> RetrievalOperatorType  # 自描述
    def health(self) -> None                          # 存活探测
```

### Retriever（`retriever.py`）

检索层入口，编排完整链路。

| 方法 | 签名 | 语义 |
|---|---|---|
| `retrieve` | `(scope: Scope, query: RetrievalQuery) -> RetrievalResult` | 在 scope 内执行完整检索链路；层级字段为空时执行既有链路 |

目标父优先链路固定为：

```text
QueryParser
→ hierarchy kind/role/span 硬过滤
→ 既有 L0/L1/L2 内容层多路召回
→ fusion → rerank → resolve → [rollup] → threshold → [secondary_rank] → top_k
→ 可选 Expand（expand_depth > 0）
→ tree score / convergence / tree token budget
→ 对每个保留 unit 调用 Discloser
→ RetrievalResult
```

`hierarchy_kind`、`hierarchy_role` 与结构 span 先于内容层召回生效；显式层级召回只接受
`HierarchyStatus.ACTIVE` 的节点。生命周期过滤与普通 recall 相同：
FORGOTTEN/SUPERSEDED 不可见，ARCHIVED 仅在 `include_archived=true` 时可见。
指定父侧 `hierarchy_role` 时，召回集合只包含该父角色；省略 role 时，同 kind 下所有
可见活动角色均可参与。过滤后的候选仍走既有融合、重排和阈值链路，因此层级父节点
不是一条绕过相关性判断的特殊结果通道。默认不展开。

#### Schema TemporalEntity 选择链路

`globals.schema_temporal_enabled=true` 时，Retriever 在普通 Reranker、阈值、top-k
和 disclosure 完成后执行只读 Schema 时序选择：

```text
最终普通 MemoryUnit 结果提供 Entity seed
→ 独立 schema_entities Entity 路径与直达 Property 路径分别召回
→ 按 schema_entity_key 临时组装 TemporalEntity
→ 实体内 Property 二次选择
→ 直达 Property 晚融合 + 同属性前后相邻历史（default_property 除外）
→ knowledge-time / event-time 选择
→ 每 Entity 一个格式化 RetrievedItem
→ 最终按预算融合必要的 Source fallback
```

Entity 路径的名额不得剪掉已直接命中的 Property；直达属性按 `unit_id`
保留原分数，并可扩展同实体、同属性时间线的前后邻居（`default_property`
除外）。各实体独立裁剪，
不允许因一个实体到达全局上限而中止后续实体。Source fallback 只作为结构化
Property 缺失或不完整时的证据保全通道，不扫描并平铺整个 Scope。

Property 直达召回可在 parse 阶段后立即并行提交，并在普通 pipeline 完成（disclosure）
后 join；时序选择仍在普通 Reranker、阈值、top-k 与 disclosure 之后执行，`Fuser.fuse`
与 `RecallChannel` 契约不变。

该链路以 `SchemaTemporalRetrievalResult.schema_temporal` 返回结构化时间线，并将
`items` 替换为实体级视图与必要 Source。未启用硬门、未指定
`RetrievalQuery.schema_temporal`/`extensions["schema_temporal"]` 且未命中自动
条件时，必须执行既有链路，普通 `RetrievalResult` 不包含 `schema_temporal`。

### QueryParser / Fuser

| 接口 | 签名 | 语义 |
|---|---|---|
| `QueryParser.parse` | `(query: RetrievalQuery) -> ParsedQuery` | 产生规范化文本、软召回信号、硬过滤条件和时间条件；完整保留层级查询字段 |
| `Fuser.fuse` | `(query: ParsedQuery, candidates: list[list[ScoredUnit]]) -> list[ScoredUnit]` | 按 unit_id 融合多路、多内容层候选并稳定排序 |

单路召回（`Recaller`）不是本层算子：它是 `CompositeDomainStore` 的内部件，契约与实现
在 `storage/domain_store_impl/`，签名见 S06-storage。本层只经数据面的
`recall` / `recall_and_get` / `retrieve` 消费其结果。

关键词通道优先调用 `FulltextStore.recall(..., output_fields=["metadata"])`，只有
`NotImplementedError` 才回退 `search + get`，后端或授权失败不得被降级吞掉。两条路径均保留
Scope、scalar_filters、extensions 及 `unit_id` MaxP 归并；完整 metadata 中的 `entities`
仍作为 L2 实体关联扩展的种子，扩展候选继续经 KV 真源生产过滤，再截断至 top_k。

`RecallChannel.TEMPORAL` 仅应用 event-time/valid-time 条件，不创建、过滤或展开 `HierarchyKind.TIME` 树。TIME 层级过滤必须来自明确的 hierarchy 字段。

`RecallChannel.SPACE`（control/F07 随跨空间检索新增）不是召回通道，是「某个空间整体没进结果」的标记位，只出现在 `RetrievalResult.errors` 的 `ChannelError.channel` 上。它不进候选、不参与融合，也不出现在 `ChannelEvidence.channel` 里，因此按通道配置融合权重或按通道打点的消费方不为它配权重。该取值的构造点是本层的 `cross_space.space_error`，由 API 层（判权剔除）与控制层（扇出失败）两侧共用。

`cross_space.py` 只提供取数上界、结果合并与失败编码三个纯函数；跨空间的召回扇出编排落控制层 `control/collective/cross_space_recall.py`，它 import 本模块，本模块不反向依赖控制层。

### SecondaryScorer（`fuser_impl/secondary_scorer/secondary_scorer.py`）

次级排序算子，与 `Fuser` 平级但不是 `Fuser`：`Fuser` 在召回之后、精排之前按 unit_id
融合多路候选；`SecondaryScorer` 在相关性阈值（及 rollup MaxP）之后、`top_k` 截断之前，
只对单路已排好序的候选做带内重排。

```python
class SecondaryScorer(RetrievalOperator):
    def operator_type(self) -> RetrievalOperatorType  # SECONDARY_SCORER
    def health(self) -> None
    def explain(self) -> dict[str, str]  # 默认返回空 dict，业务实现可不覆盖
    def score(
        self, query: ParsedQuery, candidates: list[ScoredCandidate], *, calibrated: bool
    ) -> list[ScoredCandidate]
    def score_with_detail(
        self, query: ParsedQuery, candidates: list[ScoredCandidate], *, calibrated: bool
    ) -> tuple[list[ScoredCandidate], dict[str, str]]  # 默认委托 score，明细为空
```

- 业务实现只须实现 `score`（及基类要求的 `operator_type` / `health`）；`explain` 与
  `score_with_detail` 有默认实现，轨迹明细随之为空。
- 入参已按相关性分降序；返回值必须是入参的一个排列——只重排，不增删候选。
- `calibrated=False`（未精排，分数是 RRF 融合分）或候选数 ≤ 1 时返回原顺序。未精排时
  Retriever 在调用算子前也会门控，直接记 `skipped: uncalibrated`。
- 默认实现按锚定分带：带首分减带宽 `score_band`（闭区间）以内的候选同带，带宽恒
  ≤ `score_band`；带间严格保持相关性顺序，带内按 `importance_weight·importance +
  recency_weight·recency` 稳定降序。`importance` 读 `system_metadata["importance"]` 并按
  数值解析（缺失/非法取 0.5，越界裁剪 [0,1]）；`recency = 1/(1+age_days/recency_tau_days)`，
  基于 `Temporal.t_ingest`，缺失取 0，未来时间裁剪为 1。

配置分两处：总开关 `secondary_rank_enabled`（出厂在 `globals`，默认 false；写在 `globals` 或
`retriever.<name>.params` 都生效，params 优先）与引用 `retriever.<name>.params.secondary_scorer`
（默认 `default`）；算子参数在顶层命名空间
`secondary_scorer.<name>.params`（`score_band` 0.05、`importance_weight` 0.5、
`recency_weight` 0.5、`recency_tau_days` 30）。业务实现以
`@SecondaryScorerProducer.register("<名>")` 自注册并把 `target` 指向它即可替换算法。
**启用前须按所用 Reranker 的分数分布校准 `score_band`**：带宽是绝对值，`overlap` 的
`hits/(len+1)` 与 BGE 经 sigmoid 后数量级下降的分数域都与出厂 0.05 不匹配，固定带宽会
过度并带（见 F11-recency-importance-secondary-rank 已知遗留 3、9）。

`PipelineRetriever` 恒记 `secondary_rank` 轨迹 step：关闭时 `skipped=disabled`；算子
返回非排列、`explain` 或打分抛异常时记 `error` 并保持原顺序，不阻断检索。

### ContentPacker（`content_packer.py` / `content_packer_impl/adaptive_content_packer.py`）

```python
class ContentPacker(RetrievalOperator):
    def pack(
        self, query: ParsedQuery, candidates: list[ScoredCandidate]
    ) -> list[ScoredCandidate]: ...
```

在 `cut_to_top_k` 之后、`Discloser` 之前对最终胜出的 K 条候选在 `budget_ratio`（默认 0.8）预算内做价值筛选与单条正文无模型压缩，输出仍为逐条候选子序列（保持原相关性相对顺序；未改写条目直接复用原对象，正文改写时以 `dataclasses.replace` 浅拷贝替换 `segments` 并清空旧 `layers`，与 `Fuser` 同守「不原地修改输入 `MemoryUnit`」约定以保异常降级回退干净）。阶段方法 `pack_content` 在 `StagedRetriever` 以可选钩子声明（非抽象，未覆写时保持 final 不变并记 `skipped=not_supported`）。`retriever.<name>.params.content_packer` 显式配置时无论总开关是否开启均经标准依赖解析，无效引用装配期 fail fast；`PipelineRetriever` 不提供运行期替换算子的入口。默认实现 `AdaptiveContentPacker` 按五项可配 Mixed-Score（`w_rel` / `w_question` / `w_recency` / `w_entity` / `w_cost`，默认 `0.45 / 0.50 / 0.0 / 0.0 / 0.05`，`recency_tau_days=30.0`）排序并根据实际候选数自动路由：`≤10` 条 `role_compact`（`U/A` 角色缩写 + 去同日日期前缀）、`11–20` 条 `telegraph`（前 `h` 条保原文 + 尾部去重及脱英文虚词；词内部字符不改写，含比较/运算符号的条目保留原文）、`>20` 条 `drop`（贪心保留高价值条目）。总开关 `content_pack_enabled` 出厂在 `globals` 默认 `false`（`retriever.<name>.params` 可覆盖，`RetrievalQuery.content_pack` 可单次覆盖）；请求级 `content_pack_keep_count`（经 search `Context.extensions["content_pack_keep_count"]`，不进 globals）为 true 时禁止删条、仅压缩正文，轨迹记 `keep_count` / `suppressed_drops`；`expand_depth > 0` 时自动跳过；算子抛异常或返回非多重集子集（含空结果、增条、伪造 id、输入已有重复 id 时输出再膨胀，或 keep_count 下改变条数）时记录 `error` 并降级保留原 `top_k` 候选。

### Expander（`expander.py` / `expander_impl/default_expander.py`）

```python
class Expander(RetrievalOperator):
    def expand(self, scope: Scope, request: ExpandRequest) -> ExpandResult: ...
```

Expander 接收已物化的根，使用 Retriever 注入的同一个 DomainStore 点读后代。
先校验根的 Scope 和结构，再按深度从浅到深遍历；同父按 `child_ids` 顺序，同层父
分组沿上一层结果顺序。选中的后代交给回调，返回诊断统计而非树容器。
深度 1 表示直接子节点，深度 N 最多遍历 N 条父子边。

边界规则：

- 根由直接召回完成物化与可见性复核，Expander 不重新读根或声明事务快照；根不属于
  传入 `scope` 时抛 `NotFoundError`。
- root 的 kind 与请求 kind 不同或 root 为空层级：抛 `ValidationError`。
- 子 id 在其驻留 Scope（`child_scopes[i]` 或父 unit 完整 Scope）缺失：记录 `ExpandIssue(code="missing_child")`，跳过该分支并置 `complete=false`。
- 子节点 kind 不同：记录 `kind_mismatch` 并跳过；不得转入另一 kind。
- 自环或祖先环记录 `cycle`；普通重复到达去重而不报环。每个完整 Scope + id 至多
  返回一次，跨 session 同名节点可分别返回。
- 越过请求 Scope 的引用在点读前记录 `scope_excluded`，不暴露被排除对象的身份或正文。
- 子结构须有效且 ACTIVE；反向 parent_id/parent_scope 必须对应当前父，子 span 不得
  超出父 span。分别记录 `invalid_structure`、`status_excluded`、`parent_mismatch`
  或 `span_not_covered`。
- 子继承 kind、结构 span、event-time、valid-time、include_archived 及业务/权限过滤，
  只移除 typed 父角色。历史 as_of 可见的 SUPERSEDED 不被额外屏蔽；排除记录
  `visibility_excluded`。通用 filters 内的角色条件不移除。
- 读取失败记录 `read_error`；批次 NotFound 回退逐项，保留健康兄弟。问题码按首次出现
  顺序去重。达到请求深度不是截断；预算或节点上限导致未完成才置 `truncated=true`。

**retrieve 路径**：
```
QueryParser.parse(query) → ParsedQuery
→ 若 ParsedQuery.raw 为空则短路返回空结果
→ 按 DomainStore.preferred_retrieval_pipeline 选择 recall→get、recall_and_get 或 retrieve
→ Fuser 前物化候选并完成 lifecycle/valid-time/event-time/filters 真源复核
→ Fuser.fuse(parsed_query, candidates) → list[ScoredMemoryUnit]
→ 截断精排预算；补位路径保存此时的融合候选顺序
→ 可选 Reranker 以 ParsedQuery.rewritten 精排 → [rollup=True] 祖先准入及 MaxP
→ 相关性阈值过滤（结果数可 < top_k）
→ [secondary_rank_enabled] SecondaryScorer 带内重排（仅精排路径生效）→ 截断 top_k
→ [content_pack_enabled] ContentPacker 预算内筛选与压缩（expand_depth>0 跳过）
→ Discloser 塑形；若 expand_depth>0，内部准备阶段暂不分配预算、不读后代
→ [expand_depth>0] 共享预算准入根；TIME 父角色上卷时复用命中后代，否则 Expander BFS
→ 统一截断父子返回总数到 top_k
→ 组装 RetrievalResult（items + trajectory + errors）
```

Expander 是 Retriever 内部结构遍历算子；展开请求采用已召回后代补位时不调用它。
其余 `expand_depth>0` 请求使用 BFS；**不另设公开 `MemoryAPI.expand`**。
`ExpandRequest.query` 由 recall 内部装配，保留原调用 filters 与解析后 filters 的 AND，
以及生命周期、时间可见性。它不依赖 Parser 理解 expand_depth，不为子另查索引。

### 上卷准入与 MaxP

`SearchOptions.rollup` / `RetrievalQuery.rollup` 默认 False；仅接受 bool，True 要求
显式 kind。父和后代不分两次独立归一化：移除 typed 输出 role 的等值限制，
TIME 指定角色时改为“目标角色及其下层”的 IN 过滤，同时下推索引并复核真源。
例如 TimeSpan 仅召回 TimeSpan/Snapshot，Scene 增加 Scene，Event 包含四层。
仍保留 kind、span、lifecycle、时间窗、原 filters 与 parser filters 的 AND；统一完成
既有融合、精排后，再执行祖先准入与 MaxP，随后才做阈值及 top_k。

- 指定 role：直接命中该角色者保留；其他候选沿 parent_id/parent_scope 上卷到最近
  该角色祖先，可准入从未命中索引的父。中间节点不自动加入结果。
- 省略 role：保留原直接命中，并额外准入其直接父；不把新准入的父再次递归上卷。
- 只开 rollup 不自动展开后代。若结果里有直接命中的叶，它来自普通召回；要保证只
  返回父角色，请显式给 role。expand_depth 控制后代相对最终根的最大父子边距离。

固定算法为 MaxP，不新增 score_propagation 策略键：

```text
parent_score = max(存在的父直接命中分, 各已命中后代的最终分)
```

分数取 max 而非累加；父缺席时直接使用后代分，不虚构父自身检索得分。精排开启时
使用精排分，否则使用融合分。祖先聚合按完整 Scope+id，保留父自身已有 evidence，
新准入父不复制子 evidence 冒充父的索引命中；传播统计在 rollup 轨迹中说明。

上卷只用同源 DomainStore 点读，先查授权 Scope，
再检查本体身份、kind、ACTIVE、生命周期、valid-time、event-time、结构闭区间、
业务/权限过滤、双向边和父 span 覆盖；任一中间节点不可见即停止，不越过它找更高祖先。
查询的 org/space 必须相等，非空 user/agent/session 不可放宽，session 限定请求不能
上卷到更宽的 home Scope。缓存以完整身份为键，不扫描 Scope、不写回或修树。

每条链最多 32 跳，每次 Pipeline 调用共尝试 1000 条父引用（含重复/坏引用），不是
全局跨空间共享限额。各空间先上卷并准备候选，全局选根后再共享预算补入后代；
其他结构展开仍在全局选根后执行 BFS。
缺失、越界、坏边和上限记录为 source=rollup 的 HIERARCHY 错误，
即使不开轨迹也返回；不回显被排除节点身份或后端异常。轨迹记录 algorithm、admitted、
boosted、visited、target_role、complete 和 issues。

**已有边界**：只处理 recall_k / 融合精排 budget_n 内实际得到的候选，不保证全树穷举。
当前 CompositeDomainStore 的裸 id 候选点读使用查询的精确物理 Scope，不枚举 session；
因此宽 Scope 索引命中不能据此保证跨 session 叶被物化。原始候选及 Fuser 的裸 id
归并未在本阶段改造；新增祖先的完整身份隔离不等于原始跨 Scope 同 id 召回已解决。

### 父优先与已召回后代补位

TIME 的 time_span/scene/event 查询同时满足 rollup=True、expand_depth>0 时：

1. 保存真源复核、融合及 budget_n 截断后的候选顺序；发生在可选 Reranker 之前。
2. 既有 Reranker、MaxP、阈值及 top_k 继续决定父节点及其顺序。上卷同时记录后代
   到目标父的归属与实际边距离，沿途校验 Scope、可见性、双向引用及时间覆盖。
3. 最终保留父顺序，再按已保存的融合顺序补入属于选中父且距离不超过 expand_depth
   的已召回后代。Scene/Event 可补多层后代；不要求中间节点本身也被召回或返回。
4. 父子总数达到 top_k 即停止补位。不额外召回、不遍历整棵子树、不再次向量化子正文；
   候选不足时允许少于 top_k，不回退到未命中叶。不按父分配子配额。

普通查询的可选 Reranker 保留；子候选补位顺序不随其精排结果重排。
RetrievedItem.score 仍为根召回分或继承分，不改成子候选融合分。
补位保留 child_select 汇总轨迹，记录 candidate_count、parent_count、selected_children、ranking_cutoff；
同时按完整 Scope+id 为每个已准入根记录 expand，具体口径见下方「轨迹」。
内部上卷参数 child_depth 必须为非负整数且不能为 bool；0 表示不记录后代补位映射。
非法值在上卷读取前抛出 ValidationError。

rollup=False、未指定 TIME 父角色的展开请求仍使用结构 BFS，保持遍历顺序，
不再进行额外子正文 embedding 排序。expand_depth=0 仅返回选中的根。
跨空间扇出通过 defer_expansion=True 返回物化根和已召回后代；全局选根后，
按现有空间处理顺序依次取各空间内部保持融合原序的子候选，只补入属于已选父的后代。
不按异步完成时间排列，也不比较不同空间的融合分数。父子共享一个 top_k、披露预算
和节点上限，后代按完整 Scope+id 去重；空间内的权限与可见性复核保留。
准备结果以 recalled_children_ready 标明后代候选已准备完成，默认 false；
keep_recalled 完成后置为 true，候选为空也视为完成且不增加错误。
窗口有剩余名额时，仅校验提供已选父节点的结果；尚未准备则抛出
UnsupportedCapabilityError。父节点已占满 top_k 或提供方没有已选父节点时不要求该标志。

两条路径均在预算准入后按真源完整正文排除空白根/后代，不退还预算；空白根仍可
带回合法后代。不得用自定义 L0 披露器可能省略的返回 content 判断空白。

### 展开准入与预算

`top_k` 限制选中根数量及最终父子返回总数。展开子节点不改变先前的选根名额，
但必须与根共享最终返回名额。先按最终顺序为所有根分配预算，
再执行已召回后代补位或逐根 BFS，最后截取前 `top_k` 项。补位按融合顺序准入，
达到名额或预算上限即停止；BFS 按根及各根遍历顺序准入，每根预算不足时停止该根。
节点访问、披露预算及轨迹计数反映实际工作，不回退或回填；根自身预算不足时
停止后续根准入，结果可少于 top_k。
跨空间选根沿用既有合并/去重规则，后代阶段按完整 Scope + id 去重。

根与子共用 `max_tokens`，先用注入的 Discloser 塑形，再按实际主字段估算
`max(1, ceil(字符数 / 4))`。固定 L0/L1/L2 不降级；ADAPTIVE 在有限预算下逐节点选
能容纳的最丰富 L2→L1→L0，无预算上限时以 L1 为主。只改变展开请求的准入逻辑，
depth=0 保持既有 Discloser 行为。预算截断记录 `budget_exhausted`。

一次结构 BFS 收尾最多尝试 1000 个子引用（坏引用和重复引用也计数），单批最多 64 个，
跨根、跨空间共享上限；补位路径最多尝试 1000 个去重后的候选。超限记录 `node_limit`。
不实现独立子相关性阈值，不把子 id
塞入父 `RetrievedItem`。全程只读，不修复坏树。

`RetrievedItem` 始终返回 `abstract/overview/content` 全字段，因此这些字段的完整序列化
大小可能超过上述逻辑预算。当前契约不提供严格 wire-size/token-size 投影或上限保证。

多模态 profile 使用 `MultimodalRetriever` 包装基础 Retriever，并行执行原生文本、CLM
和 ELM 三个过滤分支后按 RRF 融合。该包装器不扫描 KV 判断多模态记忆是否存在，也不
依赖具体 Store；没有视频记忆时 CLM/ELM 分支返回空，融合结果由原生分支提供。
该包装器尚未适配层级过滤、上卷后的分支融合及延迟展开；只要请求显式设置
`hierarchy_kind` 就明确抛 `UnsupportedCapabilityError`，而不是让三个分支各自执行一部分
层级语义后返回看似完整的结果，
不能视为基础 PipelineRetriever 的三条存储路径不支持展开。

### QueryParser（`query_parser.py`）

| 方法 | 签名 | 语义 |
|------|------|------|
| `parse` | `(query: RetrievalQuery) -> ParsedQuery` | 将检索请求解析为结构化查询表示 |

**产出**：raw/rewritten/intent/tokens/keywords/entities/vector/scalar_filters/as_of/time_from/time_to/channels/extensions/rewrite_status/rewrite_fallback_reason。

`raw` 表示进入检索链路的规范化 query 文本，不要求逐字等于调用方传入的
`RetrievalQuery.text`。默认 `simple` 实现会先剥除上游包装噪声（如 UTC 时间戳、
`Sender (untrusted metadata)` 元数据行），再基于清洗后的文本产生分词、向量和时间窗。

`simple` 的 `sanitize_enabled`、`sanitize_strip_code`、`rewrite_enabled` 按实例 `params` >
`globals` > 实现默认值读取，默认值依次为 `true` / `false` / `false`。默认实例不得预先固化
这些值，否则会遮蔽 `globals`；未配置时必须保持上述默认行为。

默认 `simple` 实现的 LLM 改写关闭。显式开启且注入 LLM 时，parser 将 sanitized raw
放入 `<current_query>`，把规范化后的可选 `query_context` 放入 `<recent_context>`，
并要求 `{"rewritten": "..." | null}` 单对象输出。分区内容会转义 `&` 与 `<`；
上下文最多保留最近 5 项、8192 字符尾部。非空字符串驱动软召回信号与 Reranker 精排；
显式 null 表示当前消息明确无检索意图，产出空软信号并在 Retriever 进入 DomainStore
前短路。Reranker 使用 `ParsedQuery.rewritten`；关闭或 fallback 时该值即 sanitized raw。
缺字段、空串、非法 JSON、超长输出或普通模型异常回退 sanitized raw。
改写模型或查询向量化抛出 OpenAI SDK `RateLimitError` 时，Parser 原样传播该异常；
改写后端已包装为 `LLMServiceError` 且 `upstream_status == 429` 的限流转换为领域
`RateLimitedError`。单空间与跨空间搜索均由入口按 S02 的 429 契约返回；
其他查询向量化异常仍允许词法召回继续执行。
`rewritten` 的字符级上限是 `max(512, len(sanitized raw))`；QueryParser 不设置任务级
`max_tokens`，由 LLM 后端的 `llm_max_tokens` 统一控制。硬过滤、`as_of` 和
event-time 窗仍来自调用方输入与 raw 文本。`parse` 轨迹用
`detail["rewrite"]` 记录 `off/used/fallback/no_intent`，fallback 时用
`detail["fallback_reason"]` 记录原因，不记录 query、上下文或模型原始输出。

### 过滤表达式

`RetrievalQuery.filters` 的内核类型是 `FilterExpr | None`：

- `FilterClause(field, op, value)` 表示叶子谓词；
- `FilterGroup(logic, children)` 表示可嵌套的 `AND` / `OR` / `NOT`；
- 旧 `list[FilterClause]` 在查询对象边界规范化为 `AND`；
- dict DSL 仅作为 API / SDK 兼容输入，在进入检索内核前转换为 `FilterExpr`；
- scope 字段不得进入 filters，隔离仍由 `scope: Scope` 专用入参保证。

metadata 比较保留 JSON 原生类型。查询侧不做 string / number / boolean 隐式互转；
范围算子只接受有限 `int` / `float`，同一业务 key 的类型稳定性由调用方负责。
字段形态同样属于比较语义：`EQ` / `IN` 的正向匹配只命中标量，`CONTAINS` 只命中
数组成员；`NE` / `NOT_IN` 分别按对应正向谓词取反。标量 `CONTAINS` 不退化为等值或
字符串子串，数组 `EQ` / `IN` 也不退化为成员匹配。

历史 `as_of` 查询追加 `lifecycle != forgotten`、`t_valid <= as_of`、
`t_invalid > as_of`。开放有效期在索引中投影为 `T_INVALID_OPEN`，真源仍保持
`t_invalid=None`；UnitReader 按真源 `[t_valid, t_invalid)` 区间复核。

事件时间窗 `[time_from, time_to)` 下推为 `OR(AND(GTE from, LT to), EQ 0)` 子树：
`AND` 子组放行窗内已知事件时间 unit，`EQ 0` 分支放行 `t_event=None` 的派生
（common/F07 净化后此类派生常见）。真源 `t_event=None` 在索引投影与 `memory_filter`
后置复核两侧都投影为哨兵 `T_EVENT_UNKNOWN=0`，使下推与复核语义不分叉。
`in_event_window` 后置仍读真源 datetime、对 None / naive 放行，与下推的
「窗内 OR 未知放行」意图对齐。半开边界与原扁平 GTE+LT 一致，不引入 LTE。
相对日、周、月、年的默认窗口按部署进程的本地日历取界，起止零点分别换算为 UTC。
本周、本月、今年的上界为当前时刻；显式参考时间的日历由调用方指定。自动 Schema 时序回退的英文相对词使用相同的本地日历规则。绝对日期查询
和仅日期写入共用部署本地日界，自动 Schema 时序检索回退识别的英文等绝对日也沿用此规则，显式事件时刻按原值比较。「最近 N 天」等滚动窗口
仍以当前 UTC 时刻为参考。

月粒度的绝对日期（如「8月」「2026年8月」）使用 `[月初, 次月月初)`，日粒度使用
`[当日零点, 次日零点)`。直存侧使用同一解析规则，月粒度的事件时间锚定月初。完整年月范围由自动时序检索解析，主解析器不截取首月。
年月范围的起点与排他终点分别按部署本地零点换算为 UTC。仅自动规则查询的实体时间线对年、月精度的
UTC 零点标签按同一日历解释，保留原始存储值和显式查询时刻。
组装实体时间线时，将旧 DAY 属性的连续两个 UTC 零点分别解释为部署本地日界，
仅在查询视图转换。DAY 的可选 `calendar_date` 保留换算前的自然日，优先取 `schema_event_date`。
直达 Property 重排与实体投影按原始年、月、日精度输出日历标签，
保留 DATETIME 的完整时刻。普通内容压缩在事件对应本地零点时按本地日期匹配英文日期前缀。

属性问（多大/几岁/爱好/是谁/住址/名字/生日/年龄…）即便含时间词也清空
`time_from/to` 不下推——属性问不是事件时间检索，误下推会放大 `t_event=None`
派生的误伤。`time_parse` 入口对此类 query 直接返回 `(None, None)`。

### Fuser（`fuser.py`）

| 方法 | 签名 | 语义 |
|------|------|------|
| `fuse` | `(query: ParsedQuery, candidates: list[list[ScoredMemoryUnit]]) -> list[ScoredMemoryUnit]` | 融合已物化的分入口候选，保持 MemoryUnit 与 evidence |

### SDK 经验工具的过滤边界

SDK Adapter 在目标 `org + space` 的授权范围内按经验类型检索。query 必填；category
可省略，指定后只在经验 Selector 排序阶段给匹配候选加分。工具能力清单与复现作者数均
不排除候选。对可执行条目返回 reproduction_verified，表示复现作者数是否达到两位，
读取经验不授予执行权限。相关性、探索名额和结果条数约束仍生效。

### Selector（`selector.py`）

相关性过滤之后、截断 `top_k` 之前的可选阶段：从通过过滤的候选中决定返回哪几条、
按什么顺序（名额分配），与 Fuser 的分工是「Fuser 合并多路候选成一份按相关性排好
的列表，Selector 在过滤后的候选上分配名额」。首版实现是经验条目的选取
（`selector_impl/experience_selector.py`，注册名 `experience`：复现要求、排序分、
探索名额、按能力分组四步），对话记忆检索不配置。

| 方法 | 签名 | 语义 |
|------|------|------|
| `select` | `(survivors: list[ScoredMemoryUnit], query: RetrievalQuery) -> list[ScoredMemoryUnit]` | 选出返回的条目并排序；被淘汰的候选不出现，调用方截断前 top_k 条即最终返回 |

契约约束：

- 不带 scope 参数——scope 是召回前置谓词，进入选取的候选同属一个空间，
  实现取 `survivors[0].unit.scope`。
- 不原地修改入参（存储后端返回的可能是缓存中的同一对象）；需要改写条目
  （如经验条目的 `usage_ref`）时在候选上换条目副本，调用方
  （`PipelineRetriever`）据此重建 units 字典。
- `PipelineRetriever` 经 `selector_enabled` 开关装配（true 而未指名时取缺省
  实现 `experience`，与 `rerank_enabled` 同构）；未配置时链路行为不变。
- Selector 不依赖 construction：经验检索的效用部件（效用事件、统计记录、
  质量分公式）经 `common/experience.py` 与构建侧共用。

### Discloser（`discloser.py`）

| 方法 | 签名 | 语义 |
|---|---|---|
| `disclose` | `(query, candidates, units, level, max_tokens=None) -> list[RetrievedItem]` | 为已选中的单个 unit 候选填充 L0/L1/L2 内容和实际主披露级 |

`RetrievedItem` 始终一次性具有 `abstract`、`overview`、`content` 三个字段；`level` 表示本次主披露级。已有行为必须准确区分：

- `StructuredDiscloser` 的 `ADAPTIVE` 会先给所有候选 L0；无 `max_tokens` 时尝试把首项提升到 L1；有预算时按预算尝试首项 L1、满足置信差时首项 L2，再依次提升其余项到 L1。
- 默认 `TruncatingDiscloser` 不实现自适应升级；收到 `ADAPTIVE` 时确定性降为 L0。其 `max_tokens` 不改变该行为。


**参数说明**：
- `query: ParsedQuery` — 提供改写后查询与关键词（L1 据此挑最相关片段）
- `candidates: list[ScoredUnit]` — 最终顺序的候选列表（已融合/重排）
- `units: dict[str, MemoryUnit]` — unit_id → MemoryUnit 的内容查找表
- `level: DisclosureLevel` — L0/L1/L2/ADAPTIVE
- `max_tokens: int | None` — 自适应披露预算

以上是单 unit 披露行为，不承担选子、遍历或树预算。

## 数据结构

### RetrievalQuery

当前字段如下：

| 字段 | 类型 | 默认 | 语义 |
|------|------|------|------|
| `text` | str | `""` | 自然语言查询 |
| `filters` | FilterExpr \| None | `None` | scope 之外的硬过滤；支持 AND / OR / NOT 树 |
| `as_of` | datetime \| None | `None` | valid-time 回溯点 |
| `top_k` | int | `10` | 选根与最终父子结果总数上限 |
| `disclosure` | DisclosureLevel | `L0` | 父结果及后代的请求披露级 |
| `max_tokens` | int \| None | `None` | 展开时为根与后代共享的主字段预算 |
| `with_trajectory` | bool | `False` | 是否返回轨迹 |
| `channels` | list[RecallChannel] \| None | `None` | 覆盖召回通道 |
| `rerank` | bool \| None | `None` | 覆盖重排开关 |
| `include_archived` | bool | `False` | 是否纳入归档 unit |
| `schema_temporal` | SchemaTemporalQuery \| None | `None` | 强类型 Schema 时序查询；未设置时可按配置自动识别时间意图 |
| `extensions` | dict[str, Any] | `{}` | 调用级透传配置；`schema_temporal` 是内核保留键，本地调用可携带运行时对象 |
| `hierarchy_kind` | HierarchyKind \| None | `None` | 单一结构 kind |
| `hierarchy_role` | HierarchyRole \| None | `None` | 父层角色过滤 |
| `span_start` | datetime \| None | `None` | 结构区间起点 |
| `span_end` | datetime \| None | `None` | 结构区间终点 |
| `expand_depth` | int | `0` | 后代最大边深度；0 不展开 |
| `rollup` | bool | `False` | 是否启用后代分数向父传播 |
| `query_context` | tuple[str, ...] \| None | `None` | 可选最近上下文；由 API 从 `Context.extensions["query_context"]` 校验并转换，仅上下文感知改写 parser 消费 |
| `pipeline` | str \| None | `None` | Engine 具名检索流程选择键；None 保留 profile/default 路由。直接调用 Retriever 不解析该键，不进入 `ParsedQuery.extensions` |
| `hierarchy_policy_enabled` | bool \| None | `None` | 可信树策略的请求内快照；API 按 `hierarchy.enabled`（缺省 false）写入，False 表示本次树策略关闭。不是新增的 `MemoryAPI.search` 公开参数 |

### ParsedQuery

| 字段 | 类型 | 语义 |
|------|------|------|
| `raw` | str | 进入检索链路的规范化 query；默认实现会先做保守去噪 |
| `rewritten` | str | LLM 改写后的 query；`no_intent` 时为空 |
| `intent` | str | 意图标签 |
| `tokens` | list[str] | 分词结果 |
| `keywords` | list[str] | 抽取的关键词 |
| `entities` | list[Entity] | 实体（FeatureExtractor NER 抽取，graph 通道召回读本字段做实体扩展；实体反向索引召回**不读本字段**——它读 fulltext L2 文档 `metadata['entities']` 明文，见 [F06](../features/retrieval/F06-entity-recall-channel.md)） |
| `vector` | list[float] | query 向量 |
| `scalar_filters` | FilterExpr \| None | 已规范化的硬前置过滤谓词 |
| `recheck_filters` | FilterExpr \| None | 用户原始硬过滤谓词，供物化后的真源复核 |
| `as_of` | datetime \| None | valid-time 回溯 |
| `time_from` | datetime \| None | event-time 下界 |
| `time_to` | datetime \| None | event-time 上界 |
| `channels` | list[RecallChannel] | 建议启用的通道 |
| `include_archived` | bool | 当前态真源复核是否允许 archived |
| `extensions` | dict[str, Any] | 透传配置 |
| `rewrite_status` | str | 改写状态：`off` / `used` / `fallback` / `no_intent` |
| `rewrite_fallback_reason` | str | 改写回退原因；成功、关闭或 no-intent 时为空 |
| `hierarchy_policy_enabled` | bool \| None | 末尾可选字段；Parser 从 `RetrievalQuery` 原样快照，供数据面和父节点准入区分树策略关闭与直接内部调用未提供快照 |

1. `top_k > 0`，`expand_depth >= 0`；非空 `max_tokens` 必须大于 0。
2. `hierarchy_role`、任一 span、`expand_depth > 0` 或 `rollup=true` 都要求显式 `hierarchy_kind`。
3. span 必须成对出现且 `span_start <= span_end`。
4. 区间采用闭区间相交：节点满足 `node.span_start <= query.span_end AND node.span_end >= query.span_start`；端点相等算相交。没有 span 的节点不匹配有 span 的查询。
5. `hierarchy_kind=HierarchyKind.TIME` 的查询可以省略 query span，此时查询已有 TIME 结构的全部范围；但每个匹配节点自身必须具有有效 span。阻塞 ensure 仍要求 query span 有界。这不改变对 `MemoryUnit.temporal.t_event` 的普通时间过滤。
6. hierarchy 功能关闭时，API 将本次层级类型、角色、结构区间清为空，展开深度归零、上卷关闭；显式树参数同样忽略，再执行普通召回，普通参数与权限约束保持原语义。

| 类型 | 关键字段 |
|------|----------|
| `ScoredUnit` | unit_id / score / channel / evidence: list[ChannelEvidence] / route_roots: tuple[str, ...] |
| `ChannelEvidence` | channel / rank / score / weight / contribution |
| `RetrievedItem` | unit_id / score / content / user_metadata / system_metadata / parent_id / level: DisclosureLevel |
| `TrajectoryStep` | stage / channel / candidate_count / cost_ms / detail |
| `ScoredMemoryUnit` | unit: MemoryUnit / score / channel / evidence / route_roots: tuple[str, ...] |
| `ChannelError` | channel / source / error_type / message |
| `RetrievalResult` | items / trajectory / errors: list[ChannelError] |

### ParsedQuery

`ParsedQuery` 保留既有 `raw/rewritten/intent/tokens/keywords/entities/vector/scalar_filters/as_of/time_from/time_to/channels/extensions`，已包含与 `RetrievalQuery` 同名的 kind/role/span 字段。Parser 不把 hierarchy span 改写成 event-time，也不从 TEMPORAL 通道推导 TIME kind。

`ParsedQuery.extensions["schema_temporal"]` 的规范字典字段如下：

| 字段 | 语义 |
|---|---|
| `mode` | `latest` / `snapshot` / `history` / `range` |
| `event_at` | snapshot 的事件时间点 |
| `event_from` / `event_to` | range 的事件时间半开边界 |
| `event_precision` | `unknown` / `year` / `month` / `day` / `datetime` |
| `knowledge_as_of` | 按 `[t_valid, t_invalid)` 回溯知识版本 |
| `property_names` | 可选的属性白名单 |
| `include_undated` | 是否保留没有 event-time 的属性 |
| `include_archived` | 是否允许归档属性参与 knowledge-time 选择 |
| `fallback_policy` | snapshot/range 选择为空时的 `none` / `full_timeline` 策略 |
| `entity_limit` / `per_entity_limit` | 实体数与单实体 Property 数上限 |

为兼容简单调用，值 `true` 表示使用 `latest`，非空字符串表示相应
`mode`。强类型 `RetrievalQuery.schema_temporal` 以及字典值未显式给出
`knowledge_as_of/include_archived` 时，继承查询的 `as_of/include_archived`。
`latest/history` 默认保留无 event-time 属性，
`snapshot/range` 默认不保留。
扩展解析或时序选择异常时，Retriever 返回 TEMPORAL `ChannelError`，
并使用未经时序选择的已融合候选继续后续链路。

### ExpandRequest / ExpandIssue / ExpandResult（内部契约）

```python
@dataclass
class ExpandRequest:
    root: MemoryUnit
    query: ParsedQuery
    depth: int
    select: Callable[[MemoryUnit, int], bool]  # 披露与共享预算准入
    seen: set[NodeKey] = field(default_factory=set)
    node_limit: int = 1000

@dataclass
class ExpandIssue:
    code: str

@dataclass
class ExpandResult:
    actual_depth: int = 0
    selected_count: int = 0
    visited_count: int = 0
    truncated: bool = False
    complete: bool = True
    issues: list[ExpandIssue] = field(default_factory=list)
```

以上类型不暴露为公开 MemoryAPI 方法。depth 为正整数、node_limit 为非负整数。
actual_depth 是准入后代的最大边深度；空结果为 0。complete=true 表示请求深度内
遍历处理无 issue、无预算/节点上限截断，不保证全库一致性或并发快照。
NodeKey 为 `(org, space, user, agent, session, id)`。issues 不包含被排除子节点的详情。

### 既有结果结构

| 类型 | 精确字段 |
|---|---|
| `ScoredUnit` | `unit_id` / `score` / `channel` / `evidence` / `route_roots` |
| `ChannelEvidence` | `channel` / `rank` / `score` / `weight` / `contribution` |
| `RetrievedItem` | `unit_id` / `score` / `abstract` / `overview` / `content` / `user_metadata` / `system_metadata` / `level` / `parent_id` |
| `TrajectoryStep` | `stage` / `channel` / `candidate_count` / `cost_ms` / `detail` |
| `RetrievalResult` | `items` / `trajectory` / `errors` |
| `SchemaTemporalRetrievalResult` | 继承 `RetrievalResult`，仅在有结构化结果时增加 `schema_temporal` |

不得向既有 `RetrievedItem` 增加 `child_ids` 或把 `content` 改作树容器。

### 枚举

| 枚举 | 值 |
|------|------|
| `DisclosureLevel` | L0 / L1 / L2 / ADAPTIVE |
| `RecallChannel` | DOCUMENT / KEYWORD / VECTOR / ENTITY / GRAPH / TEMPORAL / QMD；QMD 是已注册数据面召回通道，SPACE/HIERARCHY 仅用于诊断 |

### 轨迹

普通链路沿用 `parse/recall/fuse/rerank/resolve/threshold/disclose`（`resolve` 仅在
精排候选非空时记录，`detail` 记 `in`/`out`/`duplicates`/`conflict_dropped`）。Schema
时序选择命中时在 `disclose` 之后增加 `schema_temporal` 轨迹，记录组装后的实体数；
执行失败时记录降级原因并继续使用已融合候选。
层级召回额外使用：

- `parent_recall`：`candidate_count` 记录选中的根数量，`detail.top_k` 记录请求窗口。
- `expand`：每个 root 一步，`detail` 至少记录 `root_id`、`kind`、`requested_depth`、`actual_depth`、`item_count`、`truncated` 和截断原因。

补位路径的 `expand.detail.mode=recalled_children`，不表示执行了 BFS。每个已准入根
均记录一次（含空正文根），`item_count` 只计实际返回的后代，排除重复及空正文；
`actual_depth` 为这些后代相对根的最大真实边距离，无返回时为 0。深度复用上卷校验值，
不新增存储访问；`visited_count` 计实际尝试披露的去重候选，含预算拒绝和空正文。
`cost_ms` 累计该根候选的披露及准入耗时；`estimated_tokens` 保持共享预算累计值。

`stop_reason` 为空表示本轮合法候选处理完毕；`complete=true` 仅针对本轮候选，不保证
全子树覆盖。没有候选时数量/深度为 0、complete=true、truncated=false，不增加错误。
停止时保留已返回数量与深度，并设置 complete=false：

- `top_k_full`：父节点已占满窗口，未准备/检查后代，不增加读取或提供方校验；
  数量/深度为 0，truncated=false，表示跳过而非确认有后代被截掉。
- `top_k_limit`：补位中窗口达到上限且该根仍有未处理候选，truncated=true，不增加 errors。
- `budget_exhausted` / `node_limit`：共享预算或节点上限阻止继续补位，truncated=true；
  触发根保留既有 issue/error，后续仍有候选的根只记录停止原因，不重复增加错误。

逐根 expand 在 child_select 汇总之前记录；父节点预先占满窗口时只记录逐根跳过原因。
BFS 路径保持原有统计与遍历语义。`with_trajectory=false` 时 `RetrievalResult.trajectory=[]`；
错误仍按既有规则返回。没有独立的公开 expand 接口。

#### trajectory 统一实现（已实现，F11）

公开步骤列表及开关保持不变。common.trace 负责请求作用域、事件收集、预算、截断及
可嵌套的捕获区间 / 非破坏性局部快照，检索层负责将带内部投影元信息的阶段事件转换为
TrajectoryStep；common 不导入 retrieval 类型。检索阶段不再独立维护 trajectory 列表。
事件保留独立 stage / channel / candidate_count / 原精度 cost_ms / detail，不能通过
将 detail 摊平到通用 data 后反推兼容字段。

with_trajectory=true 必须在检索调用边界保证可用 buffer；复用已有作用域，或建立临时
作用域，调用结束投影后恢复增强 / 关闭临时作用域。noop / log 不能抑制显式轨迹请求；
临时 buffer 不隐式开启日志或通用 trace 响应。仅投影本检索区间的阶段事件，不包含
无关业务节点、包装 span 或普通 debug 明细。是否输出通用 trace 与 trajectory 分开控制。

多模态须传播线程上下文并记录分支降级和最终融合，轨迹保持原分支顺序及 detail.branch；
跨空间按既有优先级合并。内部子检索共享根捕获区间预算，不重复投影，不按并发完成顺序
改变兼容列表的编排顺序；共享节点容器的计数和挂载须并发安全。

默认限制及 globals 的 null 语义见 S07；限制后的记录同时用于两种视图，不另留无界列表。
本次检索区间若丢弃 N 个节点，末尾增加一个不占预算的 trace_truncated 步骤，字段为
channel=None、candidate_count=0、cost_ms=0，detail={"reason":"max_nodes","dropped":"N"}；
多分支只汇总一次。字符串保留截断标记，设置对应限制为 null 才取消限制。
设计、使用示例和验收计划见 [F11-new-trace.md](../features/common/F11-new-trace.md)。

## 错误语义

| 异常 | 场景 |
|---|---|
| `ValidationError` | 深度、预算、span 或 kind/role 组合非法；root kind 不匹配 |
| `NotFoundError` | 展开 root 不存在或不在请求 scope |
| 树开关关闭 | API 忽略树参数并执行普通召回；不因传入合法树参数抛 PolicyError |
| `BackendError` | 召回或点读后端失败，且不能按 issue 规则局部处理 |

## 实现注册机制

```
jiuwen_memory/retrieval/<算子>_impl/
    __init__.py             # 重导出实现类
    <impl_class_snake>.py   # 具体实现 + 尾部 @XxxProducer.register("name")
```

各 Producer：`QueryParserProducer` / `FuserProducer` / `SecondaryScorerProducer` /
`SelectorProducer` / `ContentPackerProducer` / `DiscloserProducer` / `RetrieverProducer`。
注册由 `retrieval.bootstrap.register_operators` 统一触发。`RecallerProducer` 归存储层
（`storage/domain_store_impl/recaller.py`，注册随 `storage.bootstrap.register_backends`
触发）；YAML 命名空间仍是 `recaller`，配置写法不变。

multi-channel 增量的具名实现均由对应实现包的 `__init__.py` import 触发注册：
`RetrieverProducer` 的 `multi_channel_scheme_v1`、`SelectorProducer` 的
`multi_channel_dual_stage`，以及 common `RerankerProducer` 的
`multi_channel_rearrangement`；QMD recaller 的 `multi_channel_qmd` 见 S06。
这些名字是注册 target，不是单次请求可任意拼接的阶段列表。

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S02-memory_api | MemoryAPI.search → Engine → 本层 Retriever |
| S03-control | Engine.recall 委托本层 Retriever |
| S05-construction | 本层消费构建层产出的内容索引、Schema 时间字段和 Entity → Property 反向索引 |
| S06-storage | Retriever 经 `StoreManagerProducer.resolve` 取全局 manager 并持其 `domain_store()`；`Recaller` 契约、实现与装配全在存储层数据面（`domain_stores.<name>` 的选择键 → `for_manager` 组装），本层不持有召回路 |
| S07-common | 复用 Tokenizer/Embedder/FeatureExtractor/LLM/Reranker |
| S08-config | Schema TemporalEntity 装配门、自动启用及调优参数；其他能力开关与 rerank/embedder 晚绑定经 ConfigSource |
| architecture.md §8 | 检索链路设计 |

### 时间边界解释

查询时间边界与索引字段共用 S07 的时间口径：无时区 datetime 按 UTC 解释，
有时区 datetime 保持实际时刻；不得通过服务器本地时区生成 epoch 值。
valid-time 真源复核及有事件时间的边界比较也使用该规则，避免混合时间表示抛错。
保留既有 `in_event_window` 对未知/无时区事件时间的宽松兜底，索引前置过滤与显式
FilterExpr 复核仍按统一时间投影判定；不改变未知时间哨兵和半开区间边界。


## 普通召回与生成父节点

普通召回在索引 top-k 前排除 TIME 的 time_span/scene/event，并在真源物化时
独立复核。Snapshot 与无结构记忆保持原有召回行为；get/list 点读能力不受此规则影响。
显式 kind 查询使用活动结构、可选角色及结构区间条件替代普通父隔离，仍复核本体。

结构查询的真源复核保留微秒精度，索引毫秒投影只负责前置筛选。
valid-time 起点为空表示无下界：前置使用 NOT(t_valid > as_of)，真源按半开区间复核。


## 分阶段检索与可选 pipeline 契约

`Retriever.retrieve(scope, query)` 保持不变。`StagedRetriever` 是可选的中间 ABC，
声明下表阶段，`retrieve` 仍抽象，由实现提供编排。非分阶段、组合型插件无需实现这些阶段。
阶段签名为 `(self, state: RetrieveState)`；除 `parse -> bool`、
`finalize -> RetrievalResult` 外均返回 None。state 是插件扩展契约中的内部调用态，
不进入 API 序列化；每次调用独立创建，不保存在共享 retriever 上。

| 步骤 | 前置条件 | 完整业务写集 |
|---|---|---|
| validate | 输入已创建 | hierarchy |
| parse | hierarchy 就绪 | parsed（kind/role/span/extensions/as_of）；无意图返回 False |
| build_filters | parse=True | parsed.scalar_filters/recheck_filters/include_archived，user_filters |
| select_channels | parse=True | channels |
| plan_budget | 校验通过 | recall_k，budget_n |
| recall_and_fuse | 过滤、通道、预算就绪 | candidates（融合序），errors |
| cut_to_budget（state 辅助） | 融合之后、精排之前 | candidates，recalled_children；run.fused_count |
| rerank | 预算截断完成 | candidates，calibrated |
| rollup | query.rollup=True；精排后阈值前 | candidates，rolled，errors，parsed.hierarchy_role |
| threshold | 最终候选分已生成 | candidates |
| select（PipelineRetriever 可选阶段） | 阈值之后、top_k 之前 | candidates（选取顺序和条目副本） |
| cut_to_top_k（state 辅助） | 阈值与已配置的选取之后 | final |
| pack_content | parse=True 且 final 已截断；内容打包已启用 | final（子集筛选与非破坏性正文压缩） |
| disclose | final 就绪 | items |
| build_result（state 辅助） | 披露完成 | result |
| expand | query.expand_depth>0；result 就绪 | result |
| finalize | 普通 result 就绪 | 返回结果，不修改 state 字段 |

`PipelineRetriever` 在 threshold 与 cut_to_top_k 之间另有可选步骤 `secondary_rank`（次级排序，
见上文 SecondaryScorer）：前置条件为 parse=True 且阈值已应用，写集仅 candidates（只重排、
不增删）。`secondary_rank` 不是 `StagedRetriever` 的抽象阶段，其他分阶段实现无须提供。

`pack_content` 是 `StagedRetriever` 的可选阶段（见上文 ContentPacker，非抽象，其他分阶段实现无须提供；
默认实现不改 final，只记录 `skipped=not_supported`）：写集仅 final。
启停由编排层判断：`RetrievalQuery.content_pack` 优先，未设置时取 `content_pack_enabled`，
仅启用时调用该阶段，与 `rollup` / `expand` 的条件调用同构；只覆写本阶段的变体无须重复开关判断。请求级
`RetrievalQuery.content_pack_keep_count`（经 search `Context.extensions["content_pack_keep_count"]`，
不进 globals）为 true 时不得减少候选条数，轨迹以 `keep_count` / `suppressed_drops` 标识业务抑制删条。

所有阶段可向 run 追加轨迹；输入 scope/query/run 引用只读使用。
状态创建不输出 start 日志；validate 成功后才调用 log_start，disclosure 使用枚举 value，
非法输入不得因日志格式化而改变校验异常。三个 state 辅助方法是固定
语义，不是可替换算子；自定义编排仍须满足前置条件，由契约测试验证，不声称运行时禁止跳过。
parse 短路时 parsed 可为空，返回带已有轨迹的空结果。其余产物初始为 None、空列表或零值；
calibrated=False、rolled=None。RollupResult 是共享阶段数据，不依赖具体上卷实现。
`RetrieveState.property_recall` 保存已启动的 Schema Temporal Property Future；末尾扩展槽
`multi_channel_state: Any = None` 只保存 multi-channel 变体的请求局部中间态，普通 pipeline
保持 None，不得把这些状态放到共享 retriever / reranker / selector 实例上。

预算截断后、精排前保存 recalled_children 快照；精排不得原地修改快照中的候选。
TIME 父角色上卷展开时，即使快照为空也须调用 keep_recalled 标记已准备完成。
expand 先创建 PreparedRetrievalResult；defer_expansion=True 时直接交跨空间层完成展开，
不调用 finalize。否则完成展开，恢复普通结果后才进行 Schema 等后处理。

`RetrievalQuery.pipeline: str | None` 是控制层选择键，与 DomainStore 的
`RetrievalPipeline` 三种物理执行路径无关。直接调用 Retriever.retrieve 不解析该键，
仍使用当前实例；选择发生在 Engine。API 消费保留扩展键，不传入 ParsedQuery.extensions。
具名流程可配置固定包含或排除类型；控制层在鉴权和召回前与请求过滤做外层 AND，
使用规范字段 system_metadata.memory_type。配置边界覆盖普通检索、树后代和职责视图
的真源读取。显式类型范围允许经验时拒绝跨空间请求，避免破坏单空间的选取配额。

`Retriever.query_parsers() -> tuple[QueryParser, ...] | None` 是可选依赖声明：
None 表示未声明；声明时返回稳定、真实的已注入 parser 实例，不得在查询中构建依赖。
组合实现经子组件公共方法汇总，不得读取私有字段。显式配置非空可选 pipeline 白名单时，
默认 retriever 和每个白名单成员必须声明非空 parser 集合，且所有成员均为同一个实例；
不满足则装配失败。未启用白名单的旧插件不因缺少声明被拒绝。
这项检查只证明查询侧共享，默认 parser 与构建侧 tokenizer/embedder 的一致性仍由既有装配契约负责。

选择器在 with_trajectory=True 时加入首个 pipeline step，detail 为 name/source。
source=query 时 name 为白名单公开名，source=profile 时为 profile 名，source=default 时为
默认路由标识 default；后两种不是白名单存在性声明。检索直接调用的阶段轨迹不增加此 step。

### multi-channel 变体的请求契约

注册名 `multi_channel_scheme_v1` 的 Retriever 复用 `PipelineRetriever` 的请求生命周期，
但由公共 builder 的 `reranker_override` / `selector_override` 固定注入
`multi_channel_rearrangement` 与 `multi_channel_dual_stage`，并传入策略及 discovery
配置。普通 pipeline 仍使用原有可选 overlap/其他 Reranker 与 experience Selector。

- 显式 `channels=[]` 仍是非法输入；其他 channels 覆盖不会改变该变体的 KEYWORD /
  VECTOR / QMD 三路。最终融合批次固定为 `memory_page_bm25`、`qmd_consensus`、
  `dense_leaf`，每个来源从 1 独立排名并以 k=60 贡献 RRF；同 id 的 evidence 与
  `route_roots` 合并。L0/L1/L2 等同一通道的层级入口不得另算为第四个独立来源。
- 策略、预算、初始排名、可见单元和文本分析缓存只存于本次
  `state.multi_channel_state`。`plan_budget` 写当前 route/discovery 上界与 precut
  预算，默认值和计算公式见 [F16](../features/retrieval/F16-multi-channel-scheme-v1.md)。
- 候选 id 经 DomainStore 有界点读，结构子边按需懒加载，不枚举整个 Scope。仅
  KEYWORD 可在 `hierarchy_policy_enabled is not False` 且本次 hierarchy 未启用时
  使用本地父根复核，省略普通 TIME 生成父排除；VECTOR/QMD 始终执行完整
  `is_retrieval_candidate` 复核。父根只用于物化可见叶及保留 route root，进入初始
  排名的候选必须是无 `child_ids` 的最终叶。树展开时点读确认缺失的 root 记
  `missing_root_count` 并缓存空结果，缺失 child 记 `missing_child_count` 且只跳过
  该边；其他分支继续，共享缓存命中不重复计数。环、超过深度/节点上限、真实读异常
  及 `PlaintextDataError` 继续抛出，不得伪装成缺失节点；具体请求诊断和 QMD 日志
  字段见 [F16](../features/retrieval/F16-multi-channel-scheme-v1.md)。
- rearrangement 在 common 的请求局部 ContextVar 中读取准备好的特征和分数上下文，
  返回与输入同序的分数；Retriever 校验数量和有限性，但不按这些分数重新排序，
  也不调用普通 `Reranker.resolve`，并设置 `calibrated=False`。threshold 与
  secondary_rank 在该变体中为记录跳过原因的 no-op，最终由 dual-stage Selector
  先选 head、再从剩余 id 选不重复的 tail。Selector 要求候选集合与准备集合一致。
- 当前 `dense_scores` 为空且准备选择时允许 dense 分数缺失；缺失 dense 值不提供
  dense 加权。该路径不表示已读取存储向量并完成 chunk→unit 余弦计算。
- `expand_depth>0` 或 `rollup=true` 抛 `UnsupportedCapabilityError`，capability 为
  `hierarchy_composition`；显式 shards 抛同类错误，capability 为
  `sharded_multi_channel_reads`。普通 pipeline 的展开、上卷和分片语义不变。
- Property 直达 Future 在三路召回前启动并保存在 state；该变体没有覆写 `finalize`，
  仍继承 `PipelineRetriever.finalize` 的 join、Schema Temporal 与结果处理。

## 职责关系视图

`RoleView` 是独立 RetrievalOperator，Producer 命名空间 role_view，算子类型 ROLE_VIEW，角色模式装配。它由 `search` 的接续参数（`duty` / `task_id` / `anchor` / `view_budget`）触发，结果以 `RetrievalResult.paths` / `gaps` / `view_meta` 与 `RetrievedItem.view` 可选字段返回（schema `role-view/2`）；三者均缺省时 search 行为不变，接续模式下不展开关系并返回非阻断 `relation_expansion_disabled` gap；与跨空间 `spaces` 同传返回 ValidationError。输入视图查询与已授权读回调，注入图查询、关系真源解析及启动关系目录；不读取产品身份。任务背景、明确 anchor 优先；语义经验仅为独立候选，不能虚构连边。按类型/方向/优先级有界展开，逐边回查 Registry KV 关系头核对当前关系（边属性存 relation_id 与 revision；提交连接停用或隔离时视为不可用），以及端点和证据，返回路径与结构化 gaps。所有职责保留反证和前置条件检查，未知职责报错。共享总预算和保守覆盖语义见 [S11](S11-cross-agent-continuity.md)。

## 脱敏记忆的召回约束

启用隐私后，配置为 `redact` 的片段在索引、召回、重排和披露中使用脱敏表示；API 在送入
查询处理前按同一策略保护查询文本及 `query_context`。通过人的二次认证也不改变 RetrievalQuery、DisclosureLevel 或召回权限。
原文恢复仅发生在独立用户界面，在正常资源判权后生成当次展示文本，不写回检索或 Agent 上下文。
原值精确检索及通用原文 recall 不在本轮支持范围；能力与 allow 豁免边界见 S10。
