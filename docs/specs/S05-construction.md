# S05 — 构建层（Construction Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/construction/ |
| 最近一次修订日期 | 2026-12-31 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md |
| 归属判定算子 | `Router` 的契约与决策见 [F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md) |
| 关联特性文档 | docs/features/F01-system-spec-design.md, docs/features/construction/F01-construction-spec-design.md, docs/features/construction/F02-dynamic-extraction-consolidation.md, docs/features/construction/F03-extraction-layer-integrity.md, docs/features/construction/F04-cc-memory-compat.md, docs/features/construction/F05-construction-spec-multimodal-design.md, docs/features/construction/F06-unified-index-builder.md, docs/features/construction/F07-memory-write-entry.md, docs/features/construction/F08-entity-schema-extension.md, docs/features/construction/F12-importance-and-source-attribution.md, docs/features/construction/F16-dialogue-message-roles.md, docs/features/construction/F18-custom-consolidate-prompt.md, docs/features/construction/F19-dedup-batch-vector-search-and-build.md, docs/features/common/F01-memory-layer.md, docs/features/common/F03-scope-space-isolation.md, docs/features/common/F08-memory-tree.md, docs/features/retrieval/F03-metadata-filtering.md、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md) |

## 乱序陈述的修改型决策契约

- UPDATE/SUPERSEDE 应返回并指向当前判定可见的 `existing_id`。`OrchestratingEvolver`
  保留单命中兼容：仅一个可见命中且 ID 缺省时使用该命中；多命中缺省或 ID 越界时转
  ADD，不得默认修改最高相似记录。`DynamicEvolver` 同样向模型呈现确定性短引用
  （`c1` / `e1..eN`），自定义 prompt 仍要求显式短引用 ID。
  模型改选目标后，执行时使用该目标自身的召回分数。
- 去重 prompt 确定性：`time_context` 省略系统自动填充的默认 `t_valid` 时钟（与 `t_ingest`
  相同或带内核保留标记 `t_valid_is_system_default`，含后续补设 `t_invalid` 的场景），仅保留
  显式业务生效起点与失效上界；`Dedup.recall` 在相似度同分时按全部 prompt 渲染字段（内容/层/角色/消息时间/事件时间/显式有效期）稳定断平，
  避免微秒时钟与随机 UUID 破坏精确提示词缓存。
- `t_message` 仅表示陈述先后，`t_event` 表示事件时间，`[t_valid, t_invalid)` 表示已有有效期；
  三者不得互相兜底。只有双方有时区且不在未来的消息时间才可排序；同刻或缺失时保守 ADD。
- UPDATE 成功合并较新候选时，正文与 `t_message` 一并持久化，后者推进为该候选的消息时间
  （归一到 UTC），用于后续陈述排序；`t_event` 与已有有效期不随之改变。
- 文本抽取的仅日期事件按部署本地零点换算为 UTC；带时分秒的结果沿用原时刻解析规则。
- 旧 SUPERSEDE 候选落盘并退出当前态，existing 不变；旧 UPDATE 候选独立保留，禁止旧值合并覆盖。
  不相交或非法有效期不自动截断，不从消息时间回填 t_valid，不重建缺乏事实生效依据的业务历史。
- 反向失效的候选同时计入 created_ids/created_units 和 superseded_ids；后者表示本次被标为
  SUPERSEDED 的记录，可能就是刚创建的候选。不新增 expired_ids 或生命周期枚举。
- 未来 valid-time 保留真实边界；旧现任在截止点前仍 ACTIVE，新版在起点前由有效期过滤。
  SUPERSEDE 已回写旧记录的有效期但仍保持 ACTIVE 时，将旧记录计入 updated_ids；
  已转为 SUPERSEDED 时计入 superseded_ids。
- 修改前复核目标真源；批内新写入记录参与后续候选重判。该复核不构成跨请求原子事务。
  批内后继关系按原目标与后继各自的完整 Scope + ID 记录，允许去重范围内跨 session/agent
  的显式替代；不得仅凭 supersedes 的裸 ID 推断跨 Scope 关系。返回对象快照仍按完整
  Scope + ID 替换，不将去重范围等同于持久化记录身份。
  目标复核和候选重试点读必须使用与 IndexBuilder 写入相同的 DomainStore；具名数据面
  不能回落默认数据面，原文 message_store 的 KV 也不能替代记忆真源。
  标准 Evolver Producer 支持 `params.domain_store` 指定 manager 的具名数据面，供未声明读能力的
  自定义 IndexBuilder 使用；若与 builder 已声明的读接口不是同一实例，则拒绝装配，避免猜测同源。
  直接构造 Evolver 也执行相同绑定校验，不允许显式注入绕过；已声明读接口时应省略
  domain_store，或直接注入 builder 返回的同一接口实例。相同 KV 不代表门面的编码、文档模式
  和授权语义等价，因此不据此放宽校验。
- 普通文本与实体属性的提示词和相对日期校验按同一规则逐来源确定参考日：优先使用显式 observation_date；非零偏移的 t_message 保留来源日期，
  零偏移消息按该时刻换算部署本地日期；缺失或无时区消息使用当前部署本地日期。
  不允许整批借用首条消息的日期。调用方不传消息时间时，不承诺自动解决陈述乱序。
  自定义 prompts.extract 应按各来源旁的 observation_date 解析相对时间，不能假定
  首个 observation_date 是整批共享日期；来源 ID 与日期一一对应。
- 日精度实体属性保留 DAY，t_event 和区间起点使用本地零点，排他终点使用次日本地零点，分别换算为 UTC。
  新写入的 DAY 属性以 `schema_event_date` 保存原始自然日（YYYY-MM-DD），用于标签和匹配，不参与区间比较。
- 实体属性合并和带日期的删除按 DAY 自然日匹配，兼容历史 UTC 零点日期标签。DAY 与显式 DATETIME 分开匹配。

## Metadata 派生与索引契约

单源派生复制 `user_metadata`；多源派生只保留所有来源都存在且值相等的字段。
`system_metadata` 只保留相等的必要上下文，`infer` / `procedural` / `middle` / `message_role` / `role` / `is_credential` 不经 `inherited_system_metadata` 自动传播。
凭据隔离契约（#313）：标记 `is_credential="true"` 的凭据在所有去重实现（`Dedup`）与演进编排（`Evolver`）中必须与普通记忆及 `user_profile` / `daily_memory` 隔离，仅允许凭据与凭据合并（`UPDATE` 时必须保留 `is_credential="true"`）；不做逐条凭据重判的派生抽取路径在任一源带凭据时必须显式保留 `is_credential="true"`，执行逐条重判的抽取路径按每条候选重新判定且不得盲目沿用源标记；`Evolver` 在整合抽象的公共编排边界必须统一排除凭据输入并在出口校验产物溯源，确保替换任意 `Abstractor` 插件均满足 S09 §7/§11 安全不退化；层次建树入口（含定时与增量建树）必须过滤未挂父凭据叶节点，且父节点构建在任一直接子节点带凭据时必须保守回写 `is_credential="true"`，防止经高层父节点绕过预取隔离。具体实现清单见 `jiuwen_memory/construction/AGENTS.md`。
对逐条判定凭据的单 Agent 文档抽取，同批有效候选若来源相同且正文去掉首尾空白后逐字相同，任何一个凭据标记都要求只交付凭据版本。对带 `user` 角色的来源，在置信度和项目筛选前保护模型标出的凭据原文及重复出现的所有位置。凭据候选未入选也不得让普通候选覆盖这些位置。无法定位凭据时跳过该来源的普通候选。

IndexBuilder 以带命名空间的逻辑路径投影两类字段。

## 对话消息抽取与归因

- **统一公共模块与前置有效消息筛选**：构建层新增 `construction.message_role` 统一提供角色读取（`message_role_of`，优先读 `MESSAGE_ROLE_KEY`，只读兼容旧 `"role"`，原样透传任意开放角色）、有效消息筛选（`filter_effective_units`）与角色行渲染（`format_role_line`），全抽取路径（普通、Agent、动态、Schema、关键词）与中期连续性检测共同复用。按 `role.casefold()` 大小写不敏感匹配内置指令角色：普通抽取跳过 `system`/`developer`，过程记忆（`procedural=true`）跳过 `system`、保留 `developer`，其余所有标准及业务自定义角色均正常参与抽取。过滤前置到三大 Evolver（`OrchestratingEvolver` / `DynamicEvolver` / `SchemaOrchestratingEvolver`）`_evolve_extract` 入口（`_appraise` 与写 `/messages/` 之前）：整批被跳过时零 LLM 调用、不触发 `_appraise`、不写 `/messages/`（普通与动态路径返回空，Schema 路径仍先落 `source_evidence` 供原话检索并填充 `created_units`）；混合批次写 `/messages/` 前先剔除忽略角色。
- **保留既有标记骨架、围栏前置规则与代码纵深护栏**：
  - 普通 `ExtractorImpl`、`AgentLlmExtractor`（含 `DocumentFactExtractor`）和 `TeamLlmExtractor` 均保留 `observation_date`/来源块骨架并使用批内 `1..N` 短引用；`source_id` 指向块，回退规则见「构建算子的模型可见引用」。仅对携带 `message_role` 的条目追加 `[ROLE: ...]` 并用 `<message_content>...</message_content>` 围栏隔离不可信正文（转义闭合标签；无角色条目不写角色与围栏）；仅当本批 `units` 或 `context.recent_originals` 存在带角色条目时在 `_llm_extract_once` 将 `ROLE_ATTRIBUTION_SUFFIX` **前置插入 `system_prompt` 顶部**（显式覆盖基线「按行判断说话人」指令，不改 `extraction_system_prompt(units)` 签名）。`AgentLlmExtractor` 和 `DocumentFactExtractor` 在普通对话中逐条校验来源与原文，见下文 Extractor 契约。`DynamicLLMExtractor` 自定义策略分支入口同步做 `filter_effective_units` 纵深兜底并在 `user_text` 透传 `[ROLE: ...]` 与围栏，但不改写用户自定义 yml system prompt（不自动追加 `ROLE_ATTRIBUTION_SUFFIX`）。`ExtractContext.recent_originals` 存在带角色条目时按 `(as_utc(t_ingest), unit.id)` 升序（旧→新）同步携带 `[ROLE: ...]` 并以 `<message_content>...</message_content>` 围栏隔离。
  - 实体 Schema 抽取（`EntitySchemaExtractor`）沿用既有 `[unit_id=u1..uN][message_time=...][role=...][speaker=...]` 契约与 `schema_prompts.py`（无角色保持 `[role=unknown]`），统一复用 `message_role_of`、`filter_effective_units` 与 `fence_role_content`（带权威 `message_role` 时正文加 `<message_content>` 围栏并在 prompt 顶部条件追加权威覆盖说明，且无显式 `speaker` 元数据时禁止从正文正则反推 speaker），并同步 `_select_schema`（按条限长后再拼入总预算，避免长输出截断后续消息）；`SchemaOrchestratingEvolver.supports_grouped_extract()` 返回 `True`，执行属性合并写盘前补标 `_mark_persist_started()` 防部分落盘后误重放，并按源归属回传源证据与派生属性记忆（不因缺归属向被跳过角色项扩散），支持 `batch_add` 同批跨角色联合实体抽取；`VideoMemoryExtractor` 入口同步调 `filter_effective_units` 并经 `NON_PROPAGATED_SYSTEM_METADATA_KEYS` 禁止向 CLM/ELM 传播 `message_role`/`"role"`。
- **巩固抽象（`CONSOLIDATE`）与层次树（`HIERARCHY`）角色隔离**：
  - `LLMAbstractor._preprocess` 与 `ConcatAbstractor.abstract` 入口均调用 `filter_effective_units(units, procedural=False)` 过滤 `system`/`developer` 指令消息；`LLMAbstractor._llm_abstract_once` 在输入组含角色时前置插入角色归因约束并对带角色条目加 `[ROLE: ...]` + `<message_content>` 围栏（全 `assistant`/`tool` 源硬拦截 `portrait` 产物；无角色组 prompt 字节级不变）；`ConcatAbstractor` 通过 `format_role_line` 保留说话人标记。
  - 未挂父的 `system`/`developer` snapshot 叶子在 `hierarchy_candidates._select`、`hierarchy_incremental.collect_incremental` 与 `OrchestratingEvolver._evolve_hierarchy` 三处统一过滤（已挂历史旧父的子节点在替换校验中保留，全未挂父指令叶早退返回空结果），保障 `HierarchyJob(reuse_existing=True)`、`replace_in_span` 与 `HierarchyDeriveJob` 树完整性不变量一致；`time_pipeline._structural_body`、`scene_pipeline`、`event_pipeline` 复用 `format_role_line` 保留正文摘录角色，父元数据剥离 `message_role`/`"role"`；`TreeFact` 增可选权威 `message_role` 字段（空值不落序列化 JSON），`parent_enrichment` 在 `TIME_SPAN`/`SCENE`/`EVENT` 全层级对带权威角色的叶与 `TreeFact` 统一加 `[ROLE: ...]` + `<message_content>` 围栏，仅凭权威角色字段触发摘要归因规则（无角色叶子及文本以 `"[ROLE: "` 开头时均不误触发、字节级不变）。
- **不传播与去重合并保护**：派生事实（含实体属性记忆、视频 CLM/ELM、抽象巩固产物与树父节点）经 `inherited_system_metadata()` / `NON_PROPAGATED_SYSTEM_METADATA_KEYS` 自动剥离 `message_role` 与 `"role"`，且不改变多模态 `UPDATE` 语义；`should_direct_noop`（`has_meaningful_delta`）当 `candidate` 与 `existing` 的 `message_role` 不同（含无角色派生事实对比带角色原话）时禁止高相似直接 NOOP，三处去重 LLM Prompt 均对带角色条目附带 `[ROLE: ...]`；在 `OrchestratingEvolver._apply_decision` 中，当带权威 `message_role` 的直写原话命中 `DedupDecision.UPDATE` 时保守转为 `DedupDecision.ADD`（既不篡改原话、不丢旧原话独有细节，也不使原话退出按角色活跃检索），同时 `OrchestratingEvolver` / `DynamicEvolver` 的 `_merge_content` 对带角色输入加 `<message_content>` 围栏与归因约束并在降级拼接时保留 `format_role_line`。离线 `EvolveJob(mode=EXTRACT)` 对含 `message_role` 的候选桶按 `(as_utc(t_ingest), unit.id)` 升序送模（无 role 桶保持原序）。详见 [F16](../features/construction/F16-dialogue-message-roles.md)。

