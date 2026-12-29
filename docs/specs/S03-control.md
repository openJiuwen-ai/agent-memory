# S03 — 控制层（Control Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/control/ |
| 最近一次修订日期 | 2026-12-25 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md，docs/features/api/F10-batch-update-api.md |
| 规划中的变更 | 群体记忆与空间治理（含契约与决策）见 [F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md)；本文描述当前形态 |
| 关联特性文档 | docs/features/F01-system-spec-design.md，docs/features/api/F01-memory-api-impl-design.md，docs/features/api/F02-write-infer-extract.md，docs/features/api/F03-batch-write-api.md，docs/features/construction/F02-dynamic-extraction-consolidation.md，docs/features/construction/F04-cc-memory-compat.md，docs/features/construction/F07-memory-write-entry.md，docs/features/control/F02-control-isolation-and-audit.md，docs/features/control/F03-control-pipeline-routing.md，docs/features/control/F04-permission-context-routing.md，docs/features/control/F05-cloud-engine-design.md，docs/features/control/F06-middle-term-memory.md，docs/features/control/F08-engine-job-builder-alignment.md，docs/features/construction/F13-dreaming.md，docs/features/common/F08-memory-tree.md，docs/features/common/F03-scope-space-isolation.md，docs/features/retrieval/F03-metadata-filtering.md，docs/features/config/F01-config-source.md，docs/features/ingest/F02-assets-ingestor-boundary.md，docs/features/storage/F07-storage-manager-domain-store-split.md、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md)，docs/features/common/F11-new-trace.md，docs/features/control/F10-async-write-orchestration.md |

## 明文拒绝的传播边界

跨空间 recall 的部分失败容错不吞掉 PlaintextDataError：该内部拒绝信号继续传至 API，不能把明文拒绝包装成成功空结果或仅有通道警告。独立维护不进入控制层后台任务。
召回扇出收到 OpenAI SDK `RateLimitError` 或领域 `RateLimitedError` 时也继续传播至入口，
不合并成部分成功；普通后端故障仍返回空间级失败项。

## Schema source 更新准备契约

`requires_update_preparation(unit, patch)` 只检查已经读取的目标，不执行 I/O、patch
复制或 pipeline 路由。API 和 Engine 用此判断跳过普通记忆的准备阶段，保持原 update
的读库次数和索引调用；缺省 Engine 返回 False。

Engine 可通过内部 `prepare_update(unit_id, scope, patch)` 返回 `SourceUpdatePlan`，
不支持或不适用时返回 None；准备阶段不得写业务数据。API 经 command 端口取得计划中
各变更的权限上下文，全部授权后调用内部 `commit_update(plan)`。这两个方法不是
MemoryAPI 的公开接口；不经 API 的 Engine 调用仍遵守调用方已完成鉴权的既有约定。

计划仅在本次请求内使用，不保存私有操作状态或执行进度；失败不自动回滚或断点续写。

Schema 能力由目标所选 pipeline 的构建算子确定，不取决于实体索引开关或全局默认
evolver。同步模型/存储工作在工作线程调用；Engine 不实现抽取或 property 匹配算法。
普通 update 的覆盖、版本和 pipeline 行为保持原协议。参见
[F08](../features/construction/F08-entity-schema-extension.md)。

## Metadata 编排契约

个人文档的原文写入由 AgentEngine 在规约后选择分类方式。可信的 `profile`、`fact`
和 `daily_log` 按来源设置每个分片并跳过默认分类器。已验证的 Agent 主动写入仅用
专用分类器。无该配置时沿用长期事实的确定性归类。普通 pipeline、会话抽取、任务、
群体和经验写入沿用各自路径。分类不改变 Scope、正文或写入次数。

`MemoryEngine.write` 分别接收两个命名空。引擎控制流、pipeline 路由、权限上下文
和内部状态只读 `system_metadata`；`user_metadata` 只透传给领域对象、索引和返回链路。
`infer` / `procedural` / `middle` 不得从用户命名空读取。
## 范围 / 边界

**管什么**：
- 记忆引擎编排（接口层各语义的跨层委托中枢）
- 按记忆类型选择构建/查询 pipeline profile
- 记忆单元生命周期状态流转（active → superseded / archived → forgotten）
- 治理「看」侧（检视 / 血缘回溯 / 审计查询）
- 跨 scope 权限授权与校验
- 演进任务的 hot/background 双通道调度
- 长耗时摄入任务的队列、状态持久化和 Scope 内幂等
- 运行时可变策略的查询与调整
- space 生命周期、策略、成员、用量、导出与 offboarding 管理
- 应用端口（`control/application`）：已鉴权之后的数据面命令/查询、治理读取、Space 删除事务的 typed 入口；包装现有算子，不是新算子

**不管什么**：
- 不执行鉴权（PEP 在 `jiuwen_memory/api` 层，Engine 信任传入的 scope）
- 不绑定具体存储后端（只通过注入的 Store 抽象读写）
- 不实现抽取/升华/关联/冲突消解等演进逻辑（由构建层 `Evolver` 负责，控制层仅调度）
- 不生产记忆（由 `jiuwen_memory/ingest` + `jiuwen_memory/construction` 负责）
- 不执行检索（由 `jiuwen_memory/retrieval` 负责）。「执行」指调用该层的**算子**——有 Producer 注册、实现可替换、访问存储或模型的组件（`Retriever` / `Recaller` / `Fuser` 等）。两件事不在禁止之列：import 该层导出的类型与无状态纯函数（如 `retrieval/cross_space.py` 的取数上界、结果合并与失败编码），以及经调用方传入的 `recall` 回调调 `MemoryEngine` 门面。两者都不使本层持有检索算子实例，依赖方向仍是 control → retrieval，检索层不反向依赖控制层，无环。缺这条限定，`collective/cross_space_recall.py` 的召回扇出会被读成越界
- 不管不可变/重型配置（由 `jiuwen_memory/config` 在实例初始化时确定）

## 不变量

1. **引擎不实现具体算法能力**：`MemoryEngine` 只编排，Ingestor/构建算子/Retriever/Store 全部由装配注入；可通过 Store 抽象完成真源语义，但不得绑定具体后端或直接调用 LLM。
2. **引擎数据操作使用异步接口**：同步 API 自行桥接（`asyncio.run`）；能力查询和无 I/O 参数校验为同步方法。异步签名不保证内部同步插件并行执行。
3. **鉴权不在本层执行**：API PEP 经安全域 Authorizer 完成终局授权；旧 PermissionManager 不参与生产判定。Engine 信任传入 scope 已鉴权，不重复执行授权。
4. **LifecycleManager 只做非破坏式标记**：`transition` 标记状态（superseded/archived/forgotten），绝不物理删除。物理删除（purge）走 Engine 的 `delete` 路径 + `DeleteMode.PURGE`。
5. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。`*_impl/` 通过 Producer 自注册后被外部装配消费，不被顶层接口引用。
6. **types.py 零依赖本层其他文件**：纯数据定义，被本层各接口和 `jiuwen_memory/api/` 共同依赖。
7. **DeleteSelector 各条件取「与」**：至少给出一项可命中条件；空 selector 抛 `ValidationError`。
8. **UpdateMode.SUPERSEDE 产生新 id**：旧 id 标记 superseded，`update` 返回的记忆 id 可能与传入的 `unit_id` 不同。
9. **admin_* 不经 Engine**：由 API 层直达 PolicyManager；Engine 不承载策略存储。
10. **所有算子必须实现 `operator_type()` 和 `health()`**：继承自 `ControlOperator`，自描述 + 存活探测。
11. **自演进由控制层调度、构建层执行**：控制层只提交任务、管理通道和任务状态；抽取、升华、关联、冲突消解与索引维护逻辑归构建层。
12. **Pipeline 只做跨层 profile 选择**：`MemoryPipeline` 可以选择不同的构建/查询组件绑定，但不得实现抽取、索引、检索算法；construction/retrieval 不反向依赖 control。
13. **权限上下文由 API/Engine 解析，不信任调用方声明**：add/search/list 的请求条件可由 API 构造 `PermissionContext`；list 当前分页实际命中的 unit 以及 get/update/delete 这类已有 unit 操作必须由 Engine 从真源元数据解析 memory_type/tags 后再鉴权。
14. **权限路由与执行路由职责独立**：API 从 extensions 或唯一等值 FilterExpr 构造
    权限上下文，RoutingAuthorizer 仅按 PEP 构造的 ResourceDescriptor 选择授权策略；
    MemoryPipeline 选择执行组件，两者互不代替。
15. **路由授权绑定数据范围**：路由型权限根据某字段授权后，API 必须把同一值回注为
    系统过滤谓词；routing fallback 必须是最小权限策略，不得使用 `allow_all`。
16. **目标操作使用完整 Scope**：MemoryUnit id 仅在 Scope 内唯一。LifecycleManager、Governor 与 IndexBuilder 的目标修改/读取/删除不得依赖全局 `id -> scope` 猜测，调用方必须显式提供 Scope 或携带 Scope 的 MemoryUnit。
17. **Engine 部署边界明确**：`InMemoryEngine` 只接受空 `space` 兼容域；具名非空 space 的数据面操作使用 `CloudEngine`。`CloudEngine` 仍兼容空 space，但生产多租户配置应开启 `scope.require_space=true`。
18. **普通 write 不同步建父树**：`hierarchy.auto_derive` 是独立、默认关闭的后台策略；通过 Runtime 注册后周期执行，显式建树不受自动开关控制。总开关关闭时显式建树生成成功跳过任务；层级 update 仍属目标设计。
19. **树结构一致性（目标）**：同一 kind 的父子边必须同 `org+space`、无环、单父、双向一致且顺序稳定；`user`/`agent`/`session` 可按 compose profile 放宽（跨细粒度 scope 时边须可解析定位）；`HierarchyStatus` 只允许 ACTIVE/DISMISSED，且与 `LifecycleState` 分离。
20. **结构与生命周期事务（目标）**：`provenance`、`supersedes` 与 `hierarchy` 分别表示演进来源、版本替换和父子包含；FORGET/PURGE 不级联删除后代内容。
21. **重叠 span 串行化（目标）**：同一 `scope + kind` 下 span 相交的 HIERARCHY build/replace、层级 update、FORGET 和 PURGE 必须串行化，或以乐观版本条件在提交前检测冲突；replace 不得吸收未参与初始输入快照的并发叶写入。
22. **判权范围的裁剪可落本层，判权的执行不可**：`collective/write_targets.py` 决定哪些候选空间被送去判权（候选渲染、排序与上限截断），判权本身经 `can_write` 回调由 API 层执行；本层不持有 `PermissionManager`、不接收 `identity`、不抛权限异常——缺兜底落点时返回 `WriteTargets.fallback=None`，由 PEP 抛出。该裁剪可下沉的前提是失效方向为拒绝：未参与判权的空间不进候选，表现为写不进去而非越权写入。**检索侧的逐空间判权循环不适用本条**，其循环体调用 `Authorizer.authorize`，移出等于把 PEP 分裂为两处；逐空间系统谓词的生成同样留 API 层，它按 `identity` 与空间事实取值。检索侧可下沉的是判权之后的部分：`collective/cross_space_recall.py` 收已判权的空间目标（含各自的谓词）与 `recall` 回调，做取数上界摊配、召回扇出与结果合并，全程不读 `identity`、不做任何裁决，与写入侧同一形态。它把空间级扇出失败与判权剔除分两路交回——并进 `merged.errors` 之后，扇出失败会与检索层的分通道错误混在同一个列表里，API 层要为「整个空间挂了」写审计就只能按 `channel is SPACE` 过滤，那是把审计判据绑在本层的 channel 编码上。
23. **应用端口不是算子**：`control/application` 的 `MemoryCommandService` / `MemoryQueryService` / `SpaceLifecycleService` / `GovernanceService` 无 Producer、不执行 PEP、不接收 `identity`。它们由已注入的 Engine / Governor / SpaceManager 组成，供 API 与单测复用同一语义，禁止 Service Locator。`delete_space` 的 purge → SpaceManager.delete → `deleted_counts` 汇总只允许出现在 `SpaceLifecycleService`。purge 成功而 metadata delete 失败必须抛 `PartialFailureError`，重试入口仍是 `delete_space`。路由谓词回注、逐空间判权和逐单元结果鉴权仍属 PEP（见不变量 22），不经这些端口下沉。
24. **Engine 不解释资产映射**：`write` 只把 `assets` 防御性复制到 `RawPayload.assets` 后交给 Ingestor；Ingestor 返回后，Engine 不得按“首个 Segment”或其他假设改写 `Segment.assets`。
25. **后台 Job 的 IndexBuilder/Evolver 由 Engine 运行时注入**：`EvolveJobSpec` / `MiddleToLongJobSpec` 装配期不解析 Evolver/IndexBuilder（不按 `vector_enabled` 猜默认、不调对应 Producer）；Engine 经 `JobFactory.get_job` 必传注入与写入/演进同源的实例（middle 路径传 pipeline binding 或单 profile 的 `index=`/`evolver=`，`evolve` 传 Engine 装配的 `evolver=`），运行时注入优先于 Spec 兜底字段；缺失注入时 `with_scope` 抛 `ValidationError`，不静默回退默认实现。

