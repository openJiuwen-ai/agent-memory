# Agent Memory Construction（构建层）

**规约文档**：[S05-construction.md](../../docs/specs/S05-construction.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。

接收接入层产出的 `MemoryUnit`，统一经 `IndexBuilder` 交付本体并构建多形式索引。
可插拔算子由 Extractor、Appraiser、Curator、Abstractor、Associator、Classifier、
IndexBuilder、Router、Dedup、LayerAnnotator 与 Evolver（默认 `OrchestratingEvolver`、动态四步
`DynamicEvolver`，以及显式启用的 `SchemaOrchestratingEvolver`）组成。

> 契约（接口签名/数据结构/不变量）见 [`docs/specs/S05-construction.md`](../../docs/specs/S05-construction.md)；设计理念与决策取舍（双通道/演进闭环/依赖关系）见 [`docs/features/construction/F01-construction-spec-design.md`](../../docs/features/construction/F01-construction-spec-design.md)。本文件只记当前实现地图与本地约束。

## 模块地图

`DialogueActions.sources` 只包含当前请求授权执行动作的完整来源。普通 LLM 抽取、动态 JSON
抽取或直写的 LLMClassifier 在原请求中识别动作。OrchestratingEvolver.prepare_dialogue
先读历史，再抽取，最后按来源分段提交原文及候选。resolve_forget 只选择本轮可见的候选。
`DialogueActions.failures` 按真实来源 ID 记录错误。普通抽取向 `record_failure` 传入失败
子批的全部来源，包括非对话条目。直写分类只传入参与动作识别的完整来源。
空动作只有在没有正文时才按普通项处理，携带正文时拒绝整次响应。确认只匹配开头，
保留原文前缀供切片，遗忘对象仍逐字校验。抽取只展平一层嵌套数组或解包白名单单键数组，
保留多键对象中的动作和凭据供校验。解包后为空时从该 JSON 末尾继续扫描。
对话抽取拒绝从损坏的外层 JSON 恢复动作。遗忘来源的事实不计入可用候选。
普通及动态 JSON 抽取在候选构建成功后登记动作。格式或动作纠错复用 `llm_retry` 的总尝试
预算，至多纠错一次，服务错误和空响应仍按剩余预算重试。纠错提示只描述当前任务。
对话分类只纠正无效动作，EchoLLM 和自定义动态响应协议不追加 JSON 纠错指令。
普通抽取和直写分类按子批隔离非法动作。单来源子批直接反馈错误，其他子批无需重放。
抽取子批失败时，拆分重试或返回错误前先清除该子批暂存的遗忘和确认动作。
成功子批可以只含动作或合法空数组。
直写时参与动作识别的完整来源必须返回分类或动作，不允许用默认分类掩盖未识别的指令。
非对话分类的降级行为不变。
普通和动态 Evolver 将 NOOP 命中的记忆 ID 关联到近期原文，不改已索引记忆的 provenance 和写入回执。
动态 JSON 策略的动作提示与解析共用本次完整原文表。分片和截断内容只能作为普通事实来源。
Classifier 通过 supports_dialogue 声明动作识别。Evolver 通过 forget_capability 成套提供遗忘操作。
stage_forget_context 在单条原文上登记待核对的目标 ID。forget_context 按已提交目标清理原文。
recover_forget_context 和抽取前读取历史时，均按写入方真源核对已遗忘目标，保留其他独立派生记忆。
后台 FORGET 仍只处理允许清理的 SUPERSEDED 旧版本。

文档构建器复用 `skill_file_output.py` 写技能文件。默认仅写试用或已批准的技能，Local 配对启用 `drafts_only` 后仅写草稿。

| 文件 | 职责 |
|---|---|
| `conflict_resolver.py` / `conflict_resolver_impl/` | 冲突消解契约/Producer；verification、recency、llm、chain 实现；`pipeline.py` 提供 `resolve_discovered_conflicts`（旧关联器 contradicts 转候选证据、注入式消解、绝不自动确认） |
| `associator_impl/evidence_llm.py` | 按共享关系目录发现有原文依据的候选 |
| `index_builder_impl/evidence_graph.py` | 已提交关系的 RETRIEVAL_ONLY 图投影；不写正文；要求有向邻接与条件投影能力，证据图只能用普通图后端，`shard_routed` 构建期拒绝 |
| `base.py` | ConstructionOperator 基类 + OperatorType 枚举；`ExtractContext` 携带 `appraisal`（评价结论，可选） |
| `extractor.py` | Extractor 接口：信息提取（低抽象粒度） |
| `appraiser.py` | Appraiser 接口：写入准入与评价（抽取之前 `appraise`、流程结束 `finalize`）+ `Appraisal`（`proceed` 短路 / `data` 实现自定义）+ AppraiserProducer 工厂；可选装配，不配置即不接线（同 Router/LayerAnnotator 形态） |
| `experience.py` | 经验记忆的构建侧部件单文件（轨迹与判定记录及两 Store——轨迹记录带生产者主体 `producer` 与凭据指纹 `credential_id`、背景块 `context`（v3 §2.1，生产者只认认证结果注入的内核保留键）/ 报错规则 / 轨迹消息（含工具调用摘要 `tool_call_digest`）/ 密钥清洗与脱敏 / 危险操作清单 `risky_operation_hit` / 作者摘要 HMAC / 部署配置解析 `parse_experience_config`（`ExperienceConfig`：`memory_class`/`default_space`/`curated_spaces`，v3 §2）及其 `resolved_repro_unit`（`auto` 口径装配期按落点解析到底：写入者自己的空间按 trajectory、其余按 user）与 `space_naming_of` / `ExperienceAppraisal` / 按作者清除的登记回调 `make_erasure_callback`），评价与抽取算子共用；技能归纳与技能识别共用 `tool_call_digest`。效用域部件（效用事件、统计记录、`UtilityStore`、策略取值、质量分、`usage_ref`）下沉 `common/experience.py`——检索侧选取算子也读，按 F09 分家线（读者）拆分 |
| `curator.py` | Curator 接口：周期整理（CONSOLIDATE 与 EXPERIENCE_CONSOLIDATE 归纳之前 `curate`，返回参与归纳的条目）+ CuratorProducer 工厂；可选装配，不配置即不接线（同 Appraiser 形态） |
| `abstractor.py` | Abstractor 接口：抽象与精炼/升华（高抽象粒度）；类属性 `dedup_products`（缺省 True）声明产物是否过语义去重，技能实现置 False |
| `associator.py` | Associator 接口：关联分析（实体共指/因果链/引用关系） |
| `common.py` | 构建层共享工具：LLM 尝试策略、派生 metadata 继承、F12 重要度（`parse_importance` / 类别查表 `importance_category_map_from_config` / `inferred_attribution` / `fill_missing_importance` / `merge_importance_max` / prompt 类别段）、向量索引文本投影 `project_vector_text` 与公开投影契约 `VectorProjectionSpec`（`PROCEDURAL` 优先取 `searchable_text`，由索引构建与 `VectorDedup` 同批内存复核共用并在编排层核对等价），以及 F01 模型可见短引用协议的唯一实现：`build_prompt_id_map` 生成正反向短引用、`resolve_prompt_id` 统一宽容解析、`batch_source_table` 提供分类/路由的位置表、`is_ordinal_reference` / `strip_batch_reference_shell` 提供底层校验；各算子不得复刻映射或解析 |
| `extractor_impl/agent_evidence.py` | `agent_llm` 和 `document_fact` 按 `evidence_type` 核对消息角色、原文、提案和交付回执。连续原文校验使用与 Team 共用的 `common.source_evidence`。 |
| `message_role.py` | 对话消息角色公共辅助（F16）：`message_role_of`（优先 `MESSAGE_ROLE_KEY`，只读兼容旧 `"role"`）、`filter_effective_units`（普通跳 `system`/`developer`，过程记忆仅跳 `system`）、`format_role_line` 与 `(as_utc(t_ingest), unit.id)` 保序键 |
| `classifier.py` | Classifier 接口：多维分类（认知角色/主题/重要度） |
| `document_classification.py` | 个人文档原文的来源映射与模型分类结果约束，保留正文和 Scope |
| `prompt_strategy.py` | 动态抽取/巩固/反思 prompt metadata 的解析与传递（key 透传） |
| `prompt_registry.py` | PromptRegistry：从 yml `prompts` 段加载命名 prompt，按 phase+key 查询，支持 ConfigSource 运行时覆盖 |
| `prompts.yaml` | 随包发布的个人对话遗忘提示词默认值 |
| `prompt_guard.py` | LLM prompt 输入护栏：`unit.content` 拼 prompt 的调用点统一经 `truncate_unit_content` 限长——判定类任务（分类/路由/关联）默认 4000；内容型任务（抽取/动态抽取/抽象/分层标注）用 `CONTENT_MAX_UNIT_CHARS=8000` 与 ingest 预切分上限对齐，超限**不截断**（中段截断=静默漏事实）而是分批完整消费：抽取/动态抽取分片逐批调用候选按 source 叠加，抽象两段式（分片提炼→原分组归纳），分层标注分片生成且全部有效才合并写回；只截判定输入，不动存储与索引（embed/全文索引仍用全文） |
| `index_builder.py` | IndexBuilder 接口：多形式索引构建（文档/关键词/向量/图）；`supported_write_modes()` 公开写入模式能力，`require_full_write_chain()` 主写入链装配守卫（拒绝只声明 RETRIEVAL_ONLY 的构建器）；`vector_projection()` 公开向量投影契约（供编排层核对与 `Dedup.vector_projection()` 等价性）；`supports_grouped_build()` / `build_grouped()` 批量建索引原语（默认不支持），返回 `UnitCommitStatus` 三态（`COMMITTED`/`FAILED`/`UNKNOWN`） |
| `router.py` | Router 接口与判定表：按归属坐标判定条目落哪个空间，产出候选空间集合与收窄维标签；`SpaceNaming.is_fallback_space` 判空间名是否由 fallback 模板渲染（repro_unit 的 auto 按落点解析用，v3 §2.4）；另含归属坐标的入口校验 `reject_kernel_coords` 与折算 `narrow_dims_of`（后者入参须为已以身份覆盖过内核三项的坐标，本层不接收 `identity`）。内核三项坐标名 `KERNEL_COORD_KEYS` 在 `common/type_def/scope.py`，本模块引用 |
| `dedup.py` | Dedup 接口：去重召回契约（`recall` + 可选能力声明 `supports_batch_recall` / `recall_batch` / `begin_batch` + 抽象 `DedupBatchContext`）+ DedupProducer 工厂 |
| `evolver.py` | Evolver 接口：抽取/关联/归纳/经验整理/属性冲突巩固/遗忘/显式建树；`EvolveMode` / `EvolveRequest` / `EvolveResult`；批量抽取能力由 `supports_grouped_extract()` / `evolve_grouped()` 声明，`GroupedExtractResult` 携带结果及来源，`ExtractNotCommittedError` 只声明本次调用未提交。内置提取在确认创建后通过 common 的 `report_ingest_created` 递交新建项，合批只递交已确认提交的完整 UnitKey，替换属性先递交新版本再退役旧版本 |
| `source_update.py` | 可选 Schema source 更新能力、完整抽取结果、请求内变更计划与严格实体写入上下文；不依赖 control |
| `layer_annotator.py` | LayerAnnotator 接口：分层披露标注（L0/L1 写入 unit.layers）+ LayerAnnotatorProducer 工厂 |
| `extractor_impl/` | Extractor 实现目录（keyword / llm / agent_llm / dynamic_llm / video_memory / team_llm，以及显式启用的 entity_schema 与 experience）；entity_schema 为 Property 产出稳定实体分组 key、Source 时间上下文与事件精度/区间（日精度使用部署本地日界）；video_memory 将视频规约结果转换为 CLM/ELM；`agent_llm` 是 `llm` 的 agent 方向版——继承管线、响应解析与批内 `1..N` 来源协议，prompt 指令面 user↔agent 场景重定向 + `extractor_language` cn/en 切换（输出契约恒英文），先按来源分开记录用户事项与有执行依据的助手交付至 `daily_memory`（仅从用户陈述和明确确认中提炼 `user_profile` / `long_term_memory`，拿不准长期价值只留 `daily_memory`；子类 `build_candidates` / `_candidate_metadata` 负责 `project_fact`、`is_credential` 与跨项目 `project` 坐标收口，子类 `extract` 收口 `memory_class` 值域及 `user_profile`/凭据的 `EPISODIC → SEMANTIC` 层级，非法/缺失兜底 `long_term_memory`）；`team_llm` 使用同一批内短引用映射，采用三档分流与两阶段指令（先产含归属主体与核心交付正文、去过程审计噪音的 `kind="daily"` 项目日记，跳过纯分工播报，未决裁决与局部个例禁止升格或过度泛化为 `experience`，严格单源连续原文 `evidence` 校验，并透传 `observation_date` 解析绝对时间及支持可选 `event_date` 回填 `t_event`） |
| `appraiser_impl/` | Appraiser 实现目录（experience：轨迹沉淀八步中的 1-5 与 8 步；轨迹请求的 `context` 背景块校验（预定义字段 turn/started_at/ended_at/end_state/project/model/framework/extra 与 extra 的键数/键名/值约束，v3 §2.1）；第 5 步归因含技能识别——轨迹 `skill_tool` 调用在经验落点空间找同名已发布技能（v3 §2.5 技能与经验同空间），与取用过的经验同一次模型调用归因，见 F10；补报与反馈回填更新判定后补做——补报须与轨迹同一生产者（三主体维比对）、反馈回填按会话核对（session 相同且 turn 递增，只 gate 回填不 gate Pair P），按 `derived_ids` 补写复现事件、结论翻转时复用第 5 步重新归因，事件键带新修订号、聚合取最新一轮，见 F10） |
| `curator_impl/` | Curator 实现目录（experience：经验空间周期整理——第 0 步按作者清除、聚合（`trajectory_spaces` 内的空间按轨迹数复现、不按作者限计，v3 §3.2）、退闲置/有害、合并删除（模型可选+簇级容错）、竞争淘汰、控规模、第 7 步技能维护（同空间的聚合回写/有害退休/试用转正/旧版取代，v3 §2.5）、类别重数；运行摘要条目 `memory_type=experience`；失败隔离见 F10） |
| `abstractor_impl/` | Abstractor 实现目录（concat / llm / skill：技能归纳——类别+相似度+capability 分组、可靠成功与效用等草稿条件；独立复现数量用于自动试用（repro_unit 按落点解析为 user/trajectory）、逐组生成与重试、技能名校验与脱敏检查，草稿与来源经验同空间且 `dedup_products=False`（v3 §2.5），见 F14；llm 实现另支持 `prompts.abstract.default` 整段替换内置三路 system prompt，见 F18） |
| `associator_impl/` | Associator 实现目录（keyword / llm） |
| `classifier_impl/` | Classifier 实现目录（keyword / llm） |
| `router_impl/` | `LLMRouter` 判定空间归属，个人文档的原文分类不经过空间路由 |
| `index_builder_impl/` | IndexBuilder 实现目录（forward / fulltext / hybrid / unified / vector / entity + 共享 `_index_ops.py`）。**IndexBuilder 是记忆写入的唯一入口**：`hybrid`（默认 target）纯编排，组合 forward / fulltext / vector / entity 四个子 builder；`unified` 全部写委托 DomainStore 领域接口（`add`/`update`/`delete`，`mode` 原样透传，不触碰任何底层端口），构建侧完成两件事——(a) `vector_enabled` 时按 VectorIndexBuilder 同管线（Chunker 切片 → 共享 Embedder 逐 chunk embed，经 `_index_ops.vectorize_unit` 与 vector builder 共用实现）回填 `MemoryUnit.vectors`（`list[ChunkVector]`）随本体下传（一体化数据面实现消费该字段自建 chunk 级向量索引，CompositeDomainStore 仅随本体落盘）；(b) 把 `index_metadata` 的过滤投影字段（`content_layer`/`t_valid`/`t_event`/`t_invalid` 哨兵与 epoch 毫秒）直接补进 `unit.system_metadata`，一体化后端从 `system_metadata`/`user_metadata` 直接读取建索引、无需 `index_metadata` 投影下传；`forward` 只交付记忆本体（正排 KV），`fulltext`/`vector`/`entity` 只建各自的检索索引，**不交付记忆本体**，作为独立 target 使用时写路径无人写本体。`_index_ops.py` 承载 fulltext / vector 共享的投影与流水线（metadata 投影、scope 分组、端口解析、全文文档构造、向量切片-embed-写库、L0/L1 分层建删），unified 复用其 scope 分组与 `vectorize_unit` 切片-embed 单元管线。另提供分片装配守卫 `require_forward_index_when_sharded`（分片部署的归属由 KV insert 创建，只写派生索引的构建器 fulltext / vector 在装配期直接拒绝并提示改用 forward / hybrid / unified）。写接口用 `IndexWriteMode`（`ALL`/`FORWARD_ONLY`/`RETRIEVAL_ONLY`）表达写入范围，`remove` 用 `IndexRemoveMode`（`SOFT`/`HARD`）表达删除语义：`SOFT` 只移出检索索引、本体保留且 get/list 可读；`HARD` 物理删除。vector/fulltext 各扩展 L0/L1 分层索引（独立 store 分表，store None 跳过），详见 F01-memory-layer |
| `layer_annotator_impl/` | LayerAnnotator 实现目录（keyword / llm）；evolver 抽取后调用，对超阈 content 标注 L0/L1 |
| `dedup_impl/` | Dedup 实现目录（vector / keyword / shadow / project_team + 批量上下文与 KV 批量读取辅助 `batch_context.py`）。shadow 显式选配，读取文档机器真源。project_team 对非群体日记按 personal_daily 标记分开去重，个人日程要求项目精确匹配。IndexedCollectiveDedup 复用落点过滤条件，按 KV 去重索引回读并核对每个存储分片。 |
| `index_builder_impl/document_index_builder.py` | document target：通过 DomainStore 写入 Markdown/shadow；不依赖某个 SQLite/Markdown 实现类 |
| `evolver_impl/` | Evolver 实现目录（orchestrating=legacy / dynamic=动态 prompt 四步（可配 `dedup_decisions` 按抽取策略限定允许的去重结论）/ schema_orchestrating=Source-first Schema 属性抽取 + `batch_persist.py` 轻量纯 ADD 批内缓冲与 peer 复核池）；前两者共享 Appraiser/Curator 可选装配。`orchestrating_evolver.py` 定义每次调用独立的 `ExtractState` 及上下文、抽取、候选准备、整理、归纳、产物准备与持久化阶段；主方法显式编排路由、分层和判定 |
| `profile_merge.py` / `profile_merge_impl/` | 画像合并算子契约及默认 LLM 实现；接收已授权的文本和可用的项目、团队来源标记，区分本人偏好与群体约定，不访问文档和游标 |
| `dreaming.py` | 普通记忆巩固和目录长期摘要的算子与 Producer 契约，独立任务的有序并发执行，嵌套任务复用同一线程池并在当前线程执行一个子批次 |
| `evolver_impl/memory_consolidation.py` | 默认巩固算子，负责增量分页、持久簇归组、候选判定和条件写回，按完整 Scope 与 ID 定位条目，群体长期文档按落点和共享标记分区，群体日记另按来源坐标和日期分区，独立校验写回条件；通过调用方的执行边界在条目阶段成功后确认增量进度 |
| `evolver_impl/user_profile_summary.py` | 按用户范围增量合并画像，校验通过后发布正文和游标 |
| `evolver_impl/long_term_memory_summary.py` | 默认长期摘要算子，每个 Scope 一次读取完整来源快照，按目标目录分批综合正文，根摘要仅使用根目录长期记忆和日记，个人和项目仅新增时复用已核验的旧摘要，增量结果为 `NO_MEMORY` 时保留旧正文并更新来源，来源扫描不完整时停止发布，非空摘要复核全部输入的完整 Scope 与 ID |
| `evolver_impl/schema_update.py` | Schema source/property 对应、模式动作和提交前修订检查；记忆写入只调用 IndexBuilder，注入 KV 仅用于读取，不保存恢复记录 |
| `evolver_impl/conflict_consolidator.py` | `CONFLICT_CONSOLIDATE` 的规划器：按 `(schema_entity_id, schema_property_name)` 成簇，两段 LLM 产出无副作用的 `ConsolidatePlan`；不落盘 |
| `evolver_impl/temporal_validity.py` | UPDATE/SUPERSEDE 的时间护栏纯函数；只以显式 aware `t_message` 排陈述先后，已有 valid-time 区间独立校验 |
| `extractor_impl/observation_time.py` | legacy/dynamic 与实体属性抽取共用的逐来源日期上下文，显式 observation_date 优先，带非零 UTC 偏移的消息保留来源日期，UTC 或缺少消息时刻时取部署本地日期；支持调用方日期前缀模板 |
| `bootstrap.py` | 统一触发所有构建算子注册（含 dedup_impl） |
| `schema_bootstrap.py` | 由统一 assembly 在 Schema 开关开启时内部调用，注册 Schema Extractor/Evolver target；不是独立公共装配入口 |

注册的 IndexBuilder target 为 forward/fulltext/vector/hybrid/unified/document；EntityIndexBuilder
是 hybrid 的内部辅助组件，不注册独立 entity target。实体端口（F09 起）以 `Scope` 为首参；
解除关联改发增量 `UNLINK`（单文档原子，不整读替换），读到的剩余关联为空时同批追加
`DELETE_IF_EMPTY`，构建层不感知分片。唯一例外：`_index_ops.require_forward_index_when_sharded`
由 `vector` / `fulltext` 构建器在装配期调用，只按 KV 端口的 `SHARD_ROUTED` 能力拒绝「分片部署却不写
正排 KV」的组合，不读分片规则、不参与路由（F09）。标题、正文、prompt、模型响应和 Scope
trace 均使用 common/log 的敏感参数标记，不能因调试文档路径恢复明文日志。

## 构建链路

```
接入层产出 MemoryUnit
  ↓
1. Classifier.classify(units) → 打上 tier/主题/重要度标签
  ↓
2. IndexBuilder.build(units) → 交付记忆本体（内部调 Storage）+ 构建多形式索引
     │
     ├─ Chunker.chunk → chunks → Embedder.embed → VectorRecord → VectorStore
     ├─ Tokenizer.tokenize → Document → FulltextStore
     ├─ FeatureExtractor → Node → GraphStore
     └─ Associator.associate → Edge → GraphStore（后台 ASSOCIATE 模式）
  ↓
默认直写到此返回，不自动提交后台 EXTRACT。
infer=true 由 Engine 等待抽取；显式 evolve/dreaming 经 Scheduler 执行：
Evolver.evolve(units, mode):
  EXTRACT     → [orchestrating] _evolve_extract: (可选)appraise→proceed=False短路 |
                context→extract→prepare→route→显式画像编辑复核（非procedural）→annotate→按配置直写/去重写→(可选)finalize
              → [dynamic]     _evolve_extract: (可选)appraise→短路 |
                context→extract→prepare→route→annotate→consolidate(判定)→reflect→显式画像编辑复核→落盘→(可选)finalize
              → [schema]      _evolve_extract: Source-first→属性抽取→属性落盘→Source entities 写回
  CONSOLIDATE → _evolve_consolidate: (可选)curate→abstract→prepare→annotate→按产物契约直写/去重写
  EXPERIENCE_CONSOLIDATE → 校验经验类型与 Curator→复用上述整理归纳流程一次
  CONFLICT_CONSOLIDATE → _evolve_conflict_consolidate: 成簇→两段 LLM 规划→
               产物 build 全索引 + 旧版 SUPERSEDED/SOFT→done 标记（FORWARD_ONLY）
  ASSOCIATE   → _evolve_associate: associate→冲突消解→图索引 Edge（逐个节点、逐条边写入；分片图缺归属 / 搬迁中的那一条跳过记日志，不连累同批）
  FORGET     → _evolve_forget: 遗忘候选筛选→lifecycle 置 FORGOTTEN→
               IndexBuilder.update(mode=FORWARD_ONLY) 回写本体 +
               IndexBuilder.remove(mode=SOFT) 移出检索
```

三个 Evolver 同属 `evolver` 顶层命名空间。`DynamicEvolver` 与显式启用的
`SchemaOrchestratingEvolver` 都继承 `OrchestratingEvolver`。前者覆盖 `_commit_candidates`，
后者覆盖 `_evolve_extract` 切换抽取路径。
其他模式继承父类。装配或 pipeline profile 选择注册名即启用对应 EXTRACT 路径。
阶段状态只存在于单次调用，不保存在共享 Evolver 上。

普通与动态 EXTRACT 共用 `_extract_step`。此步收到模型超时或服务错误时设置 `during_extraction`，供上层区分候选抽取与后续去重或提交阶段。

### 隐私保护装配

`privacy_index_builder.py` 在 IndexBuilderProducer 边界包装各 target，先保护完整投影、
校验引用，再调用实际构建器；成功后同步指纹匹配的已提交修订号，不提前覆盖清单。
组合构建器只执行一次外层保护，Schema 反向索引机制保留。
三种 Evolver 的具体构造器可注入共享 PrivacyProtection；路由和分层处理可使用本次原文，
实际图写入前保护；Schema 辅助实体注册表在保存及索引生成前转换为安全投影。
受控路由通过候选空间校验后只迁移密文引用，不解密片段。原 Evolver/IndexBuilder ABC
及写入/删除模式不变。私有关联由 KV 真源边界维护，构建失败或仅删除投影不撤销关联。
prompt_guard 对受保护 unit 的内容分批保留原子引用，过小的正数上限拒绝；判定型头尾
截断把跨界占位符完整省略，原有限长和完整分批策略保持。

## 行为铁律

- `CurateOutcome` 区分合并组数和淘汰条数。经验整理只累计成功组的参与数，未完成组保留重试进度。
- 技能归纳在模型重试范围内校验名称、描述和步骤。仅空对象 `{}` 表示模型主动放弃生成，必填内容不完整不得确认该组进度。
- 仅写文件的技能归纳按空间记录已处理的草稿 ID，先排除已处理的证据再应用每轮组数上限。持久化失败不得确认本批进度。
- 整理期间只统计文件写入器实际新建的技能，同名跳过和未发布的候选均不计数。统计随本轮结束而解除绑定。
- Local 技能草稿按组织和空间分目录保存，由文件写入器标记来源空间。只读预览按空间匹配，缺失归属的历史文件不自动认领。
- 技能步骤描述可跨客户端执行的操作，保留必要的命令、参数和依赖。手动安装由 Local 接入层处理，归纳器不写客户端目录。

- 普通记忆判重、长期摘要、画像合并、经验合并判定和技能归纳共用 `common.consolidation_output_limit`。长期摘要在组批前预留实际输出额度，判重和画像按本次消息计算剩余空间。

- `keyword` 抽取器注册 `host_switchable` 检查器。宿主仅对声明该能力的抽取器启用模型绑定切换。

- 长期摘要可选取有保护修订的脱敏正文，仍排除 `is_credential=true`。发布前重新校验
  输入版本和授权，禁止把此例外扩展到合并或覆盖。技能文件只创建新文件，不能覆盖用户编辑。
- Schema 抽取单独保留 DAY 的原始自然日。Property Merge 按自然日匹配更新和删除，兼容历史 UTC 零点标签，保留显式时刻的精度。

- `agent_llm` 中英文两阶段规则和判定顺序共用 `memory_class` 字段定义。按事实主体区分用户本人的稳定画像与关于世界、他人的持久关键事实，后者归入 `long_term_memory`。
- 已知文档来源不调用分类模型。仅专用 `agent_direct` 分类器同时判定文档类别、项目事实和凭据，标签与认知层级沿用原请求。模型输出不能指定作者、Scope 或文件路径。
- `agent_direct` 的模型调用须限制并发并共享等待预算。后台线程只请求模型，只有等待方可以应用按时返回的分类结果。
- 经验提炼和普通对话记忆提取共用输出上限默认值。判定、归因、修正和分类共用另一输出上限，与小窗口提炼的最小输出预留量、经验整理的输出额度相互独立。
- 经验提炼在脱敏后按整次模型输入预算组装轨迹，与长期记忆摘要共用输入计数方式。优先完整保留步骤，必须舍弃时对调用和返回整组取舍。判定、归因和经验修正仍走原有 `compress_trace`。
- 经验提炼和修正时随正文生成标题，非空标题写入 `system_metadata.md_title`。分类只负责类别。
- 经验提炼和修正共用条件动作正文，分类和候选写入使用同一份渲染结果。保留三段原文及基于原始动作的可执行性判断。
- 经验事实正文和技巧的适用条件应能单独理解。提炼和修正只从轨迹背景中选取可用的项目和平台名称作为参考，不能将共享空间、来源平台或安装身份当作项目名。
- `experience.py` 统一维护验证工具与测试、构建命令的匹配规则。`verified_tool_results` 复核平台、工具和已配对的命令结果，只生成候选。评价模型须引用有效候选并判定任务成功，方可采用 `tool_verified`。
- 经验判定优先采用外部评分和用户明确反馈。规则未匹配到成功重试时，模型须引用最后一次未匹配报错之后、可唯一配对的工具结果，才能判为成功或部分成功。保留原始报错用于提炼，复核不放宽 `tool_verified` 的条件。

- 经验抽取保留来源应用 source_app 与同步批次标记 sync_created_by，用于 Portal 来源筛选和新建计数。

Orchestrating 的 `_commit_candidates` 在路由后、去重及落盘前调用 `_filter_edited_profiles`；
Dynamic 的 `_persist_decisions` 在反思完成后对实际待提交候选执行同一复核，
通过写入方绑定的 DomainStore 在同一共享画像范围（org/space/user/session）查询
`md_edit_superseded` 标记并复核各 agent 当前可见正文。
精确匹配、恢复及作用域边界以 S02 的 `edit_md_file` 规约为准。

- `llm_retry.call_llm_with_retry` 不重试超时或确定性拒绝的原请求。仅普通记忆整理在首次请求
  明确输出超限时可在原预算内下调一次额度，不得改变共享模型配置。
  空响应在一次调用内共用一次重试机会，遇到其他错误不重置；耗尽后保留原异常，
  置 `retryable=False` 并提示自动重试已结束。所有重试仍受原有总尝试次数及退避
  预算约束，不按 SDK 异常类型分流。可选 ReplyCheck 将文本解析和调用统计纳入同一重试预算。
  `reply_check` 与抽取和分类的 `parse_items` 互斥。
- 经验评价中的 `tool_call_threshold` 只决定是否满足按次数尝试提炼的条件。显式配置优先，
  未配置时装配入口和直接构造共用 `DEFAULT_TOOL_CALL_THRESHOLD`。次数不参与任务成败判定。
- 经验抽取、评价、整理通过 `experience.call_experience_llm` 将调用和 JSON 解析
  纳入同一重试预算，不嵌套重试循环。仅抽取的 `allow_empty=True` 将有 choice 的
  空正文视为无候选；缺失 choices、评价和整理的空正文仍是服务错误。
- `LLMResolver` 对 `LLMServiceError.empty_content=True` 恢复待复核候选，
  不重试、不自动选胜；缺失 choices 和其他服务异常继续传播。

0. **派生 metadata 按来源合并**：单源复制 `user_metadata`，多源只保留相等交集；
   `infer` / `procedural` / `middle` / `message_role` 不传播。IndexBuilder 分别投影
   `system_metadata.<key>` 和 `user_metadata.<key>`。

1. **落盘由本层负责**
   接入层产出 `MemoryUnit` 后，记忆本体的写入由本层完成——统一经 `IndexBuilder`，由其内部
   调用 Storage。**Evolver 不得直接调用 Storage 的 `add`/`update`/`delete`**（读取与原文接口不受限）。
   接入层禁止落盘。

2. **索引是可重建派生（目标约束）**
   派生索引（向量/关键词/图/文档）应全部可从记忆本体重建，`IndexBuilder.rebuild()` 应提供
   非破坏式保障。当前 Forward/Fulltext/Vector/Hybrid/Unified/Entity 实现均为 no-op，
   因此当前版本不能宣称删索引后可恢复。`IndexBuilder` 不根据 `unit.lifecycle` 推断操作；
   调用方通过 `IndexWriteMode` / `IndexRemoveMode` 明确要求回写本体、刷新检索索引或软删除。

3. **provenance 回指来源**
   派生记忆单元（Extractor/Abstractor 产出）的 `provenance` 字段记录由哪些 unit 演进而来，保证可重建、可审计回溯。
   普通分类、路由、普通/Agent/Document Fact/Team 抽取只在本次批内用 `1..N` 标记来源，
   响应解析先恢复真实 `MemoryUnit.id`；需要真实 UUID 的路径统一经 `build_prompt_id_map`
   与 `resolve_prompt_id`，不得手写正反向表。普通/Agent/Document Fact 抽取在分批前排除
   无法唯一回指真实来源的输入；事实与对话动作共享编号表，只有事实可做单来源越界回退。
   冲突巩固动作只能解析当前问题组展示的短号，必需引用无效时不得提交模型计划或打完成标记。
   普通去重 prompt 用 `cN`/`eN`，批量 prompt
   的全部已有命中共用唯一 `eN` 表，每个候选只可解析本块编号。正文中的 UUID 原样保留，
   短号不进入存储、Scope、`source_ref`、`provenance` 或公开 API。

4. **构建与存储解耦**
   算子负责构建逻辑（生成索引投影：Chunk → VectorRecord/Document/Node，MemoryUnit → KV 记录），持久化由注入的 Store 承担。算子不依赖具体后端。正排与派生索引同此模式——`ForwardIndexBuilder` 写 `manager.kv()`，与 `FulltextIndexBuilder` 写 `manager.fulltext()` 同构；端口名可经 `params.<ns>_store` 具名选择。

5. **scope 原生隔离**
   构建侧把来源 MemoryUnit.scope 作为 Store CRUD 的独立入参；索引记录不另含 Scope
   字段，也不把 Scope 放进 metadata/filters，后端负责命名空间或专用过滤。

6. **Evolver 内容演进与结构演进独立**
   `EXTRACT`（信息提取）/ `ASSOCIATE`（关联分析）/ `CONSOLIDATE`（归纳整理）/
   `EXPERIENCE_CONSOLIDATE`（经验整理与技能归纳）/
   `CONFLICT_CONSOLIDATE`（Schema 属性簇内冲突巩固）/ `FORGET`（遗忘/降权）独立触发。
   一次 add 不串行触发抽取与周期整理。HIERARCHY 只委托 Composer，不进入抽取/去重。
   经验专用模式要求 Curator 且仅接受 experience 条目。索引维护不作为 evolve 模式。

7. **去重召回与判定分离**
   `agent_llm` 与 `document_fact` 在结构、置信度和项目筛选前标记用户原文中所有凭据区间。
   分片共享保护范围，无法定位凭据时跳过该用户来源的普通候选。对无角色来源，有效候选同源同文时只保留凭据版本。
   普通候选按来源、归一化正文和有效类别去重；凭据正文保留大小写与内部空白差异。
   `Dedup` 接口只管召回（向量化/分词 → Store.search → 加载 → 聚合取 max），判定
   （ADD/UPDATE/SUPERSEDE/NOOP）与落盘归 Evolver 实现：
   `OrchestratingEvolver._evolve_extract`（legacy）启用 `dedup_extract` 时由 `_dedup_batch` 耦合判定与落盘；
   `DynamicEvolver._commit_candidates`（dynamic）在 consolidate 只判定，reflect 后统一落盘。
   `VectorDedup` 在 `dedup_impl/` 中实现 `supports_batch_recall`/`recall_batch`/`begin_batch` 合批 embed、在后端声明 `StoreCapability.BATCH_SEARCH` 时优先走 `BatchSearchableVectorStore.search_batch`（异常自动回退逐条 `search`）与按 Scope 合批 KV `mget`，并在 `score_higher_is_better()` 为真、`similarity_metric()` 为 `"cosine"`/`"ip"` 且已注入 `Chunker` 时按共享 `project_vector_text` + `Chunker` + MaxP 提供同批内存 peer 复核；`OrchestratingEvolver` 与 `DynamicEvolver` 共用 `evolver_impl/batch_persist.py`（`BatchPersistState` / `flush_batch_persist_state` / `validate_candidate_id_conflicts`）、`_begin_dedup_batch` / `_open_batch_persist_state`（经公开 `VectorProjectionSpec` 核对读写投影等价）/ `_recheck_with_batch_state`（best-effort 异常隔离）及 `batch_add`（`evolve_grouped`）多条 `_related_memories` 批量上下文召回，免除批内远端复查并将全新纯 ADD 经 `build_grouped` 合批落盘（遇改写或重试先刷出缓冲纯 ADD 再走原单条路径并回写 peer 池）；不支持批量或投影未对齐时自动回落逐条路径。
   装配按 `vector_enabled` 选 `VectorDedup`/`KeywordDedup`，保证 fulltext-only 下去重仍可用。
   模型改选目标后，执行时使用该目标自身的召回分数，不能继续携带最高分命中的分数。
   LLM 返回 UPDATE/SUPERSEDE 时应给出 `existing_id`；执行时只能在该候选本次
   recall 命中中解析目标。`OrchestratingEvolver` 仅在一个可见命中且 ID 缺省时使用
   该唯一命中；多命中缺省或 ID 非法时降级 ADD，禁止改用最高相似项。
   `DynamicEvolver` 与 `OrchestratingEvolver` 均在去重 prompt 中使用确定性短引用（`c1` / `e1..eN`），
   禁止将随机 `unit.id` 拼入 prompt，且 `DynamicEvolver` 的自定义 consolidate prompt 仍要求显式短引用 ID。
   `LLMAbstractor`（`u1..uN`）、`LLMAssociator`（按首次出现顺序分配 `u1..uN`，替代按随机 UUID 排序）、`EntitySchemaExtractor`（`u1..uN`，使用公共映射函数）、`SchemaEntityResolver`（`e1..eN` + 同分稳定断平）、`ConflictConsolidator`（按有效时间与内容排序分配 `mem1..memN`，使用公共映射函数，有显式 `t_event`/`t_message` 时省略墙钟 `ingest_time`）与记忆树父摘要 `parent_enrichment`（`n1..nN`）同样使用确定性短编号并在解析端映射回真实 ID。
   `time_context()` 省略系统自动填充的默认入库/更新 `t_valid`（与 `t_ingest` 相等或带内核保留键 `t_valid_is_system_default`），
   仅保留显式业务有效期与 `t_invalid`；`VectorDedup`/`ShadowDedup`/`KeywordDedup` 同分命中按全部 prompt 渲染字段（内容/层/角色/消息时间/事件时间/显式有效期）稳定断平，
   保证 `dedup.single`、`dedup.batch` 与动态巩固 prompt 跨次运行完全确定。
   `_evolve_consolidate` 的归纳产物按 `Abstractor.dedup_products` 决定是否过
   `_dedup_batch`——技能实现置 False 跳过语义去重直接落盘（F10：技能新旧版本
   内容天然相近，语义去重会误杀新版）。
   高相似 direct_noop 短路（`score ≥ dedup_high_similarity`）须经
   `evolver_impl/dedup_direct_noop.should_direct_noop` 校验：仅当相对已有记忆无
   `has_meaningful_delta`（`t_event` 冲突、更正词、日期 span 集合差）时才允许跳过 LLM。
   `dedup_high_similarity` 默认 `1.0`；仅精确重复且无实质差异时才允许 direct_noop。
   凭据隔离实现清单（对应 S05 凭据隔离契约）：去重侧 `VectorDedup`、`KeywordDedup`、`ShadowDedup`、`ProjectTeamDedup` 与演进侧 `OrchestratingEvolver`、`DynamicEvolver` 复用 `dedup.py` 的 `is_credential_unit` / `credential_filter_clause` / `is_credential_dedup_isolated` 隔离凭据与非凭据及 `user_profile`/`daily_memory`（同类合并回写 `is_credential="true"`），同时经 `is_memory_class_dedup_isolated` 与 `ShadowDedup` / `ProjectTeamDedup` 谓词下推分池隔离单 Agent 三类记忆（`user_profile` / `long_term_memory` / `daily_memory`，及普通与群体项目日记），防止完整的 `daily_memory` 与精炼的画像/长期记忆跨类 NOOP/UPDATE/SUPERSEDE；不做逐条凭据重判的派生抽取路径 `KeywordExtractor`、`ExtractorImpl` 基类（含过程记忆汇总）与 `EntitySchemaExtractor` 在任一源带凭据时显式保留 `is_credential="true"`，逐条判定的 `AgentLlmExtractor`（含 `DocumentFactExtractor`）按候选重判不盲继承；整合抽象在公共编排边界 `OrchestratingEvolver._consolidate_curated` / `_abstract_step` 统一排除凭据输入并由 `_enforce_abstracted_credential_isolation` 出口兜底，内置 `ConcatAbstractor` 与 `LLMAbstractor` 同步保留本地入口过滤；层次建树在 `evolve(HIERARCHY)` 与定时/增量建树入口过滤未挂父凭据叶节点，且 `build_time_span_parent`、`build_scene_parent`、`build_event_parent` 在任一直接子节点带凭据时保守回写 `is_credential="true"`。

8. **构建层不依赖 control**
   SUPERSEDE/FORGET 标记由 `OrchestratingEvolver`/`DynamicEvolver` 经
   `IndexBuilder.update` 完成，不经 `LifecycleManager`（construction → control 严禁）。

   forward 经 manager.domain_store_for_kv 取得与正排 KV 同源的领域读接口，hybrid 透传；
   unified/document 暴露写入绑定的数据面，Schema 与 Privacy 包装器透传 `read_domain_store()`。
   Evolver Producer 显式注入该接口；旧 builder 必须配置 params.domain_store，手动装配传入
   domain_store，缺失读能力时拒绝执行。构造器与 Producer 共用 `_bind_read_domain`，
   显式选择与已声明读接口不是同一对象时在构造阶段拒绝；省略显式参数即使用 builder 绑定。
   不通过 KV 对象推断门面等价，禁止默认库兜底。
   legacy/dynamic 共用父类 `_apply_decision`；修改前经同 profile 的 DomainStore 重新读取目标，
   候选写入使用副本，目标仅在实际 UPDATE/SUPERSEDE 修改前复制；直接 NOOP 不复制对象。
   旧 SUPERSEDE 候选自行退出当前态；旧 UPDATE 候选单独保留，不覆盖新内容。
   UPDATE 合并正文时同步推进 `t_message` 至较新候选的 UTC 消息时间，后续决策重新读取该值；
   不修改 `t_event` 和已有有效期。
   缺时间、naive 时间、同刻冲突和不相交区间均保守 ADD；不从 t_event 推导陈述先后，
   不把 t_message 回填为 t_valid。批内 ADD 提交前重新召回，dynamic 重判仍走其配置 prompt。

9. **Dedup 与 IndexBuilder 共享底层 Store**
   去重召回检索的是已索引内容，`Dedup` 实现取的 `VectorStore`/`FulltextStore` 必须与 IndexBuilder 写入的是同一实例（按字段名缓存命中）。

10. **L0/L1 分层索引分表且 store None 跳过**
    `unit.layers.l0`/`l1` 非空时，VectorIndexBuilder/FulltextIndexBuilder 对整段文本（不切片）建独立 store 索引（record id 向量=`{uid}-layer-l0`/`-layer-l1`、全文=`{uid}:l0`/`:l1`，与 content 的 chunk id 不冲突），metadata `content_layer`="l0"/"l1"，content 表 chunk record 补 `content_layer="l2"`。物理分表不混 content。`vector_l0`/`vector_l1`/`fulltext_l0`/`fulltext_l1` 任一为 None 则该层跳过（不报错、不建空记录）。update 先删旧分层 record 再按新 layers 重建（SUPERSEDE 不残留），remove 使用 MemoryUnit 自带 Scope 幂等删除。详见 F01-memory-layer。

11. **动态抽取格式在实现内收敛**
    `_extract_prompt_<strategy>` 支持任意非空策略名，其值是引用 yml `prompts.extract` 段的
    prompt **key**，运行时由 `PromptRegistry` 按 `phase=extract + key` 查真实文本作为 system
    prompt 发送；registry 未配置或 key 缺失时回退把值本身当文本用（兼容内联文本）。不由内核
    追加输出契约。`DynamicLLMExtractor` 默认按 JSON 解析，子类可覆盖 `parse_response` 支持
    XML 等格式，但必须在该方法内转换为 `list[MemoryUnit]`；格式相关中间结构不得传给 Evolver。

12. **consolidate 只判定不落盘**
    `DynamicEvolver` 的 consolidate 步只产出 `ConsolidateDecision`（候选 + 决策 +
    已有记忆 + 相似度），不调 KVStore / IndexBuilder；落盘在 reflect 之后统一执行。
    reflect 默认 no-op，子类可覆盖 `_reflect_step` 在落盘前做反思修正。

13. **prompt key 而非文本**
    metadata 只写 prompt 的 **key**（引用 yml `prompts` 段的命名 prompt），不内联 prompt 文本。
    运行时由 `PromptRegistry` 按 `phase + key` 查真实文本。三步
    （extract/consolidate/reflect）共享同一份 `prompts` 配置与查询规则；
    Extractor 和 Evolver 的 builder 分别构造并注入 registry。升华（CONSOLIDATE 抽象）
    只按固定 key `prompts.abstract.default` 查：`AbstractorProducer` 的 `llm` 实现装配期
    注入 `PromptRegistry`，非空即整段替换内置三路文本，空白回退。
    个人对话按固定键 `prompts.forget` 下的 `actions`、`advice`、`targets`、`retry` 取值，
    缺失或空白回退 `prompts.yaml` 对应项。普通 LLM 抽取仅在当前子批含 `assistant` 来源时
    独立成段追加一次 `advice`，不依赖 `DialogueActions`。角色归因段不重复定义助手筛选策略。
    保真核对只面向筛选后符合条件的内容。普通抽取保留混批中的短 `tool` 消息作上下文，
    跳过纯工具子批和超长工具消息。`_build_batch_candidates` 在结构校验前按来源排除工具项，
    不改变动态策略共用的 `build_candidates`。
    识别动作复用抽取或分类请求，仅在有明确遗忘请求且有完整候选时调用模型选择目标。
    来源、角色、原文和候选引用校验由代码执行。

14. **过滤索引投影与真源语义对齐**
    Vector/Fulltext IndexBuilder 原样复制业务 metadata，再由真源系统字段覆盖保留 key；
    时间写 epoch 毫秒，开放 `t_invalid=None` 在索引中投影为 `T_INVALID_OPEN`，
    未知事件时间 `t_event=None` 恒写哨兵 `T_EVENT_UNKNOWN=0`（F08 派生常为此值）。
    真源仍保留 None，禁止为适配后端改写 MemoryUnit；`memory_filter._field_value`
    对 `t_event` / `t_invalid` 的 None 同步投影为对应哨兵，使后置复核与下推不分叉。

15. **抽取与分层优先保证完整性**
    派生 L2 只保存紧凑陈述，通过 `source_ref`/`provenance`/`evidence` 回指来源；坏候选
    与坏子批分别隔离。无候选且有失败时向上抛错，已逐项反馈的对话部分失败除外。
    动态抽取可隔离单策略失败，但全部策略失败必须向上抛错。LLM 分层的重复、越界或
    遗漏 ID 拒绝整批，单条长度异常只跳过该条，其余合法结果在结构校验完成后写入。

15. **Schema 时间投影保留精度与来源语义**
    年/月精度用 `schema_event_start/end/precision` 半开区间表达，
    不伪造 `t_event`。Source `t_message` 可写入 Property content 作为
    as-of 上下文，但不得当成事件时间。相对时间必须绑实际
    `source_unit_ids` 对应的 Source 日期。

16. **Schema 实体反向索引是派生数据**
    `schema_enabled=true` 时，由 `IndexBuilderProducer` 包装任意具体 target
    统一维护。`FORWARD_ONLY build` 记录排除项，`FORWARD_ONLY update` 保留已有
    membership。Property canonical identity
    依次取 `schema_entity_id`、`schema_entity_key`、`type::name`，并要求非空
    `schema_property_name`。首次启用时按整个 Scope 一次性回填，再以 Scope watermark
    提交完整状态；失败必须使 watermark 失效并让读侧回退——失效先写 `needs-repair` 标记
    再删 watermark，双故障（删除失败）下读侧仍按未建索引回退真源；恢复依赖下一次成功
    写入（`_commit_scope` 清标记）或 `rebuild`，失效失败会把错误附到写入回执；旧版本
    坏数据（成员被错误排除）用 `repair_scope()` 清该 scope 全部 exclusion 后立即重建（维护命令
    `deploy.migration.backfill repair-schema-index`）。
    软删保留 membership 以支持
    属性版本历史，携带 MemoryUnit 的硬删和 `remove_with_scope()`
    均同步维护 membership/pointer。manager 没有 KV 端口时不包装，读取侧使用
    DomainStore Scope fallback。

17. **Schema Identity 与 Property Merge 顺序固定**
    Extractor 只生成临时观察 key；Evolver 必须在任何 Property 写入前运行 Entity
    Resolver，写入 canonical entity id，然后 Property Planner 才能按该 id 召回与合并。
    Registry 是可重建派生投影，Property MemoryUnit 是事实真源。显式 delete 不落盘，
    通过 `IndexBuilder.update(FORWARD_ONLY)` 加 `remove(SOFT)` 归档命中旧事实。时间缺失、
    格式非法或与 value 矛盾必须进入 Schema 纠错重试，不得静默清空后接受。

18. **重要度由类别查表，origin 由产出方写**
    LLM 只输出 `importance_category`，数值经装配期固化的 `globals.importance_category_map`
    查表（未命中取 `default`，再兜底 `"0.50"`）；运行期不再读 config。LLM 提示词的类别段受
    `globals.importance_category_prompt_enabled` 控制，默认关，关时一律取 `default`。Classifier 只补写
    缺失的 importance，不覆盖调用方显式值。Extractor / Abstractor 产出的派生 unit 一律
    `| inferred_attribution(...)` 写 `origin="inferred"` 与查表重要度，放在继承字典右侧以
    覆盖 `inherited_system_metadata` 带来的源值。Evolver UPDATE / SUPERSEDE 用
    `merge_importance_max` 按数值取 max；UPDATE 先备份 existing 的 origin，交集继承后
    写回（两侧不同时交集会丢键），SUPERSEDE 不动 origin。新增 Evolver 实现若自写合并须同步。

### 经验文档数据面

经验写入与查重显式绑定同一存储模式。文档模式下经验提炼与评价通过经验数据面
读取被引用条目，轨迹、反馈和发布技能继续使用 KV。

轨迹中的工具名优先从 `tool_calls[].function.name` 读取，兼容直接记录在调用对象上的名称。
给模型的工具结果摘要保留正文首尾，字符预算仍由 `compress_trace` 控制。

经验提炼/条件修正输出独立标题，事实支持 `title/content` 对象且兼容旧字符串格式；
标题写入 `md_title`，分类同时消费标题与正文，脱敏检查覆盖两者。
缺标题的旧输出仍可写入；非法正文或缺失动作不得通过字符串化生成经验。

## 与其他子目录的边界

**本模块管**：
- 记忆本体落盘（经 IndexBuilder 调用 Storage）
- 原文（`/messages/`）读写（调用独立注入的 `message_store: KVStore`）
- 信息提取与抽象升华（Extractor / Abstractor）
- 写入准入与评价（Appraiser，mem2.0 经验记忆）
- 技能归纳与使用反馈（mem2.0 四期：SkillAbstractor 归纳草稿、Curator 第 7 步
  维护、Appraiser 从轨迹识别加载并归因；技能条目与来源经验同空间
  （v3 §2.5）。已发布技能可同步到 Agent 技能目录并按名加载，Local 只保存文档，见 F14）
- 经验记忆的专用记录读写（轨迹/判定记录与效用事件的写入；效用域部件在
  `common/experience.py` 供检索侧共用——F08。都不建索引、不参与检索）
- 关联分析（Associator）
- 多维分类（Classifier）
- 动态 prompt 四步演进（DynamicEvolver：extract→consolidate→reflect→落盘，Evolver 的子类实现）
- 多形式索引构建（IndexBuilder）
- 去重召回（Dedup）
- 记忆自演进（Evolver）

**不管**：
- 鉴权（归 `api`）
- 检索（归 `retrieval`；去重召回不经 retrieval 的 Recaller，`Dedup` 直接调 Store）
- 存储实现（通过注入的 Store 抽象间接调用）
- 共享插件实现（Chunker/Embedder/Tokenizer/LLM 等归 `common`）

## 本地约束

普通文档事实使用每次调用独立的 `ExtractState`。候选抽取只消费上下文快照，
路由、标注、语义去重与落盘共用 `_commit_candidates`，在写编排提供的提交锁内执行。

1. 所有 Operator 必须实现 `operator_type()` 和 `health()`（继承自 `ConstructionOperator`）。
2. 算子实现通过 `@XxxProducer.register("name")` 自注册。
3. IndexBuilder 必须实现四个方法：`build(units, *, mode=IndexWriteMode.ALL)` /
   `update(units, *, mode=IndexWriteMode.ALL)` /
   `remove(units, *, mode=IndexRemoveMode.HARD)`（按 MemoryUnit 自带 Scope 删除）/ `rebuild()`；
   不得维护仅按 unit id 的单值 Scope 缓存。`FORWARD_ONLY`/`RETRIEVAL_ONLY` 把写入限定到
   正排本体或检索索引单侧（生命周期治理与索引迁移用）；`SOFT` 软删除只移出检索索引、
   记忆本体保留且 get/list 可读。`unified` 全部写委托 Storage 领域接口（`mode` 透传，
   能否单侧操作由该 DomainStore 实现按能力决定，CompositeDomainStore 下 `RETRIEVAL_ONLY`/`SOFT`
   为空操作），自身只做两件事：(a) `vector_enabled` 时按 vector builder 同管线切片-向量化并
   回填 `MemoryUnit.vectors` 随本体下传（单 unit embed 失败不阻断本体写入，vectors 留空）；
   (b) 把 `index_metadata` 过滤投影字段（`content_layer`/`t_valid`/`t_event`/`t_invalid` 哨兵）
   补进 `unit.system_metadata`，一体化后端直接读、无需单独投影下传。
4. Evolver 返回 `EvolveResult`（created_ids / updated_ids / superseded_ids / forgotten_ids）。
5. Dedup 必须实现 `recall(candidate) -> list[(MemoryUnit, score)]`；实现内部异常吞掉返回空列表，不阻断演进。
6. 算子内部调用共享插件（Chunker/Embedder/Tokenizer/FeatureExtractor/LLM）必须使用注入的实例，不自行构造。
7. `DynamicEvolver` 继承 `OrchestratingEvolver`，复用父类全部依赖（extractor/abstractor/associator/index_builder/kv/graph/dedup/llm/layer_annotator/`PromptRegistry`）；覆盖 `_commit_candidates` 完成动态判定、反思与落盘，其他模式（含 HIERARCHY）继承父类。
8. `DynamicEvolver` 与 IndexBuilder/KVStore/Dedup 必须使用同一 profile 的共享实例；pipeline profile 选 evolver 实现名（`orchestrating` / `dynamic`）即切换 EXTRACT 路径。
9. `DynamicLLMExtractor` 子类只覆盖 `parse_response` 完成响应解析与构建；策略遍历、fallback、
   `_extraction_strategy` 标记和 consolidation/reflect prompt key 透传由基类统一执行。
10. `PromptRegistry.from_config` 供抽取、分类和演化的 builder 复用。`config.get("prompts")`
    读取配置快照（params 缺失时取 globals），查询时优先读取共享的默认 `ConfigSource`。

### 树结构索引投影

`_index_ops.index_metadata` 与 `UnifiedIndexBuilder` 共用 `hierarchy_index_metadata`。
结构变化后清理当前六字段，禁止复制陈旧系统投影；三个 tree_ 索引键不占用原通用键。
普通时间和树区间投影共用 common/time_utils.py，真源时间表示不变。
`tree_memory.facts` 只随真源持久化，不参与全文、切片、向量化或披露正文。

去重 UPDATE 的 `md_title` 使用新候选标题，不参与新旧元数据交集；候选无标题时清空旧标题，
避免更新后的记忆继续显示旧事实。

### Snapshot 继承

`snapshot_inheritance.py` 提供叶安全复制和去重前校验。Orchestrating/Dynamic 在 Router
前匹配 infer 来源；仅涉及 opt-in 来源的候选要求单源，普通多源需完整解析后放行，
缺失或跨 Scope 来源仍拒绝。KeywordExtractor 显式清空 deepcopy 的 hierarchy。UPDATE/SUPERSEDE
的结构检查必须早于正文合并与 IndexBuilder 写入。Schema/procedural 不加入自动继承。
无边 Snapshot 叶提示缺少时间时，继承/去重保留已有端点和 None，不用机器时间或单边时间
补齐；已挂树节点保护不放宽。现有 Evolver 构造参数、evolve(units, mode)、去重直接 NOOP
判据保持不变。


### 普通记忆巩固与摘要

`EvolveJob` 把已绑定授权的操作交给配置选中的 Evolver，内置 Evolver 执行该操作。
API 绑定授权范围，控制层按先巩固再生成文档的顺序执行。巩固与长期摘要算子分别由
Producer 选型，在每次真源提交或文档发布后登记任务结果。取消或普通异常时回传此前已提交的变更。

### TIME 分组与摘要

`hierarchy_composer.py` 定义构建请求、结果与配置；`hierarchy_composer_impl/` 中
`time_pipeline`、`scene_pipeline`、`event_pipeline` 负责分组和结构父生成，
`time_hierarchy_pipeline` 按层完成摘要后再向上分组，`parent_enrichment` 传递完整
事实并生成父摘要/L0/L1，`profile_config` 严格解析配置。纯流水线不读取或写入存储。
时间比较经 common/time_utils 统一，复制叶后仅变更 hierarchy，事实不从摘要反推。


`hierarchy_composer_impl/default_composer.py` 注册 default Composer；所有本体、
父边、归档和索引维护经 IndexBuilder。候选完整性由调用方取数后和 Composer
写入前分别验证；索引失败与本体失败必须保留可观察的部分结果。


### 显式建树演进入口

`Evolver.evolve(units, mode)` 保持兼容；新增 EvolveRequest 时，HIERARCHY 委托
可选 Composer.replace_in_span；内部单层增量委托 Composer.build。
未装配 Composer 明确拒绝，不回落普通抽取；hierarchy_profile 提供绑定配置快照。
`hierarchy_assembly.py` 处理显式依赖及内置预设选择；`lazy_hierarchy_composer.py`
复用本 Evolver 的 IndexBuilder/LLM 与绑定原装配的延迟 Embedder，不自行取候选。

### TIME 增量构建

`HierarchyComposeRequest.incremental` 将单层增量与显式区间重建分开。
`incremental_pipeline` 复用现有分组及父增强，在独立静默、下层边界和重叠保护后
只持久化安全前缀；旧子正文及直接子边不重建，完整下层证据参与结构校验。
各 stage 的 `settle_seconds` 仅用于自动尾组封口，不影响显式分组。
周期执行和故障保护由 control 承担；内部 hierarchy_preparation 只包围增量请求的
无写入准备段，异常转为 HierarchyPreparationError；持久化必须在该边界之外，
显式请求保留原异常语义。

抽取入口先经 `prompt_guard.chunk_unit` 无损分片并消费全部正文；
`extractor_impl/observation_time.py` 格式化时保留每片的来源日期和 ID，
`truncate_unit_content` 仅作单次格式化的有界防护，正常分片不会触发截断，不修改来源对象。

批内 `_apply_decision` 的 successors 映射由普通批量判定与动态落盘分别创建，仅在当前批次共享；
原目标和后继均按完整 Scope + ID 定位，不在 Evolver 实例上保存跨请求状态。
`created_units` 快照替换保持完整 Scope 比较；未来边界回写且仍 ACTIVE 的旧目标计入 updated_ids。

自定义 yml `prompts.extract` 兼容提醒：observation_date 已从批级单条头部改为逐来源前缀。
模板应使用对应来源旁的日期，不应将第一条日期应用于整批；来源 ID 与日期配对保持。

forward、hybrid、unified 不再提供条件更新（原仅服务角色记忆派生 updated，已删除，见 S06「原子条件更新」）。

抽取与演进 trace：关键区间与结果计数标 simple，预处理与路径标 info，
输入/抽取条目/派生结果与逐条去重决策标 debug。正文只保留于受限内存快照，
内置日志 sink 使用隐私标记；明细构造使用惰性 callable。

AgentLlmExtractor 与 DocumentFactExtractor 对项目事实统一检查来源项目，缺少项目时跳过并按批次汇总数量，告警不包含候选正文或项目值。
带角色的抽取按有效消息原序保留相邻关系。跨子批或分片时，前序消息仅作上下文，
不参与来源编号。模型判断语义并返回证据类型，代码核对来源、分片偏移和边界。
`user_statement` 须有用户原文，`user_confirmation` 须有整条回复及前一条助手提案的完整末句，
`assistant_delivery` 须与紧邻工具的整条回执匹配。证据类型不写入派生元数据。
事件日期由 `observation_time.evidence_event_date` 根据原文及观测时间确定。
通用 `ExtractorImpl` 保留 `build_candidates(items, units)` 和 `_llm_extract_batch(units, *, context=None)`。
需要批次上下文时覆盖 `_context_for_batch` 和 `_build_batch_candidates`，保留通用结构错误语义。

文档场景按配置装配 DocumentFactExtractor 和 TeamLlmExtractor。Team 的日记抽取覆盖已确认安排和当日实际进展，单段 user/agent/assistant 来源即可，不要求已完成交付或长期价值，计划不得改写为已完成；显式 record_kind=daily 的日记由 API 确定性构造，不调用抽取器。Team 使用共同的 Extractor
契约，从已授权的来源单元及落点上下文提炼候选；`TeamLlmExtractor` 区分长期写作/协作规则（`user_fact` 严格原文字面）与确认共识/角色分工（`experience`），兼容 `kind`/`label` 归一化及 `[ID: ...]` 剥壳；展示与解析共用本批短号映射，来源必须能还原为本批输入，证据必须是连续原文。模型响应无法解析或顶层不是数组时，按请求标识记录错误类别并报告抽取失败；合法空数组表示零候选。正常解析后记录请求标识、候选总数、接受数和丢弃原因计数（含超过上限的候选），无需记录正文和标题。通用 AgentLlmExtractor 与 ShadowDedup
继续使用各自策略，Team 落点默认值由文档落点规则统一提供，详见 S05 和 [群体记忆 F12](../../docs/features/control/F12-collective-memory.md)。

索引模式同样使用 TeamLlmExtractor。先前用户原话复用 recent_originals，仅补足当前指代。索引构建按 memory_field_value 投影群体可见性字段，保持预过滤与真源判定一致。

经验整理按实际经验输入分组，有新增有效经验或新增有害归因时运行，待处理作者清除也可触发。不以 curated_spaces 作白名单，新增空间的 repro_unit 在运行时解析。启用经验后 skill 默认开启，旧逐空间配置省略 skill 时继承全局开关，显式布尔值优先。

EXPERIENCE_CONSOLIDATE 的新增门控在 Evolver 内。experience_consolidation.py 按完整 Scope 隔离成功快照和未完成轮次的分组记录。内置 ExperienceCurator 只对含新增或待重试经验的相似组调用合并模型，旧经验参与匹配，统计和淘汰仍覆盖完整候选集。
CurateOutcome 区分成功空结果与失败。整理、归纳及写入全部成功后才提交本轮开始时的输入 ID 和有害事件快照，另计本轮合并产物，不确认并发新增。未完成的轮次和作者清除标记独立触发重试。普通 CONSOLIDATE 不应用该门控。

video_memory 合并来源手动标签与视频包络的模型标签，去重且手动优先，复制给 CLM/ELM；不修改输入来源对象。
视频包络的初始 category 经共享固定枚举校验后写入 CLM/ELM 的 system_metadata.video_category，缺失或无效归为 other。