## 范围 / 边界

### 可选 Schema source 更新能力

`SourceUpdateSupport` 提供 Schema 配置身份、只读准备及计划提交三个内部契约：

- `source_schema_identity() -> tuple[str, str]`：返回 Schema 名和版本。
- `prepare_source_update(old, new, *, mode) -> SourceUpdatePlan | None`：
  使用完整抽取结果产生本次请求的变更计划；不写业务数据或持久化操作状态。
- `commit_source_update(plan, *, index_for) -> MemoryUnit`：调用方完成全部权限校验后，
  使用按 unit 路由的 IndexBuilder 提交并返回目标记忆。

`SourceExtraction` 包含独立的 `properties` 和 `entities`，允许实体没有 property。
`SourceUpdatePlan` 包含操作 ID、source 前后版本及按序 `UnitChange`；
每个 `UnitChange` 的 before/after 分别可空，表达新增、
更新或删除。这不是公开 MemoryAPI 参数，不能由外部调用方直接提交任意计划。

更新专用抽取不得采用部分成功结果推断属性消失。实体结果整体替换 source 的列表，
不混入属性名称。派生写入沿用 source 的更新模式和限定来源，不递归改写其他记忆。
提交中断通过 `PartialFailureError` 报告，可能留下部分结果；不保存恢复记录，不承诺
固定 ID 重试、断点续写或跨后端事务，也不拦截后续 ADD 对旧证据的再次抽取。
关联决策见 [F08](../features/construction/F08-entity-schema-extension.md)。

### 常规范围

**管什么**：
- 真源落盘（统一经 IndexBuilder 写入记忆单元及派生索引）
- 写入准入与评价（Appraiser，mem2.0 经验记忆；含轨迹/判定/效用记录等专用记录的读写，不建索引、不参与检索）
- 信息提取（低抽象粒度：事实/事件/偏好）
- 抽象与精炼/升华（高抽象粒度：画像/长期偏好/可复用技能）
- 关联分析（实体共指/因果链/引用关系）
- 多维分类（认知角色/主题/重要度）
- 候选落盘前巩固（ADD/UPDATE/SUPERSEDE/NOOP）
- 多形式索引构建（文档/关键词/向量/图，按配置启用）
- 记忆自演进（抽取 → 关联 → 冲突消解 → 升华 → 遗忘/降权）
- 树结构派生、区间重建与双向边维护（已实现 TIME）

**不管什么**：
- 不做鉴权（由 `jiuwen_memory/api` 层负责）
- 不做检索（由 `jiuwen_memory/retrieval` 层负责）
- 不实现存储后端（通过注入的 Store 抽象间接调用）
- 不实现共享插件（Chunker/Tokenizer/Embedder/FeatureExtractor/LLM 由 `jiuwen_memory/common` 注入；Reranker 不被本层使用——去重 LLM 直接判定）

## 不变量

1. **落盘由本层负责**：接入层产出 MemoryUnit 后，记忆本体的写入由本层完成——统一经 `IndexBuilder`，由其内部调用注入的 StoreManager/DomainStore（端口名可经 `params.<ns>_store` 具名选择）。
2. **索引是可重建派生（目标契约）**：索引应全部从真源重建，`IndexBuilder.rebuild()` 应提供
   非破坏式恢复保障。当前实现中的 Forward/Fulltext/Vector/Hybrid/Unified/Entity Builder
   `rebuild()` 均为 no-op，不能据此宣称已具备“删索引不丢数据”的恢复能力；该缺口需要按本
   spec 的目标契约补齐，而不是将 Entity 视为唯一例外。
3. **provenance 回指来源**：派生记忆单元的 `provenance` 字段记录由哪些 unit 演进而来。
4. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。
5. **所有算子必须实现 `operator_type()` 和 `health()`**：继承自 `ConstructionOperator`。
6. **构建与存储解耦**：算子负责构建逻辑（生成索引投影），持久化由注入的 Store 承担。正排
   同样遵循此模式——`ForwardIndexBuilder` 生成 KV 记录投影，写入注入的 KV 端口。
7. **scope 原生隔离**：构建索引时将来源 `MemoryUnit.scope` 作为 Store 方法的显式
   入参下推；`VectorRecord` / `Document` / `Node` 等记录结构不混入 scope 字段。
8. **去重召回与判定分离**：去重召回（用哪个索引）由 `Dedup` 接口承担，判定（ADD/UPDATE/SUPERSEDE/NOOP）与落盘由 Evolver 实现承担——`OrchestratingEvolver._evolve_extract`（legacy，`_dedup_batch` 判定+落盘耦合）或 `DynamicEvolver._commit_candidates`（dynamic，consolidate 只判定、落盘延后到 reflect 之后）。装配按 `vector_enabled` 选 `VectorDedup`/`KeywordDedup`。
   LLM 判定为 UPDATE/SUPERSEDE 时应返回 `existing_id`，且该 ID 必须来自同一候选
   本次 `Dedup.recall` 的命中集合；最高相似项只用于排序，不能代替模型选择的语义目标。
   `OrchestratingEvolver` 仅对单命中且 ID 缺省保留兼容，多命中缺省或 ID 非法时降级
   为 ADD；`DynamicEvolver` 同样使用确定性短引用（`c1` / `e1..eN`），仍要求显式短引用 ID。
   `dedup_high_similarity` 默认值为 `1.0`；只有精确重复且 `should_direct_noop` 判断无实质差异时才允许跳过 LLM。
9. **构建层不依赖 control**：`DynamicEvolver`/`OrchestratingEvolver` 的 SUPERSEDE 与 FORGET 经 `IndexBuilder` 完成，不经 `LifecycleManager`。
10. **Dedup 与 IndexBuilder 共享底层 Store**：去重召回检索的是已索引内容，`Dedup` 实现取的 `VectorStore`/`FulltextStore` 必须与 IndexBuilder 写入的是同一实例（按字段名缓存命中）。
11. **派生 metadata 键保持类型稳定**：Classifier 更新 `MemoryUnit.tier` /
    `MemoryUnit.tags`，并在 `system_metadata.importance` 缺失时补写（见下条）；
    LLM Extractor / LLM Abstractor 写出 `system_metadata.confidence` 时使用浮点字符串，
    非 LLM 实现不保证存在该键。Evolver 写回 `metadata.dedup_similarity`、
    `DeleteMode.DOWNWEIGHT` 写回 `system_metadata.importance` 时也使用浮点字符串。
    查询侧不对这些键做隐式类型转换。
11a. **重要度与来源标识**：`system_metadata.importance` 是 [0,1] 内两位小数的浮点字符串，
    `system_metadata.origin` 取 `"original"`（原文，接入层写）或 `"inferred"`（派生）。
    LLM 只判重要度类别，数值由 `globals.importance_category_map` 查表（未命中取表内
    `default`，再兜底 `"0.50"`；值经钳位与非数值兜底）。原文路径（Classifier）只在
    importance 缺失时补写，调用方显式值不覆盖；派生路径（Extractor / Abstractor 产出的
    新 unit）恒写 `origin="inferred"` 与查表重要度，覆盖从来源继承的值。去重 UPDATE /
    SUPERSEDE 落盘时 importance 按数值取 max（只增不减），双方均缺失时不写；UPDATE 保留
    被合并 existing 的 origin（existing 无 origin 时不借候选的），SUPERSEDE 用新版本自带的
    origin。
12. **consolidate 只判定不落盘**：`DynamicEvolver` 的 consolidate 步只产出
    `ConsolidateDecision`（候选 + 决策 + 已有记忆 + 相似度），落盘延后到
    reflect 之后统一执行。reflect 默认 no-op；当前只有对子候选的原地修改能影响落盘。
13. **索引投影保留 metadata 命名空与类型**：Vector/Fulltext IndexBuilder
    分别投影 `system_metadata.<key>` 和 `user_metadata.<key>`，再写入一级系统真源字段；
    时间投影为 epoch 毫秒，
    `t_invalid=None` 仅在索引中写为 `T_INVALID_OPEN`，`t_event=None` 恒写为
    `T_EVENT_UNKNOWN=0`（common/F07 派生常为此值，避免事件窗下推按缺失字段排他），
    不改写真源。
14. **索引删除按 MemoryUnit 定位**：`IndexBuilder.remove` 接收带 Scope 的 MemoryUnit，禁止维护仅按 unit id 的单值 Scope 缓存；同一逻辑 id 在不同 Scope 的索引互不影响。
15. **记忆写入只经 IndexBuilder**：Evolver 与上层调用方不得直接调用 `DomainStore` 的
    `add`/`update`/`delete`；正排与各派生索引由 `IndexBuilder` 统一编排，使调用方不感知
    底层存储拓扑。剩余的合法调用方只有 `UnifiedIndexBuilder`（全部写经 DomainStore 领域接口，
    自身只做 `vector_enabled` 门控的 content 向量化并回填 `MemoryUnit.vector` 随本体下传）与
    `LifecycleManager`（状态回写）。读取（`get`/`list`/`scopes`）不受此约束。
16. **索引状态由调用方判定，构建算子不解读 `lifecycle`**：记忆处于什么状态、因而该对索引
    做什么，由调用方判断后调对应方法；`IndexBuilder` 只执行被要求的操作。如归档/遗忘为
    `update(mode=FORWARD_ONLY)`（回写本体新状态）+ `remove(mode=SOFT)`
    （移出检索）两条互不重叠的指令。到期清扫（sweep）的索引移出由控制层
    `MemoryEngine.sweep_expired` 编排（先 `remove(SOFT)`、成功后回写真源，见 S03），
    `LifecycleManager` 不直接触碰索引。
17. **一个子 builder 只负责一种索引形式，端口统一从 `StoreManager` 取**：写侧子 builder 与
    读侧 recaller 因此取自同一个全局 manager 的同一命名端口（`params.<ns>_store` 指名），
    读写不分叉。
18. **正排最先出现、最后消失**：`build`/`update` 正排在前，`remove` 正排最后。正排先删会
    留下孤儿派生索引，而删除路径的扫描源正是正排，此后无法清理。
19. **叶权威、父可重建**（已实现 TIME）：普通写入或来源转换产生的叶是权威事实；
    `HierarchyComposer` 生成的父节点是派生物。重建父层不得删除、改写或归档权威叶内容。
20. **层级边双向一致**（已实现 TIME）：父 `child_ids` 与子 `parent_id` 必须在同一构建操作中维护，
    并在写索引前通过同 org+space、无环、单 kind 单父、区间覆盖校验（跨细粒度 scope 时边可解析）。
21. **父标注先于持久化和索引**（已实现 TIME）：新派生父节点先经 `LayerAnnotator` best-effort 生成 L0/L1，
    再写 KV 和索引。标注失败保留空 layers 并继续，不得因摘要失败丢失结构结果；
超限内容分片生成时全部片段有效才合并写回，任一片无效该 unit 保留原有 layers。
22. **Schema 事件精度不伪造日期**：Property 的年/月事件时间用
    `schema_event_start/end/precision` 半开区间表达，`temporal.t_event`
    保持为空；日/日时精度可同时写 `t_event`。Source 消息时间只能进入
    Property content 作为 as-of 上下文，不得自动当成事件时间。
23. **Schema 实体分组可重现、不是独立真源**：同 org/space/user、Schema 名称、
    实体类型和归一名必须产生相同临时 `schema_entity_key`。Schema Entity Resolver 在落盘前
    通过名称、别名、语义候选与 LLM CREATE/UPDATE 判断写入 canonical `schema_entity_id`，
    并将 key 改为该 id。隐藏 Registry 是可由 Property 重建的派生投影，
    也不替代 `MemoryUnit.entities`。

## 接口契约

### ConstructionOperator（基类，`base.py`）

```python
class OperatorType(str, Enum):
    EXTRACTOR / ABSTRACTOR / ASSOCIATOR / CLASSIFIER / INDEX_BUILDER / EVOLVER / LAYER_ANNOTATOR
    ROUTER / APPRAISER / CURATOR
    HIERARCHY_COMPOSER = "hierarchy_composer"

class ConstructionOperator(ABC):
    def operator_type(self) -> OperatorType  # 自描述
    def health(self) -> None                 # 存活探测
```

> `OperatorType` 枚举无独立 DEDUP 值——`Dedup` 实现复用 `OperatorType.EVOLVER`（去重召回服务于 evolver）。`DynamicEvolver` 返回 `OperatorType.EVOLVER`，通过覆盖 `_commit_candidates` 切换 EXTRACT 的提交路径。Appraiser 与 Curator 分别返回独立的 `APPRAISER` / `CURATOR`。

### 构建算子的模型可见引用

`construction.common` 的两个公共函数统一负责幂等映射语义：
`build_prompt_id_map(ids_or_units, prefix="")` 返回真实 ID 与 prompt 短引用的双向映射，
`resolve_prompt_id(raw, prompt_to_id)` 宽容处理整数、空白与 `[ID: ...]` 外壳并还原真实 ID。
需要真实 UUID 的抽取/巩固路径不得自行复刻正反向表；分类与路由仍使用
`batch_source_table()` 的位置表，因为其允许空或重复内部 ID，且只按批内位置回写对象。

普通 `LLMClassifier`、`LLMRouter`、`ExtractorImpl`、Agent/Document Fact 与 Team 抽取对当前批
使用 `1..N` 来源编号。`source_id` 指向输入块编号，块内各行使用同一个编号。解析器只从
本批临时表恢复真实 `MemoryUnit.id`；子批和超长来源分片分别从 `1` 重新编号。
普通、Agent 和 Document Fact 抽取在分批前隔离空白或重复真实 ID 的来源，保留其他来源。
这三条路径仅在单来源批次中，对事实的正整数越界引用回退到唯一来源并记录
`source_id_inferred=true`。Team 和对话动作均不使用该回退。Agent、Document Fact 与 Team
不声明对话动作能力，不接收该协议产生的动作结果。

Entity Schema 在模型侧只接受本批 `u1..uN`，规范化后用真实 ID 计算时间归属与血缘。
Conflict Consolidator 的关系检测使用全簇 `mem1..memN`，动作只引用当前问题组展示的短号。
任一阶段的必需引用解析失败时，整簇模型计划无效，簇不标记为完成；合法空结果可标记。
落盘身份、`provenance` 与公开 API 只使用真实 ID。

