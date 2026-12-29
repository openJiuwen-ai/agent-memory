# F01 — 控制层实现规约（jiuwen_memory/control/*_impl）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-09-02 |
| 影响范围 | jiuwen_memory/control/{engine,governance,lifecycle,permission,policy,scheduler}_impl/，docs/specs/S03-control.md |
| 测试基线 | `pytest tests/unit/control` 全绿；控制层主链路同时被 `tests/unit/api/test_recall_context.py` 与 quickstart 类端到端用例间接覆盖 |
| Refs | #403（个人对话的显式遗忘） |

> 本文档归档**控制层第一版实现规约**：每个控制算子的当前实现、注册名、依赖、行为边界与取舍。接口契约本身归 [`docs/specs/S03-control.md`](../../specs/S03-control.md)；当前文件地图和本地铁律见 [`jiuwen_memory/control/AGENTS.md`](../../../jiuwen_memory/control/AGENTS.md)。本文聚焦「当前实现怎么落地、为什么这么做」。

---

## 背景

控制层（Control，C 层）是记忆系统的管理面。它不承担具体的摄入、抽取、索引、召回算法，而是把接口层语义编排到下游算子，并管理记忆生命周期、治理查询、权限、演进调度和运行时策略。

第一版实现需要解决三件事：

1. **让 `MemoryAPI` 有可跑的编排中枢**：`add/search/get/update/delete/evolve` 要能端到端串起 ingest、construction、retrieval、storage，形成最小闭环。
2. **保住治理语义**：更新默认非破坏式版本化，删除默认标记遗忘/归档/降权，合规硬删必须显式 `PURGE`，治理侧能 inspect/trace/audit。
3. **为真实后端留插拔点**：当前实现以纯内存/进程内为主，但顶层接口必须保持抽象，实现通过 Producer 自注册，后续可替换成异步队列、真实 ACL、持久化 policy 后端等。

控制层因此被拆成六个算子：`MemoryEngine`、`LifecycleManager`、`Governor`、`PermissionManager`、`Scheduler`、`PolicyManager`。所有算子继承 `ControlOperator`，实现 `operator_type()` 与 `health()`；顶层 `.py` 只放抽象接口，具体实现放到各自 `*_impl/` 子包。

---

## 决策

### 决策 1：Engine 只做跨层编排，能力全部注入

**选了什么**：当前 `InMemoryEngine` 注册为 `engine: in_memory`，构造时注入 `Ingestor`、`Classifier`、`IndexBuilder`、`Retriever`、`KVStore`、`Scheduler`、`Evolver`、`LifecycleManager`。它负责串路径，但不直接实现规约、分类、索引、检索、演进算法。

| 路径 | 第一版语义 |
|---|---|
| `write` | 构造含 assets 的 `RawPayload` → `Ingestor.ingest`（由 Ingestor 映射 assets）→ Engine 补 tags 等编排字段 → `Classifier.classify` → `IndexBuilder.build`（统一交付 Storage 并构建索引）→ 返回 units。`system_metadata["infer"]=="true"` 时改为同步走 `Evolver.evolve(units, EXTRACT)` 抽取派生记忆（原始不建索引），返回派生单元；默认路径**不再** `Scheduler.submit(EXTRACT, BACKGROUND)`（演进由调用方显式 `evolve()` 触发）。详见 [`F02-write-infer-extract`](../api/F02-write-infer-extract.md) |
| `recall` | 直接委托 `Retriever.retrieve(scope, query)` |
| `get` | 从 KV 真源加载；`as_of` 非空时沿 `supersedes` 版本族选 valid-time 命中的版本 |
| `update` | `SUPERSEDE` 新建新 id、旧版经 `LifecycleManager.supersede` 标记失效；`OVERWRITE` 原地覆写 |
| `delete` | 空 selector 抛 `ValidationError`；`FORGET/ARCHIVE` 走生命周期标记；`DOWNWEIGHT` 只更新 `metadata.importance`；`PURGE` 物理删除真源并递归删除 provenance 后代 |
| `evolve` | 委托 `Scheduler.submit`，返回 job id |
| `admin_*` | 不经 Engine；当前实现抛 `NotImplementedError`，API 层直达 `PolicyManager` |