## 接口契约

### ControlOperator（基类，`base.py`）

```python
class ControlOperatorType(str, Enum):
    ENGINE / PIPELINE / LIFECYCLE / GOVERNOR / PERMISSION / SCHEDULER / INGEST_JOB /
    POLICY / SPACE

class ControlOperator(ABC):
    def operator_type(self) -> ControlOperatorType  # 自描述
    def health(self) -> None                        # 存活探测：健康返回 None，否则抛异常
```

### MemoryEngine（`engine.py`）

编排接口层各语义的中枢。共同依赖 Ingestor、Classifier、IndexBuilder、Evolver、Retriever、Scheduler、LifecycleManager，可选注入 MemoryPipeline 做按记忆类型或 message_type 的 profile 选择。存储面按实现区分：`InMemoryEngine` 注入 KVStore 并沿用 `load_units`/`list_units` helper；`CloudEngine` 注入 DomainStore 作为 MemoryUnit 领域真源读入口。Evolver 有两个平级注册实现：`OrchestratingEvolver`（注册名 `orchestrating`）与其子类 `DynamicEvolver`（注册名 `dynamic`，EXTRACT 走 extract→consolidate→reflect→落盘）；装配或 profile 选择决定实际路径。`MemoryEngine` 另暴露抽象 property `pipeline -> MemoryPipeline | None`（未注入为 None）——供 API 层读取路由键名并校验空间绑定 profile 的可达性（F08），不新增行为。

| 方法 | 签名 | 语义 |
|------|------|------|
| `write` | `async (content, scope, source, *, assets, tags, system_metadata, user_metadata, occurred_at, event_time) -> list[MemoryUnit]` | 规约→可选抽取/分类→落盘+建索引；`infer=true` 时返回 `created_ids` 对应的派生结果，否则处理原始单元（直写不去重） |
| `batch_write` | `async (items: list[BatchWriteItem], *, continue_on_error=True) -> BatchWriteResult` | 只接收 API 已归一化并完成鉴权/space 前置校验的项；按输入顺序复用 `write`，归集领域异常及非领域异常（后者为 `InternalError`）；fail-fast 时填充 `Skipped` outcomes |
| `recall` | `async (scope, query: RetrievalQuery) -> RetrievalResult` | 委托 Retriever 完整检索链路（含目标 `expand_depth>0` 时的内部展开） |
| `list` | `async (scope, *, offset=0, limit=100, memory_types=None, extensions=None, filters=None) -> MemoryListResult` | 校验分页参数并委托当前实现的存储读入口（InMemoryEngine 为 KVStore，CloudEngine 为 DomainStore）；返回当前页和分页前匹配总数 |
| `candidate_scopes` | `() -> list[Scope]` | 枚举演进候选数据面已有记忆的 scope；InMemoryEngine 走 KVStore，CloudEngine 走 DomainStore，供 API 层 fan-out 鉴权前枚举 |
| `permission_context_for_unit` | `async (unit_id, scope) -> PermissionContext` | 读取已有记忆的权限上下文，只返回 memory_type/tags/metadata 等鉴权元数据，不返回 content/assets |
| `list_with_permission_contexts` | `async (同 list 参数) -> tuple[MemoryListResult, list[PermissionContext]]` | 从同一次列表查询的当前页构造逐项真源权限上下文，items/count/context 不做二次读取 |
| `permission_contexts_for_delete` | `async (selector: DeleteSelector) -> list[PermissionContext]` | 解析 delete selector 命中的候选 unit 权限上下文，供 API 层逐条鉴权 |
| `permission_contexts_for_update` | `async (selector: UpdateSelector) -> list[PermissionContext]` | 解析 batch_update selector 命中的候选 unit 权限上下文，供 API 层逐条鉴权；与 `permission_contexts_for_delete` 对称 |
| `get` | `async (unit_id, scope, as_of=None) -> MemoryUnit` | 真源点读；`as_of` 非空沿 supersedes 链返回当时有效版本 |
| `update` | `async (unit_id, scope, patch: MemoryPatch) -> MemoryUnit` | 仅允许 `ACTIVE` 记录（非 `ACTIVE` 前置抛 `ConflictError`，不写入、不分叉；`SUPERSEDE` 按真源提交进度分步补偿，构建或废旧失败回滚新版，真源已废旧后二级索引失败不删新版）；SUPERSEDE 新 id 记版本链 / OVERWRITE 原地覆写；`content` 实质改写时仅对正文推导 `t_event`（含内核标记 `t_event_from_content`）的条目按 `common.time_utils` 正文绝对日期规则重推导 `temporal.t_event`（无日期置空），显式/抽取时间锚保留原值；目标层级 patch 走结构事务 |
| `delete` | `async (selector: DeleteSelector) -> list[str]` | PURGE 物理删（覆盖 `SUPERSEDED` 历史版本，合规硬删不残留明文）/ 其他委托 LifecycleManager 非破坏式流转（排除 `SUPERSEDED`：`SUPERSEDED→ARCHIVED` 流转非法）；目标需维护受影响层级边 |
| `purge_space` | `async (org: str, space: str) -> list[str]` | 物理删除该 Space 全部 user/agent/session 子 Scope 的 MemoryUnit 真源与索引，供 offboarding 调用 |
| `sweep_expired` | `async () -> SweepResult` | 编排到期清扫：`LifecycleManager.sweep()` 纯计算 transition，按 (scope, 目标态) 分组执行——FORGOTTEN 组先 `IndexBuilder.remove(SOFT)` 移出检索索引、成功后 `LifecycleManager.transition` 回写真源；ARCHIVED 组只回写（`include_archived` 召回与 `as_of` 回溯仍需索引，不删）。顺序不变量（先删索引、后回写真源）保证 remove 失败时单元保持 ACTIVE、下轮 sweep 重新发现自愈；任一步失败的组计入 `SweepResult.failed`，不静默当成功。共享编排在 `engine_impl/sweep_support.py`，InMemoryEngine 直调 IndexBuilder，CloudEngine 按各 pipeline 的 builder 分组删除 |
| `document_store` | `DomainStore 或 None` | 引擎暴露自身绑定的文档数据面；装配方检查数据面的画像能力。 |
| `evolve` | `async (scope, mode: EvolveMode, channel=BACKGROUND, *, candidate=None, buckets=None, denied_scopes=None, summarize_profile=None) -> str \| None` | 纯执行（PEP 边界，F13-dreaming）：只做立即执行链——candidate→resolver→一次性 EvolveJob 提交，返回 job_id；**不鉴权**（入口鉴权与 fan-out 逐桶裁决在 API 层 `DreamingCoordinator`，S02）。`buckets` / `denied_scopes` 为 API 层 fan-out 裁决产物：获准桶直接进料，拒绝只回显 `count:N` 脱敏摘要；`buckets=None` = 内核直调路径。resolver 在 InMemoryEngine 读 KVStore、在 CloudEngine 读 DomainStore；单桶与 fan-out 总量均上限 10000 条，fan-out 上限 1000 桶，显式 ID 和 recall top_k 各上限 10000，超限拒绝。画像巩固回调由 API 绑定请求身份，在引擎和控制层间透传。dreaming 三态不在此层。Evolver 由 Engine 经 `get_job(evolver=...)` 注入装配给自身的同一实例，未装配时抛 `RuntimeError` |
| `admin_get/set/all` | — | 管理面语义由 API 层直达 PolicyManager，Engine 不承载策略存储 |

**write 路径**：
```
Engine 组装 RawPayload（含 assets 的防御性副本）
→ Ingestor.ingest([RawPayload]) → list[MemoryUnit]
  # assets 如何映射到 Segment 由 Ingestor 实现决定
→ Engine 补充引擎管理的 metadata/tags，不改写 Segment.assets
→ MemoryPipeline.select_for_write(units)  # 可选；未注入时使用 Engine 默认组件
→ if str((metadata or {}).get("procedural", "")).strip().lower() == "true"
     or str((metadata or {}).get("infer", "")).strip().lower() == "true":
      选中 profile 的 Evolver.evolve(units, EXTRACT)
      # Evolver 实现决定 EXTRACT 路径：
      #   OrchestratingEvolver → _evolve_extract: extract→annotate→_dedup_batch(判定+落盘)
      #   DynamicEvolver       → _evolve_extract: extract→consolidate(判定)→reflect→落盘
      返回 EvolveResult.created_ids 对应的新建派生单元；UPDATE/NOOP 可返回空
  else:
      选中 profile 的 Classifier.classify(units)  # 可选
      选中 profile 的 IndexBuilder.build(units)   # 记忆本体的交付含在其中
      返回 units
```


### 树结构后台触发

普通 write 不提交父树构建任务。`hierarchy.enabled` 和 `hierarchy.auto_derive` 同时开启，
宿主再显式调用 Runtime.start_background_jobs(home, security=...)，才注册周期增量任务。
每轮读取该范围的候选并交给 Composer；不依赖写入回调，也不阻塞 add/search。
默认调度间隔为 1800 秒，配置与失败行为见本文「自动增量周期任务」和 S08。
显式 evolve(HIERARCHY) 只受树总开关控制，不受 auto_derive 控制。

### 树结构目标扩展（尚未实现）

以下 ensure 与 HierarchyPatch 仍是目标契约，不代表已有公开能力。

#### ensure_hierarchy

策略名统一为 `hierarchy.ensure_on_recall`，默认 `false`。只有同时满足以下条件才允许 ensure：

1. `hierarchy.enabled=true`；
2. `hierarchy.ensure_on_recall=true`；
3. recall 显式提供一个 `hierarchy_kind`；
4. `span_start` 与 `span_end` 成对、有效且有界。

每个可 ensure 的 kind 还必须在不可变构建配置中存在 S05 定义的 `HierarchyComposeProfile`。profile 按 kind 唯一查找，提供 `leaf_role/parent_roles` 和 stage options；请求提供 kind+span，Engine 据 profile 组装完整 `HierarchyComposeOptions`。重建策略须沿用显式构建契约；当前没有 `replace_existing` 字段。缺少 profile 时抛 `PolicyError`。

本规约选择**阻塞式 ensure**：Engine 在父层召回前同步提交对应 kind+span 的 HIERARCHY 构建，并等待任务进入终态。SUCCEEDED 且 `complete=true` 后才执行 recall；FAILED、CANCELLED、修复未完成或超过调度器配置的等待期限均抛 `BackendError`。功能关闭时显式层级请求抛 `PolicyError`，不得悄悄退化为无层级结果。该行为只针对明确的有界层级 recall；普通 recall 与无 span 的层级 recall 从不触发 ensure。

当 `ensure_on_recall=false` 时，显式层级 recall 只查询当前已有结构，不自动构建；合法的空结果仍返回空结果。

#### HierarchyPatch