`OrchestratingEvolver` 的普通去重 prompt 使用 `cN` 区分候选、`eN` 区分已有记忆。
UPDATE/SUPERSEDE 和个人对话关联 NOOP 目标时只能引用当前候选自己块内出现的 `eN`。
一次批量 prompt 的 `eN` 表在
全部候选间唯一；候选不得复用其他块的句柄。短句柄只在模型协议中存在，落盘身份、
`provenance`、Scope 与公开 API 继续使用真实 ID。

### Appraiser（`appraiser.py`，mem2.0）

写入准入与评价算子，可选装配（profile 不配置即不接线，evolver 行为与未引入时一致）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `appraise` | `(units: list[MemoryUnit]) -> Appraisal` | 抽取**之前**调用：对本次写入做准入与评价，允许副作用（读写专用记录）。抛异常之前，实现自己写入的状态须已置为失败 |
| `finalize` | `(units, appraisal: Appraisal, result: Any) -> None` | 准入的写入在流程结束时调用一次；`result` 是 `EvolveResult`，流程抛异常时以 `None` 调用（实现据此置失败） |

`Appraisal(proceed, data)`：`proceed` 为假时本次写入到此结束——不抽取、也不调
`finalize`；`data` 类型由实现定义，经 `ExtractContext.appraisal` 传给抽取算子。

经验评价器复核工具报错后判为成功或部分成功时，`Appraisal.data.verdict.evidence_msgs`
依次记录规则未匹配的报错下标和一条支持结论的后续工具结果下标。下标从 0 开始，
对应 `record.messages` 原始顺序。经验抽取器据此在预算不足时优先保留判定引用的结果和相关调用。

经验提炼的 `memory_api.globals.experience.extraction_input_tokens` 为可选正整数，缺省 32768。
预算覆盖系统提示、任务信息、脱敏后的执行轨迹与能力列表，另在预算内预留 64 个 token 用于消息封装。
经验提炼与普通对话记忆提取共用 8192 个 token 的输出上限，重试沿用本次上限。
若模型声明正整数 `context_window`，输入和输出合计不得超过该窗口。窗口至少 16384 时为输出预留 8192。
更小的窗口优先给输入留出最多 8192，提炼输出至少预留 2048。输入组装后可用剩余空间增加输出，最多 8192。
任务判定（含反馈判定）、归因、经验修正和分类的单次输出上限均为 4096，重试沿用相同上限。这些调用显式传入输出上限，优先于 `llm_max_tokens`。
优先使用模型的 `count_tokens`，没有有效计数时按 UTF-8 字节数保守估算。完整输入能放下时不截取。
否则先缩短长返回，再缩短参数，尽量保留请求和最终回答。仍超限时将配对的调用和结果作为整体取舍，
按原顺序展示并标记省略。必要信息仍无法放下时抛出 `ValidationError`，不发出超限请求。
此预算不改变任务判定、归因和经验修正的输入规则。

Evolver 接线不变量：`appraise` 异常冒泡（不进抽取、不收尾）；抽取异常先
`finalize(units, appraisal, None)` 再 raise；`finalize` 自身异常不抛（只记
warning）。关联决策见 [经验记忆与技能沉淀](../features/construction/F14-experience-memory-and-skill.md)。

### Extractor（`extractor.py`）

信息提取，产出低抽象粒度的派生记忆单元。

| 方法 | 签名 | 语义 |
|------|------|------|
| `extract` | `(units: list[MemoryUnit], *, context: ExtractContext \| None = None) -> list[MemoryUnit]` | 从一批原始记忆单元中提取零或多条低抽象粒度的派生单元；context 只作 prompt 参考 |

派生单元的 `tier` 由 LLM 在抽取时产出；`tags` 为源 unit 的 write tags ∪ LLM 主题
tags ∪ 系统标记（`extracted` / `procedural`）。`layers`（L0/L1 分层标注）不由 Extractor
产出——由 Evolver 抽取后委托 `LayerAnnotator` 生成（见下文 LayerAnnotator 节 + F01-memory-layer）。

LLM 抽取只合并同一实体同一关系或同一事件。派生单元的 L2 只保存紧凑抽取陈述，
通过 `source_ref`、`provenance` 和模型返回的 `metadata["evidence"]` 回指来源（兼容
自定义 prompt，允许 evidence 为空）。表格独立记录使用 `structured_record`，可复用助手
产物使用 `artifact`。普通和内置动态 JSON 抽取接受单个对象、对象数组、单层嵌套数组，
以及由 `items`、`memories`、`facts` 或 `results` 包装的数组。仅当对象只有一个键、
键名在此列表中且值为数组时解包。展平或解包后为空时继续扫描后续 JSON，取首个非空结果。
只找到空结果时返回 `[]`。多键对象整体交给校验，避免遗漏同级的 `actions`
或 `credentials`。`AgentLlmExtractor` 和 `DocumentFactExtractor` 继承这一解析规则，
沿用各自的证据和凭据校验，不追加个人对话纠错指令。
纠错后仍非法的 JSON 作为子批失败显式记录。候选结构逐条校验并隔离坏候选，
同批合法候选继续保留。单个子批失败不阻断其他子批。若有失败且整次抽取没有可用候选，
通常向上抛出首个错误。个人对话中，如果有成功子批且所有失败均已逐项反馈，则保留成功
子批的结果，包括仅有动作和合法 `[]` 的响应，不重放成功子批。抽取失败的子批按来源
反馈模型错误并标注 `during_extraction=True`。