**关键权衡**：

- Engine 是「接口语义编排器」，不是算法容器。这样 API 层薄、下游能力可替换，测试也能用小桩件隔离路径。
- `write` 里允许直接调用 KVStore，因为 Engine 需要完成接口语义的真源落盘；但具体后端由 `KVStore` 抽象承接，不把存储实现细节写进 Engine。
- `admin_*` 选择 API 层直达 PolicyManager，避免把管理面所有操作都塞进 Engine，也让策略读写不被数据面异步协程形态绑死。

### 决策 2：生命周期只做非破坏式状态流转，硬删留给 Engine.delete(PURGE)

**选了什么**：当前 `KVLifecycleManager` 注册为 `lifecycle: kv`。它扫描 KV 真源，反序列化 `MemoryUnit`，修改 `lifecycle` 与必要的 `temporal.t_invalid` 后写回。

| 方法 | 第一版语义 |
|---|---|
| `transition(unit_ids, target)` | 跨 scope 扫描匹配 id；校验状态机；只改 `lifecycle` |
| `supersede(unit_id, invalid_at)` | 找到旧版，标记 `SUPERSEDED`，设置 `t_invalid=invalid_at`，返回旧版 |
| `sweep()` | 扫描 `SUPERSEDED` 旧版和 `t_invalid < now` 的 active 单元，按策略转为 `FORGOTTEN` 或 `ARCHIVED` |

状态流转只允许向更冷/更不可见的方向移动：`ACTIVE` 可到 `ARCHIVED/FORGOTTEN/SUPERSEDED`，`ARCHIVED` 可到 `FORGOTTEN`，`SUPERSEDED` 可到 `FORGOTTEN`，`FORGOTTEN` 只能保持自身。非法回流抛 `ValidationError`。

**关键权衡**：

- 非破坏式删除是默认治理语义：召回可移除，审计和版本链仍可追。
- `PURGE` 不放进 LifecycleManager，是为了让「物理删除真源 + 删除派生索引 + 删除 provenance 后代」作为一个显式危险路径集中在 Engine 的 delete 语义里。
- `sweep` 的目标态通过 PolicyManager 读取，第一版支持两个策略键：`lifecycle.expired_active.target` 与 `lifecycle.superseded.target`，取值仅允许 `forgotten` 或 `archived`。

### 决策 3：治理算子只负责「看」，不负责改

**选了什么**：当前 `InMemoryGovernor` 注册为 `governor: in_memory`。它依赖同一份 KV 真源和注入的 AuditLogger，提供 inspect / trace / audit。

| 方法 | 当前语义 |
|---|---|
| `inspect(unit_ids, scope)` | 在 API 已鉴权的完整 Scope 内点读 MemoryUnit，包括已失效版本 |
| `trace(unit_id, scope)` | 在同一 Scope 内沿 `provenance` 递归回溯来源链，使用 `seen` 防止重复 |
| `audit(filters, limit)` | 当前支持按 `action`、`layer`、`decision`、`target_id`、actor scope、target scope 与时间区间过滤审计事件，按插入顺序取前 `limit` 条 |

**关键权衡**：

- 治理层只做可检视、可回溯、可审计；编辑和遗忘仍走 API 的 update/delete，以便统一鉴权和审计。
- `trace` 只沿 `provenance`，不沿 `supersedes`。前者表示「这条记忆从哪些来源演进而来」，后者表示版本替换链，服务 `get(as_of)`。
- Governor 不跨 Scope 扫描，也不执行 PEP；API 对每个实际返回快照再次鉴权，安全能力见 common/F04/S10。

### 决策 4：权限第一版用 allow-all 占位，保留 Grant 记录形状