```python
class HierarchyEdgeOp(str, Enum):
    ATTACH = "attach"
    DETACH = "detach"

@dataclass
class HierarchyEdgeChange:
    op: HierarchyEdgeOp
    child_id: str
    expected_parent_id: str = ""

@dataclass
class HierarchySpanPatch:
    span_start: datetime | None
    span_end: datetime | None

@dataclass
class HierarchyPatch:
    kind: HierarchyKind
    status: HierarchyStatus | None = None
    span: HierarchySpanPatch | None = None
    edge_changes: list[HierarchyEdgeChange] = field(default_factory=list)
    child_order: list[str] | None = None
```

patch 以被 update 的 `unit_id` 为父节点。`ATTACH` 把 child 挂到该父；若 child 已有父，`expected_parent_id` 必须精确匹配旧父，Engine 才能在同一事务中从旧父移除并改挂。`DETACH` 要求 child 当前父为该 unit；`expected_parent_id` 为空或等于该 unit，否则 `ConflictError`。

`child_order` 若提供，必须恰好是应用全部 edge_changes 后的完整直接子集合，无重复、无缺失。未提供时保留未变子节点的相对顺序，DETACH 删除原位置，ATTACH 按请求顺序追加。TIME 结构最终按 span 起点、事件时间和稳定次序校验；其他 kind 按 `ordinal` 和领域稳定顺序校验。

`span=None` 表示不修改区间；`HierarchySpanPatch(None, None)` 表示清除区间，仅非 TIME kind 允许；其他组合必须同时给出起止且起点不晚于终点。

Engine 在写入前必须一次性加载所有受影响 unit 并验证：同 org+space、同 kind、单父、无环、双向一致、span 有效且 TIME 必填；跨细粒度 scope 时 `child_scopes`/`parent_scope` 可解析。调用方不得通过 `metadata`、完整 `HierarchyRef`、裸 `parent_id` 或裸 `child_ids` 绕过该接口。校验失败不写任何 unit。

`UpdateMode.SUPERSEDE` 对已挂树 unit 生成新 id 后，必须在同一结构事务中把父列表中的旧 id 替换为新 id，并把直接子的 `parent_id` 改为新 id，位置不变；随后旧 unit 进入 SUPERSEDED。`OVERWRITE` 保持 id。

#### delete 与层级边

删除选择器先解析完整命中集，再按稳定 id 顺序处理：

| DeleteMode | 生命周期/存储 | 层级边 |
|---|---|---|
| DOWNWEIGHT | lifecycle 保持 ACTIVE，仅降权 | 不改边 |
| ARCHIVE | lifecycle 设 ARCHIVED | 保留边；默认召回和展开按 lifecycle 排除，显式 include_archived 可见 |
| FORGET | lifecycle 设 FORGOTTEN | 提交前双向断开所有直接父边和子边 |
| PURGE | 物理删除真源与索引 | 先双向断边，再删除目标 |

候选生命周期规则（S02/S03 一致）：非 `PURGE` 模式排除 `SUPERSEDED` 历史版本——
FORGET/ARCHIVE 是非破坏式流转，`SUPERSEDED→ARCHIVED` 为非法迁移；`PURGE` 走物理删除
不经流转，**必须覆盖 `SUPERSEDED` 历史版本**——合规硬删（S02 数据保留、S03 审计）不
得让旧版明文按 id 残留可读。候选判定（含 delete/update selector 过滤）的唯一实现在
`engine_impl/temporal_support.py`（`matches_delete_selector` / `matches_update_selector`，
时间比较双侧 `as_utc` 归一），三引擎共用。

删除父节点时，直接子仅清空指向该父的 `parent_id`，成为未挂接节点；不删除、归档或遗忘子。删除子节点时，从父 `child_ids` 移除并保持其余顺序。一个 selector 同时命中父子时先计算最终存活边，再一次提交。空父默认保留；任何 PURGE 都不得沿 hierarchy 级联删除权威叶。

### MemoryPipeline（`pipeline.py`）

控制层的跨构建/查询 profile 编排抽象。Pipeline 不实现具体能力，只返回一组已装配的组件绑定。

```python
@dataclass(frozen=True)
class PipelineBinding:
    name: str
    index_builder: IndexBuilder
    retriever: Retriever
    evolver: Evolver
    classifier: Classifier | None = None

class MemoryPipeline(ControlOperator):
    def select_for_write(units: list[MemoryUnit]) -> PipelineBinding
    def select_for_recall(query: RetrievalQuery) -> PipelineBinding
    @property
    def route_key(self) -> str                 # 路由键名（F09 新增）
    def has_profile_for(memory_type: str) -> bool
```

默认 `metadata` 实现的配置形态：

```yaml
pipeline:
  default:
    target: metadata
    params:
      route_key: memory_type
      fallback: default
      routes:
        coding: coding
      profiles:
        default:
          index_builder: default
          retriever: default
          evolver: default
          classifier: default
        coding:
          index_builder: coding
          retriever: coding
          evolver: coding
          classifier: coding
```

路由规则：

- `route_key`（缺省 `memory_type`）：查询侧从 `RetrievalQuery.extensions[route_key]` 读路由值；经验与技能显式类型优先于配置的通用路由键。
- `has_profile_for(value)`：该路由值是否有对应 profile。引擎在选 profile 前用它核对 `NO_FALLBACK_MEMORY_TYPES`（`pipeline.py` 上的 `frozenset({"experience"})`，不回落类别）——不回落的取值没有 profile 即返回参数错误而非静默落默认。
- 写入侧读取 `MemoryUnit.system_metadata[route_key]`。
- 查询侧优先读取 `RetrievalQuery.extensions[route_key]`，其次从规范化
  `FilterExpr` 提取逻辑上强制成立的 `system_metadata.<route_key>` 唯一等值；
  `memory_type` 裸字段仅作为 `system_metadata.memory_type` 的输入别名。
- `routes` 把路由值映射到 profile 名；未命中时若路由值本身是 profile 名则直接使用。
- `strict_routes=false`（默认）保留未知值退回 `fallback`；设为 true 时，未知显式流程抛 ValidationError，且写入批次的路由值必须一致（含空值）。未指定流程仍使用 `fallback`。
- 未配置 `pipeline.default` 时不启用 pipeline，行为等价旧单 pipeline；用户通过 YAML 显式声明后启用。

> `infer` 开关详见 [`S02-memory-api.md`](S02-memory-api.md)「infer 开关」与 [`docs/features/api/F02-write-infer-extract.md`](../features/api/F02-write-infer-extract.md)。默认路径不再自动提交 background EXTRACT——`InProcessScheduler` 同步执行下"自动提交"实为同步阻塞，与双通道时延初衷相悖；真异步 Scheduler 落地后是否恢复可选自动提交另行决策。

**delete 路径**：
```
按完整 Scope 分组遍历 selector 命中的 MemoryUnit:
  → PURGE: IndexBuilder.remove([unit])                        # 本体与派生索引一并删除（HARD）
  → 其他: LifecycleManager.transition(scope, [unit.id], 对应状态)   # 本体保留新状态
           + IndexBuilder.remove([unit], mode=SOFT)                  # 仅退出检索
→ 返回命中 id 列表
```

### LifecycleManager（`lifecycle.py`）

| 方法 | 签名 | 语义 |
|------|------|------|
| `transition` | `(scope: Scope, unit_ids: list[str], target: LifecycleState) -> None` | 在指定 Scope 内批量非破坏式状态标记 |
| `supersede` | `(scope: Scope, unit_id: str, invalid_at: datetime) -> MemoryUnit` | 在指定 Scope 内将旧版本标记 SUPERSEDED，并把 valid-time 失效边界设为 `invalid_at` |
| `sweep` | `() -> list[SweepTransition]` | 纯计算：扫描到期（`t_invalid` 已过）的 active 单元与 superseded 旧版本，按策略给出目标态，返回待执行 transition（含 Scope、unit_id、from/to state、扫描时单元快照）；不写真源、不触碰检索索引。执行由 `MemoryEngine.sweep_expired` 编排 |

LifecycleManager 不修改 `HierarchyStatus`。结构 status 的 ACTIVE 不会覆盖 ARCHIVED/FORGOTTEN 等生命周期过滤。

**状态机**：
```
active → superseded → forgotten
active → archived → forgotten
```

非法流转：forgotten → *；superseded → active；superseded → archived；archived → active。

`supersede` 是 `update` SUPERSEDE 路径的专用入口，必须同步写入旧版本的 `t_invalid`；且严格要求源记录当前处于 `ACTIVE` 状态（禁止 `SUPERSEDED → SUPERSEDED` 自环，防止覆写历史失效边界与产生版本分叉）。KV 实现支持 `compare_exchange` 时以原子 CAS 提交旧版状态，并发漂移抛 `ConflictError`。

### Governor（`governance.py`）

| 方法 | 签名 | 语义 |
|------|------|------|
| `inspect` | `(unit_ids: list[str], scope: Scope) -> list[MemoryUnit]` | 在已鉴权目标 Scope 内检视完整内容与治理字段（含已失效版本） |
| `trace` | `(unit_id: str, scope: Scope) -> list[MemoryUnit]` | 在已鉴权目标 Scope 内沿 `provenance` 血缘向上追溯；`supersedes` 仅用于版本链与 `get(as_of)` |
| `audit` | `(filters: dict[str, str], limit=100) -> list[AuditEvent]` | 治理层唯一对外审计查询入口，按 `action` / `layer` / `decision` / `target_id` / `actor_org` / `actor_space` / `actor_user` / `actor_agent` / `actor_session` / `target_org` / `target_space` / `target_user` / `target_agent` / `target_session` / `occurred_after` / `occurred_before` 过滤审计事件；底层 `AuditLogger` 负责记录事件，并通过 `query(filters, limit)` 向治理层提供后端内查询能力 |

### PermissionManager（`permission.py`，历史兼容接口）

下述 check 与旧 permission 配置仅描述兼容组件，不是当前生产 PEP 的授权入口；
生产判定使用安全域 Authorizer，不能把兼容规则当作现行 API 授权依据。

| 方法 | 签名 | 语义 |
|------|------|------|
| `grant` | `(grant: Grant) -> None` | 新增跨 scope 授权 |
| `revoke` | `(grant: Grant) -> None` | 回收授权（幂等） |
| `check` | `(actor: Scope, target: Scope, action: Action, context: PermissionContext \| None = None) -> bool` | 校验 actor 对 target 是否可执行 action；context 为资源类型、memory_type、pipeline、unit_id、tags 等可选上下文 |
| `routing_fields` | `() -> tuple[str, ...]` | 继承安全域共享的 `RoutingFieldsProvider`；返回本实现鉴权路由所依据的 metadata 字段，非路由实现返回空元组 |

**check 规则**：
1. `actor == Scope()`（platform admin）→ 全局通过
2. actor owner-cover target → 通过：先要求同 `org + space`，再按 `PermissionContext.metadata["principal_path"]`（`user_agent` / `agent_user`，默认 `user_agent`）判断 actor scope 是否为 target scope 的合法前缀；空字段不能跳过中间层
3. `actor.org != target.org` 且 actor 非 root → 拒绝；跨 org grant 不属于默认授权契约
4. 存在匹配 Grant（未过期 + action 在授权集合内 + grantee 覆盖 actor + grantor 覆盖 target）→ 通过；grantor/grantee 都持久化 `space`，显式 grant 可跨 space
5. 否则 → 拒绝

权限后端由配置选择；无具体 target scope 的管理面方法（`admin_get` / `admin_set` /
`admin_all` / 全局 `audit`）统一以根 scope `Scope()` 作为鉴权目标，普通租户
scope 不默认具备管理面访问权；`grant` / `revoke` 则以 grantor scope 为 target
做 `Action.SHARE` 校验。

`routing` 权限后端按 `PermissionContext` 分派到不同具名 permission policy。示例：

```yaml
permission:
  default:
    target: routing
    params:
      route_key: memory_type
      fallback: standard
      routes:
        coding: strict
  standard: sqlite
  strict: sqlite
```

