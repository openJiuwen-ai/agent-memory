# Agent Memory Control

**规约文档**：[S03-control.md](../../docs/specs/S03-control.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。

编排层（管理面）：不直接生产/检索记忆,而是管理它们的生命周期与使用规则。`MemoryEngine` 是接口层各语义的编排中枢，驱动接入层、构建层、检索层、存储层完成实际工作；其余算子（Pipeline/Lifecycle/Governance/Permission/Scheduler/IngestJob/Policy/Space）各自管一个治理切面。

三种引擎通过 `document_store` 暴露其巩固数据面。AgentEngine 与 CloudEngine 还用此数据面检查文档画像能力。InMemoryEngine 的普通读写保持原 KV 路径，巩固提交后通过原有 IndexBuilder 更新检索投影。
画像巩固请求携带 API 层绑定的生成回调，Engine 将它传给现有演进任务。

所有算子继承 `ControlOperator`（`base.py`），由外部装配注入到引擎，引擎本身不实现具体能力。

Engine 摄入后补入调用方标签，原文及标签交给可信分类、抽取、分层和去重流程，不在此
提前替换。MemoryUnit 在 IndexBuilder 生成持久化索引前统一保护，直接 KV 原文消息
写保护副本；真源私有关联提交和删除由 KV 边界负责，preview 不覆盖待处理业务输入。

AgentEngine / CloudEngine 共用 `doc_mode_support.edit_document`：普通编辑维持
`DomainStore.edit_md_file` 原签名；仅 API 注入授权画像 Scope 集合时调用可选
`edit_shared_profile` 契约，不自行枚举或扩大共享范围，具体边界见 S02 / S06。


共享文档删除的候选查询经 `MemoryQueryService.read_md_file` 和 Engine 透传内部 `body_contains` 至领域存储，控制层不按索引行重建 Markdown 块。普通读取不启用该过滤。

## 模块地图

`application/audio_query.py` 接收已授权的有效音频事项，核对发布状态和附件身份，提取
该事项的时间证据或保留的原件。`media_write.finish_video_archive` 协调完成记录、归档和
失败恢复，接收已绑定的回调，归档异常不撤销记忆写入回执。


InMemoryEngine 限定个人对话入口。GroupedWriteMixin 消费原有分类或抽取请求返回的动作，
跳过识别失败的来源并返回逐项错误。用户与助手共用原有批次，分段提交只消费已生成的候选。
在遗忘指令处先提交前段，通过 `ingest_forget` 获取本次请求授权的 `ForgetAccess`。
控制层先确认 Evolver 的完整遗忘能力，直写还要求分类器声明动作能力。未声明则沿用原写入。
遗忘时先恢复已提交目标的原文清理，再筛选并复核新目标。删除回调在鉴权通过后登记原文关联，
删除后仅按实际回执处理原文。认证和授权由接口层回调完成。
对话遗忘经 MemoryCommandService 转到引擎的 forget_if_unchanged。生命周期管理器在同一真源
按全部目标快照原子提交，成功后才退索引。缺少原子能力时拒绝按 ID 无条件流转。

视频资源分类由 video_archive_impl/library.py 读取有效记忆初始值，人工覆盖只保存资源登记；分类与文字组合筛选先于计数分页。保存分类必须校验完整 Scope、写权限和成功且可编辑的解析状态。

个人聚合辅助 `application/personal_memory.py` 在授权回调返回的完整条目集合上筛选来源、
Agent、文档项目、生命周期、认知层级、记忆分类及正文／标签，再计算 count、snapshot 和分页；
来源／Agent／项目／记忆分类选项仍来自过滤前的授权集合。不接收或构造客户端身份。
默认分页校验 snapshot。可选边界分页在同一筛选结果中按完整 Scope 和记录 ID 定位，
返回实际 offset，禁止与非零请求 offset 或 snapshot 混用。

| 文件 | 职责 |
|---|---|
| `continuity.py` | 接续应用契约与 ContinuityProducer |
| `continuity_impl/` | 单写持久 Registry、事件与关系回执、构建/视图编排；内部 repository 辅助 |
| `base.py` | `ControlOperator` 抽象基类 + `ControlOperatorType` 枚举；所有算子的自描述契约 |
| `types.py` | 控制层数据类型（Channel/JobInfo/MemoryPatch/DeleteSelector/BatchWrite*/WriteTargets 等）+ 安全域 Action/Grant 兼容再导出，被本层所有文件及上游 `api/` 依赖 |
| `engine.py` | `MemoryEngine` 抽象接口——跨层编排中枢，异步协程；`supports_grouped_write` / `write_group` 为非抽象原语（默认逐条回退），内置三引擎覆盖 |
| `executor.py` | `BlockingExecutor` 契约 + `ExecutorLane`（`llm`/`io`）+ `ExecutorProducer`；把阻塞 SDK 调用搬离事件循环，泳道分离防止 LLM 慢调用占满 IO 线程 |
| `write_orchestrator.py` | `WriteOrchestrator` 编排契约 + `WriteTask` + `WriteOrchestratorProducer`（配置段 `write`）：位于命令服务与引擎之间，只做分组/切批/并发/加锁，不鉴权、不审计、不调模型 |
| `engine_impl/retrieval_pipelines.py` | 具名完整 Retriever 与固定类型范围的装配、纯查询约束与选择；跨流程共享同一 QueryParser |
| `pipeline.py` | `MemoryPipeline` 抽象接口——按记忆类型选择构建/查询 profile |
| `executor_impl/` | 按泳道执行阻塞调用的线程池实现 |
| `lifecycle.py` / `lifecycle_impl/` | `LifecycleManager` 接口与实现，负责状态流转（transition）与到期清扫（sweep） |
| `governance.py` / `governance_impl/` | `Governor` 接口与实现，负责检视、血缘回溯和审计查询 |
| `permission.py` / `permission_impl/` | `PermissionManager` 历史兼容接口与实现，不参与生产请求授权 |
| `membership_impl/` | 基于 KV 的成员关系解析 |
| `scheduler.py` | `Scheduler` 接口——hot/background 双通道演进调度；`supports_recurring` 周期能力、`link_child` 父子任务观测关联、`RecurringJobStoppedError` 永久停摆信号、`validate_shutdown` 关闭上下文校验、`shutdown` 优雅关闭 |
| `ingest_job.py` | `IngestJobController` 接口、任务数据类型与 Producer；任务私有取消上下文及 Engine 检查点——长耗时摄入任务管理 |
| `policy.py` / `policy_impl/` | `PolicyManager` 接口与实现，负责运行时可变策略读写 |
| `space.py` | `SpaceManager` 接口——space 创建/读取/列表/更新/归档/`begin_delete`/删除/导出/用量/策略/成员 |
| `collective/` | 群体记忆的控制层纯逻辑子包，三个模块均非算子（无 Producer 注册、不访问存储与模型），不由 `bootstrap` 触发注册。`routing.py`：结论直写路径的归属判定调用，API 层传入成品 `RouteContext`（含已鉴权候选集）与 `Router` 实例，本模块调 `route_batch` 并归一结果，存在的理由是分层边界——判定由构建层承担、判定输入由 API 层的鉴权点构造，二者之间的调用不能落在 API 层（S02「不调用构建」）。`write_targets.py`：写入候选空间集合的渲染、排序、截断与取交，收 `can_write` 回调而不收 `identity`。`cross_space_recall.py`：跨空间召回的取数上界摊配、扇出与轮转合并，收 `recall` 回调与 API 层判权后给出的空间目标（含逐空间谓词）；使用 `retrieval/cross_space.py` 合并，并将选中的物化根交给 `retrieval/expansion.py` 统一收尾；不持有引擎、不依赖检索实现；空间级扇出失败与判权剔除分两路交回，不并进 `merged.errors`。三者共同形态是「裁决留 PEP，裁决之后的机械换算与 I/O 编排落本层」，上下之间经回调或成品数据衔接。带实现的模块收在子包而不放顶层，见「文件关系」第一条 |
| `application/` | 按用例划分的 typed application ports，四个服务及个人聚合辅助模块均非算子（无 Producer、不执行 PEP、不接收 `identity`）。`command.py`：`MemoryCommandService` 包装 Engine 的 write/batch_write/update/delete/evolve/evolve_v2/start_background_jobs，并提供 `batch_write_aligned` / `collect_batch_result` 做鉴权后的下标回填。`query.py`：`MemoryQueryService` 包装 recall/list/get/get_for_recall、候选范围枚举与鉴权元数据读取；调用方须先做可信上下文预检。`space_lifecycle.py`：`SpaceLifecycleService` 先 `begin_delete` 标 `DELETING`，再 purge + `SpaceManager.delete` + `deleted_counts` 汇总；第二步失败抛 `PartialFailureError`，重试入口仍是 `delete_space`。`governance_service.py`：`GovernanceService` 包装 Governor 的 inspect/trace/audit。`personal_memory.py`：使用上游授权回调聚合绑定范围列表和检索结果，限制聚合规模并检测分页变更。`source_attribution.py`：集中历史本地安装来源格式的兼容解析和 Portal 快照来源补入，不证明安装身份、不执行鉴权；新接入应显式写入 `source_app`。由已注入的算子组成，不引入 Service Locator；SDK/HTTP/MCP 经 `LocalMemoryAPI` 共用。带实现的模块收在子包而不放顶层，见「文件关系」第一条 |
| `membership.py` | `MembershipResolver` 接口——读空间授权事实（成员表与归属登记）供鉴权点判定，带短 TTL 缓存；正查与反查都只依赖 `SpaceManager` 一个契约 |
| `__init__.py` | 公开导出全部接口类与数据类型 |
| `engine_impl/` | MemoryEngine 实现目录（三引擎均混入 `GroupedWriteMixin`，构造时接受可选 `executor`）：`in_memory_engine.py`（本地最小实现）/ `cloud_engine.py`（云侧 message_type/profile 编排）/ `evolve_dispatch.py`（evolve 纯执行共用件：candidate→resolver 装配 + 一次性 EvolveJob 提交；三态分发 / 持续授权在 API 层 DreamingCoordinator）/ `dreaming_registry.py`（定时任务 KV 注册表：`created_by` 持续授权档案、`state + generation` 注销/旧代隔离状态、单实例锁 acquire/release；由 API 层 DreamingCoordinator 持有驱动，锁看守线程负责同一事件循环上的连接复用与关闭） |
| `engine_impl/grouped_write.py` | 三 Engine 共用的写入编排 mixin，统一构造 RawPayload，文件准入留在 Ingest。`write` 拆成 `_prepare`（构造 payload/ingest/选组件）+ `_execute_group`（分组执行），并提供 `write_group` 原语与 `supports_grouped_*` 查询助手。分组键 `(载体 scope, stream_id)`；infer 段合并抽取、直写段批量建索引；prepare、逐项 build、middle 子路径各自按条隔离失败；`UNKNOWN`/缺失回执映射为领域异常 `WriteIncompleteError`（单条与批量入口同类型） |
| `write_orchestrator_impl/` | 编排实现目录：`signals.py`（降级事件枚举 + `WriteSignals` 装配实例级线程安全计数 + trace；引擎与编排器经装配共享同一实例）、`segments.py`（分组/锁段/切批纯函数）、`grouped.py`（缺省实现：组间有界并发、段内合并）、`sequential.py`（兼容实现：逐条保序、fail-fast 时逐项提交，仍加锁）。注册名即配置 `write.orchestrator` 的取值；`segments.py` 还负责装配期锁范围校验（按实际使用的锁）。`grouped.py` 的 `health()` 只反映锁路径的最近故障：取锁成功即清除，引擎/存储异常不污染；非领域异常写 ERROR 日志并在回执里屏蔽原文 |
| `engine_impl/schema_update_support.py` | 两 Engine 共用的无 I/O 候选判断、Schema 能力/路由校验及更新委托；通过 Engine 注入的 Evolver/IndexBuilder 解析回调取得组件，不直接访问 Engine 受保护成员；普通更新跳过准备阶段，算法在构建层，计划授权在 API，异步入口将同步构建工作放入工作线程 |
| `engine_impl/temporal_support.py` | 三 Engine 共用的时间比较真源：`valid_at`（as_of 与 t_valid/t_invalid 的有效期判定，含「非正有效期窗口」引擎特例）、`valid_sort_key`（历史版本按 UTC 生效时间排序，缺值为最早时间哨兵）、`matches_delete_selector`（delete 选择器逐条命中判定）与 `matches_update_selector`（batch_update 候选逐条命中判定，与 delete 同构；三引擎共用唯一实现）。跨「入参时间」与「记忆时间」的比较一律双侧过 `common/time_utils.as_utc` 后再比——契约层与 SDK 直调都接受带/不带时区后缀两种合法 ISO 形态，落盘也原样保留形态，naive 与 aware 裸比较恒抛 `TypeError`；naive 按 UTC 解释，与 `common/type_def/retrieval_filter.valid_at` 同约定，且不改写落盘值 |
| `engine_impl/update_support.py` | 三 Engine 共用的补丁叠加（`apply_memory_patch`，实质改写正文时清除 `message_role`/`role`（F16），仅对带 `t_event_from_content` 标记的正文推导条目按 `common.time_utils` 正文日期规则重推导 `temporal.t_event`（无日期置空），显式/抽取时间锚保留原值）、单条 `update` 活跃态前置校验（`ensure_unit_active_for_update`，非 `ACTIVE` 抛 `ConflictError`）、文档模式同进程废旧串行锁（`doc_supersede_lock`）与 `SUPERSEDE` 按真源提交进度分步回滚补偿（`build_new_or_rollback` / `finalize_supersede_or_rollback` / `should_rollback_after_supersede_error`） |
| `*_impl/` | 每个算子对应一个实现子目录，含具体实现类；Producer 定义在顶层接口文件，具体实现用 `@XProducer.register(...)` 自注册 |
| `bootstrap.py` | `register_controllers()` 统一 import 各 `*_impl/` 包，触发实现自注册（幂等） |
| `pipeline_impl/` | MemoryPipeline 实现目录（metadata） |
| `space_impl/` | SpaceManager 实现目录（kv） |
| `job_impl/` | IngestJobController 实现目录（in_process：后台队列、状态持久化、同任务库协调与 payload 幂等） |
| `jobs.py` | `Job` 抽象（scope + interval 标识，`run() -> JobInfo` 唯一执行入口、`trace_type` 稳定追踪策略键，不自带循环；`schedule_key` 调度去重键——默认类名，Scheduler 只按此通用键去重，业务身份区分由子类覆写，如 EvolveJob 含 mode）+ `JobFactory`（按 job_type + scope + 运行时参数生成实例）+ `JobType` 枚举 + `JobFactoryProducer` |
| `evolution/` | 显式建树请求验证、树开关分流与任务提交，以及 background 周期注册，不鉴权、不做分组算法 |
| `jobs_impl/` | 后台 Job 实现目录：`evolve_job.py`（EvolveJob + EvolveJobSpec，普通巩固先完成所有目标写回并确认条目进度，再并发生成获授权的摘要和画像）、`middle_to_long_job.py`（MiddleToLongJob + MiddleToLongJobSpec + default JobFactory 装配）。Spec 装配期固化业务参数与 storage/lifecycle/llm 依赖；index/evolver 不在装配期解析（行为铁律 17） |

普通 `document_fact` 写入由编排器提供同一用户的锁。引擎在摄入后复核实际绑定及单元类型，
只让支持分阶段的普通文档批次在候选抽取期间释放锁。详见 F10 决策 7。

## 文件关系

- `engine_impl/human_view.py` 的 HumanViewEngineMixin 供三个 Engine 复用，实现安全域
  HumanViewRenderer；在线程中委托隐私模块消费获准快照，仅返回独立的用户访问结果。
  普通 get/recall 仍只处理脱敏 MemoryUnit，不承载浏览器认证或等待状态。

- 顶层 `.py` 只定义抽象接口，零实现逻辑
- 带实现的非算子代码收在子包（`collective/`、`application/`），不得为了方便把实现逻辑放到顶层 `.py`
- `types.py` 不依赖本层其他文件（纯数据定义），被本层各接口和 `jiuwen_memory/api/` 共同依赖
- 每个 `*_impl/` 子目录：具体实现类 + 尾部 `@XProducer.register("<target>")` 注册函数，由外部装配消费
- 顶层接口文件不 import `*_impl/`；`*_impl/` import 顶层接口文件
- Producer 工厂定义在对应顶层接口文件中（如 `engine.py` 的 `EngineProducer`），不要新增独立 `*_producer.py`

## 行为铁律

- 单条合并抽取在未提交阶段遇到 `LLMTimeoutError` 或 `LLMServiceError` 时直接返回原错误，
  不重复执行逐条抽取；多条合并抽取仍沿用既有未提交降级规则。

- `AgentEngine` 装配 `engine.default` 时，若缺失或为 null 的依赖引用使其回退到匿名实现并
  绕过已声明的具名默认实例，应汇总记录装配告警。JobFactory 经具名查找，沿用其独立装配路径。

- **明文拒绝不可合并成部分成功**：跨空间 recall 的 gather 结果遇到 PlaintextDataError 必须继续传播至 API，不只记录通道错误后返回空结果。
- `collective/cross_space_recall.py` 的 gather 结果处理原样传播 OpenAI SDK `RateLimitError` 和领域 `RateLimitedError`，其他空间的成功结果不能覆盖限流异常。

- **提交循环分支一致**：AsyncTimerScheduler.submit 以当前运行循环是否为所属循环决定直接提交或跨线程提交；同线程异循环显式拒绝，不允许落入未初始化 future 的路径。等待关闭不设整体期限，自定义 Job 须能正常结束或在执行边界响应取消，外部调用配置超时。

- **调度器关闭必须释放线程**：`AsyncTimerScheduler` 用短生命周期锁串行化关闭标记、提交和 tick 入队；关闭后拒绝提交，取消排队任务，通知在飞任务协作式收尾，再释放 Runner。保留任务历史，查询/取消不得重启线程。中期转换取消后停止新批次，已成功抽取的批次仍完成归档并保留结果 ID。摄入控制器重复关闭时仍须允许等待此前未等待的线程池收尾。

0. **系统控制只读 `system_metadata`**：Engine/Pipeline/PermissionContext 所需的
   `infer` / `procedural` / `middle` / 路由和内部状态不得从 `user_metadata`
   读取或 fallback。`MemoryPatch` 对两个命名空间分别 merge-update。

1. **引擎不实现具体算法能力**：`MemoryEngine` 只编排，Ingestor/构建算子/Retriever/存储端口全部由装配注入。**记忆本体的写入一律经 `IndexBuilder`**——engine 不直接向真源写 KV。`InMemoryEngine` 保持 KVStore 读取路径；`CloudEngine` 与 `AgentEngine` 的 MemoryUnit 读取（点读、列表、`scopes()` 枚举及 dreaming 候选解析）经注入的 `DomainStore` 完成——文档模式分流到影子索引、非文档模式分流到 KV。文档模式下 `AgentEngine` 的 `update` SUPERSEDE / `delete` FORGET·ARCHIVE 在 engine 侧绕过 `KVLifecycleManager`（`supersede`/`transition`/`sweep` 均已注入 `domain_store` 文档分流，见 F09 issue_261；engine 侧绕过是 F09 决策 2 既定范式），直接改 unit 落 shadow（对齐 `CloudEngine` SUPERSEDE 范式，见 [F09](../../docs/features/control/F09-agent-engine-doc-mode-read.md)）；非文档模式维持 `lifecycle.*` 直调。禁止绕过存储抽象绑定具体后端或在 engine 内调用 LLM。
2. **引擎方法一律异步协程**：同步调用由 `api/` 层经 `common/loop_runner.run_coro_sync` 桥接（无活动 loop 时等价 `asyncio.run`，活动 loop 内改在独立守护线程执行）；本层自有 loop 线程（`AsyncTimerScheduler` 后台 loop）内调同步入口直接抛 `RuntimeError`，不得在那里阻塞等待。engine 内不做同步阻塞。
3. **鉴权不在本层执行**：安全域 `Authorizer.authorize` 由 `api/MemoryAPI` 唯一 PEP 调用，engine 信任传入的 scope 已鉴权。Engine 提供 `permission_context_for_unit`、`list_with_permission_contexts`、`permission_contexts_for_delete` 和 `permission_contexts_for_update`，供 API 使用真源 metadata 做类型化鉴权；list 的 items、count 与 contexts 必须来自同一次存储列表查询。禁止在 engine 内部重复 check。**判权范围的裁剪可落本层，判权的执行不可**：`collective/write_targets.py` 决定哪些候选空间被送去判权（截断规则），判权本身经 `can_write` 回调由 API 层执行；该裁剪的失效方向是未判即不进候选、表现为拒绝而非放行，因此可下沉。本层也不抛权限异常——缺兜底落点时返回空值，由 PEP 抛出。检索侧的逐空间判权循环不适用本条：其循环体就是 `Authorizer.authorize` 本身，移出等于移出 PEP；逐空间系统谓词的生成同样留 API 层，它按 `identity` 与空间事实取值。判权之后的部分可以下沉——`collective/cross_space_recall.py` 收已判权的空间目标与 `recall` 回调，做摊配、扇出与合并，不读 `identity`、不做裁决。
4. **LifecycleManager 只做 Scope 内非破坏式标记**：`transition` / `supersede` 必须接收完整 Scope，只标记该 Scope 下的目标 id，绝不物理删除。物理删除（purge）走 engine 的 `delete` 路径 + `DeleteMode.PURGE`。
5. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。`*_impl/` 通过 producer 工厂被外部装配消费，不被顶层接口引用。
6. **Pipeline 只做 profile 选择**：`MemoryPipeline` 选择一组已装配的 `IndexBuilder` / `Evolver` / `Retriever` / `Classifier` 绑定，不实现抽取、巩固、索引、检索算法，不让 construction/retrieval 反向依赖 control。
7. **PermissionContext 由可信边界构造**：add/search/list 的请求 context 来自 API 入参；list 当前页实际 unit 与 get/update/delete 的已有 unit context 必须由 Engine 从真源元数据解析，不能信任调用方声明 memory_type。
8. **权限路由与数据范围绑定**：RoutingAuthorizer 只按 PEP 构造的 ResourceDescriptor 选择
   delegate；API 必须把授权所依据的路由字段回注为系统过滤谓词。未知路由值和直接
   policy 名落最小权限 fallback，fallback 不得配置为 allow_all。
9. **space 是权限硬边界**：Authorizer 按可信角色、`org + space` 和主体路径判断覆盖；空 `Scope()` 不是特权身份。跨 space 必须有符合规则的授权，ROOT 特权只来自可信角色。owner-cover 的主体路径由 PEP 从 space policy 投影到资源属性（默认 `user_agent`，可选 `agent_user`）。
10. **space policy 是主体路径来源**：`LocalMemoryAPI` 在鉴权前读取目标 space policy，并用其中的 `principal_path` 覆盖 `PermissionContext.metadata["principal_path"]`；调用级 metadata 不能临时改变已有 space 的主体路径。
11. **Space id 全局唯一**：`KVSpaceManager` 在根 Scope 维护全局 Space 注册键；不同 org 创建同一非空 Space id 必须报 `ConflictError`。
12. **治理读取按已鉴权 Scope 定位**：Governor 的 `inspect` / `trace` 必须接收 API 已鉴权 target Scope，不得仅按 unit id 跨 Scope 扫描；返回快照由 API 再逐条执行 READ 判定（含祖先），Governor 不充当 PEP。
13. **批量写入保序且不鉴权**：Engine 的 `batch_write` 只接收 API 已前置校验的归一化 item，按输入顺序复用 `write`；不得在 Engine 内并发提交或重复执行授权判定。
14. **Ingest 任务按 Scope 隔离**：任务状态查询为纯读取，不更新进程缓存或
    `payload_id -> job_id` 映射；`_find_existing` 只有在任务 Scope 与请求 Scope
    完全一致后才维护映射，READ 鉴权由 MemoryAPI 执行。
15. **授权值对象与路由 capability 单一真源**：`Action` / `Grant` 只从 `common.security.types` 兼容再导出，不在 control 重定义；`PermissionManager.routing_fields()` 继承自 `common.security.authorization.RoutingFieldsProvider`，只允许路由实现覆盖。
16. **Engine 不回填 Segment assets**：`write` 将 API 入参中的 `assets` 复制到 `RawPayload`，之后由 Ingestor 负责映射。Engine 可继续处理 tags 和引擎管理的 metadata，但不得假设首 Segment 并改写 `Segment.assets`。
17. **后台 Job 的 IndexBuilder/Evolver 由 Engine 运行时注入**：`EvolveJobSpec` / `MiddleToLongJobSpec` 装配期不解析 Evolver/IndexBuilder（不按 `vector_enabled` 猜默认、不调 `EvolverProducer` / `IndexBuilderProducer`）；Engine 提交 Job 时必传注入与写入/演进同源的实例（middle 路径传 pipeline binding 或单 profile 的 `index=` / `evolver=`，`evolve` 传 Engine 装配的 `evolver=`），运行时注入优先于 Spec 兜底字段；缺失注入时 `with_scope` 抛 `ValidationError`，不静默回退默认实现（见 docs/features/control/F08-engine-job-builder-alignment.md）。
18. **dreaming 控制层纯执行**（F13 D7，PEP 边界）：Engine / EvolveJob / FanOutResolver **不鉴权**——不接收 identity、不调 `PermissionManager.check`、不收 guard 闭包。三态分发、持续授权、fan-out 逐桶裁决与恢复编排在 API 层 `DreamingCoordinator`；Engine.evolve 只保留 candidate→resolver→一次性 EvolveJob。拒绝桶只以 `count:N` 脱敏摘要回显。定时注册要求 `scheduler.supports_recurring`。首次注册写序 submit→save，失败 cancel；更新复用 schedule_key 时 save 失败必须恢复旧 Job 声明。注销先持久化 `CANCEL_REQUESTED`，旧代 Driver 用 generation 自停；API 协调器不得在短状态锁内等待 Scheduler。周期实例空表启动也持 leader 锁，register 与每 tick 均复核；失锁以 `RecurringJobStoppedError` 停父 Timer。Scheduler 的 cancel/status 必须在其私有循环串行化，shutdown 必须 await 已取消任务后才能关循环。EvolveJob 的同步 Evolver 返回后须先合并结果再检查取消，使 CANCELLED 状态保留部分写入 ID。

## 双通道调度机制

- 周期任务可通过 `Job.ready_for_tick()` 延迟到期入队。调度器在生命周期锁外检查，
  未就绪时保留到期时间，下一轮轮询重试。

`Scheduler` 管理两条执行通道：

- **HOT**：在线低时延——write 返回前完成的轻量索引构建走这条
- **BACKGROUND**：离线异步——重的抽取/升华/重索引提交到这条，不阻塞主链路

`MemoryEngine.write` 返回时 background 任务尚未完成；`evolve` 显式触发时返回任务 id，通过 `Scheduler.status` 查询进度。

## 与其他子目录的边界

个人文档写入由 `api/` 验证来源和权限。`AgentEngine` 在规约后交给 `construction/`
对已知来源的全部分片做确定性归类，已安装 Agent 的主动直写仅选专用 `agent_direct`
实例。两者都跳过默认分类器，不向构建层传入认证身份。文件落点由 `storage/` 确定。

## write 路径调用级开关（infer / procedural）

`InMemoryEngine.write` 先经可选 `MemoryPipeline.select_for_write` 选择构建 profile，再据 `system_metadata` 下推的两个开关分三路（详见 `docs/features/api/F02-write-infer-extract.md` 决策6-8）：

- **`procedural="true"`**（过程记忆）：原文不落 KV；Extractor 汇总成一条 PROCEDURAL 后由 Evolver 直接落盘（`DynamicEvolver` 也走父类 procedural 路径，不判定）。
- **`infer="true"`**（同步抽取）：原文落 `/messages/{id}` 但不建索引；Evolver 收集上下文后调用 Extractor，派生候选经 Evolver 落盘（`OrchestratingEvolver` 走 `_dedup_batch`，`DynamicEvolver` 走 consolidate→reflect→落盘）。
- **缺省（infer=false）**：原文经 Classifier 后直接落 `/memory/{id}` + 建索引（直写路径，不去重）；去重交给显式 `evolve()` 触发。
- **evolver 缺失**：procedural/infer=true 但未注入 `Evolver`（`None`）时抛 `RuntimeError`——装配问题暴露而非静默降级。

> tier+tags 的产出路径：**infer=false** 时由 `Classifier`（LLMClassifier）给原文打；**infer=true** 时由 `Extractor` 在派生时一并产出（不经 classifier）。两条路径产出同口径（episodic/semantic/procedural + tags）。procedural 路径 tier 固定 PROCEDURAL。

**KV key 前缀分离**（决策6）：真源 key 按「是否建索引」带前缀——`/memory/{id}`（建索引记忆）、`/messages/{id}`（未建索引 infer 原文）；前缀常量与 helper 在 `common.type_def.memory` / `common.type_def.raw`。**正排的 key 拼装与序列化由 `ForwardIndexBuilder`（写）与 KV 读路径（`load_units` / `list_units` helper、`DomainStore.get`/`list`）分担**，两侧共用 `memory_key` + `memory_codec`；控制层只传 MemoryUnit 与 unit_id。原文不经存储层——构建层注入独立的 `KVStore` 自行读写 `/messages/`。仅 `kv_space_manager` 的跨类型全局遍历（统计、清空 space）与 `EncryptedKVStore` 的按前缀加密策略仍直接匹配前缀。

引擎只调用注入的 Evolver（`OrchestratingEvolver` 或 `DynamicEvolver`，由装配/pipeline 选择），不直接调用 LLM。write 同步路径中的动态抽取仍要求 `infer=true`；
metadata 用 `_extract_prompt_<strategy>` / `_consolidation_prompt_<strategy>` / `_reflect_prompt_<strategy>` 传 prompt key（引用 yml `prompts` 段）。

## pipeline 路由

`MemoryPipeline` 是 control 层的跨构建/查询 profile 编排点：

- 写入侧：`select_for_write(units)` 返回 `PipelineBinding`，默认 `metadata` 实现读取 `MemoryUnit.system_metadata[route_key]`（默认 `memory_type`）。
- 查询侧：`select_for_recall(query)` 返回 `PipelineBinding`，默认 `metadata` 实现优先
  读取 `RetrievalQuery.extensions[route_key]`，其次从规范化 FilterExpr 提取逻辑上
  强制成立的 `system_metadata.<route_key>` 唯一等值（`memory_type` 裸字段仅作兼容别名）。
- metadata 的 strict_routes 默认关闭；开启后拒绝未知显式流程和不同路由值的混合写入批次，空路由仍走 fallback。
- 引擎不根据 Team 标签或应用来源分流；业务校验由 Provider 执行，分类由选定的 Classifier 执行。
- `PipelineBinding` 只绑定组件引用：`index_builder`、`evolver`、`retriever`、可选 `classifier`。
- `InMemoryEngine` 仅接受 `space=""` 的本地兼容域，使用绑定后的 `index_builder/evolver/classifier` 处理 write；profile 选择 `OrchestratingEvolver` 或 `DynamicEvolver` 决定 EXTRACT 路径。recall 使用绑定后的 `retriever`；`list` 把分页、类型、过滤和 extensions 透传 `KVStore.list`（经 `list_units` helper），不经 pipeline。未注入 pipeline 时走原单 profile 字段。
- `CloudEngine` 使用 `message_type`（默认 metadata key）选择构建/查询 profile，写入后固化 `system_metadata["message_type"]` 与 `system_metadata["pipeline"]`，并校验真源 unit.scope 与 target scope 一致。
- 未配置 `pipeline.default` 时不启用 pipeline，行为等价旧单 pipeline；用户通过 YAML 显式声明后启用。

### 具名检索与专用演进任务

- `engine_impl/retrieval_pipelines.py` 装配具名 Retriever 与固定记忆类型范围；
  `retrieval_pipeline_names` / `retrieval_pipeline_filter` / `prepare_retrieval_query`
  是 Engine 的纯查询配置能力。API 在鉴权前装配固定类型范围，Engine 直调同样下推，
  请求条件只能继续收窄。所有具名 Retriever 共享默认 Retriever 声明的 QueryParser。
- `engine_impl/evolve_dispatch.py` 的 `ModeEvolverBinding` 绑定 mode 的处理实例，
  长值可显式指定候选 `domain_store` 与 `retriever`；普通未绑定 mode 沿用原执行路径。
  `experience_consolidate` 必须显式绑定，候选在取数与 Job 执行边界均限定为经验，
  不逐条选择写入 profile；Curator/Abstractor 的算法仍在 construction。
- `candidate_scopes_for_mode` 让 fan-out 授权枚举与本轮候选真源一致；
  `validate_evolve_mode` 在定时注册、恢复及执行前检查模式绑定。显式候选数据面的
  recall 源还必须显式绑定同源 Retriever，禁止默用其他数据面的召回结果。
- Dreaming 主备要求共享任务注册表及分布式锁。共享注册变更用 KV 条件更新或删除，锁操作在同一专属事件循环执行。
- Dreaming 实例锁优先使用显式配置的 LockProvider。固定持久 KV 支持单写时先检查旧版租约，仍有效时不得接管。单写独占 `dreaming` 命名空间，只有持有者可释放。其他 KV 沿用 TTL，竞争失败不得切换锁机制。
- `DreamingEntry.next_due_at` 在首次注册就持久化；成功提交一次性演进后更新下一次到期。
  重启、重复注册及旧记录迁移都延续已等待时间，首次执行前重启也不重置周期。

### 经验文档

普通文档列表与经验列表使用各自数据面。文档经验的删除候选读取同时用于权限上下文与
执行，按经验 profile 调用写入器。周期整理通过专用 mode 的绑定读取经验数据面。

## 与其他子目录的边界

- `api/` 负责摄入任务的请求鉴权与入口审计，控制层维护执行状态与结果。
- `job_impl/ingest_store.py` 通过 `storage/KVStore` 管理共享记录、payload 原子认领及执行租约。
  任务状态查询只读；经授权的提交可持久化失去执行者的任务状态。

## 本地约束

- 单实例的摄入取消与任务开始、完成在控制器状态锁内串行。共享模式由 KV 条件写协调状态跃迁，
  提交、取消、状态发布和完成回调的 KV 操作均在控制器状态锁及进程内 owner 注册锁之外执行。
  每个控制器只对相同完整 Scope 和 payload 的提交串行。Future 完成回调统一释放容量与执行句柄。
  控制器为任务体绑定 common.ingest_cancellation 的共享信号并在 finally 中 reset，
  使内置视频模型调用和 ASR 分片可检查取消，不把 control 类型下传到 common 插件。
  回调观察并记录 Future 异常；终态持久化失败不覆盖内存实际结果，不留下无句柄的 running。
  存储的条件写协调任务启动、取消与完成；只有赢得 payload 映射的实例可入队。
  公开装配在声明多实例时启用共享协调并检查能力，单实例继续使用进程内协调。
  失租和用户取消共用唤醒机制，但保留各自原因。失租在检查点中止时以 interrupted failed 收尾；
  已完成的任务和远端恢复竞争同一条终态记录。监控只在锁内取得快照或更新本地结果，
  在锁外调度 KV 操作。`job_impl/ingest_leases.py` 在同一状态锁下管理发布交接、名额、
  续租节拍和本地停工。起租后即参与批量续租，发布期限固定。每个控制器最多一轮在途，
  计时独立于续租 I/O 和取消轮询。所有权轮询或过期发布的清理结束时唤醒监控线程，
  让关闭流程及时观察到后台任务完成。续租预算取 5 秒与租期六分之一的较小值。
  过期后晚到的成功应答不能恢复执行。可重试终态释放执行容量，但继续占一个租约名额。
  终态补写以退避方式重试 BackendError，确定性错误停止补写。
  Engine 只检查任务私有 ContextVar 中的取消信号，普通 write 无信号时行为不变；
  分组抽取在实际提交边界记录可能写入，仅接收当前任务完整 Scope 的已确认创建回执。
  读旧记录时统一归并失败、取消任务的核对标志、写入风险与已知 ID。已进入的同步写入先收尾，不提前报告终态。
  写入后取消保留产物并阻止原 payload 自动重试。

- `job_impl/ingest_job.py` 分开记录 `_closed`（停止接收）与 `_drained`（工作线程结束且终态已确认）。
  关闭入口后先等已进入提交路径的共享任务完成入队交接，再关闭线程池。wait=False 后仍允许
  wait=True 完成 drain。强制补写整轮共享截止时间，超时保留未确认结果。
  等待提交和线程退出时释放状态锁，确保任务可写入终态。

- `AsyncTimerScheduler` 同循环提交也须 await 实际提交体；周期实例浅拷贝与 `link_child` 派生任务通过 `Job.inherit_cancellation_from` 读取父任务的只读 `cancellation_signal` 并共享取消信号，调度器只经 `Job.request_cancel` 发出取消，不直接访问事件对象。取消/永久停摆后不开始新的执行步骤，`EvolveJob` 每桶在线程内复核，已进入的同步调用不强制中断。活跃 Job 引用随完成清理，一次性与终态周期父任务的历史共用 10000 条有界上限。
- `types.py` 中 `DeleteSelector` 各条件取「与」关系，至少给出一项；Engine 收到空 selector 必须抛 `ValidationError`
- `UpdateMode.SUPERSEDE`（默认）生成新 id，旧 id 标记 superseded——`update` 返回的记忆 id 可能与传入的 `unit_id` 不同；无论 `SUPERSEDE` 还是 `OVERWRITE`，`update` / `prepare_update` 必须在任何写入之前要求目标处于 `LifecycleState.ACTIVE`，否则抛 `ConflictError`（HTTP 409），且 `KVLifecycleManager.supersede` 严格禁止非 `ACTIVE`（含 `SUPERSEDED -> SUPERSEDED` 自环）流转
- `DeleteMode.PURGE` 是唯一物理删除路径；会删除真源、移除索引，并递归删除 provenance 后代
- `DeleteMode.DOWNWEIGHT` 不改变 lifecycle，只降低 `system_metadata.importance`
- 运行时策略的读写职责归 `PolicyManager`；Engine 不承载具体策略存储或策略键校验逻辑
- space 元数据、space policy、成员和 offboarding 状态职责归 `SpaceManager`；Engine 的 `purge_space` 负责枚举目标 `org + space` 的全部子 Scope 并清理记忆真源与索引
- `delete_space` 鉴权后的 purge → `SpaceManager.delete` → `deleted_counts` 汇总只允许出现在 `application/SpaceLifecycleService`；该服务不执行 PEP、不失效 membership 缓存、不写入口审计。删除完成后可选调用注入的 `on_deleted` 回调组（mem2.0 按作者清除，缺省空 = 现有行为）：owners 在元数据删除之前读出，回调异常不上抛、不拦后续回调（`SpaceManager.delete` 不幂等，上抛即重试死循环）；回调实现在 construction 侧、装配注入
- `application/` 四个端口由已注入的算子组成，不是 `ControlOperator`，无 Producer，不引入 Service Locator
- `PolicyManager` 只管理运行时可变策略；未知 key 或试图新增 key 必须抛 `PolicyError`
- 所有算子必须实现 `operator_type()` 和 `health()`（继承自 `ControlOperator`）
- 跨模块规则（如 scope 隔离、MemoryUnit 跨层传递）见 `docs/specs/`，不在本文件重复

### Snapshot 自动接入

两个 Engine 的可选 policy 依赖由 Producer 解析共享的 policy.default；每次 write 按
hierarchy.enabled 调用 ingest 的纯补齐函数：开启时补齐，关闭时移除合法叶提示，再交 Ingestor。DictPolicyManager 的装配
未配置 policies 时使用默认表（hierarchy.enabled=false），显式表完整替换，空表保留为空；
Engine 缺少树开关时按关闭处理，不在 config/defaults.py 堆叠查询参数。
CloudEngine 不回填已消费的叶提示。此流程不提交父节点构建任务。


### 显式建树的稳定边界

- `jobs_impl/hierarchy_candidates.py` 按有界 Scope/时间收齐候选和完整旧子树；支持
  本地 KV 与云端 DomainStore（含管理器端口代理）。读取不完整时失败，不能截断后建树。
- `jobs_impl/hierarchy_job.py` 使用 Engine 注入的读源/Evolver。缺时未挂树叶跳过，
  已挂树损坏报错；复用检查不修改内容。可选锁覆盖取数到同步写入收尾。
- Job 支持上游协作取消；已经进入的同步工作先结束并记录结果，不提前释放锁。
  `scheduler_impl/job_outcome.py` 校验终态，两个 Scheduler 均保留真实业务失败。
- 提交先校验基础请求，关闭时成功跳过且不校验树选项，开启后再验证区间与父层链。
- 显式 HIERARCHY 是单次任务；自动建树独立使用 HIERARCHY_DERIVE，不复用普通 dreaming。

### 跨空间树查询

recall_spaces 扇出时设置内部 defer_expansion，先按既有规则全局选根，再交检索层完成
共享预算展开；未选根不读后代。自定义 Retriever 返回非空结果但不提供准备协议时，
记录该空间能力错误，不能静默绕过共享预算。身份与逐空间判权仍只由 API 处理。
TIME 父角色、rollup=True 且 expand_depth>0 使用已召回后代补位。准备结果沿用
targets 顺序，检索层按该顺序及各空间融合原序补入已选父的后代，共享预算与数量上限；
不按任务完成时间或跨空间分数重排。

### 增量候选读取

`jobs_impl/hierarchy_incremental` 负责水位、未挂父输入与有界跳过诊断；
`hierarchy_candidates.collect_root_subtrees` 只补齐已选根的完整后代并复核外部反向引用，
不重新吸纳游离候选。沿用 KV/DomainStore 双读端口、公共 UTC 转换与缺时叶判据。
显式与增量候选共用 `validate_snapshot_links` 校验 Snapshot 引用；非法子引用或孤立
parent_scope 在进入 Evolver 前报错，不触发写入阶段的故障暂停，也不静默跳过。


### 自动增量调度

`evolution/background.py` 校验双开关、绑定 profile、周期能力及同源依赖，提交
`jobs_impl/hierarchy_derive_job.py`。JobFactory 首次注册时延迟构造 derive spec；同一
完整 Scope 共享故障保护状态，不因重复注册清零。自动 Job 每轮重新读取策略，逐层
候选→构建→记录结果；使用与显式建树相同的 hierarchy:time 锁。
注册必须注入 API 提供的 BackgroundJobAdmission；Job 在读取及构建派发前调用，
并将不含身份的回调交给 Composer 在准备结束及写入批次前复验。准入拒绝必须失败，
已写入时保留计数及故障保护；不得将无写入的拒绝当成永久 repair。
AsyncTimerScheduler 只新增通用 last_run_id/last_run_detail 最近结果摘要，不实现树算法。
诊断详情序列化失败时记录日志并回退为 JSON 空对象，不中断完成记录、活跃引用清理或队列。
周期副本响应当前协作取消协议；同步写入收尾后才释放锁，故障保护不声称事务回滚。
只接受构建层明确的 HierarchyPreparationError 作为本层未写入证据，失败后允许下轮重试；
部分写入、未分类插件异常和强制取消的未知结果保持暂停，不按空变更 ID 推断无写入。


### 可选检索 pipeline

- engine_impl/retrieval_pipelines.py 统一装配白名单与运行期选择；in_memory/cloud/agent 三个
  Engine 都通过它执行 query > profile > default 路由，不改写共享默认实例。
- 装配只通过 RetrieverProducer 与 Retriever.query_parsers 公共声明，不读取插件私有字段，
  不按具体实现类型或 target 增加分支。显式白名单内依赖未知或 parser 不共享则启动失败。
- MemoryQueryService 转发公共名称校验，API 在空间分流前调用；recall 再兜底校验。
- 原 candidate_resolver 等直接注入 Retriever 的组件继续使用固定实例。

AgentEngine、CloudEngine、InMemoryEngine 的主写构建器统一通过 require_full_write_chain 按 supported_write_modes 校验，拒绝仅 RETRIEVAL_ONLY 插件。

Command/Engine.write 显式透传 event_time，batch_write 逐项转发 BatchWriteItem.event_time，内置三类 Engine 在摄入后、持久化前保证 t_event 投影；替换 Ingestor 不改变显式时间语义。

接续引用保留检查无法读取或解析关系真源时保守保留候选记忆，并仅记录异常类型；未预期的编程异常向上传播，不按“无引用”放行清理。

关系真源存 Registry KV，保留检查读关系头而非关系 MemoryUnit；EvolveJob 仍排除 `continuity_kind=relation` 的单元，仅保护尚未迁移的旧关系单元。Engine.list 接收 API 下推的接续来源系统过滤谓词，在分页与 count 前生效；三种 Engine 的 batch_write 均保持逐项结果对齐，并把 `BatchWriteItem.source_ref` 透传给 write，供接续层分阶段提交回执。

Scheduler 的实际 job.run 与摄入控制器 task 执行入口使用 common.trace.runtime 的
background_trace。任务策略在装配时绑定，不读取提交请求覆盖；Job.trace_type 显式声明
类型（默认 default，内置 evolve/middle_to_long/dreaming），取消路径也成对结束作用域。
`InProcessScheduler` 在提交调用内执行，向 `background_trace` 传入 `inline=True`。
异步调度和独立摄入任务使用各自的宿主配置作用域。

文档团队直写的标签/坐标校验由 engine_impl/doc_mode_support.py 统一完成；Agent/Cloud 两引擎共用，API 保留键校验不放宽。

`EvolveJob` 将已绑定授权的 `MEMORY_CONSOLIDATE` 操作交给选中的 Evolver，并记录已提交的条目变更和已发布的摘要。任务缺少绑定操作时构建失败，取消时保留已有提交结果。普通演进分支继续逐桶执行。

AgentEngine 的批量更新候选解析逐条验证 DomainStore 返回记录的完整 Scope；不调用未定义的 CloudEngine 私有辅助方法，错域候选在变更前拒绝。

### 原生视频资源与归档

新资源创建、上传及原生受管副本准备均复核运行时 Embedding 配置，缺失时拒绝；不限制已有资源读取。
资源服务关闭先等待归档/预览工作，再关闭视频模型更新器，更新器等待在途配置提交并释放其拥有的客户端。

`video_archive_impl/library.py` 管理视频资源、直接 add 结果及图片交付数据（旧任务关联仅用于迁移读取）；`native.py` 将已鉴权的视频写入接到受管副本与归档调度；`storyboards.py` 的 `process_archive` 统一推进单资源状态，负责归档发布、哈希复核及副本释放；HTTP 与 SDK 共用资源初始化。FFmpeg 实现在 common/media/media_impl，SQLite 事务在 storage/video_impl/video_resources.py。写入 PEP 在授权后准备受管副本，在核心提交后通知归档；批量路径保留相邻非视频项的合并抽取语义。归档失败不改变核心写入回执。资源 OS 租约跨 SDK 进程覆盖准备、解析与归档，活动资源不被另一实例初始化重置。中断且无法确认提交结果时保留副本和已知 ID，标记需对账，不自动重放、到期删除或再次解析。关闭等待归档线程并释放租约。

自动归档初始化先验证导入绑定；可选配置无效或推导目录不可写时不阻断文本，显式配置仍严格报错。
内核关闭视频资源失败后仍执行其他独立资源清理，保留原异常并在多个失败时聚合上报。

视频能力查询报告运行时 vision/ASR 停用项，原生准备在复制源文件前复核启停；资源读取不依赖启停状态。

宿主通过 `api.media_resources.video.archive` 访问可选归档，提交前通过 `api.media_resources.video.prepare_ingest` 完成预检。视频资源服务契约位于 `video_resources.py`，只定义协议、错误和稳定路由前缀；资源登记、归档编排及恢复均在 `video_archive_impl/`。公共契约不导入具体实现。

`VideoResourceProducer` 在 `video_resources` 配置段注册资源实现，内置 `local` 由 `video_archive_impl/__init__.py` 注册；配置通过 `globals.video_resources` 选择具名或内联服务，装配负责注入受管配置及共享依赖。模型设置、热更新和发布句柄分别使用协议，不暴露具体实现。

资源插件提供独立装配端口：prepare 在规约装配前准备配置并声明是否启用，build 在依赖就绪后交付服务。默认本地目录推导与导入根处理只属于 local 插件；其他实现无需配置本地归档目录。

原生视频准备在资源租约和同实例准备标记下执行；复制、探测和摘要不持全局锁，发布仅在短临界区重新校验服务状态和路径。关闭等待在途准备退出。已物理删除的关联记忆仅跳过 NotFoundError，不吞权限或后端故障；文字/分类筛选至多复核1000个候选，超过时明确拒绝并要求缩小项目或来源。

## 媒体直接写入约束

图片/音频/视频统一直接 add；HTTP/MCP 不创建摄入任务。公开 submit_ingest 已删除；内部控制器仅保留恢复和排空用途。
`media_write.py` 管理请求局部取消与提交信息，无任务 ID；资源库 submit 等待 add，
等待期间释放资源锁，失败保存部分写入信息再原样上抛。

## 图片流水线约束

`image_ingest.py` 为 add 流程的受信图片快照绑定；`image_search.py` 只编排整图召回，不调用公开 add、不提交任务。图片 update 保持 ID，交构建器发布媒体版本；来源读取回指完整 Scope。


## 音频流水线

audio_ingest.py 在已鉴权 add 的 Ingest 回调中准入，audio profile 由同一引擎写流程调用；部分覆盖、超时和取消显式传播。


audio_ingest.py 同时准入已授权文件和私有上传 bytes，完整 Scope/URI 必须匹配。上传显式保留原件；audio_ingest.kv_store 选择证据 KV，与构建算子的具名后端保持一致。

图片 visual 模式在执行前跳过普通 Retriever；hybrid 在可信图片准入后执行普通与图片通道，共享披露预算。图片准备、召回和原件访问仅消费 ImageRevisionPort，不读取默认构建器的内部成员。

默认附加图片召回失败保留原生结果并填充 ChannelError；显式图片查询失败不降级。