**历史方案**：早期 `AllowAllPermissionManager` 注册为 `permission: allow_all`，以恒放行与内存记录占位。PR2 后 PermissionManager 只保留历史兼容，不进入生产判定或授权管理路径；当前安全能力统一见 common/F04/S10。

**关键权衡**：

- 本地 demo 和单租户测试需要默认可跑，不能被未完成的 ACL 规则拦住主链路。
- `Grant` / `Action` / `check(actor, target, action)` 的接口形状先稳定下来，API 层已经把 PEP 鉴权点放在入口，后续替换真实权限实现不需要改 Engine。
- 这是刻意的最小实现，不代表生产权限语义。真实部署应实现 scope 包含关系、授权过期、逐 action 撤销和审计。

### 决策 5：Scheduler 第一版进程内同步执行，但保留任务状态流

**选了什么**：当前 `InProcessScheduler` 注册为 `scheduler: in_process`。`submit` 创建 `JobInfo` 后立即在当前进程调用 `_execute_task`；若注入了 KV 和 Evolver，则加载目标 scope 下的所有 `MemoryUnit` 并调用 `Evolver.evolve(units, mode)`，把结果 id 写入 `job.detail`。

| 状态 | 第一版触发 |
|---|---|
| `PENDING` | job 创建后进入任务表 |
| `RUNNING` | `_execute_task` 前设置 |
| `SUCCEEDED` | 执行无异常 |
| `FAILED` | 捕获异常并记录 `error_type/error` |
| `CANCELLED` | 仅 pending 任务可被取消；已完成任务取消为幂等 no-op |

**关键权衡**：

- 第一版不引入线程池、队列或外部 worker，避免调度基础设施压过记忆主链路。
- 即便同步执行，也保留 job id、状态、时间戳、执行结果详情，API 和 UI 可以先依赖稳定的任务查询契约。
- 缺少 KV/Evolver 时执行体空转并成功返回，用于极简装配；完整装配中通过 Producer 依赖默认注入 `KvProducer.dep(..., default="memory")` 与 `EvolverProducer.dep(..., default="orchestrating")`。

> **增量（2026-07，[`F06`](F06-middle-term-memory.md)）**：`Scheduler.submit` 改为 `async def submit(self, job: Job, channel: Channel) -> str`——task 内容由 `Job` 封装，Scheduler 不再决定 mode；InProcessScheduler 不再持 KV/Evolver，签名 `def __init__(self) -> None`，直接 `await job.run()` 执行。原 `_execute_task` 逻辑外提为 `EvolveJob`（`jobs_impl/evolve_job.py`）。`AsyncTimerScheduler` 作为真异步调度实现注册为 `async_timer`，见 F06 决策 2。

### 决策 6：Policy 第一版是已知键内存表

**选了什么**：当前 `DictPolicyManager` 注册为 `policy: dict`。策略存内存 dict，`get/set` 仅允许访问已存在 key，未知 key 抛 `PolicyError`。默认策略：

| key | 默认值 | 消费方 |
|---|---|---|
| `rerank.enabled` | `true` | 检索/装配侧策略开关 |
| `lifecycle.expired_active.target` | `forgotten` | `KVLifecycleManager.sweep` |
| `lifecycle.superseded.target` | `forgotten` | `KVLifecycleManager.sweep` |
| `scope.require_space` | `false` | `LocalMemoryAPI` target scope 校验 |

**关键权衡**：

- 策略是运行时可变配置，不是后端选型、连接串、索引结构这类初始化期重型配置。
- 不允许新增未知 key，是为了避免拼写错误静默生效，也避免 admin 接口把不可变配置伪装成运行时策略。
- 第一版未做持久化和审计落点，后续可替换为 DB/配置中心实现。

---

## 当前实现矩阵