`routing` 不改变授权语义，只选择 delegate；`grant` / `revoke` 会广播给全部
delegate，避免调用方理解授权记录应落在哪个后端。路由值只接受 `routes` 中显式
声明的业务值，未知值和直接 policy 名都落 `fallback`；`fallback` 在装配期禁止指向
`allow_all`。

当前生产 recall / list 完成权限检查前，API 构造 `PermissionContext` 时从
`extensions` 取路由值**只解释 `Authorizer.routing_fields()` 声明的键**
（extensions 优先、filter 等值兜底）；其余扩展键对权限层不透明——不进
`PermissionContext.metadata`，也不被隐式 `str()`。完成权限检查后，API 读取
`Authorizer.routing_fields()`（或按入口的 routing_fields_for_entry），把授权所依据的路由值作为等值系统谓词回注
查询，并与用户 `FilterExpr` 做外层 `AND`。这保证“选择哪条权限策略”和“实际能读取
哪类数据”使用同一个值，用户表达式中的 `OR` 不能绕过该约束。

### Scheduler（`scheduler.py`）

| 方法 / 属性 | 签名 | 语义 |
|------|------|------|
| `validate` | `(job: Job) -> None` | 提交前校验可调度性（供 Engine 在落盘等副作用前 fail fast，默认无约束） |
| `supports_recurring` | `property -> bool` | 是否支持周期任务（`interval>0` 真实定时触发）；默认 `False` fail closed。dreaming 注册要求 True，不支持时注册处 `ValidationError`——拒绝"注册了定时任务但实际只同步跑一次"的静默降级 |
| `submit` | `async (job: Job, channel: Channel) -> str` | 提交任务（`interval=0` 一次性入 per scope FIFO；`interval>0` 注册 per scope 定时），返回 job_id |
| `status` | `(job_id: str) -> JobInfo` | 查询任务状态 |
| `cancel` | `(job_id: str) -> None` | 取消尚未完成的任务（幂等） |
| `link_child` | `(child_job_id: str, parent_job_id: str) -> None` | 周期调度器关联派生任务的观测信息和协作式取消生命周期；子任务执行前完成关联，同一调度循环内 submit 返回后立即调用、不让出循环；不支持周期任务的实现可忽略 |
| `validate_shutdown` | `(*, wait: bool = True) -> None` | 关闭前检查调用上下文，不改变生命周期状态；异步实现拒绝在所属循环内同步等待自身关闭，供 Runtime 在启动后台收尾前 fail fast。默认无约束 |
| `shutdown` | `(*, wait: bool = True) -> None` | 幂等关闭：异步调度器立即拒绝新提交并停止新一轮触发，取消排队任务，通知在飞任务协作式收尾。`wait=True` 等待任务、默认线程池及私有循环线程退出；`wait=False` 安排后台收尾，之后可再次用 True 等待。任务历史保留，持久化注册表不受影响。同步实现默认无后台资源可关 |

Dreaming 注册表优先使用注入的 `lock.dreaming`。未注入时，固定持久 KV 支持
单写声明则使用独立的 `claim_single_writer("dreaming")`，由持有者释放。
不具备该能力时使用 KV 租约。锁冲突不能触发降级。`instance_lease_seconds`
对单写声明返回 `None`，对租约返回默认租期（秒）。申请单写前若发现仍有效的旧版
KV 租约，按租约竞争处理，不抢占或改写该记录。切换锁协议时须先停止原实例。

启用 Dreaming 主备时，实例共享持久化任务注册表与分布式租约。协调器完成恢复后才能受理周期注册与注销，失锁时取消本机驱动并重新参与竞选。Runtime 关闭时先等待竞选退出，再收尾调度任务，最后释放租约。

**关闭与任务终态**：排队而未执行的任务取消；在飞任务正常返回则保持 SUCCEEDED，响应
协作式取消提前结束则为 CANCELLED，真实执行错误仍为 FAILED。进入关闭状态本身不覆盖
任务的实际执行结果，已有结果 ID 保留。

**等待期限与 Job 扩展约束**：`shutdown(wait=True)` 不设整体关闭超时，须等在飞任务和
所属线程实际收尾后返回。自定义 Job 应能正常结束，或在执行步骤边界响应取消信号；
未检查取消但能正常结束的 Job 仍允许完成。模型、存储等外部同步调用应配置调用超时。
`request_cancel` 不强制中断已进入的同步调用；永久阻塞的调用可能使等待关闭持续阻塞。
需要不等待收尾时使用 `wait=False`，其返回不代表在飞调用已停止，不得提前释放依赖资源。

**定时去重键**：`Job.schedule_key`（`jobs.py`，默认任务类名）——Scheduler 判定同 scope 内"是不是同一个任务"**只依赖该通用键**，不识别具体 Job 类的业务字段；需要区分业务身份的实现覆写（EvolveJob 含 mode：同 scope 下 EXTRACT 与 FORGET 定时器互不覆盖）。

**周期触发条件**：异步定时调度器在入队前调用已到期任务的 `Job.ready_for_tick()`，默认允许。
返回 false 或检查异常时保留原到期时间，下次轮询重新检查。检查在生命周期锁外执行，返回后重新校验任务仍有效。

`JobInfo.detail` 与取消异常的 detail 由字符串键和 JSON 值组成。巩固的归档 ID、暂缓 ID、
摘要路径和变更记录使用数组。原有计数及通用演进 ID 字段继续沿用字符串格式。
周期任务的 `last_run_detail` 为以上结构序列化后的 JSON 字符串。取消回执仅将实际发布或条目提交计入部分写入。

普通记忆巩固沿用 EvolveJob 和 API 绑定的授权操作。控制层先完成所有目标的条目判定与写回，成功后才调度目录摘要和个人画像。各阶段内置模型调用最多三个并发，同一组目标与嵌套批次共享工作线程。条目阶段在锁内确认进度，释放锁后再生成文档。条目阶段失败或取消时不确认进度，文档阶段失败不回退条目进度。

**周期取消边界**：父定时器取消或永久停摆后，其既有排队实例和已关联派生任务在执行边界检查共享取消信号，转为 CANCELLED；不得继续开始新的演进桶。EvolveJob 在候选解析前、每桶派发前以及工作线程实际调用 Evolver 前检查，运行中同步调用可以结束。同步调用返回后必须先合并 `EvolveResult` 再响应取消；此时 CANCELLED 的 `JobInfo.detail` 保留变更 ID，并以 `partial_write`、`completed_groups`、`retry_requires_reconciliation` 明示部分写入与人工/上层核对要求。取消不会终止同 scope 的消费循环或影响无关任务。注销后重新注册以持久化 `generation` 隔离旧代驱动；注册状态为 `CANCEL_REQUESTED` 时不得产生新演进，恢复只收口、不重提。协调器不得在短状态锁内调用阻塞式 `Scheduler.cancel/status/submit`。该机制不是存储写入 fencing，检查与同步调用之间不提供跨实例原子性。

**双通道**：HOT（在线低时延：write 返回前完成的轻量索引）；BACKGROUND（离线异步：重的抽取/升华/重索引）。

显式 HIERARCHY 的 JobInfo.detail 使用字符串键：mode、kind、span_start/span_end、
trigger=explicit、created_parent_count、updated_child_count、replaced_parent_count、
repair_required_count、complete、built、reused、skipped、skipped_incomplete_time_count。
失败附 error，部分持久化附 JSON repair_required。JobInfo 不新增 result 字段。
complete=false 或 repair_required 非空必须 FAILED；Scheduler 保留 Job 返回的
SUCCEEDED/FAILED/CANCELLED，非终态返回视为错误。auto derive 已接入下述周期任务；ensure 尚未实现。

#### 后台任务 trace（已实现，F11）

Scheduler 实际执行入口、IngestJobController 工作入口及 dreaming 驱动执行入口复用
common.trace 的 begin/end 与模块级埋点，不复用提交请求作用域。任务类型由
Job.trace_type 显式声明、执行器传入：evolve / middle_to_long 沿用既有 JobType 值，
ingest / dreaming 是执行入口
策略键，不新增 JobType 枚举值。自定义执行器提供稳定类型键，不根据 Python 类名猜测。

启动时按 `globals.trace_jobs.types[task_type]` > `globals.trace_jobs.default` >
`trace.default` 解析具名 collector；完整保留 level / log_file 参数，显式 noop 不回退。
任务不使用提交请求的 extensions.trace。trace_id 为实际任务 scope 与执行 job_id
的固定顺序编码拼接，编码规则及 collector 参数扩展见 S07；通过 begin_trace 显式传入。

一次实际执行建立独立根 Job.run span；周期执行优先使用实例 job_id，复用 job_id 的
入口须记录 execution_id / attempt。根节点记录 task_type、job_id、parent_job_id（如有）、
状态及耗时；派生 job 另建作用域，通过 parent_job_id 关联，不共享可关闭的父容器。
每次执行独立预算；子协程与工作线程传播本次任务 context，直接线程池须显式复制。
成功 / 失败 / 取消均在 finally 配对结束作用域，不改变既有取消与失败传播语义。

memory / memory_log 的快照交给执行器内部完成处理，未消费则释放，不新增 JobInfo
字段或改变 job_status。文件 sink 资源由装配 runtime 管理，在任务停止 / 收尾之后
flush / close，不能每个任务关闭共享 handler。设计及配置示例见
[F11-new-trace.md](../features/common/F11-new-trace.md) 第 8 节。

### IngestJobController（`ingest_job.py`，废弃 SDK 迁移层）

2026-12-17 起至下一次破坏性版本发布仅保留进程内 SDK 兼容；不在媒体 add 主链路中。
直接媒体 add 的请求生命周期由 media_write 管理，无任务回执；取消等待线程收尾，
异常保留已知 unit_ids 与部分提交/需核对标记。HTTP/MCP 不创建模态任务。

长耗时摄入任务使用独立 Control 算子管理，具体线程池实现位于 `job_impl/`。`status`
是无缓存副作用的只读查询；payload 幂等映射只在 Scope 一致后维护。接口层通过
`MemoryAPI.job_status()` 对任务真实 Scope 执行 READ 鉴权与审计。

`cancel(job_id, *, scope)` 按完整 Scope 定位任务，未知或错域抛 NotFoundError；终态幂等。
Pending 取消阻止任务体执行并归还队列容量；Running 仅记录取消请求，实际收尾前仍是
running，之后为 cancelled；执行异常保持 failed。任务记录追加 cancel_requested、
partial_write、retry_requires_reconciliation。读取旧记录时，failed 或 cancelled 的任务只要
已有核对标志、partial_write 或非空 unit_ids，均要求人工核对。缺失字段按空值读取。
状态查询只投影，不改写原记录。历史记录若未留下任何写入证据，无法事后推断是否已写入。
多个实例共享支持原子条件写、TTL 和批量条件续租的任务 KV 时，同一 Scope 的同一 payload 只有取得幂等映射的实例能执行。
任意实例可读取执行状态和提交取消请求。排队任务进入执行前与取消竞争同一条状态记录；
在执行中的任务于协作检查点响应取消。已接受的取消请求与已完成的任务以条件提交顺序为准。

起租前预留名额，起租成功即纳入续租。任务记录和 payload 映射在原 Scope 发布。只有明确赢得
认领且未超出发布和执行期限的提交者才能在状态锁内完成本地入队交接。认领结果未知或迟到时
放弃执行，保留可能已发布的记录及映射，尝试清理本任务的租约。清理失败时等待存储 TTL 到期。
发布期限自起租前算起，续租不延长发布期限。同步调用未返回时仍占用同 payload 的提交锁，
关闭等待已接收的提交完成交接。