普通 Agent 与 Document Fact 抽取先校验候选结构。全部结构非法时保留原有错误，混合响应保留合法项。
用户、助手和 agent 来源须提供当前块的连续原文 `evidence` 和临时字段 `evidence_type`。
用户来源只接受 `user_statement` 或 `user_confirmation`，助手和 agent 只接受 `assistant_delivery`。
模型判断语义，代码核对类型、来源角色、原文边界和相邻关系。未知或缺失的类型不能回退为用户事实。
证据不足时跳过该项，合法空结果不重放。事件时间只取原文可确定的日期，解析相对时间须有观测依据。
用户采纳提案须引用完整回复，用 `confirmed` 引用紧邻助手的完整末句，来源仍绑定用户且不可写入画像。
助手交付须有紧邻工具的完整回执匹配，仅归入独立的 `episodic` / `daily_memory`。工具消息只提供上下文。
无角色来源与自定义角色保持兼容。过程记忆及 Team 的独立抽取契约不变。详见 [Agent 抽取 F09 §4.5](../features/construction/F09-agent-llm-extractor.md#45-带角色对话的原文证据)。

超过 `CONTENT_MAX_UNIT_CHARS`（8000，与 ingest 预切分上限对齐）的 unit 不截断——中段截断等于静默漏事实，显式拒绝又会丢掉合法输入——而是按段落边界分片逐批调用，候选按 `source_unit_ids` 叠加合并（溯源不变），单批 prompt 保持有界。

动态实现识别 `_extract_prompt_<strategy>`。普通 write 路径以 `infer=true` 触发抽取，
procedural write 或显式 `evolve(EXTRACT)` 也会进入同一 Extractor；每个非空自定义策略
执行一次 LLM 调用。metadata 中 `_extract_prompt_<strategy>` 的值是 prompt 的
**key**（引用 yml `prompts.extract` 段的命名 prompt），运行时由
`PromptRegistry` 按 `phase=extract + key` 查真实文本作为 system prompt 发给 LLM；
registry 未配置或 key 缺失时回退把值本身当文本用（兼容内联文本）。响应格式由 prompt
自身约定，调用方在 prompt 文本里写清。`DynamicLLMExtractor` 默认按 JSON 解析，并开放
`parse_response(response, sources, strategy) -> list[MemoryUnit]` 继承扩展点，允许新实现
解析 XML 或其它响应格式。格式相关中间结构不得越过 `parse_response` 边界；所有实现最终
仍向 Evolver 返回 `list[MemoryUnit]`。单个策略失败与其它策略隔离；若所有策略都失败则
向上抛出最后一个错误，以区别于策略成功返回合法空结果。没有动态 prompt 时委托配置的旧
Extractor。

`VideoMemoryExtractor` 是 Extractor 的视频实现：只消费 ACTIVE 的源视频单元，跳过已有
`system_metadata.modal_type=multimodal` 的派生单元，将 Normalizer 输出的 clips/events
转换为 CLM/ELM `MemoryUnit`。两类单元使用 `system_metadata.memory_level` 标识层级，
不生成 L0/L1；事件的 `child_clm_source_ids` 为 `list[str]`，并通过 provenance 保留源
视频血缘。

#### 可选 Entity Schema 抽取契约

Schema 抽取先选择本轮相关 entity type/property，再使用同一选中集合生成并校验属性。
生成器不得借完整 Catalog 放行未选中的属性。每个属性候选必须包含 Schema 内的实体类型和
属性名、非空事实文本，以及同 Scope 输入中的一个或多个 `source_unit_ids`。

每个合法属性生成一个独立 MemoryUnit。属性 Unit 的 `entities` 为空；Schema 名称、版本、
实体类型、实体名、稳定 `schema_entity_key` 和属性名写入系统 metadata。
属性成功落盘后，仅实体明文聚合写回相应 Source MemoryUnit 的 `entities`，
属性名不得进入实体列表；稳定实体 key 另存于系统 metadata，并经
`IndexBuilder.update(mode=ALL)` 回写本体与刷新检索索引；
来源业务 metadata 仍按通用派生规则写入 user metadata。

Schema 生成上下文须按每个 Source 显式提供 unit id、说话者、角色和
`temporal.t_message`，使相对时间能绑定到正确来源。时间字段按下列契约投影：

- 年/月/日/日时分别记录 `schema_event_precision`；
- `schema_event_start` 为包含边界，`schema_event_end` 为不包含边界；
- 年/月仅写半开区间，日/日时同时把起点写入 `temporal.t_event`；
- 无事件时间时允许 content 附带 Source message date 作为 as-of 上下文，
  `temporal.t_message` 保持来源消息时间，`temporal.t_event` 保持为空；
- 相对时间的 Property content 同时保留 Source message date 和原始相对表达。

时间不是属性合法性的必要条件。不得以 `t_message` 填充缺失的 `t_event`，
也不得把月/年精度扩展为任意具体日期。

`schema_enabled=true` 时，`IndexBuilderProducer` 在任意具体 IndexBuilder
target 外包装 Schema Property 反向索引维护器。`FORWARD_ONLY build` 记录排除项，
避免后续 Scope 回填误纳入未建检索索引的 Property；`FORWARD_ONLY update` 保留已有
membership，以便软删后仍可保留属性版本历史。
Property canonical identity 依次取 `schema_entity_id`、`schema_entity_key`、
`type::name`，且必须具有非空 `schema_property_name`。一个 Scope 首次维护时从该
Scope 的全部 MemoryUnit 一次性回填 membership/pointer，并以 Scope watermark 作为
最终提交标记；watermark 缺失或失效时读侧回退 Scope 列表查询。携带 MemoryUnit 的
硬删和 `remove_with_scope()` 均同步维护索引；维护失败必须使 watermark 失效并恢复
fallback。没有 KV 端口的一体化/自定义 manager 不装配该索引，读取侧改走 DomainStore
Scope fallback。该索引可从 MemoryUnit 重建，是派生数据而不是实体真源。

Schema Evolver 对非 procedural 写入采用 Source-first，并将属性候选直接 ADD，不进入普通文本
相似度 Dedup。Extractor 连续重试后仍失败时只放弃 Schema 派生，不回滚已持久化 Source。
该链路必须显式装配；默认 Extractor/Evolver 行为不变。

### DynamicEvolver（`evolver_impl/dynamic_evolver.py`）

`OrchestratingEvolver` 的子类，覆盖 `_evolve_extract` 走动态 prompt 四步编排：`extract → consolidate(判定) → reflect → 落盘`。其余模式（CONSOLIDATE/CONFLICT_CONSOLIDATE/ASSOCIATE/FORGET）继承父类行为；`DynamicEvolver` 未注入 `ConflictConsolidator`，冲突巩固在该实现上空跑。注册名 `dynamic`，与 `orchestrating` 平级，同属 `evolver` 顶层命名空间——装配或 pipeline profile 选哪个 evolver 实例即启用哪条 EXTRACT 路径。

| 方法 | 签名 | 语义 |
|------|------|------|
| `_evolve_extract` | `(units: list[MemoryUnit]) -> EvolveResult`（覆盖父类） | 动态四步：抽取候选 → 巩固判定 → 反思 → 按判定落盘 |

**四步语义**：

1. **extract**：`_extract_step` 只调用 `Extractor.extract` 产出派生候选；来源约束与
   consolidation/reflect prompt key 由候选准备阶段补全。主方法随后显式调用归属路由与
   分层标注，二者不再隐藏在抽取阶段内。
2. **consolidate（只判定不落盘）**：通过 `Dedup.begin_batch` 对整批候选执行批量去重召回（不支持或异常时降级逐条 `Dedup.recall`），按相似度阈值 + LLM 判定产出 `ConsolidateDecision`（候选 + `DedupDecision` + 已有记忆 + 相似度 + 初查命中与批上下文）。无命中 → ADD；低相似（`< dedup_medium_similarity`）且与已召回命中不共享精确标识（邮箱/URL）→ 直接 ADD，共享精确标识时仍送 LLM 判定；高相似度且 `should_direct_noop` 为真（`score ≥ dedup_high_similarity` 且候选相对已有记忆无 `has_meaningful_delta`）→ NOOP；高相似但有实质差异 → 走 LLM；中段（`dedup_medium_similarity` ~ high）→ 查 `PromptRegistry` 取 consolidate prompt 调 LLM 判定；无 prompt 或 LLM 失败 → 回退规则（高相似且无实质差异才 NOOP，否则 ADD）。
3. **reflect（默认 no-op）**：基类 `_reflect_step` 直接返回候选；子类可覆盖
   `_reflect_step` 在落盘前原地修正候选。当前持久化仍读取
   `ConsolidateDecision.candidate`，替换候选对象不会生效。
4. **落盘**：按每个 `ConsolidateDecision.decision` 执行 ADD/UPDATE/SUPERSEDE/NOOP——当批上下文声明 `supports_peer_recheck=True` 且读写公开 `VectorProjectionSpec` 一致时，先完成全批 ID 冲突预检，随后在内存中对同批 peer 执行复核（免远端搜索 RPC），仅缓冲全新无依赖纯 ADD 并在末尾或遇改写/重试前经 `IndexBuilder.build_grouped` 一次性刷盘，改写本身走原单条路径并回写 peer 池；否则回退逐条远端复核与落盘。NOOP 跳过；记忆本体的交付含在 IndexBuilder 内部。

**procedural 路径**：`_evolve_extract` 检测到 procedural=true 时 `super()._evolve_extract(units)` 走父类行为（不收集 context、不判定、直接落盘）——procedural 语义是"记成一条 how-to"，无需动态判定。

**PromptRegistry**（`prompt_registry.py`）按 `phase + key` 查询命名提示词。动态策略的
metadata 只写 key。查询先读 `ConfigSource.fetch("prompts.<phase>.<name>")`（S08），
缺失时读装配期 `prompts` 快照。抽取、分类和演化通过 `PromptRegistry.from_config`
接入同一配置源。动态抽取和巩固分别按 `extract` 和 `consolidate` 查询。reflect key
目前只透传给候选，默认实现不查询注册表，子类可按 `PHASE_REFLECT` 扩展。
`LLMAbstractor` 由装配注入注册表，按固定键 `prompts.abstract.default` 查询。

**prompt key 透传**：源 unit 的 `_consolidation_prompt_<strategy>` / `_reflect_prompt_<strategy>` 由 `copy_consolidation_prompts` / `copy_reflect_prompts` 透传给派生候选，供后续步骤按 key 查 PromptRegistry。`_extract_prompt_<strategy>` 由调用方在 write 时直接传入，extract 步就地消费。

### Abstractor（`abstractor.py`）

抽象与精炼/升华，产出高抽象粒度的新记忆单元。

| 方法 | 签名 | 语义 |
|------|------|------|
| `abstract` | `(units: list[MemoryUnit]) -> list[MemoryUnit]` | 对一批记忆单元做抽象与精炼，产出高抽象粒度的新记忆单元 |

超过 `CONTENT_MAX_UNIT_CHARS` 的 unit 采用**两段式**消费：先按段落边界分片逐片提炼（分片级候选 `source_unit_ids` 回指原 unit，原文事实不丢），再把每个超限 unit 替换为其提炼视图（各片候选拼接、显式截到 2000 字符的压缩视图）与未超限 unit 合并进**同一次**归纳调用——PATTERN/PORTRAIT 的跨记忆共同归纳不因分片调用拆散。多组消费时单组失败隔离跳过，不影响其它组。

类属性 `dedup_products: bool = True`（F10）：产物是否在落盘前与落点空间已有条目
做语义去重。缺省 True（事实/画像类产物语义相同即重复，向后兼容）；技能归纳
（`skill` 实现）置 False——同一技能的新旧版本内容天然相近，语义去重会把新版
误判成重复，版本演进由条目 id 幂等与版本号承载。`OrchestratingEvolver.
_evolve_consolidate` 在 `_annotate_layers` 之后读本属性，False 时跳过
`_dedup_batch` 直接落盘。

升华步的 system prompt 可由 yml 顶层 `prompts.abstract.default` 覆盖：`AbstractorProducer`
的 `llm` 实现装配期注入 `PromptRegistry`，查询非空时整段替换内置 summary / pattern /
portrait 三段文本，缺失或空白回退内置文本；产物契约（JSON 数组）由该文本自行约定。
自定义文本不改变 F16 护栏——批内含 `message_role` 时权威归因段仍前置拼接，全非用户源
仍硬拦 `portrait` 产物。`concat` / `skill` 实现不读取该 key。

### Associator（`associator.py`）

关联分析，发现记忆间的关联关系。

| 方法 | 签名 | 语义 |
|------|------|------|
| `associate` | `(units: list[MemoryUnit]) -> list[Relation]` | 在一批记忆单元间做关联分析，返回发现的关联关系 |

产出的 `Relation` 交由 IndexBuilder 写入图索引。

### Classifier（`classifier.py`）

个人文档的 `agent_direct` 分类器在同一批响应中读取 `memory_class`、`is_credential`
和 `project_fact`。仅接受三类文档。用户画像取 semantic 且清空项目标签，日志取
episodic，长期知识取 semantic 或 procedural。凭据标记优先于同一来源的其他分类，
强制长期记忆并丢弃模型生成的标签。项目事实不能进入画像。缺项和模型失败保留原文，
回落长期事实。所有原文分片共享模型等待预算。等待超时或并发名额用尽时同样降级，
迟到的模型结果不得修改记忆单元。确定性归类沿用普通分类器的默认重要度配置。该扩展不改变
默认分类提示或对话动作的错误契约。

多维分类，为记忆单元打上分类标签。

| 方法 | 签名 | 语义 |
|------|------|------|
| `classify` | `(units: list[MemoryUnit]) -> list[MemoryUnit]` | 为一批记忆单元打上 tier/主题/重要度等分类标签，返回更新后的单元 |

重要度维度与 tier 正交：实现判出重要度类别（默认七类 identity / rule / preference /
knowledge / relation / default / transient，业务可在配置表中增删），按装配期固化的
`importance_category_map` 查表写入 `system_metadata.importance`；已有值不覆盖，判类失败
回落 `default`。LLM 实现的类别段受 `globals.importance_category_prompt_enabled` 控制，
默认关：提示词不带类别段，重要度一律取 `default`。

### LayerAnnotator（`layer_annotator.py`）

分层披露标注，给已有 `MemoryUnit` 写 `layers.l0`/`layers.l1`（不产出新记忆）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `annotate` | `(units: list[MemoryUnit]) -> list[MemoryUnit]` | 为一批 unit 生成 L0/L1 标注，原地写 `unit.layers`，返回原列表 |

按 `layer_annotator_threshold`（默认 512）筛选：仅对 `len(content) > threshold` 的 unit
标注，短 content 留空。LLM 批量结果必须以合法、唯一的 ID 完整覆盖输入；重复、越界或
遗漏 ID 时整批不写。每条结果应满足 `0 < len(L0) < len(L1) < len(L2)`，仅长度不合法的
条目单独跳过，其余条目在结构校验完成后写入。超过 `CONTENT_MAX_UNIT_CHARS` 的 unit
不截断，按段落边界分片逐片生成 L0/L1：**全部片段都有效才合并写回**，任一片无效则该
unit 整体放弃本次标注——保留原有 layers（未标注为空）并 warning 上报，不提交残缺的
整篇摘要。Evolver 在 EXTRACT/CONSOLIDATE 抽取
（升华）后、去重落盘前调用。

### Router（`router.py`）

归属判定算子：逐条决定派生记忆落哪个空间、打哪些收窄维标签。与 `LayerAnnotator` 同构——契约在接口层、实现自注册、不注入即整段跳过。契约细节见 [F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md)。

| 方法 | 签名 | 语义 |
|------|------|------|
| `route` | `(units: list[MemoryUnit], ctx: RouteContext) -> list[RouteDecision]` | 逐条给出目标空间、标签、命中类别与是否丢弃 |

| 约束 | 内容 |
|---|---|
| 落点范围 | 只在 `ctx.candidates`（由 API 层按写权算出的候选空间）内选择，判定不可扩权 |
| 插入点 | 抽取之后、分层标注与去重之前。晚于去重会导致在源空间比对、在目标空间落盘 |
| 上下文通道 | `RouteContext` 经源单元的瞬态 metadata 键传入，存储层写入前移除、不落盘 |
| 生效范围 | 构建层插入点覆盖同步抽取与过程记忆两条路径；结论直写路径没有抽取环节，由 API 层把入参内容整体作为一条候选调本算子；后台演进通道从存储重读原文，取不到上下文键，不判定 |
| 失败处置 | 未装配即原样透传；判定异常时全批落 fallback 空间，不阻断写入 |
| 调用粒度 | 每批一次模型调用，不逐条调用 |

两个落盘不变量由本模块的公共函数承担，不放进任何 `Router` 实现内部——放实现内则换一个实现即可能漏掉，而漏掉的失效方向都是放行或静默收窄：

| 函数 | 作用 |
|---|---|
| `enforce_sanitized` | 目标类别声明「不含主体标识」时做一次确定性检查，命中即改落 fallback；不改写内容，也不阻断整批 |
| `with_all_tag_keys` | 补齐本次未出现的全部收窄维标签键为空串。检索侧的集合谓词在键缺失时判为不匹配，靠「不写键表示默认值」会静默收窄 |

两处调用点：本层的判定应用处与 API 层的单条判定入口。

配套数据类：`RouteContext` / `RouteDecision` / `MemoryClass` / `NarrowDim` / `SpaceNaming`，判定表由 `router` 配置命名空间声明，加载期十四条校验不通过即装配失败。解析产物由实现经 `Router.table` 向上暴露，API 层不另读一次配置。

`route_batch` 是两处调用点共用的入口：调判定、套两个落盘不变量、并对「落点不在候选集内」复判一次。三种情形一律落 fallback——未装配、判定抛异常、落点越出候选集；`apply_decisions` 随后把结果写回单元（改 scope、写判定标签与 `memory_class`、剔除判为丢弃的、剥除判定上下文的瞬态键）。

### IndexBuilder（`index_builder.py`）

多形式索引构建与维护。

**IndexBuilder 是记忆写入的唯一入口**：调用方只调本接口，正排（记忆本体）与各派生索引
由实现内部编排；上层不得自行调用 `DomainStore` 的写接口（见不变量 15）。

**正排是一种索引形式**，与倒排、向量、实体反向平级，由 `ForwardIndexBuilder` 承载。

| 方法 | 签名 | 语义 |
|------|------|------|
| `read_domain_store` | `() -> DomainStore \| None` | 可选能力：返回写入所绑定的领域真源读接口；包装器透传。未声明能力时返回 None，Evolver 必须显式配置或注入同源读接口，否则拒绝装配或写入；禁止回落默认数据面 |
| `build` | `(units, *, mode: IndexWriteMode = ALL) -> None` | 建立已启用的各形式索引；`RETRIEVAL_ONLY` 表示记忆本体已存在、只补建检索索引，`FORWARD_ONLY` 表示只交付本体 |
| `update` | `(units, *, mode: IndexWriteMode = ALL) -> None` | 更新各形式索引；`FORWARD_ONLY` 表示只回写记忆本体、检索索引不动，`RETRIEVAL_ONLY` 表示只刷新检索索引 |
| `remove` | `(units, *, mode: IndexRemoveMode = HARD) -> None` | 按每个 MemoryUnit 自带 Scope 删除索引（幂等）；`SOFT` 为软删除——只移出检索索引（search/recall 不再召回），记忆本体保留、get/list 仍可读；`HARD` 物理删除本体与全部索引 |
| `rebuild` | `() -> None` | **目标契约**：从记忆本体全量重建派生索引（删索引不丢数据的保障）；重建时也重新投影 hierarchy metadata。当前实现尚未提供该能力。 |
| `supported_write_modes` | `() -> set[IndexWriteMode]` | **公开能力**：声明本构建器实现的写入模式。默认返回 `{ALL, FORWARD_ONLY, RETRIEVAL_ONLY}`（完整写入链）；只声明 `RETRIEVAL_ONLY` 的构建器（如关系投影器 `evidence_graph`）只能配到投影位置，配到 Engine 主写入链时装配期拒绝（S09 §9 按能力声明而非 target 名/类型识别）。 |
| `vector_projection` | `() -> VectorProjectionSpec \| None` | **公开投影契约**：返回写侧向量索引使用的 `(chunker, embedder, scheme)` 投影依赖，供编排层与 `Dedup.vector_projection()` 核对等价性；基类默认 `None`，`PrivacyIndexBuilder` 因写入前会替换为隐私占位符亦显式返回 `None`（安全关闭内存 peer 复核与纯 ADD 缓冲）。 |

模块级助手 `require_full_write_chain(builder)` 承载主写入链装配守卫：声明不含 `ALL` 的构建器即抛 `ValidationError`，已接入 `cloud` / `in_memory` 两个 Engine 装配。

写接口枚举 `IndexWriteMode`（`ALL` / `FORWARD_ONLY` / `RETRIEVAL_ONLY`）表达写入范围，
删除接口枚举 `IndexRemoveMode`（`SOFT` / `HARD`）表达删除语义，均归口
`jiuwen_memory/storage/types.py`：

| 取值 | 用途 |
|---|---|
| `build(mode=RETRIEVAL_ONLY)` | 索引迁移与部分失败后的补建——本体已在，只补检索索引 |
| `update(mode=FORWARD_ONLY)` | 生命周期治理——只回写本体新状态，检索索引另行处置 |
| `remove(mode=SOFT)` | 归档 / 遗忘 / 跨 pipeline 迁移——本体保留，仅退出检索 |

**本层不解读 `unit.lifecycle`**：记忆处于什么状态、因而该对索引做什么，由调用方判定后
调对应方法。如遗忘为 `update(mode=FORWARD_ONLY)` + `remove(mode=SOFT)` 两条
互不重叠的指令（见不变量 16）。

**顺序约定：正排最先出现、最后消失。** `build`/`update` 正排在前——派生写失败时本体仍在、
索引可重建；`remove` 派生在前、正排最后——正排先删会留下孤儿派生索引，而删除路径的扫描源
正是正排，此后再也清不掉。

目标 hierarchy metadata 重建必须实现真实的 KV `scopes()` + `list(scope)` 枚举，解码
每个 `MemoryUnit` 后重新生成内容层与 hierarchy metadata；不得从旧索引反推。该能力
落地前，不得把 `rebuild()` 接口存在视为“删索引不丢数据”的当前保证。

**build 路径**（按配置启用的索引类型，各实现独立构建）：
```
MemoryUnit
├─ 关键词路：unit.content 整篇不切片
│   → Document(id=unit.id, text=unit.content,
│              metadata={unit_id,tier,lifecycle,tags,source,content_layer="l2",...hierarchy})
│   → FulltextStore.insert
├─ 向量路：Chunker 切片
│   → Chunker.chunk(unit.content) → chunks
│   → Embedder.embed(chunks)
│   → VectorRecord(id={unit.id}-{chunk.id}, vector,
│                  metadata={unit_id,tier,lifecycle,seq,content_layer="l2",...hierarchy})
│   → VectorStore.insert + KVStore 维护 chunk_id 跟踪（供 update/remove 读旧 chunk）
├─ L0/L1 分层路：
│   → unit.layers.l0/l1 非空且对应 store 已注入 → 整段不切片
│   → VectorRecord.id={unit.id}-layer-l0/-layer-l1
│   → Document.id={unit.id}:l0/:l1
│   → metadata 保留 content_layer，并复制同一 unit 的 hierarchy metadata
│   → 写独立 FulltextStore/VectorStore 实例（不同 collection/index = 分表，与 content 物理隔离）
│   → store 为 None 跳过该层（向后兼容 + 配置降级）；update 先删后建，remove 幂等删
├─ 图路（Evolver ASSOCIATE 模式编排）：
│   → FeatureExtractor → Node → GraphStore.insert
│   → Associator.associate → Edge → GraphStore.insert
├─ 实体反向索引路（EntityIndexBuilder，`entity_enabled=true` 时启用）：
│   → EntityIndexAdmissionPolicy.decide（SEMANTIC/CORE/EPISODIC 准入，WORKING/ARCHIVAL 跳过）
│   → 消费 unit.entities 明文构造 EntityMention（type 统一 PROPER；为空跳过该 unit，无 spaCy 兜底）
│   → EntityNormalizer.normalize + hash_entity_text（sha256，精确匹配 key）
│   → EntityLinkService 两级归并：hash 精确命中 → LINK；未命中 → INSERT 新实体（不做向量归并）
│   → EntityStore.execute_operations（bulk，per-item 粒度，partial failure 不抛）
│   → update 走「unlink 旧链接 + link 新内容」；SUPERSEDED（仅 lifecycle 变）不 unlink（保留 as_of 回溯）
│   → 失败全程 try/except 吞异常，不中断 build 主链路（增强层，坏了不拖累主流程）
├─ HybridIndexBuilder：纯编排，组合 forward / fulltext / vector / entity 四个子 builder
│   （默认实现；entity 子 builder 在 entity_linker=None 时跳过）
└─ 统一存储直写路：由 DomainStore 实现按自身能力建立索引时，实现退化为按 Scope 转发
```

> 注：文档索引（path → unit_id 映射）与 FusionStore 融合索引不属于本文已固化的构建接口契约，属设计预留。
> L0/L1 分层索引的召回接入未落地（为披露层预留），详见 F01。

`layers_index_enabled` 默认 `true`；对应 L0/L1 store 未配置时仅跳过该层。L0/L1/L2
记录均以 `unit_id` 指向同一真源 unit。记录到 unit 的折叠由单路 recaller 完成；
不同 recaller 的结果再由融合阶段按 `unit_id` 累加贡献，IndexBuilder 不负责召回聚合。

目标 hierarchy metadata 的精确键、空值和区间表示由
[S06-storage.md](S06-storage.md) 单点定义。IndexBuilder 必须把同一 unit 的结构
metadata 一致投影到已启用的 L0/L1/L2 索引记录；索引是派生物，必须可从 KV 中的
`MemoryUnit` 重建。

### HierarchyComposer（已实现的显式与增量 TIME 构建）

与 Extractor / Abstractor 并列，消费备齐的 MemoryUnit，经 IndexBuilder 持久化，
不自行查库、鉴权或调度。控制层 evolve_v2(HIERARCHY) 通过 Evolver 委托本算子。

```python
@dataclass(frozen=True)
class HierarchyComposeProfile:
    kind: HierarchyKind
    leaf_role: HierarchyRole
    parent_roles: tuple[HierarchyRole, ...]
    stage_options: dict[str, dict[str, str]] = field(default_factory=dict)

@dataclass
class HierarchyComposeOptions:
    kind: HierarchyKind
    leaf_role: HierarchyRole
    parent_roles: list[HierarchyRole]
    tree_home_scope: Scope
    span_start: datetime | None = None
    span_end: datetime | None = None
    metadata: dict[str, str] = field(default_factory=dict)

@dataclass
class HierarchyComposeRequest:
    leaves: list[MemoryUnit]
    options: HierarchyComposeOptions
    existing_parents: list[MemoryUnit] = field(default_factory=list)
    incremental: HierarchyIncrementalContext | None = None

@dataclass
class HierarchyRepair:
    unit_id: str
    issue: str
    expected_parent_id: str = ""
    observed_parent_id: str = ""

@dataclass
class HierarchyComposeResult:
    created_parent_ids: list[str] = field(default_factory=list)
    updated_child_ids: list[str] = field(default_factory=list)
    replaced_parent_ids: list[str] = field(default_factory=list)
    repair_required: list[HierarchyRepair] = field(default_factory=list)
    complete: bool = True
    deferred_child_count: int = 0
    pending_before: datetime | None = None
```

`HierarchyComposer.build(request)` 为首次构建，拒绝旧父边；
`replace_in_span(request)` 要求有界 span，允许新叶与旧树完整输入共同构建。
显式 Evolver 使用 replace_in_span；完整复用由 Job 在调用算子前判断，
不存在 replace_existing 字段。空候选由 Job 返回空操作，不发送给严格 Composer。

当前只支持 TIME：Snapshot→TimeSpan→Scene→Event 的非空父层前缀。
profile 按 kind 唯一配置，stage_options 只接受 TimeSpanMerger、SceneSegmenter、
EventBuilder。时间以 hierarchy 区间比较，naive 按 UTC、aware 按实际瞬间；
原始叶的 temporal、正文、来源、生命周期不变，仅更新 hierarchy。

父驻留 tree_home_scope；叶允许位于其覆盖的更细 Scope，org/space 必须精确相同。
所有结构节点以完整 Scope + id 定位。重建备齐相交旧根的整棵子树，包含区间外子叶；
先构造副本并验证，再按新父本体从根向下→叶父边→旧父归档断边→检索索引刷新写入。
旧父本体保留 ARCHIVED，旧索引软删除。无事务回滚保证；失败返回真实完成项及
repair_required，调用方须报告 FAILED。当前没有自动修复或事务恢复执行器。

逐层分组、完整事实和摘要契约见本文末尾交付部分。单层增量通过内部上下文驱动，
后台注册、候选扫描与逐层增量已接入，调度契约见 S03；ensure、多 kind 构建和自动修复尚未实现。

内部增量准备段（Evolver 请求校验与 Composer 分组、摘要、候选树验证）尚未调用持久化时，
异常以 HierarchyPreparationError（ValidationError 子类）保留原原因并向上传递。
该信号仅证明当前层未写入，不否认此前已完成的下层。显式建树保留原异常类型。
持久化调用必须在准备段之外：部分写入按 complete/repair_required 报告，未分类的
插件异常不声明无写入；控制层据此保守处理。模型摘要已有的摘录回退策略保持不变。

### Evolver（`evolver.py`）

记忆自演进。OrchestratingEvolver、DynamicEvolver、SchemaOrchestratingEvolver
保留各自普通抽取行为；HIERARCHY 共用父类分流，仅调用可选 HierarchyComposer。

| 方法 | 签名 | 语义 |
|------|------|------|
| `evolve` | `(units: list[MemoryUnit] | EvolveRequest, mode: EvolveMode | None = None) -> EvolveResult` | 对一批记忆单元执行指定阶段的演进，返回变更结果 |

#### 阶段编排契约

EXTRACT 的每次调用持有独立 `ExtractState`（sources / procedural / appraisal /
context / candidates），不得在共享 Evolver 实例上保存请求状态。阶段函数在实例内可覆盖，
调用方仍选择预先配置的完整 Evolver，不通过请求参数任意拼接阶段。

| 阶段 | 输入与输出 | 约束 |
|---|---|---|
| 准入评价 | sources → 可选 Appraisal | 异常与 proceed=False 不进入后续阶段、不收尾 |
| 上下文准备 | 本次 ExtractState → context | procedural 跳过；评价存在而 context 为空时创建空壳 |
| 抽取 | sources + context → candidates | 只产候选，不隐藏路由、标注或写入 |
| 候选准备 | sources + candidates → 补全后的候选 | 非 procedural 的 Snapshot 继承校验先于路由与写入；dynamic 另传反思 prompt |
| 路由、分层 | candidates → 目标空间候选及 L0/L1 | 路由在目标空间去重之前执行 |
| legacy 判定与写入 | candidates → EvolveResult | 保留原批量判定与有序应用的耦合，不改变写入顺序 |
| dynamic 判定、反思、写入 | candidates → decisions → 原地反思 → EvolveResult | 判定不写入，反思后执行决策；沿用原候选对象契约 |
| 收尾 | sources + appraisal + result/None | 正常空结果亦收尾；阶段 Exception 先以 None 收尾再抛出原异常；收尾自身错误只记录 |

procedural 仅沿用评价、抽取、候选准备、路由、分层与直接写入；不维护原文、不收集上下文、
不继承 Snapshot、不去重，也不传播 dynamic 反思 prompt。未配置 Appraiser 时评价和收尾均跳过；
不增加抽取器必须配置评价算子的强制装配规则。

CONSOLIDATE 按“可选整理 → 归纳 → 产物准备 → 分层 → 按产物契约直写/去重写入”执行。
Curator 已装配且返回空时，本轮不调用 Abstractor；未配置 Curator 时保持原直接归纳行为。
EXPERIENCE_CONSOLIDATE 在任何整理副作用前验证输入全部为 `memory_type=experience`、
且已装配 Curator；按完整 Scope 分组，存在未成功处理的有效经验 ID 或最新修订为有害的新归因事件时执行同一组阶段。
默认任务候选包含该空间全部有效经验，因此新增触发时旧经验也参与整理；显式候选约束仍被尊重，
不在构建层扩大候选或选择其他 profile。首次无进度记录时执行一轮。
进度仅在整理、归纳及落盘正常完成后写入同一 message_store 的
`/experience/consolidation/progress`，保存版本、已处理输入/本轮产物 ID、有害归因事件键与成功时间。
整理开始后并发写入的条目和归因事件不在本轮快照，不会被误确认；合并产物不会再次触发新增门控。
内置 ExperienceCurator 的合并判定只处理含待判断 ID 的相似组。统计、淘汰、竞争与技能维护仍使用完整候选。
失败或部分失败时保留上次成功快照。在同一 Scope 的 `/experience/consolidation/reviewed`
单独记录已完成判断的新增 ID、本轮合并产物 ID 与待重试组的成员 ID，不存正文。
下次手动或定时整理可据此恢复，整轮成功提交后清理该记录。待重试轮次与待处理作者清除均豁免新增门控。
普通 CONSOLIDATE 及其他 mode 保持原行为，周期注册间隔不在本次变更范围。
相关决策见 [Evolver 阶段编排](../features/construction/F15-staged-evolver.md)。

**EvolveMode**：
- `EXTRACT` — 信息提取
- `ASSOCIATE` — 关联分析
- `MEMORY_CONSOLIDATE` — 执行一次已授权的长期条目巩固。判定以已落盘条目为输入，保留身份和落点，通过绑定的提交操作写回。普通短事实流程独立负责增量分页、按有效可读成员的簇中心归组和组内候选判定。群体长期文档按落点及共享标记分区。团队约定可跨项目巩固，专家经验可跨团队巩固。日常记忆按文档日期分区，群体项目日记同时保留项目、团队和 Group 来源边界。选材接纳各 memory_class 以及除 ARCHIVAL 外各层级的合格条目。冷启动时，同批新条目完成归簇后可互为候选。候选先按正文匹配，再按向量相似度排序。模型每批只判断一个持久簇内的候选对，同一条变更的候选一次送完，优先合批共享旧条目的候选。控制层 EvolveJob 执行 API 绑定的巩固操作。算子通过可选的 `run` 执行边界延迟确认条目进度，所有目标条目写回成功后即提交，独立于后续摘要和画像。失效证据仅用于复核旧画像。文档个人任务返回受影响的条目 ID 及已生成的画像路径。默认索引返回条目变更；文档任务也返回生成的摘要路径。

普通记忆巩固和目录长期摘要分别由 `MemoryConsolidationProducer` 和 `LongTermSummaryProducer`
装配。API 绑定权限与执行范围，Job 经选中的 Evolver 执行已授权操作。缺少绑定时构建失败。
巩固的候选、配对、归簇及写回均按完整 Scope 与 ID 定位。模型使用局部编号。
普通记忆合并判定、长期摘要、用户画像合并、经验合并判定和技能归纳共用 `globals.consolidation_max_tokens`，
内置组件的同名参数优先于全局整理配置。整理额度和模型 `output_token_limit` 均缺失时使用 16384。
Swarm 单机的全局普通请求默认值不参与此计算，模型实例显式上限仍生效。
同时设置时取较小的正整数，并遵守端点已知上限。首次请求明确因输出上限被拒时，
在原有两次尝试内降低额度重试一次。优先采用服务端返回的上限，未提供时尝试 8192。
新额度必须为正且小于本次请求，否则直接报告错误。其他重试沿用原额度，不修改共享模型配置。
窗口限制见 S08。
同一归属与共享边界内，普通记忆可跨来源 Agent、会话、类型、类别、业务标注和事件时间比较。
日记按日期单独归簇。情景记忆事件时间不同时不得按正文直接去重。写回时复核类别、有效期和业务标注。
可替换算子在每次提交后更新共享任务结果，供取消或异常时回显此前的条目变更及摘要路径。
非文档巩固可用 `globals.memory_consolidation.embedder` 引用顶层 `embedder` 中的具名实例。
缺省优先复用 `embedder.default`。该实例也缺省时，经同一 `EmbedderProducer` 选择本地
`hashing` 实现，使用 256 维和默认空白分词。该设置仅控制 KV 巩固的聚类向量。切换具名实例时，巩固从现有
真源重新分页建簇，并先处理未完成的索引修复。

画像文档编排按同一用户选择已授权的增量输入，允许跨项目、团队、Agent 和会话，并负责分批、校验输出和原子发布。默认实现中，同簇和跨簇的独立批次均可并发判定，依赖相同条目的批次按原顺序复核，调用线程按序写回。全部目标完成写回后，个人画像与各目录摘要可并发生成。每轮同时最多执行三次内置模型调用，包含分批综合。目录长期摘要按授权目标归集候选。根摘要只取根目录的长期记忆和日记，排除 `USER.md` 和其他目录。个人和项目摘要仅在旧来源均仍授权、版本未变、提示词一致且只有新增时合并旧正文与新增材料。来源减少、变更或无法核实时重新综合当前授权材料。按上下文窗口扣除提示词、消息封装及输出预留，能容纳时只调用一次，超出时并发分批后逐层综合。模型直接返回 Markdown 正文，仅当没有可保留内容时返回 `NO_MEMORY`。仅新增时收到该结果，保留已核验的旧正文并按当前输入更新来源和缓存。非空摘要按完整 Scope 和 ID 复核全部输入。合并策略通过
`ProfileMerge.merge(current_profile, new_memories)` 返回完整 Markdown 正文。策略可通过 `needs_refresh(current_profile)` 请求在无新增证据时重排已有正文，采用同一校验和原子发布流程。策略接收的
材料已经过授权，无须访问存储、任务游标或请求身份。使用
`globals.memory_consolidation.profile_merge` 引用顶层 `profile_merge` 具名组件，或提供
`{target, params}` 内联配置。未配置时通过同一 Producer 选择 `llm` 实现，继续使用
`globals.memory_consolidation.llm`。显式选择 `llm` 策略时可在该组件的 `params.llm`
指定模型，默认引用 `llm.default`。

非默认项目日记与长期记忆可参与个人画像。本人项目和团队非日记条目可复用个人巩固授权，保留逐条读取检查，排除明确标记为其他作者的材料。群体日记不参与个人画像。无新增证据时仅尝试重排，无效结果保留原画像和游标。

- `CONSOLIDATE` — 冲突消解（近重复融合/矛盾标记失效）
- `EXPERIENCE_CONSOLIDATE` — 专用经验整理与技能归纳，仅接受经验条目且要求 Curator。
  `CurateOutcome` 记录合并组数和淘汰条数。成功组的参与条数、合并组数、淘汰条数通过
  `EvolveResult.experience_counts` 交给任务层。未完成组单独计数，不推进该组进度。
  `skills_created` 只累计本轮成功新建的 `SKILL.md` 文件。同名跳过、未通过发布检查和仅入索引的产物不计数。
  技能归纳要求名称、描述和步骤非空。缺少必填内容时重试，耗尽后该组保留为未完成，空对象 `{}` 表示正常无产出。
- `CONFLICT_CONSOLIDATE` — Schema 属性记忆的簇内冲突巩固（需注入 `ConflictConsolidator`，未注入空跑）
- `FORGET` — 清理无需继续保留的 SUPERSEDED 旧版本，标记为 FORGOTTEN 并退出检索
- `HIERARCHY` — 显式创建或重建父节点及双向包含边

`Evolver.forget_capability()` 默认返回 None。启用时返回完整的 `ForgetCapability`，
一次提供选择目标、预记来源、清理和恢复四项操作。声明不完整时在执行删除前报能力错误。
`Classifier.supports_dialogue()` 默认返回 False，返回 True 时必须实现 `classify_dialogue`。
控制层仅在取得完整能力后使用对话动作。未声明能力沿用原写入，不将不支持解释为匹配结果为空。
个人对话的 `Evolver.prepare_dialogue(units, dialogue)` 只在抽取器支持本批对话动作时启用。
普通 LLM 抽取和动态 JSON 策略通过 `ExtractContext.dialogue` 在同一响应中返回动作和普通事实，
沿用各自的来源引用协议。未使用动态策略时由 fallback 决定是否支持。直写通过
`LLMClassifier.classify_dialogue` 在原分类请求中返回动作。请求内的 `DialogueActions` 校验
来源、角色和原文，用户只能指定独立遗忘请求中的对象，助手只能标识确认前缀。分片、截断和
历史参考项不能作为指令。动态策略逐次校验原始对象和实际展示的正文，动作提示和响应解析
共用本次完整来源表。动作不生成事实，混合回复的事实需有剩余正文中的逐字证据。
`prepare_dialogue` 返回按来源提交原文和候选的操作，未启用时返回 None 并沿用原流程。
只对有完整候选的遗忘请求发起目标匹配。格式和动作有效时，普通对话和确认均不增加模型请求。

普通条目应省略 `action` 和 `text`。`action` 为 null，或去掉首尾空白后为空串或
忽略大小写的 `"none"` 时，仅在 `text` 缺失、为 null、空串或仅含空白时告警并移除
这两个字段，按普通条目校验。若空动作携带其他 `text` 值，抽取与直写分类均抛出
`InvalidDialogueAction`，拒绝该次响应。用户 `forget` 的对象必须是原文连续子串。
助手 `acknowledge` 仅用于开头明确确认移除个人记忆的回复，匹配时允许
外层引号和连续空白差异。先匹配前缀本身，以保留开头词组的引号，再尝试匹配整段外层
引号。按匹配到的原始前缀切除。角色、来源或原文不符时拒绝整个响应。
对话抽取要求外层 JSON 完整。解析失败时不从内部恢复动作。遗忘来源的冗余事实仍须
校验格式，但不计入可用候选。候选校验成功前不登记动作，纠错不继承失败响应的动作。

直写时，参与语义动作识别的每个完整来源须返回有效 `tier` 或通过校验的动作。
超时、模型异常、无效 JSON、空数组或漏项导致无法判断时，通过 `DialogueActions.failures`
按真实来源 ID 反馈错误。普通分类的默认值不能证明已识别动作。未启用动作的分类仍可降级。

普通 LLM 对话抽取允许返回合法空数组。子批调用、解析或候选校验失败时，按该子批全部来源
反馈错误，包括混批中的非对话条目。失败回执不授予遗忘或确认权限。
拆分重试或返回失败前撤销该子批暂存的所有动作，包括长消息分片
失败前已识别的短消息动作。不同子批的局部编号可以相同，错误只按本轮原始单元 ID 归属。
合批写入隔离非法动作后保留各来源的失败回执。其余情况下，
所有子批均失败时仍抛出首个错误。

个人对话使用 `prompts.forget` 下的固定键，缺失或空白时按键回退到
`jiuwen_memory/construction/prompts.yaml`。`actions` 追加到抽取或分类请求，`{roles}`
替换为当前批次允许的来源与角色，其他 JSON 花括号原样保留。动作项与事实共用响应数组，
包含 `source_id`、`action`（`forget` 或 `acknowledge`）和逐字 `text`。
发言人请求润色、翻译、改写或审阅自己的第一人称草稿时，普通 LLM 抽取优先保留正文
披露的事实和经历，沿用原文的发言人标记，并将感受与触发它的具体对象一起记录。
普通 LLM 抽取只将 `tool` 消息和历史原文用作上下文。候选校验前丢弃引用工具来源的项，
以免掩盖其他来源的格式错误。纯工具子批不调用模型，超长工具消息不单独分片抽取。
在线对话和后台抽取都只在当前子批含 `assistant` 来源时，将 `advice` 作为独立段落追加到
用户消息末尾一次。历史参考消息不触发该规则。
主系统提示词约定先执行当前请求附带的内容筛选与分组规则，再对符合条件的内容应用
完整性、细节保留、言语行为与粒度规则。开启保真模式时，最终核对也仅覆盖符合条件的内容。
助手内容的筛选策略只由 `advice` 指定，角色归因提示不重复定义该策略。
默认跳过通用建议、科普、教程和草稿改写或译文，只保留依赖个人事实的建议、直接回答
问题的具体结论或具名推荐。相关选项合并记录，依赖不同个人事实的建议与其他独立内容
按同一 `source_id` 分开，以便单独撤回。过滤助手内容不影响用户事实和控制项。
`targets` 要求返回含 `targets` 短引用数组的对象，
`retry` 仅在首次目标校验失败后追加。覆盖提示词不改变来源和目标的校验规则。

`ForgetCapability.resolve_forget(request, candidates)` 接收完整请求及有权读取的候选，模型只能选择本次
提供的短引用。格式或引用不合法时整组丢弃，在相同候选集内最多重试一次，仍不合法则报错。
返回值为选中记忆的 ID 列表。识别和目标选择均不修改存储。
个人对话的 NOOP 只在近期原文中记录重复目标 ID（S07），不改已有记忆的 `provenance`、
经验复现统计和分组写入回执。精确重复沿用命中目标，语义去重使用有效短引用。未给出编号
且只有一个可选目标时可确定归属。无法确定归属时该原文退出抽取参考，不猜测最高分目标。
`stage_forget_context(targets)` 在删除前按 `provenance` 和重复目标 ID 登记本人近期原文的
目标关联，保持原文可见性。删除后 `forget_context(forgotten)` 只让已生效目标的原文退出上下文。
`recover_forget_context(scope)` 与读取抽取上下文共用恢复逻辑。按关联 ID 批量读取同域真源，
仅对已 FORGOTTEN 的本人目标幂等清理，原文状态与标记移除同次写入。核对或清理失败时
不得将待核对的原文送入模型。恢复不重新匹配目标或执行删除。
窗口淘汰策略不变，其他同源派生记忆的状态保持不变。

```python
@dataclass
class EvolveRequest:
    units: list[MemoryUnit]
    mode: EvolveMode
    metadata: dict[str, str] = field(default_factory=dict)
    hierarchy_options: HierarchyComposeOptions | None = None
    hierarchy_incremental: HierarchyIncrementalContext | None = None
```

`metadata` 承载 correlation id、触发来源等请求级透传信息，不写回 unit 核心字段。
仅 `HIERARCHY` 接受 `hierarchy_options`，且必须提供 kind、leaf_role、parent_roles 与
tree_home_scope 与 TIME 所需 span；其他 mode 提供该 options 或 incremental 时拒绝。继续兼容
`evolve(units, mode)` 作为兼容入口，其语义等价于构造不带 metadata/options 的请求；
该入口不能触发 HIERARCHY，也不直接执行 MEMORY_CONSOLIDATE。

**EvolveResult**：

```python
@dataclass
class EvolveResult:
    created_ids: list[str] = field(default_factory=list)
    updated_ids: list[str] = field(default_factory=list)
    superseded_ids: list[str] = field(default_factory=list)
    forgotten_ids: list[str] = field(default_factory=list)
    created_units: list[MemoryUnit] = field(default_factory=list)
    hierarchy_result: HierarchyComposeResult | None = None
    profile_path: str | None = None
```

`hierarchy_result` 只在 HIERARCHY 模式返回结构结果与修复报告，其他 mode 为 `None`。

### LLM 调用尝试策略

Construction 层的 LLM 实现统一使用 `max_attempts` 与 `retry_backoff_ms`：

- `max_attempts` 表示本次逻辑调用允许的 **LLM 总调用次数**，必须是大于等于 `1`
  的整数；`1` 表示只调用一次，不重试。默认值为 `3`。
- `retry_backoff_ms` 表示两次调用之间的指数退避初始值，必须是不小于 `0` 的整数，
  默认值为 `1000`。
- 适用配置键分别为 `extractor_max_attempts`、`abstractor_max_attempts`、
  `associator_max_attempts`、`classifier_max_attempts`、`layer_annotator_max_attempts`
  和 `router_max_attempts`；对应退避键为各自的 `*_retry_backoff`，Router 使用
  `router_retry_backoff`。技能归纳（`skill` Abstractor）用独立的
  `skill_max_attempts`（F14）。
- `max_attempts` 非法时在算子构造期抛出 `ValidationError`，不得等到第一次 LLM
  调用时才失败；最后一次调用失败时原始异常向上抛出。
- 普通和内置动态 JSON 抽取遇到 `InvalidExtractionJSONError`、`InvalidExtractionCandidateError`
  或 `InvalidDialogueAction`，以及对话分类遇到 `InvalidDialogueAction` 时，若总尝试次数
  尚有余额，可在原系统提示后追加一次当前任务的格式要求并立即重试。首条消息不是系统
  消息时，在原消息前插入系统提示。只有启用动作识别的来源才追加动作规则。纠错告警只
  记录算子名和异常类型。纠错不附带失败响应，仍不合法时按原异常处理。纠错后
  如遇可重试服务错误或空响应，仍可在剩余预算内沿用已纠正的提示重试。
- 重试循环统一收敛在 `construction/llm_retry.py::call_llm_with_retry`，各算子一律委托
  之，不再各自维护循环。**超时是确定性失败，不重试**：超时判别只认 LLM 契约的统一超时
  类型（`common.errors.LLMTimeoutError` 或内建 `TimeoutError` 子类），由各 LLM Adapter
  把自家 SDK 超时异常转换后抛出（见 S07「LLM」小节）；构建层不得依赖具体 SDK 异常类名
  （S09 §9 抽象边界）——超时叠加重试会把单次超时放大为 N×timeout。
  `LLMServiceError.retryable=False` 不重发原请求。仅上述普通记忆整理可在明确输出超限时
  下调额度重试。可重试的服务错误仍受原尝试次数与
  退避预算约束，分类规则见 S07。空响应在一次调用内共用一次额外重试机会，
  不因夹杂其他错误而重置，也不突破 `max_attempts`（含首次调用）：连续空响应最多
  调用两次；总预算为三次时，连接失败、连接失败、空响应在第三次结束。空响应耗尽
  后保留原异常及异常链，置 `retryable=False` 并返回明确的重试结束提示。
  经验抽取、评价和整理的 JSON 解析失败与模型调用失败共用该预算。仅经验抽取
  允许空正文作为无候选结果，不重试；空 choices 不属于此例外。评价和整理的
  空正文仍按空响应服务错误处理。

这与 common 层的 `llm_max_retries` 不同：后者表示 SDK 在一次出站请求中的自动重试次数，
因此 `N` 次 SDK 重试最多产生 `N + 1` 次底层请求。Construction 层不再读取
`retry_max_retries` 或各组件的 `*_retry_max` 旧键；装配期发现旧键时直接抛出
`ValidationError` 并提示对应的新键名，避免升级后静默回落默认值。

各模式对 hierarchy 的行为：

| 路径/模式 | hierarchy 契约 |
|---|---|
| 普通 `write` | 默认空；调用方提供经校验的叶字段时可保留 kind/role/span，但不得写父或子边 |
| `EXTRACT` | 既有节点不变；新派生节点默认空，`provenance` 来源不自动成为父 |
| `ASSOCIATE` | hierarchy 不变；关系只写 GraphStore，不写 `parent_id` |
| `CONSOLIDATE` | 既有节点不变；新合成节点默认空，需单独建树 |
| `EXPERIENCE_CONSOLIDATE` | 复用整理归纳的 hierarchy 契约，不隐式建树 |
| `CONFLICT_CONSOLIDATE` | 既有节点不变；新产物由簇内代表单元复制，不新建父节点 |
| `FORGET` | 不改其他节点 kind/role/span；断开直接父边和全部直接子边，不级联删除父或任何子孙 |
| `HIERARCHY` | 委托 HierarchyComposer 创建/替换父节点并一致回写直接子边 |

- `created_units: list[MemoryUnit]` — 落盘产物本身。判定改写派生单元的 scope 后，调用方按原 scope 回读真源会落空，只有回传实际落盘的对象才取得到。新增与版本替换两条分支都回填；引擎的 `write` 优先取该字段，为空时才回落按 id 回读，以兼容不回填它的第三方 `Evolver` 实现。

### Dedup（`dedup.py`）

去重召回，由 Evolver 实现（`OrchestratingEvolver._dedup_batch` / `DynamicEvolver._consolidate_step`）及 infer 上下文收集调用。召回 + 阈值过滤 + 加载 + 聚合取 max 全在实现内完成；判定与落盘动作归调用方（evolver）。

LLM 的修改型判定（UPDATE/SUPERSEDE）必须绑定具体已有单元：判定结果同时携带
`existing_id`，执行层按该 ID 在当前候选的召回命中中解析目标和对应相似度。
`OrchestratingEvolver` 仅对单命中且 ID 缺省使用该唯一命中；多命中缺省、非法或不属于
该候选命中集合的 ID 一律降级为 ADD，不得回退到最高相似项执行修改。
`DynamicEvolver` 同样使用确定性短引用（`c1` / `e1..eN`），修改型判定仍要求显式短引用 ID。

| 方法 | 签名 | 语义 |
|------|------|------|
| `recall` | `(candidate: MemoryUnit) -> list[tuple[MemoryUnit, float]]` | 对候选召回已有相似记忆，返回 (unit, score) 列表（按 score 降序，同分按全部 prompt 渲染字段稳定断平）；已完成过滤自身、过滤非 ACTIVE、按 unit 聚合取 max、按 min_similarity 过滤低分。空列表 → 调用方判 ADD |
| `supports_batch_recall` | `() -> bool` | 声明是否支持批量去重召回（`recall_batch` / `begin_batch`），遵循 S09 §6；基类默认 `False`，未声明支持时调用方回落逐条 `recall` |
| `recall_batch` | `(candidates: Sequence[MemoryUnit]) -> list[list[tuple[MemoryUnit, float]]]` | 对一批候选执行去重召回，返回与 `candidates` 等长、同序的命中列表；基类默认抛 `UnsupportedCapabilityError`，具体实现放 `dedup_impl/`（如 `VectorDedup` 合批 embed、在后端声明 `StoreCapability.BATCH_SEARCH` 时走 `search_batch` 并按 Scope 合批 KV `mget`） |
| `begin_batch` | `(candidates: Sequence[MemoryUnit]) -> DedupBatchContext` | 执行批量初次召回并返回抽象批复核上下文 `DedupBatchContext`（具体上下文实现在 `dedup_impl/`）；基类默认抛 `UnsupportedCapabilityError`。当后端 `similarity_metric()` 为 `"cosine"` 或 `"ip"`、高分优先且已注入 `Chunker` 时声明 `supports_peer_recheck=True`，并经公开 `vector_projection() -> VectorProjectionSpec | None` 契约与写侧 `IndexBuilder.vector_projection()` 核对等价（`scheme`/`chunker`/`embedder` 一致时方由 Evolver 启用同批内存 peer 复核，不一致或未知时安全回退逐条路径）；启用后按共享 `project_vector_text`（含 `PROCEDURAL searchable_text`）+ `Chunker` + MaxP 与后端一致度量比对同批 peers，仅缓冲全新无依赖纯 `ADD` 并经既有 `build_grouped` 合批落盘（遇 `UPDATE`/`SUPERSEDE`/`older`/重试前先刷出缓冲纯 `ADD` 再走原单条路径，并同步更新 peer 池） |
| `vector_projection` | `() -> VectorProjectionSpec \| None` | 公开向量投影契约，供编排层在不访问私有属性前提下核对去重读侧与 `IndexBuilder.vector_projection()` 是否共享等价切片/向量化投影（S09 §3/§7）；非向量路或未注入 `Chunker` 时默认返回 `None` |

**score 量纲**：倒排路（词重叠率）为 `[0, 1]`，向量路 `cosine` 及单位归一化向量的 `ip` 同为相似度高分优先量纲（`[-1, 1]`，常规非负语义区间 `[0, 1]`）；若使用未归一化向量的原始 `ip`，分数随向量范数缩放而不受 `[0, 1]` 约束，阈值需按实际向量范数配置或对嵌入做 L2 归一化。

**内置实现**（缺省装配按 `vector_enabled` 选 vector / keyword）：
- `VectorDedup`（`vector`）— Embedder → VectorStore.search / search_batch，cosine/ip；record_id 为 `{unit_id}-{chunk_id}` 需解析
- `KeywordDedup`（`keyword`）— FulltextStore.search，词重叠率；Document.id = unit.id 恒等无需解析
- `ShadowDedup`（`shadow`）— 显式配置使用文档 shadow 召回，保持相同候选召回契约

**降级契约**：实现内部任何异常（Embedder/Store 失败）都吞掉并返回空列表——去重是尽力而为，不可阻断演进。

### Curator（`curator.py`，mem2.0）

周期整理算子，可选装配（orchestrating/dynamic 实例参数 `curator` 声明引用名，或使用
`curator` 命名空间的 `default` 实例；两者皆无即不接线，普通 CONSOLIDATE 直接升华，
现有行为不变）。经验专用 EXPERIENCE_CONSOLIDATE 明确要求装配 Curator。

| 方法 | 签名 | 语义 |
|------|------|------|
| `curate` | `(units: list[MemoryUnit]) -> list[MemoryUnit]` | CONSOLIDATE 升华**之前**调用：整理本轮读入的条目，返回参与后续归纳的条目；失败轮返回空列表（本轮不归纳） |
| `curate_with_status` | `(units: list[MemoryUnit]) -> CurateOutcome` | 经验专用 mode 使用显式 succeeded；区分成功后全部退休与失败。旧插件默认包装 curate，空结果保守视为未成功；内置经验算子明确报告部分失败 |

接线不变量：`curate` 异常冒泡（不进升华）；返回集是「参与归纳」的条目，非
经验类型的条目不得混入。整理器筛选有效经验并按实际 `org + space` 分组，
不要求预先列举空间；范围仍受任务候选、空间授权及逐桶检查约束。
Local 的草稿按 `org + space` 分目录保存并校验文档头，同名保护限定在当前空间。
仅写文件的技能归纳按草稿 ID 去重后再应用每轮上限，未处理的组保留续跑进度。
启用经验后，`globals.experience.skill` 默认为 `true`，显式设为 `false` 可关闭技能生成。
旧版 `curated_spaces` 中省略 `skill` 的空间继承全局开关，显式布尔值覆盖全局设置。
`skill_release` 仍为 manual / auto（默认 manual），`repro_unit` 为 auto / user / trajectory，auto 逐实际空间运行时解析。
旧版空间配置不限制整理范围。运行摘要条目
`memory_type=experience` + `EPISODIC` + 标签 `run-summary`，只写本体不建索引，
编辑者用 `list` 按 `memory_type` 与标签列出。

整理流程与失败隔离的分层语义（第 0/1 步失败本轮中止；第 2-6、8 步失败记
运行摘要跳过；簇级失败只跳过该簇）、按作者清除协议（space 删除回调写
`/experience/erased-authors/{摘要}` 标记 → 下一轮聚合之前删该作者事件、退休「只剩
该作者复现」的条目、删标记；统计随聚合全量重算）的决策与取舍见
[经验记忆与技能沉淀](../features/construction/F14-experience-memory-and-skill.md)。按作者清除的
登记回调由装配注入 `SpaceLifecycleService`（S03），密钥与评价算子的
`author_key` 同值。

## 数据结构

### MemoryUnit（`common/type_def/memory.py`）

| 字段 | 类型 | 语义 |
|------|------|------|
| `id` | str | Scope 内唯一 id |
| `scope` | Scope | 归属 scope |
| `tier` | MemoryTier | 认知角色（working/core/episodic/semantic/procedural/archival） |
| `segments` | list[Segment] | 内容段列表（多段内容投影，每段含 content+assets+source） |
| `source_ref` | str | 来源引用（RawPayload id / 会话 id 等，可溯源） |
| `temporal` | Temporal | 时间：t_event / t_ingest / t_valid / t_invalid / t_message |
| `provenance` | list[str] | 演进血缘（多→一）：由哪些 unit 抽取/升华/合并而来 |
| `supersedes` | str | 版本链（一→一）：本版取代的上一版 id（空=首版） |
| `tags` | list[str] | 标签（检索前置过滤用） |
| `system_metadata` / `user_metadata` | dict[str, MetadataValueType] | 系统/用户双命名空间元数据（保留 JSON 标量原生类型）；Schema Property 可用系统字段承载实体分组键与事件精度/区间 |
| `lifecycle` | LifecycleState | 生命周期状态 |
| `entities` | list[str] | L2 记忆里由大模型抽取得到的实体文本（明文）。entity linker 建反向索引时只消费本字段构造 `EntityMention`，为空时直接跳过该 unit（已砍 spaCy 兜底，无回退抽取，见 [F06](../features/retrieval/F06-entity-recall-channel.md)）。默认空，向后兼容 |
| `vectors` | list[ChunkVector] | content 的 chunk 级向量投影：构建期由 IndexBuilder 在 `vector_enabled` 时按 VectorIndexBuilder 同管线（Chunker 切片 → 共享 Embedder 逐 chunk embed）填充，`id`/`seq` 与 Chunk 对齐，随本体经 `DomainStore.add/update` 下传；一体化数据面实现消费它自建 chunk 级向量索引（record id 沿用 `{unit_id}-{chunk_id}`），CompositeDomainStore 仅随本体持久化。空列表表示未向量化；codec 加字段兼容演进，`_v` 不升（见 F06-unified-index-builder） |

构建层直接消费 S07 定义的 `HierarchyRef` 和层级枚举。TIME 父节点复用既有
segments、layers、tier 和 metadata 槽位，结构边只写 hierarchy；`content/assets/source`
仍是基于 segments 的只读合并视图。精确类型与默认值见 [S07-common.md](S07-common.md)。

### Relation（`common/type_def/feature.py`）

| 字段 | 类型 | 语义 |
|------|------|------|
| `source_id` | str | 关联起点（记忆单元/实体 id） |
| `target_id` | str | 关联终点（记忆单元/实体 id） |
| `relation` | str | 关系类型（caused_by / refers_to / corefers ...） |
| `score` | float | 关联置信度 |
| `metadata` | dict[str, Any] | 附加信息 |

### Segment（`common/type_def/memory.py`）

| 字段 | 类型 | 语义 |
|------|------|------|
| `content` | str | 文本内容（索引与检索的对象） |
| `assets` | list[str] | 本段原模态资产引用（图像/音频原件等） |
| `source` | Modality | 本段来源模态 |

`MemoryUnit.content` 是所有段 `content` 以换行连接的只读合并视图。

## 实现注册机制

```
jiuwen_memory/construction/<算子>_impl/
    __init__.py             # 重导出实现类
    <impl_class_snake>.py   # 具体实现 + 尾部 @XxxProducer.register("name")
```

各 Producer：`ExtractorProducer` / `AbstractorProducer` / `AssociatorProducer` / `ClassifierProducer` / `IndexBuilderProducer` / `DedupProducer` / `EvolverProducer`；`RouterProducer`（可选装配，首版只有模型实现）；`AppraiserProducer` / `CuratorProducer`（mem2.0，可选装配）。
注册由 `construction.bootstrap.register_constructors` 统一触发。

> 当前有哪些实现、文件职责、行为铁律归 [`jiuwen_memory/construction/AGENTS.md`](../../jiuwen_memory/construction/AGENTS.md)，本 spec 只列契约。

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S01-ingest_access | 本层接收接入层产出的 MemoryUnit 做落盘+索引 |
| S03-control | Engine.write 路径调用本层 IndexBuilder.build，Engine.evolve 路径调用本层 Evolver |
| S04-retrieval | 检索层消费本层构建的内容索引、Schema 时间投影和 Entity → Property 反向索引 |
| S06-storage | 本层通过注入的 Store 抽象做真源与索引持久化 |
| S07-common | 本层消费 Chunker/Tokenizer/Embedder/FeatureExtractor/LLM/Reranker 共享插件 |
| S08-config | Prompt 文本与模型晚绑定经 ConfigSource；业务入参只传 prompt key |
| F07-collective-memory | `Router` 是本层承担的归属判定算子；判定表配置、生效范围与失败方向由该规约定义 |
| architecture.md §4/§6/§8 | 分层记忆结构 / 多形式索引 / 记忆自演进 |

## 同步 infer 的 Snapshot 继承

Orchestrating/Dynamic Evolver 在抽取后、归属路由前，仅为明确 infer=true 的 TIME/Snapshot
来源传递叶身份。匹配要求完整 Scope 相同，优先唯一 source_ref，无法解析时完整解析
provenance。涉及参与继承的来源时必须唯一；明确全部来自非参与来源的候选允许多源，
保持普通抽取行为。缺失、无法解析或跨 Scope 的来源引用仍拒绝，不能猜测是否参与继承。
先验证整批候选再赋值，
避免引用失败留下半批结构。独立 Extractor、procedural、Schema 与普通后台 EXTRACT
不自动获得该继承语义。KeywordExtractor 清除 deepcopy 带出的结构，防止沿用来源父子边。

继承只复制 kind/role/span 和 ACTIVE 状态，不复制边、ordinal、tree_memory 或修改 temporal。
对于未挂树的 TIME/Snapshot，缺失时间端点保留 None，不在继承或去重时自动补齐。
写入缺时提示的容忍不改变默认结构校验；显式和自动建树已在候选层跳过未挂树缺时叶，再严格校验树。
去重 ADD 保持一条候选；NOOP 不修改已有节点；UPDATE 用新叶区间替换，不做区间并集，
缺少新提示则保留旧结构；SUPERSEDE 保留原版本替换规则。UPDATE/SUPERSEDE 涉及已挂树
节点或其他树角色时，在正文合并和存储写入前拒绝，避免产生未经维护的父摘要/边。
这些检查不构成批量事务；它们保护当前决策涉及的记忆，之前成功的独立决策不会回滚。


## TIME 分组与逐层事实摘要

`HierarchyComposeOptions` 指定 kind、叶角色、非空父角色前缀、tree_home_scope，
以及可选成对区间和新父 metadata。仅实现 TIME/Snapshot，父链为
TimeSpan→Scene→Event 的非空前缀；调用方原始叶不被分组与摘要过程修改。

`HierarchyComposeProfile` 固定树形与三个阶段选项。TimeSpan 的 gap_seconds 表示
整组累计区间跨度，等于阈值不切分；单个超长叶保持原子性。Scene 可设最大跨度，
Event 不设时间跨度窗口。会话、上下文、结束信号、语义判据按各层配置执行。

每层先生成结构与摘要，再进行上一层分组。完整事实独立于摘要逐层传播，
结构摘录数量/长度上限仅约束回退正文。摘要失败保留结构摘录，父 L0/L1 标注失败
保留空层；模型缺依赖属于配置错误。时间比较统一使用 common 的 UTC 解释规则。


### 显式构建持久化契约

`HierarchyComposer.build(request)` 拒绝已有父边；`replace_in_span(request)` 要求
有界时间范围和相交旧根的全部父层、叶节点。两者返回 HierarchyComposeResult，
包含 created_parent_ids/updated_child_ids/replaced_parent_ids/repair_required/complete。
新父与子边写入前严格校验，正文与来源不通过树构建修改。部分失败不保证回滚，
调用方不得将 complete=False 或非空 repair_required 当作完整成功。


### TIME 单层增量构建与封口

内部增量上下文可携带 `write_admission: Callable[[Scope], None] | None`。
周期任务必须从 API 注入该回调，Composer 不实现授权或接收身份；直接内部纯构建请求
仍可不带回调。准备完成后，先对实际父/子目标 Scope 执行准入检查；随后每批
IndexBuilder 真源及索引写入前再次检查。准备阶段拒绝以 HierarchyPreparationError
报告本层未写入；写入期间拒绝按现有部分失败协议返回完成项和 repair_required。
不承诺空间状态改变与底层写入间的原子性，已发生的部分写入不能宣称回滚。

`HierarchyComposeRequest.incremental` 是可选的内部 `HierarchyIncrementalContext`，
包含 `settle_at`（本轮时间）、`ready_before`（下层待定最早起点）与
`supporting_units`（输入根的完整后代）。只允许 profile 中相邻的一层，输入根不得已挂父。
`build` 处理增量；`replace_in_span` 拒绝增量上下文。既有显式请求语义保持。

非尾组按已形成的边界尝试封口；尾组要求本轮时间减组最大结束时间严格大于
`settle_seconds`。TimeSpan/Scene 未配置静默时回退至各自分组跨度，Event 默认三天。
待提交组不能越过下层待定起点，也不能与后续待定组重叠，只提交安全连续前缀。
未封口组不生成摘要、不写父节点。静默不改变显式分组结果。

新增 `HierarchyComposeResult.deferred_child_count` 和 `pending_before` 表达等待数量
与最早待定时间。已挂下层子树保持正文、披露层与直接子边，仅为本轮输入根补父边；
完整证据与双向引用必须校验通过，部分写入仍返回 repair_required。


Evolver 的可选能力 `hierarchy_profile(kind) -> HierarchyComposeProfile | None` 返回其
绑定 Composer 的配置快照；默认 None，不为自动任务构造另一套模型依赖。
`EvolveRequest.hierarchy_incremental` 仅供内部周期任务使用：非空时以相邻单层请求
委托 Composer.build；为空时沿用显式 replace_in_span。Dynamic/Schema Evolver 继承该
委托路径，原 `evolve(units, mode)`、显式分组和重建行为保持。


## 证据关系构建与冲突消解

`Associator.configure_relations(catalog)` 是可选能力，默认报不支持；支持者接受构建与检索共用的启动关系目录。模型产出候选不因置信度高自动成为验证事实，缺原文依据或端点无效的候选不生成关系。

`ConflictResolver` 继承 ConstructionOperator，类型 CONFLICT_RESOLVER，Producer 命名空间 conflict_resolver；resolve(memory_a, memory_b, edge, context) 返回 Resolution(decision, reason, candidate)，不直接修改正文。策略链对 advisory 保留差异，对证据不全和多方冲突升级复核；人工裁决优先于自动结果。

模型裁决的有 choice 空正文按无法判断处理，单次调用后返回 `ESCALATE` 候选，
允许关系保存为未决状态；缺失 choices、连接故障、鉴权失败、限流和超时等错误
继续传播。该局部降级不改变普通记忆抽取的空响应重试策略。

关系端点的记忆正文仍通过既有写入链落盘为 MemoryUnit；角色模式的关系记录真源位于 Registry KV。证据图 IndexBuilder 只接已提交记录的 RETRIEVAL_ONLY 投影，拒绝代写正文；按命名空间内确定 ID 幂等重建。修订/撤回先作用于真源，再更新图，查询必须回查，详见 [S11](S11-cross-agent-continuity.md)。

### 文档模式的技能文件输出

配置 `skill_files` 的文档构建器将通过自动试用检查的技能交给宿主技能库，
只创建新的 `SKILL.md`；后续记忆条目更新、删除和索引重建不管理该文件。
该装配下，技能归纳丢弃未通过自动试用检查的产物。

### IndexBuilder 写入模式声明

IndexBuilder 须以公开能力 `supported_write_modes() -> frozenset[IndexWriteMode]` 声明其支持的写入模式；默认实现返回全部模式。只声明 `RETRIEVAL_ONLY` 的构建器（如证据图投影）是部分能力，装配器在把构建器放到主写入链（需要写入本体与索引）的位置时检查该声明，不满足即启动失败。判断只依据能力声明，不按 target 名、模块路径或具体类型识别（S09 §9）。依赖外部图存储的构建器须由装配方注入已解析的 GraphStore 对象，不在构建器内部另行解析同名依赖。

### 投影依赖与自动遗忘保留

`IndexBuilder.projection_graph()` 默认返回 None，关系投影器返回所用 GraphStore；装配器只通过该公开声明核对实例，不读取私有字段。`Evolver.configure_retention(guard)` 注入证据保留检查，`retains(unit)` 为 true 时自动 FORGET 不得删除；未配置默认 false。关系真源和接续原始事件不得交给常规抽取、巩固或遗忘改写。

### 条件更新写入链

`IndexBuilder.supports_conditional_update` 默认 false；`update_if_unchanged(unit, expected_digest)`
先通过后端 CAS 提交真源，再刷新本实现承载的检索投影。false 表示未写入；异常可能发生于
真源已提交后的投影阶段，调用方必须核对冻结的前后摘要，不能据此创建第二条记忆。
恢复可对匹配更新后摘要的同一内容再次条件更新以修复投影；不重新调用抽取或巩固模型。
Schema 装饰器未声明此能力时继续拒绝，不绕过其派生写入契约。

## 隐私保护的构建边界

启用时，任何 IndexBuilder target 在正文/索引写入前统一复检段正文、L0/L1、实体、标签、
业务元数据和事实文本。组合构建器的同一对象只由外层保护一次，新增对象仍需保护；
ALL/FORWARD_ONLY/RETRIEVAL_ONLY 与 HARD/SOFT 原有语义保留。
索引包装层不提前提交或删除清单，私有关联由 KV 真源写入/删除边界维护；构建成功后
只同步指纹匹配的已提交修订号。索引失败不撤销幸存真源的私有状态，部分成功批次逐条
保留对应版本；`remove_with_scope` 等仅移除投影的操作不撤销关联。
派生、分层标注和去重可使用本次原文，统一在索引投影前保护；图节点/关系的直接写入
也在持久化边界保护。原始等级不得因线索被替换而自动下降。Schema 辅助实体注册表
在 KV 和向量/全文索引生成前保存不可还原的安全投影，正式 Source/Property 保留可逆保护。
合法占位符保持幂等，未知/过期/无来源或格式损坏的占位符拒绝，不能回落原文。
内容型 prompt 的完整分批保留原子占位符及长度上限；判定型 prompt 的头尾截断把跨界引用
完整移入省略区，不把半个引用送入后续模型。小于单个引用的分批上限明确拒绝。
受控路由只重绑定已授权目标的密文引用；同组织范围及关联校验见 S10。

## 文档事实与团队结论算子

| 注册名 | 契约 |
|---|---|
| extractor.document_fact | 复用 AgentLlmExtractor，要求候选 project_fact 为布尔值；与 agent_llm 一样，项目事实只取来源 project 或 coords.project，缺少有效项目时跳过当日及长期项目候选，按批次告警并统计跳过数 |
| extractor.team_llm | 从带角色的瞬态来源抽取群体记忆，并按条目选择本次允许的落点，见 [Team 来源抽取](#team-来源抽取) |
| dedup.project_team | 复用 ShadowDedup 相似度算法。普通记忆排除 team_memory，团队候选限定同项目、同团队。个人日程只与同项目、同为 personal_daily 的非群体日记去重。未标记的普通日记排除个人日程。 |
| classifier.team_document | 给原文设 memory_class=team_memory；可通过 base_classifier 委托既有分类器保留 tier/tags/importance 行为 |

以上是 Producer 的 target 注册名；具体实例名由配置决定。算子不根据 source_app 或
memory_scene 选择业务策略，调用方通过 profile 选择实例。通用 agent_llm、shadow
不包含 Team 策略。团队结论的 infer=false 路径保持分类后直接落盘，不增加抽取和去重。
应用标签校验在 Provider；数据格式、路径与 Scope 约束仍由内核和存储保证。

## 批量抽取与批量建索引（F10）

两个能力均为**非抽象、默认不支持**的契约，避免要求仓库外实现重写：

| 组件 | 声明 | 原语 | 默认行为 |
| --- | --- | --- | --- |
| `Evolver` | `supports_grouped_extract() -> bool` | `evolve_grouped(units) -> GroupedExtractResult` | 声明 `False`；原语抛 `UnsupportedCapabilityError("grouped_extract", ...)` |
| `IndexBuilder` | `supports_grouped_build() -> bool` | `build_grouped(units) -> list[UnitCommitStatus]` | 声明 `False`；原语抛 `UnsupportedCapabilityError("grouped_build", ...)` |

`GroupedExtractResult` 携带 `EvolveResult` 与 `sources: dict[str, list[str]]`
（派生 unit id → 来源 unit id）。来源缺失的派生 unit 由编排层整批共享并记
`shared_attribution` 降级信号；抽取在落盘前失败抛 `ExtractNotCommittedError`
（可安全重放），落盘后失败不包装（重放可能重复，按未知处理）。只有多条输入才退回
逐条抽取，单条直接按原始原因返回失败。错误映射与隔离见 [S03](S03-control.md#锁与失败语义)。
普通与动态抽取仅在生成候选的调用中将模型超时和服务错误的 `during_extraction` 设为 `True`，表示本次派生记忆尚未提交。调用方可据此区分候选生成失败与去重、反思或落盘阶段的错误。

`UnitCommitState` 三态：`COMMITTED` / `FAILED` / `UNKNOWN`。`UNKNOWN` 表示
「写入已发出但结果未知」，调用方不得假定未提交；后续条目在首个失败后为 `FAILED`。
`COMMITTED` 只表示正排（真源）已确认提交，检索索引仍可能附带 `error`——即
`COMMITTED + error` 表示部分成功，不能当完整成功。

回执对齐：unit id 只在 Scope 内唯一，消费方不得按裸 `unit_id` 建表。必须使用
`align_unit_receipts` 的「位置 + `(scope, unit_id)`」结果：数量一致且位置 id 匹配时按位置；
数量不符时只采信一一对应的 id；同一 id 多候选或返回多份回执（无论顺序）一律 `UNKNOWN`。
索引维护、错误归属、隐私修订刷新与入库记账都按对齐后的位置执行。

`build_grouped` 抛错（取消除外）时，调用方无法确认哪些 unit 已落盘：一律按 `UNKNOWN`
返回（`WriteIncompleteError` + `recover_then_retry`），不得当普通失败或自动重放；原始异常
经消息与 `__cause__` 保留供诊断。隐私包装器只为 `COMMITTED` 条目刷新修订号；刷新失败
保留该条 `COMMITTED`、生成单条复合错误（原错误挂 `__cause__`），后续条目继续。


## Team 来源抽取

索引模式的集体记忆按目标 Scope、作者、有效落点和可见范围区分相同正文，并保留不同事件时间和不同观察日的日记。命中去重索引后，须回读所有分片，核对正文、归属、生命周期和有效期。

索引模式的历史用户原话经 `ExtractContext.recent_originals` 单独送入 `recent_user_context`。每条参考携带正文和自己的 `observation_date`，缺少日期时留空，不套用确认当天的日期。历史内容不分配来源短号，不能作为新证据、画像资格或独立提取对象。当前来源、历史参考均不随派生条目持久化。

Team 具名抽取器实现同一 `Extractor` 契约。输入为本轮瞬态来源单元，`ExtractContext`
可携带宿主已授权的落点集合。模型在一次响应中逐条返回正文、原文证据和落点。
同一来源可产生多个独立条目，每条引用支持自身及其适用条件的最短原文片段。
抽取器校验证据属于引用的来源、落点在允许集合中。通常将真人引文作为用户事实正文。已校验的卡片选项须引用完整的字面答复，正文由选项与问题确定性生成。
有授权项目时，同一模型响应可返回项目工作进展，只有落点为 `project` 的 `daily` 候选可进入项目日记。缺失有效来源角色的输入由抽取器拒绝。源片段不随派生条目写入。

## 视频语义标签

视频结构化规约包络可包含 `tags: list[str]`，由文本模型依据已有描述和事件总结归纳；缺失或生成失败视为空数组，不使已成功的视频感知失败。最多 10 个模型标签，每个最多 20 字。构建侧将其与来源标签按手动优先合并、去重，仅补足到 20 个（已有来源超过 20 个时不截断来源标签）；CLM 和 ELM 均写入顶层 `MemoryUnit.tags`，不是元数据字段。


## 群体日程抽取

Team 的第一阶段 daily 候选包括已确认项目日程、计划及当日事实进展，单段 user/agent/assistant 来源足够，不依赖助手重述、已完成交付或跨任务价值。计划只表示安排成立，不能标为已经完成。抽取的证据和来源校验保持不变；裸确认、推测和明确不记忆内容继续排除。显式保存日记的确定性写入契约见 S02「群体文档入口」，不以降低模型采样温度替代可靠写入。
