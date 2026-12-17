# Agent Memory Retrieval（检索层）

**规约文档**：[S04-retrieval.md](../../docs/specs/S04-retrieval.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。

混合检索的完整链路编排：查询理解 → 按 Storage 首选路径执行 recall/get/rank → 精排 →
相关性阈值 →（可选）选取 → 渐进式披露 → 返回 + 检索轨迹。rank 只指 Fuser，Reranker 保持
独立阶段；选取（Selector）是相关性过滤后、top_k 截断前的名额分配阶段（F10 经验记忆），
对话记忆检索不配置、链路行为不变。

**单路召回不在本层**：`Recaller` 契约与实现在 `storage/domain_store_impl/`——它是
`CompositeDomainStore` 的内部件，本层只经数据面的 `recall`/`recall_and_get`/`retrieve`
拿结果，不持有也不装配召回路（F07）。

## 模块地图

| 文件 | 职责 |
|---|---|
| `role_view.py` / `role_view_impl/bounded.py` | 职责视图接口/Producer 与有界关系展开实现：单/多职责（duty 列表）逐职责边判定、带剩余深度的路径状态与支配、跨职责路径、`matched_duties`/`valid_duties`/`common`/`duty_coverage`，保留证据路径与缺口；经验条目按 candidate/supported_in_conditions/needs_review/refuted 流转。由 search 的接续参数触发，结果经 `Continuity.view_result` 归一化后写入 `RetrievalResult.paths/gaps/view_meta` 与 `RetrievedItem.view`，角色模式装配；关系从 Registry KV 关系头回查 |
| `base.py` | RetrievalOperator 基类：所有检索层算子的自描述契约 |
| `types.py` | 检索对外类型；Storage 共用的 ParsedQuery/候选/错误类型从 common 重导出 |
| `cross_space.py` | 跨空间检索的取数上界（`allocate_quota`）与结果合并（`merge`）；不访问存储、不调模型的纯函数，与算子并列而非算子，不进工厂 |
| `query_parser.py` | QueryParser 接口：查询理解（去噪/改写/分词/实体/向量化/时间解析） |
| `fuser.py` | Fuser 接口：多路融合排序（重排由 common `Reranker` 独立阶段承担） |
| `content_packer.py` / `content_packer_impl/` | ContentPacker 接口/Producer 与三档无模型自适应实现（`AdaptiveContentPacker`，F15）：`pack_content` 在 `StagedRetriever` 以可选钩子声明（非抽象）；Top-K 后按预算筛选与正文压缩；请求级 `content_pack_keep_count` 可禁止删条；内置 target 登记于 `egress._BUILTIN_LOCAL` |
| `discloser.py` | Discloser 接口：渐进式披露（L0 摘要/L1 片段/L2 全文） |
| `selector.py` | Selector 接口：选取——相关性过滤后、top_k 截断前的名额分配（F10 经验记忆；对话记忆不配置）|
| `retriever.py` | Retriever 接口与 Producer；完整链路入口及可选 query_parsers 依赖声明 |
| `trace_projection.py` | 统一阶段记录到 TrajectoryStep 的有界投影、截断步骤与延迟展开记录；保留 detail 和原精度 cost_ms |
| `staged_retriever.py` | StagedRetriever 抽象阶段与请求独占 RetrieveState / RetrieveRun；不提供 retrieve 编排；`RetrieveRun.record` 只写统一 trace 事件与独立投影字段 |
| `query_parser_impl/` | QueryParser 实现目录（simple_query_parser / sanitize / time_parse，绝对日期复用 common 解析并按粒度生成时间窗） |
| `fuser_impl/` | Fuser 实现目录（rrf【默认】/ weighted_rrf / score_max）+ `layered_merge` 分层归并前处理；`secondary_scorer/` 子目录是次级排序算子（`SecondaryScorer` 接口 + `default` 分带实现，非 Fuser） |
| `discloser_impl/` | Discloser 实现目录（structured / truncating） |
| `selector_impl/` | Selector 实现目录（experience：复现要求 → 排序分 → 探索名额 → 按能力分组；效用部件读 `common/experience.py`；`multi_channel_dual_stage_selector.py` 是请求局部 head/tail 两阶段选择器，注册名 `multi_channel_dual_stage`）|
| `retriever_impl/` | Retriever 实现目录；pipeline 经 `StoreManagerProducer.resolve` 取全局 manager 并持其 `domain_store()`；`multi_channel_scheme_retriever.py` 注册 `multi_channel_scheme_v1`，实现固定三路来源、请求局部特征、rearrangement 与 dual-stage 选择；multimodal 组合原生、CLM、ELM 三个过滤分支并执行 RRF 融合 |
| `schema_temporal/` | 只读 Schema TemporalEntity 视图：双轴查询、实体/Property 双路、实体内裁剪、邻居扩展与最终 Source fallback；正式输出为每 Entity 一个结果 |
| `bootstrap.py` | 统一触发所有检索算子注册 |

## 检索链路

```
1. QueryParser.parse(query) → ParsedQuery
     ↓ 结构化查询（tokens/keywords/entities/vector/scalar_filters/channels）
2. ParsedQuery.raw 为空时短路返回空结果
     ↓
3. 根据 DomainStore.preferred_retrieval_pipeline 选择：
     ↓ recall → 去重 id 点读 → 恢复分入口候选
     ↓ 或 recall_and_get → 物化候选
     ↓ 或 DomainStore.retrieve(scope, parsed, fuser) → 已融合候选
4. Fuser 前完成真源复核，再对 ScoredMemoryUnit 做分层归并和跨通道融合
5. 截断精排预算 budget = fused[:max(rerank_max, top_k)]
     ↓
6. 可选 Reranker 用 `ParsedQuery.rewritten` 精排（记 calibrated 标志；fallback/off 时该值即 sanitized raw）
     ↓
6b. 可选 `Reranker.resolve` 语义去重 + 冲突消解（锦上添花；失败降级 keep_all，轨迹记 degraded；复用精排 score 不二次打分，送 LLM 候选受条数上限 + 总字符预算约束，被截断候选只保留不丢）
     ↓
7. 相关性阈值：绝对 min_score（仅校准路径）+ 相对 ratio（校准/未校准两路，默认关闭）
     ↓ + min_results 从正分候选兜底回填（结果数可 < top_k）
     ↓ + 可选次级排序（secondary_rank_enabled，globals 或 retriever params，默认关）：SecondaryScorer 带内按重要度/时效 tie-break
8. 截断 top_k
     ↓ + 可选内容打包（content_pack_enabled，globals 或 retriever params，默认关；RetrievalQuery.content_pack 可单次覆盖；请求级 extensions content_pack_keep_count 禁止删条）：ContentPacker 对 K 条候选筛选与压缩（expand_depth>0 时跳过）
     ↓
10. Discloser.disclose(...) → list[RetrievedItem]
     ↓ 按层级加载内容（L0/L1/L2）
10. 可选 Schema TemporalEntity（最终普通结果作 Entity seed，Property 独立召回）
     ↓ 组装、实体内裁剪、直达 Property 回融、时间线邻居和 Source fallback
     ↓ Property 直达召回在 parse 阶段后并行提交，disclosure 后 join；时序组装位置不变
→ RetrievalResult（items + trajectory + errors）
```

## L0/L1 分层召回 + 三层披露

L0/L1 分层检索在 content（L2）之外，额外召回预生成的概要（L0）/片段（L1），三层并行召回 + 融合 + 三层一次性披露。详见 `docs/features/common/F01-memory-layer.md` §6；融合策略与分层归并见 `docs/features/retrieval/F04-score-max-fusion.md`。

**构建侧**（已就绪）：`LayerAnnotator` 对长 content 产出 `unit.layers.l0`/`l1`，`VectorIndexBuilder`/`FulltextIndexBuilder` 对非空 layers 整段 embed 建独立分表（`vector_store.layers_l0/l1`、`fulltext_store.layers_l0/l1`）。向量 record id 为 `{unit_id}-layer-l0/l1`，全文 document id 为 `{unit_id}:l0/l1`。

**召回侧**：复用 `VectorRecaller`/`KeywordRecaller` 加 `layer` 参数（l2/l0/l1），注册 `vector_l0/l1`/`keyword_l0/l1` 具名实例，查对应分表 store。`layers_index_enabled` 开时（回退 globals）接入——store 为 None 时 recall 返空（该层未配，向后兼容）。同通道不同层级，Fuser 按 unit_id 聚合：**同通道多层命中一律取 MaxP（最高分）**（F01-memory-layer §6.3）。分层是同通道的多个索引入口，不是独立信号源——按多路处理会让分数偏向"有 layers 的 unit"，那是索引覆盖差异而非相关性差异。三层 store 必须使用同类后端、同一分词/度量配置，并统一满足「分越大越相关」。归并由 `fuser_impl/layered_merge.py` 统一前置，三个 Fuser 实现共用；未启用分层时为恒等变换。跨通道如何合并则取决于所选 Fuser：默认 `rrf` 按名次倒数累加，`weighted_rrf` 加通道权重，可选 `score_max` 取通道归一化分的最大值。

**披露侧**：`RetrievedItem` 三层一次性填充——`abstract`(L0) / `overview`(L1) / `content`(L2)，优先用 `unit.layers.l0/l1`（空则回退截断/取窗兜底）。调用方按需取用：紧预算用 abstract，中等用 overview，全文用 content。`level` 标本次披露主层级（ADAPTIVE 按 max_tokens 选）。

## 行为铁律

绝对日期及相对日、周、月、年查询默认采用部署进程的本地日历，各边界分别换算为 UTC。自动时序检索回退识别的相对日历窗口、绝对日期和年月范围与自动查询的日、月、年精度属性共用部署本地日界。显式时序查询保留原始时间边界。

- **明文拒绝不可降级**：扩展、rollup、多模态及 Schema Temporal 的容错分支必须继续传播 PlaintextDataError，由 API 返回明确错误，不吞成缺失节点或成功空结果。
- `SimpleQueryParser` 的改写与查询向量化捕获点原样传播 OpenAI SDK `RateLimitError`；改写捕获点将 `upstream_status == 429` 的 `LLMServiceError` 转为领域 `RateLimitedError`。普通改写故障回退原 query，普通向量化故障保留词法召回。

0. **metadata 过滤不跨命名空间**：`user_metadata.<key>` 和
   `system_metadata.<key>` 从对应真源字段复核，不 fallback。`RetrievedItem` 同时附带
   两个命名空间，调用方按接入形态决定是否暴露系统字段。

1. **scope 是独立轴**  
   `scope: Scope` 作为 `Retriever.retrieve` / `Recaller.recall` 的显式第一入参贯穿全链路，不随 `RetrievalQuery` 携带、也不混进 `filters`。query 是"找什么"，scope 是"在谁的范围内找"。

2. **读写同一套共享插件**  
   `QueryParser` 必须与构建侧使用同一套 Tokenizer/Embedder/FeatureExtractor，保证同词表/同向量空间。由装配层（build_kernel）保证同一 Producer 的同一 name 返回同一单例。

3. **query 原文先规范化再召回**
   默认 `SimpleQueryParser` 在分词、向量化和时间解析前做保守去噪，剥除 UTC 时间戳与 `Sender (untrusted metadata)` 等上游包装噪声；`ParsedQuery.raw` 是进入检索链路的规范化文本。清洗后为空时，`PipelineRetriever` 必须在召回前短路返回空结果。
   LLM 改写默认关闭；显式开启后把 sanitized raw 与 API 边界传入的 typed `query_context` 交给 strict JSON 改写任务。非空 `rewritten` 驱动软召回与 Reranker 精排；显式 null 表示 no-intent，产出空软信号并在 DomainStore 前短路；解析失败或模型异常回退 sanitized raw。硬过滤、`as_of` 与 event-time 窗不被 LLM 输出或上下文改写。parse/rerank 轨迹记录 `off/used/fallback/no_intent`、fallback 原因和 rerank query source，不记录 query、上下文或模型输出。

4. **通道到物理 Store 非 1:1**
   一路可对应一个 Store（如 VectorStore），多路也可合到一个 Store（如 FusionStore 同时支持向量+关键词），TEMPORAL 通常是叠加在其他通道上的时间过滤。

5. **scalar_filters 与软召回信号分离**
   `ParsedQuery` 中 `scalar_filters`（硬前置过滤）与 `tokens/keywords/entities/vector`（软召回信号）不能互相折叠。前者决定"先排除什么"，后者决定"召回什么"。

6. **双时间轴独立**
   `as_of`（valid-time 回溯点，问"T 时刻哪个版本有效"）与 `time_from/time_to`（event-time 范围，问"事件发生在何时"）是两条独立时间轴，不可混用。

7. **生产过滤必须先于 top-k**
   Milvus / Elasticsearch / pgvector 必须在 limit 前完整下推系统谓词与用户 FilterExpr。
   UnitReader 复核只能防错召，不能找回已经被 top-k 截断的真实命中。

8. **UnitReader 复核保持字段形态**
   标量上的 `EQ` / `IN` 与数组上的 `CONTAINS` 不得互相退化；标量
   `CONTAINS`、数组 `EQ` / `IN` 均判否，否定算子按对应正向谓词取反。

9. **系统谓词以外层 AND 合并**
   lifecycle / valid-time / event-time 谓词不得摊平进用户表达式；用户 OR/NOT 不能稀释
   系统边界。历史 as_of 使用 `[t_valid, t_invalid)`，开放 t_invalid 依赖索引哨兵。

10. **Discloser 只做内容塑形**
   候选记忆单元已由 Retriever 经 UnitReader 点读、有效性过滤、（可选）重排后给定。Discloser 不再做点读/过滤/重排，只按 level 截/取内容产出结果。

10a. **次级排序只做带内 tie-break**
   `SecondaryScorer` 是独立算子（`RetrievalOperatorType.SECONDARY_SCORER`），不是 Fuser；
   `PipelineRetriever.secondary_rank` 步骤在阈值（及 rollup MaxP）之后、top_k 之前执行，默认关闭。只在
   `calibrated=True`（精排成功）路径生效——RRF 融合分量纲下绝对带宽会把全部候选并成
   一带。默认实现按带首锚定分带（带宽 ≤ `score_band`），带间严格保持相关性顺序；
   算子只能重排、不得增删候选，违约或抛异常时保持原顺序并记 `secondary_rank` 错误 step。

11. **Schema TemporalEntity 只读但正式返回**
   临时视图不持久化，所有 Property/Source 必须先经过点读和生命周期复核。
   每个 Entity 可投影为一个 `RetrievedItem`，结构化视图仅写入
   `SchemaTemporalRetrievalResult.schema_temporal`；普通结果无此字段。其 id 是 Entity id，不得伪装成可点读的
   MemoryUnit。必要 Source fallback 仍保留真实 MemoryUnit id。

12. **Schema TemporalEntity 保持两条时间轴**
   `knowledge_as_of` 只选择 `[t_valid, t_invalid)` 内可知的版本；
   `event_at/event_from/event_to` 只选择事件时间。年/月精度使用区间，
   不将 Source message time 伪造为 `t_event`。

## 与其他子目录的边界

**本模块管**：
- 查询理解（QueryParser）
- 多路召回结果的编排消费（Retriever；单路 Recaller 归 `storage` 数据面）
- 融合与重排（Fuser）
- 渐进式披露（Discloser）
- 选取（Selector，F10 经验记忆的名额分配）
- 检索轨迹记录（TrajectoryStep）
- 只读 Schema TemporalEntity 候选选择（不创建或持久化新记忆）

**不管**：
- 鉴权（归 `api`）
- 记忆写入/演进（归 `construction`）
- 单路召回与其装配（`Recaller` 归 `storage/domain_store_impl/`）
- 存储实现（通过注入的 Store 抽象间接调用）
- Tokenizer/Embedder/Reranker 实现（消费 `common` 注入的实例）

## 本地约束

1. 所有 Operator 必须实现 `operator_type()` 和 `health()`（继承自 `RetrievalOperator`）。
   `RetrievalOperatorType` 不含 `RECALLER`——单路召回不是本层算子。
2. 算子实现通过 `@XxxProducer.register("name")` 自注册。
3. Retriever 内部 UnitReader 点读后必须复核 lifecycle、valid-time、event-time 和完整
   FilterExpr；当前态也须按当前 UTC 时间检查 `[t_valid, t_invalid)`。
4. `extensions` 默认透传：RetrievalQuery.extensions → ParsedQuery.extensions。
   `schema_temporal` 是内核保留键，仅在 `globals.schema_temporal_enabled=true`
   时解析；支持 `true`、模式字符串或规范字典。其余 key 依旧透传给自定义
   Recaller，内核不解释。
5. 显式空 `channels` 无效；`RetrievalQuery.channels=None` 时优先使用
   `QueryParser` 建议的通道，parser 未给出建议时再由 Storage 使用已配置入口。
   部分通道失败返回 items 与 `ChannelError`，全部选中通道失败抛
   `StorageRetrievalError`。
6. Fuser 接受物化候选并保持 MemoryUnit 与 evidence；读取前只允许对 id 去重，不得合并
   多通道候选。Fuser 不执行 Reranker。
7. `PipelineRetriever` 的生产装配必须经 `StoreManagerProducer.resolve` 取全局 manager，构造
   持其 `domain_store()`（keyword-only `domain_store=`）；Retriever 不持有召回路——
   `CompositeDomainStore` 的 Recaller 由 `for_manager` 在 manager 装配期按
   `domain_stores.<name>` 的选择键同步组装，非 Composite 实现自带检索路径、无需 Recaller。
   手工/测试接线用 `CompositeDomainStore.bind_recallers`。
8. `MultimodalRetriever` 只组合已注入的基础 Retriever，不得直接依赖 `KvProducer`、
   扫描 KV 或识别具体存储后端。原生、CLM、ELM 分支分别检索；无视频记忆时两个视频
   分支自然为空，再按 RRF 融合并截断到请求的 `top_k`。各分支已返回的 `ChannelError`
   按原生、CLM、ELM 顺序汇总到 `RetrievalResult.errors`，不受轨迹开关或结果截断影响。
10. Schema TemporalEntity 选择器只在普通 Reranker、阈值、top-k 与 disclosure 完成后运行。
   最终普通结果只提供 Entity seed；Entity 索引与直达 Property 路径独立，直达 Property 不受 Entity 名额截断，
   并扩展同实体、同属性前后 `property_extension_step` 条（`default_property`
   除外）。各实体独立截断，不使用全局 `break`。Source fallback 只保留
   普通融合候选中尚未被直达 Property 充分覆盖的 Source，
   不将整个 Scope 平铺到候选。

9. 查询时间边界的 epoch 投影复用 common/time_utils.epoch_ms；真源时间比较复用 as_utc。
   内容压缩识别本地零点对应的日期前缀，仅剥离同日冗余文本，保留真源时间。
11. `Selector.select` 不原地修改入参（存储后端返回的可能是缓存中的同一对象）；
   改写条目（如经验条目的 usage_ref）必须换条目副本，`PipelineRetriever` 接线处
   据此重建 units 字典，副本才能进披露与返回结果。Selector 不依赖 construction
   ——效用部件经 `common/experience.py` 共用（`test_experience_layer_boundary.py` 双重固定），
   `selector_enabled` 缺省关闭，未配置时链路行为不变。



### 普通召回的树父隔离

`predicate_builder.build_hierarchy_filters` 对无 kind 请求复用普通父隔离；显式 kind
则下推结构状态、角色与闭区间条件。common 的 is_retrieval_candidate 在真源层复核。
不得仅做返回后过滤，否则父节点会抢占普通叶的候选名额。

12. 检索层忠实透传调用方传入的 `state.scope`，不在管线内部隐式改写 Scope（空间级跨主体召回由上层显式传入经入口 PEP 鉴权的 `Scope(org, space)`，底层存储解释口径见 S06）；检索物化回读（`RECALL_GET_RANK` / `schema_temporal`）直接调用公共契约 `DomainStore.get_for_recall`（不做 `getattr` 探测；文档模式全链路闭环，非文档模式 KV `UnitReader` 仍按五维分桶）。

### 显式层级召回

- PipelineRetriever 保真传递 kind/role/span，不依赖自定义 Parser 识别新字段。
- 结构条件与用户条件以外层 AND 合并；结构时间索引使用 tree_span_start/tree_span_end。
- recall/get/rank、recall_and_get/rank 和 retrieve 三路都复核本体；索引旧值不能授权命中。
- Discloser 优先使用 ScoredMemoryUnit 自带本体，避免跨完整 Scope 的相同 id 覆盖；
  普通查询不披露父引用，显式层级请求的 parent_id 来自 HierarchyRef。
- MultimodalRetriever 尚不支持层级组合，显式拒绝，不静默退回普通多模态搜索。

### 上卷与展开

- `retriever_impl/hierarchy_rollup.py` 在融合/精排之后、阈值/top_k 之前上卷；父与后代
  共用评分池。MaxP 取最大值，不累加，不为新准入父伪造通道证据。
- `expander.py` 定义内部只读契约；`expander_impl/default_expander.py` 只使用注入的
  同源 DomainStore，按完整 Scope 和有序父子边 BFS，不扫描、不写树。
- `expansion.py` 在单空间或跨空间全局选根后统一分配披露预算和节点上限；
  PreparedRetrievalResult 只在内部传递，不序列化、不直接返回公开调用者。
- 越权 Scope 在点读前拒绝；kind、状态、双向引用、区间覆盖和可见性逐边复核。
  缺节点、坏结构、读失败及截断用 HIERARCHY 诊断表示，不泄露被排除内容。
- 请求带 `extensions["shards"]` 时点读改走 `DomainStore.get_in_shards`：缺失记
  `missing_child`，存在但不在选中分片记 `shard_excluded`（F09 D3）；展开器只透传分片名，
  不理解分片规则。
- 展开收尾限制父子总数为 top_k；补位达到窗口即停止，结构 BFS 最后统一截断。
- 保留文档模式与可选 Reranker 的 BackendError 降级路径，不用原分支旧实现覆盖。

### 父子结果整理

- TIME 指定角色上卷时，初次召回及真源复核只允许该角色及其下层，不能仅在返回后筛选。
- TIME 父角色、rollup=True 且 expand_depth>0 时，复用融合后、budget_n 截断后、精排前
  的候选顺序。MaxP 记录已校验祖先归属与实际路径深度，仅补入所选父的合法命中后代。
- keep_recalled 完成后标记 recalled_children_ready，合法空候选也完成准备；窗口未满时
  仅校验已选父对应的提供方，未准备明确拒绝。内部 child_depth 独立校验非负整数并排除 bool。
- 父保持最终查询顺序，后代按融合原序补至 top_k；不重查子树或额外 embedding 排序。
  候选不足允许少于 top_k。普通 Reranker、阈值及父分数逻辑保持。
- 其他展开请求继续 BFS，按遍历顺序返回。跨空间先延迟至全局选根，再按现有空间
  处理顺序、空间内融合原序补入所选父的后代；不比较跨空间分数或按完成时间重排。
- 共用披露预算及完整 Scope+id 去重；空正文在预算准入后按真源排除，不退还预算。
  空父仍可带回合法后代。score 仍表示原根分或继承分。
- 上卷结果保留后代到目标父的真实边距离，经 keep_recalled 传给补位，不为轨迹另查子树。
  expansion 按完整 Scope+id 累计实际返回后代数量、最大深度及停止原因，逐根记录
  expand（mode=recalled_children），最后保留 child_select 汇总。预算/节点上限触发根
  保留原错误；后续未完成根只记录原因。满窗口不新增错误或提供方校验。


### 分阶段实现与具名选择

- PipelineRetriever 继承 StagedRetriever，具体 retrieve 编排依次调用阶段；变体只覆写需要变化的阶段。
- 状态及轨迹每次请求创建，不能挂到共享实例上；预算截断必须在精排前保存后代候选原序。
- RollupResult 位于 types.py，阶段契约不得反向依赖 retriever_impl。
- PipelineRetriever.query_parsers 返回注入的 parser；MultimodalRetriever 经基础 Retriever
  的公共方法转交声明。装配校验不允许读取 _parser 或识别具体插件类型。
- pipeline 选择和具名流程的固定类型范围归 control，Retriever 不解析 query.pipeline；
  召回和真源复核使用同一类型过滤。三个 DomainStore 执行路径保持原有语义。
- 经验 Selector 在 threshold 后、top_k 前执行，披露使用选取后的条目副本。

- 阶段前置状态缺失时显式抛出 RuntimeError，不使用会被 Python 优化模式移除的 assert。

### multi-channel 检索变体

- `multi_channel_scheme_retriever.py` 注册 `multi_channel_scheme_v1`。构造走公共
  `build_pipeline_retriever`，通过 keyword-only `reranker_override` / `selector_override`
  固定注入 `multi_channel_rearrangement` / `multi_channel_dual_stage`，通过
  `extra_init` 传 `multi_channel_policy` 与 `discovery_limit`；不要把这两个算法依赖
  退化成普通可选项，也不要改写普通 pipeline 的默认装配。
- 策略、预算、初始排名、可见单元、文本分析缓存和准备分数只存
  `state.multi_channel_state`（普通 pipeline 为 None）。rearrangement 的 ContextVar
  作用域必须随调用结束 reset；共享 retriever、reranker、selector 不得保存请求中间态。
- 三路固定为 KEYWORD / VECTOR / QMD，最终来源 id 为 `memory_page_bm25` /
  `qmd_consensus` / `dense_leaf`；每个来源独立从 1 排名，以 k=60 做 RRF。同通道
  L0/L1/L2 层级入口沿用 MaxP/分层归并，不得包装成额外独立 RRF 来源。
- 候选只按有界 id 经 DomainStore 点读，`child_ids` 与正文按需加载，不枚举 Scope。
  仅 KEYWORD 父根允许在 `parsed.hierarchy_policy_enabled is not False` 且
  `state.hierarchy` 存在但本次 hierarchy 未启用时，省略普通 TIME 生成父排除；
  生命周期、事件窗和普通 filters 仍检查。VECTOR/QMD 始终完整
  `is_retrieval_candidate`。物化后只有无 `child_ids` 的最终叶进入初始排名，
  `route_roots` 随候选保留。
- `rerank` 只计算并校验 rearrangement 分数，不按返回分重排、不调用普通
  `Reranker.resolve`，并保持 `calibrated=False`；`threshold` 与 `secondary_rank`
  在本变体中是记录跳过原因的 no-op；Select 先 head 后 tail，候选 id 集合必须与
  准备集合完全一致且不得重复。
- 当前 `dense_scores={}` 且允许 dense 缺失；不得伪称读取了存储向量或完成完整
  chunk→unit 余弦 MaxP。缺少 dense 分时不增加 dense 加权。
- `expand_depth>0` / `rollup=true` 拒绝为 `hierarchy_composition`；显式 shards
  拒绝为 `sharded_multi_channel_reads`。这是该变体的边界，不改变下文普通树展开、
  上卷与分片契约。
- Property 直达 Future 在三路召回前启动并写入 `state.property_recall`；本类不覆写
  `finalize`，必须保留继承的 join、Schema Temporal 和结果收尾。

角色视图复用已判权关系快照传播依赖失效：supports 正向、requires 反向；视图内按此做保守降级。
跨视图的复核聚合（`meta.review`、变更日志与影响面传播）已随 2026-11-05 接口合并删除，不再有视图外未检查范围的汇总。

检索 trace 使用 common 的三级过滤与局部捕获；PipelineRetriever 与多模态分支共用预算，
多模态直接线程池逐次复制 context，轨迹按既有分支编排顺序合并。