每个控制器每轮向绑定的任务库提交一个批次，覆盖发布、排队、运行与可重试终态补写。
同一时刻至多一轮在途。调度计时独立于续租 I/O、取消轮询与终态补写。按单调时钟从
起租或最近一次按时确认的续租发起时刻计算执行期限。未知结果不延长本地期限。
检查点在远端读取前后复查期限，期限内的临时读取错误留待复查。失租、权限被拒或
到达期限立即锁存停工。迟到的明确拒绝或失租仍有效，迟到的成功应答无法恢复执行权。
整轮超时暂停新认领，仍允许查询、取消和重复请求复用。按时续租成功后恢复。
无可续任务时仅允许一个新请求探测起租和实际续租。
租约失效时，状态查询把未结束任务投影为 interrupted failed；
运行中失联须核对潜在写入，排队失联可在成功回收旧记录后重提。失租触发协作停工，
在检查点停下的任务以 interrupted failed 收尾。已正常返回的任务仍可 CAS 提交 succeeded，
若取消或远端恢复先写入则依照已提交状态处理，保留已确认的产物 ID。
公开装配仅在 `deployment.multi_instance=true` 时启用共享任务协议。单实例继续使用 CRUD
和进程内协调。启用共享协议后，摄入任务的提交、查询、取消均要求任务 KV 支持原子条件写、
过期、批量条件续租与跨进程共享。缺失能力在访问记录前抛 BackendError。
直接构造控制器且省略 require_shared 时，有 CAS 仍走共享协议并要求批量续租能力，
无 CAS 则保留本地模式。一次操作固定实际任务库，运行时发现资源变更须重新装配。
内存 KV 和 SQLite 临时库不能承载该模式。部署方须将各副本指向同一数据库或数据库文件；
文件路径在各容器内相同仍可能对应不同卷。能力检查只判断配置后端是否能共享。
恢复结果只在授权的提交路径持久化。提交、取消及恢复按有界次数
重试竞争，超限抛 BackendError。临时 KV 读取错误由监控或下一检查点重查。
已结束任务的状态持久化失败时，控制器保留实际终态与已知 ID，释放句柄和执行槽位。
共享模式下每个控制器的在管上限 C = ingest_max_workers + ingest_max_pending_jobs。
K 个可重试终态即使已失租也保留名额，其他在管任务至多 C−K 个。K=C 时即使工作线程
空闲也拒绝新任务。查重优先于容量判断。临时后端失败时后台按退避策略补写终态。遇记录缺失、权限拒绝等明确错误则记录故障，停止后台补写与续租。
控制器等已提交任务结束后，在状态锁外强制补写一次。整轮共用一个单调时钟截止时间，
覆盖补写锁等待、连接池获取、KV 读写、重试及租约清理。超时抛出 BackendError，
保留未确认结果并维持可重试项的租约监控。后续可再次调用 close(wait=True) 完成补写。

取消信号只在本次摄入执行上下文中传播，不从 metadata 注入，不改变普通同步写入的
公共签名。Engine 在规约前后、分类前及写入/演进前检查；已进入的同步步骤允许收尾。
内置视频插件复用 common 的任务局部信号，在 ASR 分片、模型调用和应用层重试之间
检查；轮询/退避等待可被取消唤醒。取消异常须原样传播，不得转成 BackendError 或重试。
控制器在任务体执行前绑定信号，退出时 reset；未绑定信号的普通调用保持原行为。
已知写入 ID 必须保留，且有产物 ID 的取消或失败一律要求核对。分组抽取在实际提交边界
记录可能写入。内置构建器按完整 Scope 即时递交已确认的新建 ID，后续失败仍保留。
更新、取代、遗忘等变更只记写入风险，不列为新增。早期回执和返回对象按实际归属
记录，只有缺少归属证据的旧插件 ID 才按输入域解释。分组扩展只可用 ExtractNotCommittedError 声明本次尚未提交，其他未知提交结果要求核对。
已确认在提交前取消且无历史写入证据时仍可重试。中期写入收尾后再次检查，取消时不再提交后续演进任务。
进入写入后的失败或取消不自动回滚，不允许原 payload_id 自动重试；未写入的取消可重试。
Future 与信号在任务完成后释放，容量仅归还一次；旧任务状态更新不得覆盖重提后的
payload_id 映射。

`close` 先停止接收新任务，并等待已进入共享提交路径的请求完成入队交接或返回。
`close(*, wait=True)` 随后等待全部已提交任务及最终状态写入完成。
`wait=False` 请求线程池停机并允许已提交任务继续执行。之后再次调用
`close(wait=True)` 必须能等待剩余任务；任务结束与入口关闭是不同状态。不得在
任务写入最终状态需要的锁内等待工作线程。装配根的依赖释放顺序见 S02/S10。

### PolicyManager（`policy.py`）

| 方法 | 签名 | 语义 |
|------|------|------|
| `get` | `(key: str) -> str` | 读取一项运行时策略 |
| `set` | `(key: str, value: str) -> None` | 调整策略（未知键/不可变配置抛 `PolicyError`） |
| `all` | `() -> dict[str, str]` | 列出全部运行时策略及当前值 |

> **与 ConfigSource 的边界（S08）**：PolicyManager 只管理少量**已知策略键**（如 lifecycle 清扫目标、`scope.require_space`、既有 `rerank.enabled` 占位键）。能力开关/prompt 全文/模型凭证/Store 端点与 `*.active` 等六类动态配置走 `ConfigSource.fetch`，不通过 `admin_set` 扩展为任意配置树。

### SpaceManager（`space.py`）

space 是 `org` 下的逻辑隔离单元。API 层负责鉴权与审计，`SpaceManager` 负责
space 元数据、space policy、成员、用量与 offboarding 状态管理。

| 方法 | 签名 | 语义 |
|------|------|------|
| `create` | `(spec: SpaceSpec) -> SpaceInfo` | 创建 space，写入 display name、主体路径、policy、metadata 与状态 |
| `get` | `(org: str, space: str) -> SpaceInfo` | 读取单个 space |
| `list` | `(org: str, *, status=None, limit=100, cursor=None) -> list[SpaceInfo]` | 列出 org 下 spaces；`cursor` 是由实现解释的分页游标，调用方不得解析其内部格式 |
| `update` | `(org: str, space: str, patch: SpacePatch) -> SpaceInfo` | 修改 display name、status、principal_path、policy 或 metadata |
| `archive` | `(org: str, space: str) -> SpaceInfo` | 归档 space；API 层会拒绝已归档 space 的 add/update/evolve |
| `delete` | `(org: str, space: str) -> SpaceDeleteResult` | 删除该 `org + space` 下 KV 真源、messages、space metadata；API 层在调用前先经 Engine purge memory 并清理索引 |
| `export` | `(org: str, space: str, *, include_audit=True) -> str` | 创建导出记录并返回 export id |
| `usage` | `(org: str, space: str) -> SpaceUsage` | 统计 memory/message 数量与 KV bytes；index/audit 计数由后续专用后端补齐 |
| `get_policy` | `(org: str, space: str) -> SpacePolicy` | 读取 space policy |
| `set_policy` | `(org: str, space: str, policy: SpacePolicy) -> SpacePolicy` | 替换 space policy，并同步 `principal_path` |
| `list_members` | `(org: str, space: str) -> list[SpaceMember]` | 列出成员与角色 |
| `add_member` | `(org: str, space: str, member: SpaceMember) -> None` | 添加或更新成员角色；成员 scope 的 org/space 归一为目标 space |
| `remove_member` | `(org: str, space: str, member: Scope) -> None` | 移除成员 |

层级运行时策略（均按 bool 字符串读取，默认 `false`）：

| 键 | 语义 |
|---|---|
| `hierarchy.enabled` | 树总开关：Snapshot 接入、显式建树、树查询及后台增量 |
| `hierarchy.auto_derive` | 周期任务注册与每轮执行的独立开关；还须总开关开启及 Runtime 注册 |

自定义 policies 保留完整替换语义，缺键按关闭；修改开关不回写已有 unit 或隐式重建。
查询 kind/role/expand_depth/rollup 的默认值由公开 search 签名声明，见 S02；
MaxP、展开上限及预算由 S04 定义，不从尚未实现的策略键推导。
`hierarchy.ensure_on_recall`、`hierarchy.score_propagation`、`hierarchy.expand_default_depth`
和 `hierarchy.expand_top_m` 仍为目标设计，不是当前可使用的运行时配置。

#### 群体记忆带来的控制层变更（F07）

| 项 | 内容 | 状态 |
|---|---|---|
| 新增算子 `MembershipResolver`（`membership.py`） | 一次读取空间授权事实（元数据 + 已滤除过期记录的成员表）并缓存，向鉴权点提供同一份快照；另提供主体到空间的反查与缓存失效 | 已落地，消费方是空间感知判定实现 |
| 新增子包 `collective/` | 三个非算子模块，均不含判据、不读 `identity`。`routing.py`：结论直写路径的归属判定调用点，判定算子在构建层、判定输入由 API 层的鉴权点构造，二者之间的调用按 S02 的分层边界落在本层；不接判权回调——`RouteContext.candidates` 是 API 层判权后给出的成品集合。`write_targets.py`：写入候选空间集合的计算，接判权回调（`identity` 由 API 层闭包捕获，不出现在本层签名内），不抛权限异常，见不变量 22。`cross_space_recall.py`：跨空间召回的取数上界摊配、扇出与合并，接 `recall` 回调与已判权的空间目标（含逐空间谓词），只 import `retrieval/cross_space.py` 的三个纯函数、不持有引擎；空间级扇出失败单独返回，不并进 `merged.errors`。带实现的模块收在子包而非顶层，以保持「顶层只定义抽象接口」 | 已落地 |
| `SpaceManager` 新增 `spaces_for` | 主体到空间的反查，取代 `list` 的全 keyspace 遍历。与 `list` 是同一批成员关系的两个查询方向：`list` 按 org 枚举空间，`spaces_for` 按主体反查。KV 没有二级索引，实现须另建一份按主体组织的派生索引并在成员与归属的增删处同步维护，超集语义（允许多给、不允许遗漏）。与 `list` 同为裸算子，不含鉴权 | 已落地 |
| `SpaceManager` 改造 | 创建时按 `SpaceSpec.owner` 登记归属主体；成员表由逐成员键改单键（破坏性，须回填）；`update` 增状态机校验；拒绝主体两维同时非空的成员记录；四处索引维护 | 已落地 |
| `types.py` 加字段 | `SpaceMember` 增两轴角色（枚举类型自安全层导入）、`SpaceInfo` 增归属登记、`SpaceSpec` 增创建者身份，另新增空间授权事实快照类型 | 已落地 |
| `Scheduler` 两个实现 | `JobInfo.mode` 优先取 `Job.mode` 声明的演进模式，无声明才回落任务类名；一次性任务、定时注册、到点生成的实例三条路径同口径 | 已落地，取值域变更见 S02 契约变更表 |
| `PermissionManager` | 已退出生产请求授权路径，只保留历史兼容。授权判定由安全层 `Authorizer` 提供，本层不再承载判定 | 已落地 |

**两轴角色枚举、动作矩阵与身份推导比较函数不落本层**，统一落 `common/security/`。
本层 `types.py` 兼容再导出同一 `Action` 与 `Grant`，没有独立五值枚举或第二套授权
值对象；本层消费安全域类型，不使安全层反向依赖控制层。

#### 应用端口（B-03）

| 项 | 内容 | 状态 |
|---|---|---|
| 新增子包 `application/` | 四个非算子应用端口，由已注入的 Engine/Governor/SpaceManager 组成，不执行 PEP、不接收 `identity`。`MemoryCommandService`：write/batch_write/update/delete/evolve；`MemoryQueryService`：recall/list_with_permission_contexts/get 与鉴权元数据读取；`SpaceLifecycleService`：purge + SpaceManager.delete + `deleted_counts` 汇总；`GovernanceService`：inspect/trace/audit。SDK/HTTP/MCP 经 `LocalMemoryAPI` 共用同一组端口。带实现的模块收在子包而非顶层 | 已落地 |

## 数据结构

### 控制层数据类型（`types.py`）