| 算子 | Producer TOP_NAME | target | 实现类 | 主要依赖 | 语义摘要 |
|---|---|---|---|---|---|
| MemoryEngine | `engine` | `in_memory` | `InMemoryEngine` | ingestor / classifier / index_builder / retriever / kv / scheduler / evolver / lifecycle / job_factory | 编排 API 数据面主语义 |
| LifecycleManager | `lifecycle` | `kv` | `KVLifecycleManager` | kv / policy | KV 真源上的非破坏式状态流转与清扫 |
| Governor | `governor` | `in_memory` | `InMemoryGovernor` | kv / audit logger events | 治理检视、血缘回溯、审计过滤 |
| PermissionManager | `permission` | `allow_all` | `AllowAllPermissionManager` | — | 本地放行占位，记录 Grant |
| Scheduler | `scheduler` | `in_process` | `InProcessScheduler` | — | 进程内同步执行 Job（`await job.run()`），维护 JobInfo |
| Scheduler | `scheduler` | `async_timer` | `AsyncTimerScheduler` | — | 异步 + 定时调度：per scope FIFO 队列 + 单 drain Task + per scope TimerWheel（见 [`F06`](F06-middle-term-memory.md)） |
| PolicyManager | `policy` | `dict` | `DictPolicyManager` | policies 参数 | 已知键内存策略表 |

### 注册与装配

每个实现文件尾部通过 `@XProducer.register("<target>")` 自注册；`control.bootstrap.register_controllers()` 统一 import 六个实现包，触发注册，且幂等。装配层按两级命名空间构建实例：

```yaml
engine:
  default:
    target: in_memory
    params:
      scheduler: default
scheduler:
  default:
    target: in_process
```

未显式配置时，各实现 builder 使用 `Producer.dep(..., default="<target>")` 选择当前最小实现，并通过具名实例缓存共享同一 KV、Evolver、AuditLogger 等依赖。

---

## 拒绝的方案

### 方案 A：把鉴权逻辑下沉到 Engine

**描述**：`MemoryEngine.write/recall/get/update/delete` 内部调用 `PermissionManager.check`。

**拒绝原因**：

- API 层已承担 PEP（Policy Enforcement Point）：它同时拥有 `identity` 与 target scope，能做入口审计；Engine 收到的是已鉴权 scope。
- 下沉会导致同步/异步 API、治理方法、接入 surface 重复鉴权，且容易产生一部分路径漏查、一部分路径双查。
- Engine 应只编排数据面，权限算子作为独立管理面能力由 API 调用。

### 方案 B：LifecycleManager 同时负责 PURGE 物理删除

**描述**：把 `DeleteMode.PURGE` 也映射成 LifecycleManager 方法，由生命周期算子删 KV。

**拒绝原因**：

- `PURGE` 不只是状态流转，还要删除真源、派生索引，以及 provenance 后代；这需要 Engine 统筹多依赖。
- LifecycleManager 的语义是非破坏式管理，混入硬删会模糊危险边界。
- 非破坏式 delete 与硬删 delete 的审计/恢复语义不同，必须由显式 mode 分支隔离。

### 方案 C：第一版引入真实异步队列

**描述**：Scheduler 直接接 Celery/RQ/线程池/外部 worker，background 真异步运行。

**拒绝原因**：

- 第一版目标是跑通契约和端到端路径，引入外部调度基础设施会增加部署与测试复杂度。
- 任务状态契约比执行介质更稳定；先固化 `JobInfo` 和 `submit/status/cancel`，后续替换实现即可。
- 当前构建层 Evolver 仍以最小实现为主，真实异步队列的收益有限。

### 方案 D：PolicyManager 允许动态新增任意 key

**描述**：`admin_set("some.new.key", "value")` 若 key 不存在就创建。

**拒绝原因**：

- 拼写错误会静默制造无效策略，难以排查。
- 运行时策略与初始化期配置边界会被打破，用户可能试图通过 admin 改后端类型、连接串等不可变配置。
- 已知键白名单让策略消费方和 admin 面共享同一组明确契约。

---

## 验证

### 单元测试覆盖