| 类型 | 性质 | 关键字段 |
|------|------|----------|
| `Action` | 安全域兼容再导出 | 与 `common.security.types.Action` 为同一对象；旧 PermissionManager 运行路径仅处理 READ / WRITE / UPDATE / DELETE / SHARE |
| `PermissionContext` | dataclass | resource_type / memory_type / pipeline / unit_id / scope / tags / metadata |
| `Grant` | 安全域兼容再导出 | 与 `common.security.types.Grant` 为同一对象，不另建四字段选择子 |
| `Channel` | 枚举 | HOT / BACKGROUND |
| `WriteTargets` | frozen dataclass | candidates(tuple[Scope]) / fallback(Scope \| None，为 None 即兜底落点不在候选集内，由 PEP 拒绝) |
| `JobStatus` | 枚举 | PENDING / RUNNING / SUCCEEDED / FAILED / CANCELLED |
| `JobInfo` | dataclass | id / channel / mode / scope / status / detail；目标增加 result |
| `MemoryListResult` | dataclass | items: list[MemoryUnit] / count: int（分页前匹配总数） |
| `UpdateMode` | 枚举 | SUPERSEDE（默认，新 id）/ OVERWRITE（同 id） |
| `MemoryPatch` | dataclass | content（修正后的文本投影，应用时更新对应 Segment 内容） / tier / tags / metadata / t_valid / t_invalid / mode(UpdateMode)；目标增加 hierarchy |
| `DeleteMode` | 枚举 | FORGET / ARCHIVE / DOWNWEIGHT / PURGE |
| `DeleteSelector` | dataclass | unit_ids / scope / tags / before / mode(DeleteMode) |
| `PrincipalPath` | 枚举 | USER_AGENT / AGENT_USER |
| `SpaceStatus` | 枚举 | ACTIVE / FROZEN / ARCHIVED / DELETING / DELETED |
| `SpacePolicy` | dataclass | require_space / principal_path / storage_isolation_strategy / retention / quotas / index_profiles / pipeline_profiles（兼容配置字段） |
| `SpaceSpec` | dataclass | org / space / display_name / principal_path / policy / metadata |
| `SpaceInfo` | dataclass | org / space / display_name / status / principal_path / policy / metadata / created_at / archived_at |
| `SpacePatch` | dataclass | display_name / status / principal_path / policy / metadata |
| `SpaceMember` | dataclass | scope / role / content_role / governance_role / created_at / expires_at（两轴角色为判定依据，`role` 保留但判定不再读取） |
| `SpaceUsage` | dataclass | org / space / memory_count / message_count / index_count / storage_bytes / audit_count |
| `SpaceDeleteResult` | dataclass | org / space / deleted_counts / status / audit_event_id |

`DeleteSelector` 条件取 AND 且至少一项非空。`MemoryPatch` 仅非 `None` 字段生效；目标 `HierarchyPatch.edge_changes` 的空列表表示无边变更。

### 三种状态/引用边界（目标）

| 结构 | 允许值或作用 |
|---|---|
| `HierarchyStatus` | 结构节点修正状态；精确枚举见 S07 |
| `LifecycleState` | unit 生命周期；精确枚举见 S07 |
| `provenance` | 演进来源 |
| `supersedes` | 版本替换 |
| `HierarchyRef.parent_id/child_ids` | 直接父子包含 |

### 生命周期状态映射（delete 路径）

| DeleteMode | 目标 LifecycleState |
|------------|---------------------|
| FORGET | FORGOTTEN |
| ARCHIVE | ARCHIVED |
| DOWNWEIGHT | ACTIVE（仅降权，不变状态） |
| PURGE | 无状态——物理删除 |

### 实现注册机制

每个算子对应一个 `*_impl/` 子目录：

```
jiuwen_memory/control/<算子>_impl/
    __init__.py             # import 实现模块，触发自注册
    <impl_class_snake>.py   # 具体实现 + 尾部 @Producer.register("name")
```

自注册模式：Producer 定义在对应顶层接口文件中；实现文件尾部 `@XxxProducer.register("name")` 绑定构建函数，`__init__.py` 导入实现文件触发注册，`control.bootstrap.register_controllers()` 统一 import 各 `*_impl` 包。装配层通过 Producer 按配置选取实现。

## 错误语义（层级目标扩展）

| 异常 | 场景 |
|---|---|
| `ValidationError` | 空 selector、非法 options/patch/span/顺序、跨 kind 组合 |
| `ConflictError` | expected_parent_id 不匹配、并发版本变化或单父冲突 |
| `NotFoundError` | 已鉴权 scope 内的目标或边端点不存在 |
| `PolicyError` | 层级功能关闭、策略非法、ensure 前提不满足 |
| `BackendError` | 层级事务、调度或阻塞 ensure 失败 |

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S02-memory_api | 数据面委托 MemoryEngine；治理/授权/调度/策略/space 管理面直达控制算子 |
| S04-retrieval | Retriever 检索链路 |
| S05-construction | Engine/Scheduler 驱动构建层 IndexBuilder/Evolver；演进逻辑由构建层执行 |
| S06-storage | 控制层经 IndexBuilder 写正排与派生索引；`InMemoryEngine` 继续使用 KVStore 读取，`CloudEngine` 的 MemoryUnit 读取经注入的 DomainStore（点读 `get` / 列表 `list` / 枚举 `scopes()`）。原始消息、构建层专用数据及其他 KV 专用消费者仍按各自职责使用 KVStore。LifecycleManager/Governor 的目标操作按显式 Scope 点查或枚举，只有 sweep/offboarding 这类全局管理任务跨 Scope 枚举 |
| S07-common | 控制层消费 `MemoryUnit`、`AuditEvent`、错误类型等公共结构 |
| F07-collective-memory | 两轴角色、归属登记、空间授权事实快照落本层类型；`MembershipResolver` 是本层新增算子，`SpaceManager` 增 `spaces_for` 反查；授权判定迁出本层 |
| architecture.md §3.1 | MemoryUnit 数据模型（lifecycle / temporal / supersedes / provenance）由 `common/type_def` 定义，控制层消费 |
| architecture.md §8 | 演进调度（EvolveMode / Channel）映射到 Scheduler 双通道 + Evolver 四阶段 |
| architecture.md §9 | `jiuwen_memory/api/MemoryAPI` 是控制层的薄封装 + PEP；数据面委托 Engine，管理面直达各算子 |
| architecture.md §12 | 横切可观测/治理——Governor.audit 消费 `common/audit/AuditLogger` 记录的审计事件 |
| architecture.md §13.4 | PolicyManager 是少量已知策略键的 admin 落点；六类动态配置见 S08 ConfigSource |
| S08-config | ConfigSource 与 PolicyManager 分工 |

## Snapshot 自动接入（当前交付）

`hierarchy.enabled` 在默认策略表中为字符串 `false`。未配置 policies 时使用默认表；
显式配置时完整替换默认表，空字典表示空表。缺少树开关时 Engine 按关闭处理；
自定义表若需通过 admin 动态开启，必须预先声明该键。Engine 与 API 管理入口共享 `policy.default` 的同一实例，
每次 write 读取当前开关，不在测试框架中判断是否开启。既有策略和权限入口保持不变。

开启时，未声明层级提示，或只声明 TIME/snapshot 双身份时，使用本次 `occurred_at`
同时构造 span_start/span_end。完整显式提示优先；缺时间、单边区间保持原输入且允许写入；格式错误、逆序、非法身份/边仍拒绝，
不从写入时钟或用户 metadata 猜时间。批量写入逐项使用其有效 occurred_at。
补齐只改变结构提示，不将消息时间写成 t_event；t_message 继续保持消息时间。
CloudEngine 回注 metadata 时跳过已被 Ingestor 消费的叶提示。

当前普通 write 只产出叶及原有抽取结果，不触发父节点生成或后台建树。
hierarchy.enabled 同时控制树查询，hierarchy.auto_derive 控制已注册的周期建树；ensure 尚未交付。
手工构造 Engine 时 policy 是新增的可选末尾参数，缺省保持旧行为；Evolver 的
`evolve(units, mode)` 签名不变。


## 显式建树任务（当前交付）

API 完成鉴权后，经 Command→Engine→HierarchyJob→Evolver→Composer。
Engine 注入当前 Evolver 和读源：本地 KVStore，云端 DomainStore。候选范围按
org/space 精确匹配，home 中非空 user/agent/session 限定；父驻留精确 home。
逐页读取校验 count、重复键与身份，超过 max_leaves 报错，不截断候选后假报完整。
相交旧父需补齐所有后代并复核反向边；缺子、双向边不一致或越界引用明确失败。

未挂树缺时叶允许写入，仅在候选阶段跳过并计数；已有树不享受该豁免。
reuse_existing=True 仅复用完整请求层级或对纯新叶首次构建，混合输入拒绝隐式重建；
False（默认）允许完整旧树与新叶一起重建，无新叶也可重建。请求区间只选相交旧根，
会补齐其区间外后代，成功后旧父归档、叶父边切换；整个操作使用请求副本。

可选 hierarchy 锁覆盖读取、验证和同步构建。协作取消在步骤边界检查；在飞同步
构建先收尾，记录已完成写入，再报告取消；不提前释放锁或声称回滚。普通 dreaming
的持续授权、注册/注销、调度器关闭规则保持；自动建树使用下述独立任务。


### 增量候选收集

按固定 home 的完整 Scope 范围扫描，目标父层所有有效节点的最大 span_end 作为水位。
只选 ACTIVE TIME 且未挂父的输入。起点不晚于水位记为迟到；仅 Snapshot 应用
回看窗口（起点严格早于窗口时跳过），TimeSpan/Scene 可跨窗口等待上挂。
无完整业务时间的未挂树叶计数后跳过，已有树缺子或引用损坏仍报错。
未来输入保留 pending_before；迟到、过窗和缺时节点不占正常候选限额或待定边界。

选中根的完整后代不受回看窗口限制；按当前真源端口读取，兼容 KVStore 与 DomainStore。
完整分页、身份、双向引用、读取中变化和数量限制仍验证。诊断按互斥原因计数，
每轮样例最多 20 条；needs_rebuild_count 是迟到与过窗计数之和，不表示整轮失败。
不持久化跳过标记、不自动重建旧树。周期驱动复用本候选规则。


### 自动增量周期任务

Runtime 通过装配期绑定的 API 内部回调完成 PEP 后，经 Command→Engine 注册
HIERARCHY_DERIVE Job；MemoryAPI 及具体 API 对象均不提供公开注册方法。
这里 home 指树驻留范围 tree_home_scope，是完整 Scope，不是目录或单棵树 ID。
Engine 注入 API 提供的 `BackgroundJobAdmission = Callable[[Scope], None]` 准入回调，
以及同一 Evolver、PolicyManager 与读源（本地 KVStore / 云端 DomainStore）；
Job 通过 Evolver 的 TIME profile 快照获知层级和分组配置，不重新装配内容算子。
默认 `hierarchy.auto_derive=false`；自定义 policies 仍完整替换默认表，缺键视为关闭。

每轮流程：

1. 检查协作取消、固定 home、实时双开关及该 home 的故障保护状态；
   启用执行时调用显式注入的 API 准入回调复验授权及空间可写状态，缺少回调拒绝注册。
2. 取得可选 `hierarchy:time` 锁，与显式建树共用；锁覆盖本轮读取、验证和写入。
3. 按 profile 顺序处理 Snapshot→TimeSpan、TimeSpan→Scene、Scene→Event。
   每层读取前及派发 Evolver 前再次调用准入回调；读取目标父水位、选择候选与完整后代，
   交给同一 Evolver/Composer 单层增量构建。
4. 当前层立即持久化；下一层重新扫描，允许同轮使用新父。未来输入与未封口组最早起点
   向上传递，阻止上层水位越过未完成的下层。分组和严格静默边界见 S05。
5. 汇总结果与跳过样例，释放锁，交由 Scheduler 记录本轮终态及父定时任务的最近结果。

正常无候选返回成功；全为缺时叶时另记 `skipped=true, reason=no_eligible_candidates`。
迟到、过窗只增加跳过计数和 needs_rebuild_count，不使任务失败或阻塞正常候选。
候选超限、读取漂移、缺失子节点、双向引用损坏仍失败；一层失败即不进入更高层。

`JobInfo.detail` 的计数为字符串：created_parent_count、updated_child_count、
deferred_child_count、skipped_incomplete_time_count、skipped_late_count、
skipped_outside_window_count、needs_rebuild_count、repair_required_count。
skipped_samples 与 repair_required 为 JSON 字符串；pending_before 是 ISO 时间或空字符串。
complete 表示本轮已选候选的执行完整性，不承诺所有历史输入都已建树。

确认本层尚未持久化的准备失败以内部 HierarchyPreparationError 传递：本轮 FAILED，
detail 标记 retryable="true"，不保留故障保护，下一周期重新读取候选尝试。
已完成的下层不会回滚或重建；未修正的输入错误仍会失败，不作为普通跳过。
只有明确的无写入信号才允许解除本次保护，不能依据异常类型或空 created IDs 猜测。

进入写入后若结果不完整、有 repair_required、丢锁或无法确认执行结果，设置该 home 的
内存故障保护状态。后续轮次返回失败和原诊断，不再读写推进；定时器本身仍在运行。
取消/重新注册同 home 不清除此状态。须人工核对/修复，重新装配 Runtime 后再注册；
这不是持久化检查点、自动修复或事务回滚。

协作取消在读取及每层构建边界检查；同步构建线程一旦开始先等待结束，合并已返回
计数再报告取消，不继续上层，也不提前释放锁。若本层结果已确认完整，普通协作取消
不会额外触发故障保护；强制取消而无法核对结果时保守阻止后续推进。

当前注册不持久化、不自动发现 home，不复用 dreaming 的持续授权/恢复注册表。

宿主选择注册范围，注册许可不覆盖未来轮次。任务读取和持久化边界通过 API 准入回调
复验原注册身份、授权及空间状态；归档、冻结、权限撤销或认证过期后，后续轮次
返回 FAILED/complete=false，不得继续写入或误报成功。确认尚未写入的拒绝不闩住故障状态，
已有部分写入则保留实际计数和 repair_required，阻止自动推进。动态关闭策略只让后续
轮次跳过；需要停止任务时使用 job_cancel 或 Runtime.close。
这些复验不是事务或写入 fencing：单个底层调用已开始后不能强制回滚，也不保证跨进程
状态切换与写入原子化；后续写入批次仍必须复验，身份不向执行层下传。



## 时间比较语义

`get(as_of)` 与 `DeleteSelector.before` 接受带时区和不带时区的时间。
比较时不带时区按 UTC 解释，带时区保留实际时刻，保留微秒精度，不改写入参或存储值。

- 删除筛选严格要求 `t_message < before`；缺少 `t_message` 不命中。
- 历史有效期为 `[t_valid, t_invalid)`，缺少端点表示该侧无界。
  保留引擎对非正有效期窗口（两端存在且 `t_invalid <= t_valid`）的既有特例：
  仅 `as_of < t_invalid` 时有效。
- 多个历史版本同时有效时，按归一后的 `t_valid` 选择最新版本；缺值作为最早时间。
- 到期清扫同样按该规则比较 `t_invalid` 与当前时刻；仅 `t_invalid < now` 的 ACTIVE
  单元视为到期，等于当前时刻时不提前清扫。

## 按查询选择检索 pipeline

配置 `engine.<name>.params.retrieval_pipelines` 为「公开名 → retriever 具名实例名」映射，
所有引用装配期经 Producer 构建；名称和引用必须是非空字符串。未知引用、缺失 parser 依赖
声明或共享关系不符均装配失败，查询时不创建插件。声明契约见 S04；装配与资源所有权遵守 S09。
未配置时公开 default，指向已注入的默认 retriever（不重复构建）；显式空映射不公开任何名称，
但未指定名称的 profile/default 路由仍有效。白名单不继承或自动暴露其他 retriever 实例。

`MemoryEngine.retrieval_pipeline_names() -> tuple[str, ...]` 同步返回稳定的公开名集合；
旧引擎插件默认返回空元组，不声称支持选择。公共同步方法
`validate_retrieval_pipeline(name: str | None) -> None` 不触发检索，None 表示未选择；
非字符串、空白字符串和未知名称抛 ValidationError，未知名称附可选名单。
API 经 MemoryQueryService 的校验端口在单/跨空间分流前调用；Engine.recall 再兜底校验。

优先级为显式 query.pipeline > profile binding.retriever > 默认 retriever。
显式选择时不执行 profile 查询路由，不改变写入、演进和默认绑定。无名称请求继续既有路由；
内部直接持有 Retriever 的组件不参与选择。Cloud 的既有查询默认值规范化保持。

选择只改变本次请求所调用的完整实例，不修改共享 retriever 字段。轨迹与选择日志由选择器
记录，name/source 语义见 S04；返回对象的 Prepared/SchemaTemporal 子类型和内部来源必须保留。
跨空间各子请求保留 pipeline 值；空间级部分失败仍按既有协议处理，不能把未知名称参数错误
交到扇出后吞并。健康检查聚合默认与白名单 retriever，按身份去重，依赖失败不隐藏。
## 职责关系接续应用端口

`Continuity` 编排任务控制记录、事件幂等、关系真源登记、视图和修复；按配置 `mode` 分两档（continuity 不装配图与视图，role 装配）；关系真源存 Registry KV 的关系头与不可变修订记录，不再是 MemoryUnit；Producer 命名空间为 continuity。端口接受已授权 Scope、管理主体摘要及读写回调，不接收 identity/security 或执行认证。API 通过 task_owner/binding_connector/relation_head/event_key 取得最小鉴权事实，不访问控制存储。任务变更经 `task(..., connector_policy=...)` 在 Registry 单写锁内按同一任务记录完成 owner、绑定归属、回执归属与绑定状态判定；connector 配置校验由 API 以策略回调注入（owner bind 保留细分 ValidationError，参与者统一 PermissionDeniedError），参与者回执在同一原子提交内记录服务端提交主体与确认的 connector 标识。装配期校验 `task` 签名接受 `connector_policy`，未迁移的实现装配失败。Registry 状态和请求回执单记录原子提交，要求具名持久 KV 的单写声明与排他写者能力，不依赖 KV CAS；`batch_add` 的接续项按任务分组、经 `record_batch` 先登记 unknown 回执、一次写全部正文、每任务一次背景追加与一次修订（契约默认实现逐条回退到 `record`）；不承诺跨正文、索引、控制记录的事务。图投影交构建层 IndexBuilder，视图交检索层 RoleView，详见 [S11](S11-cross-agent-continuity.md)。

### 接续证据保留与资源所有权

`MemoryEngine.configure_retention(guard)` 向本引擎的生命周期与 Evolver 注入证据保留判定；默认实现拒绝不支持的装配，不静默忽略。`LifecycleManager.configure_retention(guard)` / `retains(unit)` 为自动清扫提供公开过滤能力，未配置时保持既有行为。活动任务背景或未撤回关系引用的证据不能被自动清扫；缺依赖清单时保守保留，修复真源投影时补建清单。

接续服务仅释放自己申请的单写 claim，装配根按资源创建记录关闭自有 Store；借用的 Store 不关闭。单个组件释放失败仍需尝试其余自有资源清理。

Engine.write 的可选 event_time 为含时区事件时间，随 RawPayload 显式传递；batch_write 逐项转发 `BatchWriteItem.event_time`，语义与 write 相同；非空时 Engine 必须在原文落盘/建索引前保障全部摄入输出的 temporal.t_event 等于该值，不依赖 Ingestor 的特定实现。普通调用省略该值保持原有行为。

### 单 Agent SDK 任务发现与层级

TaskRegistry 的 find 先查开放任务的上下文有效绑定，再用可选描述检索当前项目开放任务；
标题/说明优先使用共享 Embedder 缓存，缺少 Embedder 时用共享 Tokenizer 计算 BM25。
两者均为可重建投影，不创建 MemoryUnit 或宿主业务映射；Embedder 故障不触发回退。
父任务只在 create 登记，root_task_id 由 Registry 继承；字段和错误契约见 S11。

## 隐私保护与生命周期

可选隐私能力不改变 MemoryEngine/Evolver 的抽象签名。可信摄入、分类、抽取、分层和去重
保留本次输入原文；MemoryUnit 在生成持久化索引前统一脱敏，直接 KV 真源和原始消息
写入也不能绕过。原文缓存写保护副本，不修改本次抽取输入；历史缓存读取不解密。
路由须先经过原授权候选集合校验，
再迁移同组织的密文引用；不通过解密原文完成转移。
单条和批量标签随原文进入可信处理，在索引/存储边界生成可还原片段并参与分级。
授权和输入回显的 preview 不覆盖业务输入。临时原文向量不作为持久化索引。
明确硬删/回滚删除撤销对应关联，原始消息淘汰不误删仍被正式记忆引用的片段。
软删与定期硬删策略分开：分级 retention TTL 暂只存配置，不执行自动硬删。
用户访问控制要求 ACTIVE 快照；普通历史查询语义不因此改变。安全域增量 capability
HumanViewRenderer 的 render_human_view(privacy, operation, current) 接收完成证明及
PEP 后由 MemoryAPI.finish_human_view 传入的服务端操作句柄与当前脱敏记忆，
异步委托 PrivacyProtection 还原暂存的首次快照，返回独立 HumanViewContent，经
MemoryAPI 返回用户终端；不把原文附加到 MemoryUnit、普通 get/recall 或处理流水线。
该路径不等待浏览器认证，也不执行授权裁决；不支持此能力的 Engine 在启用用户访问控制时
拒绝装配，不修改 MemoryEngine ABC。详见 S10、S05、S06。

## 群体文档写入与召回

已鉴权的 Team 来源以瞬态单元通过 `Extractor` 进入 Team 抽取，产出受约束的候选落点。候选逐条确认落点后进入既有写入编排和文档落库流程。普通文档使用各自已配置的抽取策略。

空间和群体分支各自计算可读 scope 及过滤条件，再调用公共扇出召回和合并。公共执行器接收已授权候选，原有检索和审计边界继续生效。

## 批量写入编排（F10）

写编排端口位于 `MemoryCommandService` 与 `MemoryEngine` 之间，只做调度：不鉴权、不审计、
不调用模型。配置项 `write.orchestrator` 选择实现（`grouped` 缺省 / `sequential`），
注册式工厂名为 `write`。

### 引擎原语

| 契约 | 抽象性 | 语义 |
| --- | --- | --- |
| `MemoryEngine.supports_grouped_write(items) -> bool` | 非抽象，默认 `False` | 声明本批能否走分组编排；只表示「能否分组」，不要求组件具备批量能力。未声明时编排器走逐条路径 |
| `MemoryEngine.grouped_write_blocker(items) -> str \| None` | 非抽象，默认按 `supports_grouped_write` 推导（不支持即 `"engine_degraded"`） | 说明本批不能走分组编排的原因；可走时为 `None`。内置引擎只在本批组件解析不出时返回 `"engine_degraded"` |
| `MemoryEngine.write_group(items, *, merge_extract) -> list[BatchWriteOutcome]` | 非抽象，默认逐条 `write` | 返回与 `items` 逐条对齐的结果；内置引擎覆盖为「prepare 全部 → 分组执行」 |

内置三引擎一律声明支持分组；只有本批组件解析不出（带 pipeline 且取不到 profile）时
`supports_grouped_write` 才返回假，编排器据此退化为逐条并记 `engine_degraded`。

组件级能力缺失不阻塞分组，只在段内降级并各记一次信号（段内条目数大于 1 时）：
`IndexBuilder` 未声明 `grouped_build` 时直写段逐条 build（`build_unsupported`）；
`Evolver` 未声明 `grouped_extract` 时 infer 段逐条抽取（`extract_unsupported`）。
单条写入与 `continue_on_error=false` 本就逐条执行，不算降级。

### 真值表