| 测试文件 | 覆盖重点 |
|---|---|
| `tests/unit/control/test_engine_delete_selector.py` | selector 的 AND 语义、空 selector 校验、FORGET/ARCHIVE/DOWNWEIGHT/PURGE、purge provenance 后代删除 |
| `tests/unit/control/test_engine_update_versioning.py` | `SUPERSEDE` 新 id 与旧版失效、`OVERWRITE` 同 id 覆写 |
| `tests/unit/control/test_engine_get_as_of.py` | `get(as_of)` 沿版本链按 valid-time 选择版本 |
| `tests/unit/control/test_engine_evolve_scheduler.py` | Engine.evolve 委托 Scheduler 并返回 job id |
| `tests/unit/control/test_lifecycle_manager.py` | lifecycle 状态机、supersede、sweep 策略目标 |
| `tests/unit/control/test_governance.py` | inspect / trace / audit |
| `tests/unit/control/test_scheduler_in_process.py` | submit 状态流、失败记录、Evolver 调用、cancel 幂等 |

### 端到端覆盖

- `tests/unit/api/test_recall_context.py` 间接覆盖 API → Engine → Retriever 的 search 边界。
- `examples/quickstart.py` 类示例覆盖 add → search → get/update/delete → evolve → admin/audit 主链路。

---

## 已知遗留

1. **权限占位已替换**：生产请求由 MemoryAPI/Authorizer 唯一 PEP/PDP 判定，授权真源为具名 GrantStore；不再依赖 allow-all PermissionManager。能力与部署边界见 common/F04/S10。

2. **默认 Scheduler 同步执行**：`defaults.py` 默认装配 `in_process`，需要异步周期任务时显式配置 `async_timer`。`AsyncTimerScheduler` 的 per scope Timer/drain 托管于自有 `LoopRunner`，不再受同步 API 临时事件循环关闭影响；实例结束时通过 Runtime 级联关闭并回收线程，见 S02/S03。

3. **Policy 未持久化、未审计**：`DictPolicyManager` 只存在于进程内，重启丢失；`set` 也未直接产生日志/审计事件。后续应接持久化后端并补 admin 审计。

4. **Governor.audit 过滤能力仍是结构化精确匹配**：当前已支持 action/layer/decision/target_id、actor scope、target scope 与时间区间；更复杂的模糊查询、聚合统计和长期审计保留策略仍需后续补齐。

5. **Lifecycle 按完整 Scope 隔离**：transition 与 supersede 都显式接收完整 Scope，不能按裸 id 跨 Scope 修改。

6. **Engine.delete 的 DOWNWEIGHT 只改 importance**：当前把 `system_metadata.importance` 乘 0.5，未通知检索层访问频次/重要度模型，也没有独立降权索引字段。

7. **admin_* 在 Engine 抛 NotImplementedError**：这是当前架构选择（API 直达 PolicyManager），但如果未来所有管理面都要统一走 Engine，需要重新修订 S03 与 API 文档。

## 个人对话中的显式遗忘

### 问题

一次回复能派生多条独立记忆。普通抽取能记录事实更正，去重可以用新版本替换旧版本。
用户单独撤回某项信息时未必给出新值，依赖该信息的旧建议仍会处于 ACTIVE。助手确认时的复述也可能
被重新写入。后台 FORGET 只清理 SUPERSEDED 版本，无法处理此处仍有效的建议。

### 决策

原流程在抽取前就保存近期原文。个人对话现在先读上下文，使用同一次请求抽取事实和动作，
再保存可保留的原文及候选。`infer=true` 复用 Extractor，`infer=false` 复用 LLMClassifier。
动作只来自本轮完整消息。用户可指定待遗忘对象，助手只能标记确认前缀。确认后的独立事实需要
剩余正文中的逐字证据。普通 LLM 抽取默认跳过通用建议、科普、教程和草稿改写或译文，
仅保留依赖个人事实的建议、直接回答问题的具体结论或具名推荐。相关选项合并记录，
依赖不同个人事实的建议分开记录，便于单独撤回。