| # | 引擎支持 | 编排器 | `continue_on_error` | `merge_extract` 生效 | 分组并发 | 执行粒度 | 抽取粒度 | 加锁 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 是 | grouped | true | 是 | 是 | 分段批量 | 合并 | 是 |
| 2 | 是 | grouped | true | 否 | 是 | 分段批量 | 逐条 | 是 |
| 3 | 否 / 任意 | grouped | false | 忽略 | 否 | 逐条（按输入顺序） | 逐条 | 是 |
| 4 | 任意 | sequential | 任意（忽略） | 忽略 | 否 | 逐条（按输入顺序） | 逐条 | 是 |

四行都加锁：不存在「关掉并发就不加锁」的旁路。`merge_extract` 是调用级
`system_metadata` 键，写入边界剥离、不落盘；与部署级 `deployment.merge_extract`
（缺省 `true`）取逻辑与。

### 锁与失败语义

- 锁 key 为 `(org, space, user)`，与去重粒度一致；agent / session 不参与。
- 段 = 输入中相邻、锁 key 相同的 infer 条目；任何时刻只持有一把锁，混合用户的批次
  不会死锁。`sequential` 与 `continue_on_error=false` 的段覆盖整段连续 infer 条目，
  `grouped` 的段是一批（受 `max_items` / `max_tokens` 约束）。
- 普通 `document_fact` infer 段允许并发生成候选。摄入、原文维护和上下文读取受用户锁保护；
  候选返回后须重新取得同一把锁，按当前状态去重并提交。不同请求可按抽取完成顺序提交。
  逐条回退沿用相同锁边界。提交前取锁超时按受影响的条目返回，不重放模型调用。
  空候选直接成功返回。等待提交锁时可取消；已经开始提交时须等落盘与 ID 记账完成再释放锁。
- `LockTimeoutError` 按条归集为该批条目的失败（`error_type="LockTimeoutError"`），
  不跳过锁；锁后端不可用按后端错误失败，不降级为无锁。
- 合批段仅含一条输入，且 `ExtractNotCommittedError` 的直接原因为 `LLMTimeoutError` 时，
  该条目以原始超时异常结束，跳过逐条回退。
- 锁释放时机：获取失败、fail-fast、取消均在 `finally` 释放；取消时先等已提交的写入
  线程跑完再抛 `CancelledError`，避免「锁已释放但写入仍在进行」。
- **顺序路径（第 3、4 行）一律逐项提交**：`continue_on_error=false` 时每提交一项前检查
  上一项结果，失败后其余条目为 `Skipped`；取锁失败（含超时）按条归集，不冒出批量 API。
- **LLM 工作线程不得取写锁**：`executor.current_lane()` 为 `llm` 时拒绝需要锁的写入，
  且不进入临界区——该线程可能正被某个持锁写入等待，取了会互相堵死。
- **多实例校验针对实际使用的锁**：校验在编排器装配处进行（`write.default.params.lock`
  解析出的实例），不在装配根另建实例上判断；两者可以因具名/内联配置而不同。
- `IndexBuilder.build_grouped` 的 `UNKNOWN`/缺失回执映射为领域异常 `WriteIncompleteError`
  （`status="unknown"`、`retry_action="recover_then_retry"`）：批量结果的 `error_type` 与
  单条入口重新抛出的异常类型一致，`units` 只含已确认提交的条目。
- 批量回执按「位置 + `(scope, unit_id)`」对齐（`align_unit_receipts`），不得按裸
  `unit_id` 折叠；跨 scope 同名 id 是合法记录，漏回/多回/矛盾回执一律 `UNKNOWN`。
  schema/privacy 包装器与引擎的 outcome 分配、摄入记账都使用对齐后的位置。
- `build_grouped` 抛错（取消除外）时整段按 `UNKNOWN` 返回，不自动重放；派生索引维护失败
  保持 `COMMITTED` 并附错误（原异常挂 `__cause__`），隐私修订刷新失败同样保留
  `COMMITTED` + 复合错误，后续条目继续。
- 失败隔离按条目而非按段：prepare、逐项 `build`、middle 子路径都各自捕获单条异常，
  同段其他条目的回执与副作用不受影响。
- 降级计数是**装配实例状态**（`WriteSignals`），不是进程单例：一个 Runtime 内引擎与
  编排器共写同一份，经编排器 `degrade_counters()` 可查；两个 Runtime 互不可见。
- 锁健康只看锁路径：`health()` 在最近一次**取锁或释放锁**失败且尚未成功取锁时报告
  `BackendError`；成功取锁即清除故障（后端恢复后健康状态随之恢复）。引擎或存储抛出的
  `BackendError` 不写入锁健康状态。
- **释放锁失败不改写回执**：写入已提交后释放失败只记账并记 ERROR 日志，锁靠租约到期
  回收；把已提交条目标成失败会让调用方重试并写出重复记忆。
- **取消等待在飞分组**：分组并发用 `gather(..., return_exceptions=True)`，一组取消时
  其余组先完成再抛第一个 `IngestCancelled`，避免「已报告 cancelled 之后仍有写入落库」。
- 逐条失败必须留下日志现场：回执对调用方屏蔽非领域异常原文，因此 `_set_failure` 对
  非领域异常写 ERROR + traceback；单条入口以 `raise ... from original` 保留异常链。
- 失败日志只记条目下标与异常类型，**不得记录记忆正文或任何未脱敏内容**（隐私能力
  保护的数据不能进运行日志）；确需定位时用 `redact_for_log` / `scope_for_log` 标记。
- 回执错误口径统一：领域异常保留类型与消息；非领域异常一律 `InternalError` +
  「unexpected write failure」，不把内部异常原文带回调用方。

批量更新候选解析须验证 DomainStore 返回条目的完整 Scope 与目标 Scope 相等；错域候选在写入前抛 ValidationError，不进入授权后变更。

## 原生视频图文归档

视频资源使用固定单选分类，按 S02 的 category 契约保存和过滤。初始分类读取有效关联记忆的模型推断；人工覆盖持久化在资源登记中，先校验完整 Scope、当前写权限及解析完成状态。分类与文件名/标签筛选均在资源计数和分页前执行，不重新调模型或修改记忆本体。分类写入只原子更新资源的分类字段，其他资源快照保存必须保留最新人工分类，避免跨运行时覆盖。

视频资源服务在已鉴权的原生写入之前取得受控副本，写入成功后异步按有效 CLM 时间范围归档。视频感知、事件整理及构建仍沿原流水线；图片失败只影响归档状态，不重复视频推理或写记忆。批量接入只在 VIDEO 边界切分，保留连续非视频项的原有合并规则。

资源租约跨进程保护准备、解析和发布；新实例不能重置另一实例的活动任务。核心写入不确定时标需对账，图文归档中断可使用当前授权恢复；未取得有效权限不能恢复、交付媒体或释放副本。SDK 写入完成立即调度；成功资源的剩余归档可通过授权 Portal 资源读取重新调度。HTTP/SDK 归档按完整 Scope 排队并处理该 Scope 的待办；HTTP 在途解析等待时让出工作线程，不阻塞其他用户已完成的视频归档。标准 HTTP 提交和重试自动调度，授权列表可恢复待办；不要求独立启动器或维护线程。单资源处理统一承担就绪源的完整性复核及释放，不再提供全库维护线程入口。资源原文件释放须在完整归档与预览校验后完成。核心提交 ID 先写独立原子回执，资源数据库暂时失败后可重放完成通知，不能重跑视频推理。

标准 HTTP 在已认证的资源操作后登记来源保留期，由服务内部单个线程唤醒到期处理，不要求浏览器持续在线。按 owner 读取并在资源租约及锁内重查当前权限、任务和对账状态；无权或不确定时保留文件。已遗忘源可释放，归档图片仍遵循既有访问关闭策略。关闭服务时停止等待并回收线程。

视频资源服务经 VideoResourceProducer 注册和配置装配；资源端口定义模型设置、更新及发布协议，具体后台线程、图片与持久化实现不进入公共契约。构建归属装配上下文，不在不同宿主之间隐式共享。

资源插件提供独立装配端口：prepare 在规约装配前准备配置并声明是否启用，build 在依赖就绪后交付服务。默认本地目录推导与导入根处理只属于 local 插件；其他实现无需配置本地归档目录。

## 个人对话的显式遗忘

本地引擎校验个人文本的认证作者与消息角色。单条和批量写入复用原有抽取或分类批次，
按来源角色校验动作，不按角色另发请求。合并抽取仅执行一次，分段提交不重复抽取。
用户遗忘指令划分提交边界，等前段落盘后才读取同一完整 Scope 下本人的有效记忆并选择目标。
`ingest_forget` 由 API 绑定请求内的授权操作工厂，按 Scope 提供 `ForgetAccess` 的近期读取、
检索 ID、按 ID 读取和删除回调。身份与鉴权不下沉，回调不进公开元数据。
控制层先查询 Evolver 的完整遗忘能力，直写还需分类器声明支持对话动作。未声明时继续原写入。
识别到遗忘请求后，在查询候选前先恢复该 Scope 内已生效的原文清理，空候选也不能跳过恢复。
控制层决定候选窗口、补充检索及筛选条件，调用 Evolver 选择目标并复核内容、归属及状态。
补充检索失败或结果降级时停止本次遗忘，不使用部分候选选择目标。
内部 `DialogueForgetSelector` 携带正文摘要与候选快照。鉴权对象必须与所有目标的快照一致。
删除回调在所有 DELETE 鉴权与审计预检通过后、变更真源前执行准备操作，失败则不删除。
仅支持原子遗忘的引擎可执行 `forget_if_unchanged`。生命周期管理器按完整快照一次性将
同一 Scope 的全部目标从 ACTIVE 改为 FORGOTTEN，提交成功后才退索引。冲突时整批不写。
再按实际删除回执清理原文。部分提交或回执丢失时，按同一 Scope 的真源状态逐目标恢复。
目标退出默认召回，真源保留 FORGOTTEN。控制层按真实来源 ID 处理直写分类和合批抽取
反馈的识别错误。失败来源只返回错误，不保存原文、不进入索引，也不触发遗忘。
指令和助手确认片段不进入普通构建，同源独立记忆及后续新增记忆分别按自身生命周期处理。

## 图片编排

Engine.write 是图片唯一主编排；构造 IMAGE URI 后交 Ingest 准入，不回调公开 add。
已授权的来源快照在 VLM 前读取；生成单条正文后由构建器准备并发布，返回实际列表。
ImageIndexBuilder 在 CAS 发布点声明提交不确定性；前置规约、预算与准备失败不意味着发布成功。
图片更新保持稳定 ID；读取原件的公开入口必须先完成完整 READ，再委托版本一致读取端口。


## 音频直接写入与 KV 证据

音频在一次 Engine.write 中经 Ingest 准入与规约，使用 audio profile 的事项抽取/索引。任务局部取消贯穿所有算子；失败保留已提交 ID 和需对账标志，partial 覆盖不能报告完整成功。

音频 audio_ingest.timeout_seconds（默认 1800 秒）从准入开始覆盖 ASR 各块、语义抽取及构建的累计耗时，不按阶段重置；可用已发布转录继续重试。总超时与取消通过同一写入异常和对账信息传播。协作式取消先排空正在进行的有界厂商调用，再清理本次临时目录，不返回模态任务回执。


## 多模态 revision 扩展边界

三个 Engine 在实际执行检索前选择通道。visual 不执行普通 Retriever、文本 Embedder 或普通 QueryParser；hybrid 先准入 URI，再运行普通检索及图片检索。图片文字通道使用非空文本；视觉通道优先使用原件，否则使用视觉编码器文本输入。仅 URI 时跳过图片文字通道。native 默认补充图片文字召回，显式自定义管线保持原契约。


## 媒体检视整改边界

图片默认融合的附加通道错误不得使原生文本结果整体不可用；显式图片检索保留错误语义。图片硬删通过存储公开清理边界处理正文与全部媒体版本；音频构建器在 HARD 模式清理共享资产证据后再委托移除事项真源与索引。失败不返回完整成功。