遗忘提示词沿用 `PromptRegistry` 和 `ConfigSource`。动作识别与目标匹配跨越抽取、分类和
演化，使用独立的 `prompts.forget` 目录，避免和调用方自定义的抽取策略重名。默认模板随
`jiuwen_memory/construction/prompts.yaml` 发布，部署时可逐项覆盖 `actions`、`advice`、
`targets` 和 `retry`。只缓存随包默认文本，下一次查询即可读取配置源的新值。模板只决定发给
模型的指令，来源和候选校验仍在代码中执行。在线对话与后台抽取共用 `advice`，
避免系统消息中的固定筛选规则与运行时配置冲突。

普通抽取保留混批中的工具结果供指代消解。校验前按真实来源排除工具候选，
避免其掩盖用户事实的格式错误并使失败响应中的动作生效。
纯工具子批和超长工具消息的独立分片没有可抽取的来源，直接跳过模型调用。

混合角色共用原批次。控制层在遗忘指令处先提交前面的事实，完成遗忘后再提交后续事实。
同一条信息稍后重新声明时仍能正常写入。分段消费同一批已抽取的候选，复用原有去重和动态反思。

直写以往在模型失败时仍能补默认分类并保存原文。当分类同时承担动作识别时，这会把未识别的遗忘
指令或助手确认直接建成记忆。对参与识别的完整来源，分类器现在要求有效分类或动作，漏项按来源
返回错误，子批调用失败时该子批中参与识别的来源均不落盘。普通分类仍保留原降级语义。

合批抽取曾只返回成功子批的事实，控制层无法区分失败与合法空结果，会把未识别的遗忘指令
当成普通原文保存。普通 LLM 抽取按失败子批的全部来源反馈错误。直写分类只反馈参与动作
识别的来源。各自传入对应的来源，避免遗漏非对话输入的抽取错误或重放已成功的子批。
控制层先检查每条输入的来源回执，再处理对话动作，避免把混批中非对话条目的失败当作合法空结果。
长消息分片失败时，拆批前清除同批短消息的暂存动作，避免旧撤回指令影响重试结果。

模型可能给普通事实补空动作，或把候选数组包在对象中。只清理没有正文的空动作，
只解包白名单内的单键数组容器，避免漏掉同级撤回动作或凭据标记。解包后为空时继续扫描，
以免模型按轮次列出的空结果遮住后续事实或撤回动作。对话抽取拒绝从截断的 JSON
中恢复动作。遗忘来源的事实不会提交，因此也不能用来掩盖其他来源的候选错误。
助手确认前缀按原文位置切除。无法核验的动作和不合规的抽取响应，在原尝试预算内最多
纠错一次。候选和动作一同通过才采用，避免将第一次响应中的撤回带入第二次结果。
普通抽取和直写分类只在提交前拆分动作非法的多来源子批，避免重复请求已处理的轮次。

API 绑定本人 Scope 下已授权的读取和删除操作。控制层先读近期 24 条，历史更长时按遗忘对象
补充最多 24 条检索结果。检索报错时，哪怕已有部分命中，也无法区分漏召回和没有目标。
因此在模型选择前返回错误，保留所有候选供调用方重试。
过滤归属、类型和状态后，Evolver 用完整请求核对直接事实及依赖它的建议。模型先明确对象，再用本批短引用选择目标。
响应校验失败时整组丢弃并最多重试一次，避免误用部分候选或从任意文本中猜测编号。
控制层保留选中记忆的正文摘要和完整快照。内部遗忘沿用 `delete(FORGET)` 的权限和审计，
按快照核对授权对象。其后仍可能发生原地修改，因此在写回生命周期时用 KV 批量比较写入，
任何一条变化都使本次遗忘整批冲突。成功后目标退出默认召回，日后允许用户重新声明。

即使助手确认句本身已被跳过，其中的其他内容仍可能触发下一轮抽取。若近期原文仍包含旧建议，模型会
从上下文重新生成已遗忘的事实。删除成功后，Evolver 按实际命中的记忆的 provenance 找到同一作用域下
本人的来源原文，将其标记为 FORGOTTEN，后续抽取只使用 ACTIVE 的近期原文。原文继续按既有窗口淘汰。
重复建议走 NOOP 时，同一记忆可能对应多条原文。近期窗口在重复原文上记录已命中的记忆 ID，
遗忘时一并退出抽取上下文。关联随窗口淘汰，不改既有记忆或扩大其来源列表。语义去重返回
多个可能目标且无法确认归属时，该原文不再作为抽取参考，避免用相似度猜测归属。
这会使同一条混合原文整体退出抽取上下文，其余已独立建条的建议仍可通过索引召回。

用空匹配结果兼作未实现的默认值，会让自定义插件在没有执行遗忘时返回成功。
因此在识别动作前先确认分类器与 Evolver 的能力。未启用时保留普通写入，已启用但不完整时显式失败。

删除和原文更新分属不同存储操作。为了在中断后区分已生效的目标，删除鉴权通过后先在
近期原文登记关联目标 ID，再删除记忆。删除回执丢失或清理中断时，重试或下次抽取前
按写入方真源批量核对，只清理已遗忘目标对应的原文。原文状态和标记在同一条记录上更新。
未生效的关联不改变原文可见性，随原文窗口淘汰。恢复不依赖进程内状态或额外模型请求。

### 方案取舍

- 在每次写入前单独识别意图会使普通对话也增加模型调用，按角色拆批还会破坏原有合批收益。
- 单条同输入重放不能修正输出格式。抽取失败后直写原文会把未识别的撤回指令存为记忆。
- 按原始消息级联会误伤同源的其他建议，检索分数也无法证明用户要求遗忘该条记忆。
- 按句式或词语重合判断容易漏掉改写和错误匹配其他主体。未装配语义模型时沿用原写入行为。
- 持久化主题并过滤检索结果会让旧记忆保持 ACTIVE，也会屏蔽以后的新陈述。

### 验证与边界

恢复回归覆盖删除拒绝、准备失败、清理失败后重试、SQLite 重开、部分提交和删除回执丢失。
插件替换覆盖未声明、声明不完整和原有写入兼容性。
合批抽取回归覆盖前十条成功、第十一条遗忘指令超时或响应损坏，以及同批动作撤销、
其他子批仅返回动作或空数组和全部子批失败。直写回归覆盖模型超时、格式错误、空结果和批内漏项。
另验证纠错次数、非法动作逐条隔离、单条响应错误不重放，以及失败响应的动作不会触发删除。
普通和动态 Evolver 均验证了重复建议的来源关联、SQLite 重开后遗忘以及下一轮抽取上下文。
语义去重覆盖非第一命中和编号缺失、越界。
回归覆盖真源状态、召回、同源独立建议、用户隔离、重复请求、再次声明、权限拒绝、非法引用及 SQLite 重开。
配置测试覆盖缺省、空白、部分覆盖和运行时替换，并核对替换后的角色及 JSON 花括号。
调用计数覆盖两种写入路径、混合角色合批、无候选、助手确认和同批重新声明。原有请求增加提示词，
正常情况下仅已识别且有完整候选的遗忘请求增加一次目标匹配。无语义抽取的关键词回退路径、
自定义非 JSON 策略和带评价器的专用管线沿用原流程，不为动作识别单独调用模型。
覆盖范围受模型判断、候选窗口和原记忆粒度影响。过长候选跳过判定，避免丢失限定条件。
已经合写在同一单元的内容不能局部遗忘。历史请求需重放。
文档真源及不支持原子批写的 KV 在命中目标后显式拒绝遗忘。原文预记、真源变更和退索引
分步执行。仅真源状态变更在同一原子操作中完成。
