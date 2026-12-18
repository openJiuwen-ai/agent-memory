# F01 — 记忆接口层实现规约（jiuwen_memory/api/memory_api_impl）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-09-05 |
| 影响范围 | jiuwen_memory/api/，jiuwen_memory/control/，jiuwen_memory/storage/，jiuwen_memory/common/type_def/，jiuwen_memory_entry/，docs/specs/S02-memory-api.md，docs/specs/S03-control.md，docs/specs/S06-storage.md，docs/specs/S07-common.md |
| 测试基线 | 历史基线：API/handler/HTTP 专项通过；完整 `tests/unit` 除两个 entity logger caplog 用例外通过。当前 HTTP 评审修补与契约测试更名后的验证结果见 [F05](F05-http-memory-api-alignment.md#验证) |
| Refs | #285（摄入任务取消与故障收尾修补）、#412（多副本任务协调） |

> 本文档归档**记忆接口层实现的设计与取舍**：`MemoryAPI` 的单进程实现 `LocalMemoryAPI`（鉴权/审计执行点）与装配落点 `assembly.py`（公开 `assemble` / `assemble_runtime`，内部 `_build_kernel` / `_Kernel`）。
> `MemoryAPI` 的**公开方法签名 / 参数语义 / 返回类型**以接口 `jiuwen_memory/api/memory_api.py` 与 [S02](../../specs/S02-memory-api.md) 为准，本文不重复罗列签名，只记录「为什么这样实现」。

---

## 背景

`MemoryAPI`（`jiuwen_memory/api/memory_api.py`）是内核的**唯一对外入口**，形态无关——SDK/CLI/Skill/MCP/HTTP·gRPC 各接入形态最终都映射到这同一组语义。调用层只依赖 `api` 这一个包即可触达全部能力与所需类型，无需 import 内核其他包：

```python
from jiuwen_memory.api import (
    assemble, assemble_runtime, MemoryAPI, MemoryRuntime,  # 入口 + 接口
    Scope, Context, Modality,          # 调用上下文
    MemoryPatch, UpdateMode,           # update
    DeleteSelector, DeleteMode,        # delete
    FilterClause, FilterOp,            # search 前置过滤
    DisclosureLevel, EvolveMode,       # search / evolve
    Grant, Action, Channel,            # 授权 / 演进通道
    SpaceSpec, SpaceInfo, SpacePolicy, # space 管理
    ValidationError, Credentials,      # Access 错误映射 / 凭据
    internal_context, new_request_context,  # 进程内受控安全上下文
    build_dev_authenticator,           # 本地/开发模式的固定身份认证器
)
```

`memory_api_impl/` 落两件事：

| 文件 | 角色 |
|---|---|
| `local_memory_api.py` · `LocalMemoryAPI` | 单进程下的 `MemoryAPI` 实现——**鉴权（PEP）+ 入口审计 + 委派**，自身不含编排逻辑 |
| `assembly.py` · `assemble` / `assemble_runtime` / `_build_kernel` | 公开装配只返回 `MemoryAPI` 或 `MemoryRuntime`；内部 `_Kernel` 才持有 KV/Storage |

接口层是控制层（`jiuwen_memory/control`）的**薄封装**：数据面经 `control.application` 的
`MemoryCommandService` / `MemoryQueryService` 委托 `MemoryEngine`，治理经 `GovernanceService`
委托 `Governor`，`delete_space` 事务经 `SpaceLifecycleService`；任务/策略/space 普通 CRUD
仍直达对应控制算子。本层只做**参数装配 + 鉴权 + 入口审计**，编排逻辑全在控制层。

---

## 决策

### 1. PEP 在接口层：鉴权 + 审计 + 只透传已鉴权的 target

`LocalMemoryAPI` 是策略执行点（PEP）。每个涉及租户数据/治理的方法，统一走两个私有公共点：

- `_authorize(security, target, action, ...)` → `Authorizer.authorize(...)`，不通过抛 `PermissionDeniedError`；
- `_log(security.auth.actor, action, target_id)` → 落一条 `layer="api"` 的入口审计事件（带认证 actor）。

通过后才委托引擎/控制算子，且**只下沉已鉴权的 target `scope`，security 不下沉**（下游信任 target）。常见「本人操作自己」场景是 `security.auth.actor == scope`。

### 2. `security` 一律 keyword-only

每个方法的 `security` 都在 `*` 之后、必须具名传 `security=...`；调用方身份只能从
`security.auth.actor` 取得。这样不会把安全上下文误当成 target `Scope` 传入，也避免调用方
伪造 actor。`check_write` 为兼容历史调用保留第二个位置参数，但仍要求传入完整的
`RequestSecurityContext`。

### 3. Context 只活在接口层，边界处拆包

`search` 收到的 `Context` 在边界即被拆开，**Context 对象本身不进内核**：

- `context.scope` → 照旧作独立轴下推（先鉴权、再作检索隔离轴）；
- `context.extensions["max_tokens"]` → API 边界解析为 int 后写入 `RetrievalQuery.max_tokens` 由披露阶段消费；
- 其余 `context.extensions` → 写入调用级 options，顺 parser 透传给（用户自定义的）检索模块按约定 key 取用。

`extensions["max_tokens"]` 是接口层解释的约定 key，解析后从透传 extensions 中移除；其他 extensions 仍保持内核不解释的不透明透传语义。

### 4. 异步内核 + 同步桥接

引擎是异步的。`add_async` 是**不阻塞事件循环的真协程**，供 asyncio 宿主内的进程内 SDK 等需要在事件循环上调用的场景使用；同步 `add`（及 search/list/get/update/delete/evolve）是它的**同步桥接**——统一经 `common/loop_runner.run_coro_sync` 桥接协程（无活动 loop 时即 `asyncio.run`），供 CLI/脚本直接调用。一套语义两个入口，避免同步/异步双实现漂移。HTTP（每请求一线程）与 MCP（`asyncio.to_thread` 包住整次调用）已在入口隔离事件循环。活动 loop 内直接调同步入口不再抛 `RuntimeError`（Issue #378）：桥接在独立守护线程建一次性 loop 执行协程，调用线程阻塞等待；该 loop 在此期间停摆，异步宿主应优先用 `add_async` 或 `asyncio.to_thread`。例外是 `LoopRunner` 自有 loop 线程（调度器等后台协同 loop）：在其中调同步入口会直接抛 `RuntimeError` 而不是桥接——那类 loop 常是桥接协程的依赖方（`scheduler.submit` 的建树/中期转换任务要提交回它），占住它等待即双向死锁。

`add_async` 不再直通引擎（control/F10 起）：API 前置步骤按 io → llm → io 的固定顺序经
`BlockingExecutor` 移出事件循环——io 通道执行入参校验、审计完整性预检与判定上下文，llm 通道
执行 `route_many`（仅需判定时），再回到 io 通道执行鉴权与空间状态检查。写入委托
`WriteOrchestrator`（按 `(org, space, user)` 加锁、按 `(scope, stream_id)` 分组并发、组内保序、
失败归集），由编排器调用 `Engine.write_group`；ingest 属于引擎的 prepare 阶段，不在 API 前置
步骤内。`merge_extract` 由部署级 `deployment.merge_extract`（默认开启）与调用级
`system_metadata.merge_extract` 取逻辑与：任一为 false 即逐条抽取。

### 5. 数据面委托引擎，管理面直达控制算子

- **数据面** add/search/list/get/update/delete/evolve → `MemoryEngine`；
- **管理面** job_status/job_cancel → `Scheduler` 或 `IngestJobController`（按 `ing_` 前缀分派），admin_* → `PolicyManager`，inspect/trace/audit → `Governor`，grant/revoke → `Authorizer` 的授权管理能力，create/get/list/update/archive/delete/export/usage/policy/member space 管理 → `SpaceManager`。

接口层不替管理面做编排，直达对应控制算子，职责清晰。

### 6. 管理面闸门 = 根 scope 鉴权

admin（运行时策略）与全局 audit 查询**没有具体 target scope**，统一以「根 scope」`_ROOT = Scope()` 为鉴权目标：真实 RBAC 后端下「能对全局根 scope 行权」即等价于管理员闸门，`allow_all` 装配下为 no-op。租户数据/治理方法仍按各自 target scope 鉴权；org 级 `create_space/list_spaces` 以 `Scope(org=...)` 做管理面鉴权，不受 `scope.require_space` 拦截。

### 7. 任务鉴权：先取任务、再按其 scope 判权

`job_status`/`job_cancel` 先校验可信请求上下文，再读取任务真实 scope 并判 READ/WRITE。
演进任务从 Scheduler 读取，`ing_` 摄入任务要求显式 target scope，从 IngestJobController
读取；错域与未知任务均拒绝。摄入状态查询不写库、不更新幂等缓存。失去执行租约的遗留任务只投影为
failed，running 遗留同时标明可能写入及需要核对；授权的提交路径才持久化恢复结果。
取消在 WRITE 鉴权、入口审计及完整性健康预检通过后才修改状态和发出信号。

设置 `deployment.multi_instance=true` 后，多副本通过同一个物理任务 KV 协调。公开装配
的单实例模式仍只需要 CRUD。提交者先创建唯一任务记录，再用 CAS 认领该 Scope 的 payload 映射，
成功后才入队执行。若进程在创建记录与认领映射之间退出，或竞争失败后清理受阻，可能留下未执行且没有 payload 映射的候选记录。
排队和运行中的任务各在原任务 Scope 下持有由存储 TTL 计时的独立租约，有效期
30 秒，正常每 10 秒续租，临时续租失败后约 1 秒重试。取消、启动和终态提交比较同一条
任务记录，运行中任务在执行检查点读取取消请求或检测失租，后台监控同时唤醒等待中的工作
线程。共享模式在控制器状态锁和 owner 注册锁之外访问 KV，CAS 决定取消、启动和完成的先后；
同一控制器只对相同 Scope 和 payload 的提交串行，使重复提交先发现已认领的任务再检查队列容量。

**为何按库续租**　逐任务调用即使每次都在超时内，队尾仍可能因等待前几轮而失租。
每个控制器将同一物理库的所有在管租约交给存储端一次处理，保留单个任务独立撤销的能力。
实例心跳无法表达单项撤销，增加线程数也受连接池上限约束。计时、续租 I/O、取消轮询和
终态补写分开。每轮只允许一个在途批次，失败或部分冲突时提前发起下一整轮。

**时间边界**　以单调时钟计，租期 L，轮次间隔 L/3，预算 min(5 秒, L/6)，
重试间隔 min(1 秒, L/30)。30 秒租期下，从起租前开始计时，最多 5 秒登记、10 秒等首轮、
5 秒等待、1 秒重试间隔、5 秒重试，合计 26 秒。前提是驱动和调度按预算返回。
起租成功便参与续租，认领必须在起租后一个租期内完成。超时或应答丢失时放弃执行并尝试
结束租约，保留可能已认领的映射供下一次授权提交回收。定时线程在 I/O 阻塞期间仍能
撤销本地资格。整轮超预算暂停新增，按时续租成功后恢复。空闲时只放行一个真实起租并
续租的探测。驱动取消、同步调用和资源清理可能另需时间。数据库整体不可用、写锁或
进程暂停过久时仍可能失租，不能保证跨业务库恰好一次。
关闭入口后等待已受理的提交完成入队交接，再关闭线程池。中断后允许重提的排队任务必须
先原子回收，旧执行者恢复后仍会检查任务状态。这些操作沿用各副本本地线程池和已有 KV。
发布租约、任务记录和认领指针的整个操作必须固定在同一物理 KV 上，切库前停收与排空，
并在新资源上重新装配运行时。即使复用同一个后端对象，Redis 和 PostgreSQL 也以本次
操作入口解析的连接配置为准。连接指纹包含凭据，轮换凭据后也须重新装配。
Redis 前台与监控连接统一按字节读取，避免 URL 解码参数破坏 payload 指针和密文的读取。
SQLite 后台轮询与续租共用实例锁，单键读取和过期清理也受本次调用预算约束，
避免慢读取占用后续续租的等待时间。
失租使检查点中止的任务按 interrupted failed 收尾。已经进入的同步业务写入可以收尾，
任务完整返回时允许 CAS 提交成功结果。若另一实例已将失租的运行中任务收口为 failed，
原执行者稍后确认的产物 ID 仍以 CAS 去重追加到同一任务记录，保留失败原因和人工核对要求。

启用共享协议、从无租约版本升级或回滚时，先停收新摄入，排空队列和正在执行的任务，
确认终态已持久化，再切换全部实例。旧实例与共享协议实例共同处理活跃队列可能重复执行
同一 payload。已持久化的终态和 payload 映射仍可读取。旧版失败或取消任务已有产物 ID、
部分写入或核对标志时，拒绝原 payload 重放。内置分组抽取在每次确认创建后按 Scope
保存回执，包括部分成功的纯 ADD 和替换属性。扩展应以 ExtractNotCommittedError 明确
声明提交前失败，无法确认是否提交时保留风险。没有证据的历史写入无法自动还原。

共享 KV 暂时无法确认终态时，执行者保留实际结果和已知产物 ID，释放执行句柄。结果待补写期间，
其他实例仍可能读到 running。补写继续占用一个在管名额，上限沿用工作线程与排队容量之和，
防止存储故障时待确认结果无界增长。后台监控维持租约并按指数退避重试同一任务记录的 CAS，
补写成功后释放租约，遇记录缺失或权限拒绝等明确错误时告警并停止续租与补写。
该过程不会再次执行摄入，故障可通过执行实例的任务 error 和日志定位。控制器关闭时在状态锁外补写，
整轮复用一次续租的预算，按剩余时间限制每次读写，避免任务数和 CAS 重试次数放大等待时间。
仅在有待补写项时启动守护线程，调用方只等到截止时间。忽略超时的后端可能晚返回，
补写锁保证后续重试与在途操作串行。
若共享 KV 仍不可用，关闭操作报告未确认的任务 ID，且在仍有可重试项时保持后台租约续租。进程退出后以持久化记录恢复，
可能已有写入的原 payload_id 仍须人工核对。

### 8. delete 的 scope 兜底：未限定 scope 退根闸门

`delete` 按 `selector.scope` 鉴权 DELETE；未限定 scope（纯按 id/标签的跨范围删除）则退到 `_ROOT` 闸门，要求更高权限——避免「不指定范围」绕过隔离。

### 9. 装配（assembly.py）：Producer.dep + 默认上下文 + 合并覆盖 + kv 注入

`assemble` / `_build_kernel` 的串接策略：

- **取依赖统一走 `dep`**：`XProducer.dep(root, default=...)` 按配置值分派（引用名→`build_named` 共享 / 内联 dict→`build` 匿名 / 缺省→按 `default` 匿名新建）；字段名默认取各 Producer 的 `TOP_NAME`。根组件经 `ROOT_PARAMS` 引用各命名空间下的 `default` 实例。
- **默认装配**：无 config 时使用内置默认上下文（`config.defaults`）和具名依赖拓扑。用户配置按键覆盖 globals，按实例名整体替换同名实例。默认 AgentEngine 的依赖继承规则见 S08。
- **policies 便捷覆盖**：`policies` 折进 `globals["policies"]`。
- **真源 kv 注入**：`kv` 入参经 `KvProducer.put(KV_DEFAULT_NAME, kv)` 预置进缓存，**覆盖配置的 kv_store 选择并被各处共享**（如传 `SQLiteKVStore` 即落盘）。
- **多次装配隔离**：组装前 `_register_all()`（各层 bootstrap 幂等自注册）+ `Factory.reset_all()` 清空具名实例缓存。
- **内部 `_Kernel` 持有统一 Storage 与控制句柄**：`_build_kernel` 返回
  `_Kernel{api, storage, kv, space, config_source}`，不从 `jiuwen_memory.api` 导出；
  `assemble` 只返回 api，`assemble_runtime` 只返回 api + close。普通数据面能力应走 `MemoryAPI`。

```python
from jiuwen_memory.api import assemble
from jiuwen_memory.config import Config

api = assemble()                                  # 默认纯内存离线栈
api = assemble(config=Config(...), policies={"rerank_enabled": "true"})
api = assemble(kv=SQLiteKVStore("mem.db"))        # 注入落盘真源
```

### 10. HTTP/多 surface 的结构化 dispatch 边界

HTTP、CLI、MCP 均绕过 legacy handler，稳定边界为 `MemoryAPI` 本身：
`POST /v1/<method_name>` 的 JSON 字段直接对应同名方法参数，反射 API 签名取得字段集合、
必填/默认关系和类型注解，再机械构造 `Scope`、`Context`、`MemoryPatch` 等公开对象。
服务端拒绝未知字段以及 `target`、`item_id`、`k` 等历史 HTTP 别名，避免 DTO 与 API
再次独立演进。

认证 actor 仍只来自 `RequestSecurityContext.auth.actor`。`security` 不接收请求体输入，HTTP
认证中间件生成可信上下文后以关键字参数注入同名 API；API 再以公开参数中的 `scope`、
`selector.scope`、`spec.org/space` 等业务目标完成鉴权与审计。成功返回值不再转换成
`{ok, op, ...}`，而是按数据类字段、枚举值和 ISO 8601 时间递归序列化。

同步 API 直接调用；`add_async` / `batch_add_async` 按协程契约等待完成并序列化原返回值，
不转成新的任务模型。`evolve` / `submit_ingest` 保留任务语义，是因为 API 本身就返回任务
标识或提交结果，而不是 HTTP 根据同步/异步重新解释。

CLI 命令和 `--参数名` 直接从 API 签名生成，所有对象使用与 HTTP 相同的 JSON 结构，
不再转换旧参数或还原旧返回 envelope。本地 CLI 经受控认证入口直接调用 API，
远程 CLI 原样发送同名 HTTP 请求。两者共用 `core/api_contract.py`，以及
`core/error_response.py` 的领域错误映射。本地开发认证须显式使用 `--auth-mode dev`，
不会根据业务 scope 推导身份。MCP 手写工具将同名参数透传通用 API 契约；仅历史进程内
调用方的 flat 输入保留 `core/legacy_request_adapter.py` 与 shared handler。

### 11. list 升级为正式数据面接口

`bootstrap` 表面已有 `list` verb，但此前接口层没有正式 `MemoryAPI.list(...)`，
容易让不同接入形态各自实现枚举逻辑，甚至把“surface 直扫 KV”误读成长期架构。
参考 mem1.0 `list_memories(user_id, scope_id, offset, limit, mem_types)` 的核心语义，
本层把 list 收口到统一 API：

当前默认实现的职责链是
`MemoryAPI.list -> MemoryEngine.list_with_permission_contexts -> KVStore.list`。
`KVStore.list` 在完整 `Scope` 内完成 `/memory/` MemoryUnit 的类型/FilterExpr 过滤、精确
计数、稳定排序和分页；Engine 只反序列化当前页并生成权限上下文。

```python
def list(
    self,
    scope: Scope,
    *,
    security: RequestSecurityContext,
    offset: int = 0,
    limit: int = 100,
    memory_types: list[str] | None = None,
    extensions: dict[str, Any] | None = None,
    filters: FilterExpr | list[FilterClause] | dict | None = None,
) -> MemoryListResult:
    ...
```

设计目标：

- `MemoryAPI.list` 做 READ 鉴权、入口审计和参数委托。
- `MemoryEngine.list` 校验分页参数并把查询参数完整委托 `KVStore.list`。
- HTTP / CLI / MCP 直接调用 `MemoryAPI.list`；历史调用方的 `handler._list` 仍委托
  `srv.api.list(...)`，不再直连 KV。
- 返回范围只包含 `/memory/` 前缀的已建索引 `MemoryUnit`，不返回 `/messages/` 下的 infer 原文缓存。
- list 是范围枚举，不走 `MemoryPipeline`；pipeline 仍只负责构建/查询组件绑定。

API 层权限上下文：

- 未传 `memory_types`：构造一次 `PermissionContext(resource_type="memory_list")`，按普通 READ 鉴权。
- 显式传一个或多个类型：按清洗去重后的类型列表逐个构造
  `PermissionContext(resource_type="memory_list", memory_type=<type>)`，全部通过才委托 Engine。
- 这样 `RoutingPermissionManager(route_key="memory_type")` 可以让不同记忆类型使用不同权限逻辑，
  且多类型请求不会绕过更严格的类型策略。

KV 层列表语义：

- 校验 `offset >= 0`、`limit > 0`。
- `KVStore.list` 只加载 `/memory/` 记录。
- `memory_types` 过滤优先读取 `unit.system_metadata["memory_type"]`，缺省退回 `unit.tier.value`。
- 按 `unit.temporal.t_ingest` 倒序返回，`unit.id` 作为稳定次级排序键。
- 返回当前页 `items`；响应中的 `count` 是过滤后的分页前总数。

legacy handler payload 兼容（仅历史进程内调用方，不适用于 HTTP / CLI / MCP）：

| 字段 | 语义 |
|---|---|
| `tenant_id` + `scope` | target scope |
| `actor_*` | HTTP / CLI 拒绝；仅保留为 legacy dispatch 调用的兼容输入，不能作为新入口的身份来源 |
| `offset` | 非负整数，默认 0 |
| `limit` | 正整数，默认 100 |
| `memory_types` / `mem_types` / `memory_type` | 记忆类型过滤；可为字符串列表，或逗号分隔字符串 |

拒绝的方案：

- **handler 继续直扫 KV**：绕开 API 鉴权/审计，也会让 SDK/MCP/HTTP 的 list 语义分裂。
- **复用 search 返回全量**：会混淆“相关性检索”和“范围枚举”，并受到召回通道、top_k、阈值和披露策略影响。
- **list 支持跨 scope**：枚举多个 scope 属于治理/管理能力，不放进普通数据面读接口。
- **只用 tier 命名过滤参数**：mem1.0 是 `mem_types`，本层选择更中性的 `memory_types`；
  handler 接受 `mem_types` 与 `memory_type` 作为兼容别名。

验证覆盖：

- `tests/unit/api/test_memory_api_list.py`：分页、`memory_types` 过滤、scope 隔离、`/messages/` 不外泄、
  非法 offset/limit、单一/多值 memory_type 权限路由。
- `tests/unit/api/test_dispatch_management_compat.py`：bootstrap `list` 委托 `MemoryAPI.list`，
  以及 handler 对 offset/limit/memory_types 的入参校验。

#### 11.1 List 自定义参数、过滤与结果总数增量设计（2026-07-30，已实现）

List 需要在“按 Scope 枚举”基础上支持调用方自定义参数和结构化过滤，同时返回过滤后的
结果总数。目标接口调整为：

```python
@dataclass
class MemoryListResult:
    items: list[MemoryUnit] = field(default_factory=list)
    count: int = 0


def list(
    self,
    scope: Scope,
    *,
    security: RequestSecurityContext,
    offset: int = 0,
    limit: int = 100,
    memory_types: list[str] | None = None,
    extensions: dict[str, Any] | None = None,
    filters: FilterExpr | list[FilterClause] | dict | None = None,
) -> MemoryListResult:
    ...
```

Python API 使用 `filters` 作为规范参数名，与 `search` 保持一致；bootstrap payload 以
`filters` 为规范字段，同时兼容调用方使用单数 `filter`。两者同时出现时拒绝请求，避免
静默选择其中一份条件。

`extensions` 的契约与 `RetrievalQuery.extensions` 一致：

- 类型为 `dict[str, Any]`；API 边界只复制外层字典并原样透传值，避免调用方后续修改
  原字典影响正在执行的请求；内核不得隐式调用 `str()`。
- 内核默认实现不解释业务 key，必须沿
  `MemoryAPI -> MemoryEngine -> KVStore.list` 完整透传；自定义 Engine 或 KV
  后端可按约定消费，未知 key 不报错。
- `extensions` 不得改变 `scope`、绕过权限或覆盖系统过滤谓词。权限上下文构建只
  解释 `PermissionManager.routing_fields()` 声明的路由键（extensions 优先、filter
  等值兜底，与 search 同一口径）；其余扩展值对权限层**不透明**——既不进
  `PermissionContext.metadata`，也不被 `str()`，调用方无法借扩展键向鉴权入参
  塞入任意判定依据。参与权限路由的键，API 必须像 search 一样把对应路由值回注为
  系统等值过滤条件，并与用户 filters 做外层 `AND`，确保“按什么条件授权，就只
  列出什么范围的数据”。
- `None` 与空字典都表示没有自定义参数。非字典输入在 API/handler 边界抛
  `ValidationError`，不静默丢弃。

`filters` 复用 retrieval 的完整过滤契约：

- 接受单个 `FilterClause`、`FilterExpr` 树、旧式 `list[FilterClause]` 和 dict DSL；
  在 API 边界统一通过 `normalize` 转成 `FilterExpr | None`。
- 支持 `EQ/NE/IN/NOT_IN/GT/GTE/LT/LTE/CONTAINS` 以及 `AND/OR/NOT`。
- Scope 是独立的强隔离轴，`org/space/user/agent/session` 不允许放入 filters；
  用户过滤只能进一步收窄已鉴权的 target Scope，不能扩大查询范围。
- `memory_types` 保留为兼容快捷参数，与 filters 是 `AND` 关系；类型匹配仍优先读取
  `unit.system_metadata["memory_type"]`，缺省退回 `unit.tier.value`。
- 规范化后的 filters、`memory_types`、`extensions`、`offset` 和 `limit` 必须由 Engine
  原样下推 KV 查询契约；过滤必须在存储适配器内部先于排序、`offset` 和 `limit` 执行，
  禁止 Engine 先取一页再做后置过滤。

通用 `KVStore.scan(scope, prefix)` 是无业务语义的字节扫描能力，供 lifecycle、
offboarding 和兼容代码使用；不能直接在该方法上堆叠 MemoryUnit 过滤参数。KV 契约新增
面向 `/memory/` 真源的结构化查询：

```python
@dataclass
class KVMemoryListResult:
    entries: list[tuple[str, bytes]] = field(default_factory=list)
    count: int = 0


class KVStore:
    def list(
        self,
        scope: Scope,
        *,
        offset: int = 0,
        limit: int = 100,
        memory_types: list[str] | None = None,
        filters: FilterExpr | None = None,
        extensions: dict[str, str] | None = None,
    ) -> KVMemoryListResult:
        ...
```

参数传递规则：

- API 对 `extensions` 做防御性复制和字符串值规范化，对 filters 做 AST 规范化。
- Engine 校验分页参数后，以同名 keyword 参数直接调用 `KVStore.list`。
- KV 实现将 `memory_types/filters/extensions` 视为只读参数；需要异步保存或跨请求缓存时
  自行复制。
- `KVMemoryListResult` 由同一次存储查询返回当前页 entries 和分页前 count，保证两者基于
  相同的数据状态。

`KVStore.list` 只查询 `MEMORY_KEY_PREFIX` 下由 `memory_codec.dumps` 写入的 MemoryUnit，
不包含 `/messages/` 或其他普通 KV 记录。各 KV 实现必须保证：

- 在完整 Scope 内执行查询，不能跨 Scope/Space。
- 返回的 `entries` 已完成 filters、memory_types、稳定排序和分页。
- `count` 是同一查询条件下的分页前精确总数。
- `extensions` 完整到达后端；默认后端可以不解释未知 key，但不能在 Engine 层提前丢弃。
- 原生支持 JSON/metadata 查询和 count 的后端可直接下推；不支持的内存、加密或简单
  key-value 后端在自身适配器内执行“枚举、解码、过滤、计数、排序、分页”兼容回退。
- `EncryptedKVStore` 不能把 MemoryUnit filters 直接下推到密文 raw KV；它必须先解密再执行
  兼容回退，或者依赖不泄露敏感值的独立可查询 metadata sidecar。无 sidecar 时不能用密文
  条数近似过滤后 count。

新增 `KVStore.list` 是抽象接口变更，当前所有 KV 实现都必须同步修改，不能只在
默认 `memory` 后端实现：

| KV 实现 | `list` 首版策略 | 约束 |
|---|---|---|
| `InMemoryKVStore` | 在目标 Scope 的 `/memory/` entries 上解码并使用公共 MemoryUnit filter evaluator，再精确计数、排序、分页 | 不得依赖 dict 遍历顺序 |
| `SQLiteKVStore` | 当前 bytes schema 使用公共 evaluator 回退；先按 Scope 和 `/memory/` 前缀取值，再解码、过滤、计数、排序、分页 | 不拼接 FilterExpr SQL；后续 schema 支持 JSON 查询后再单独增加原生下推 |
| `RedisKVStore` | 普通 Redis bytes 模式没有通用 metadata query，首版按 namespaced `/memory/` key 扫描并使用公共 evaluator；将来启用 RedisJSON/搜索索引时可增加方言编译器 | 不得把不同 Scope 的 key 混入候选 |
| `EncryptedKVStore` | 先取得并解密目标 Scope 的 `/memory/` entries，再使用公共 evaluator；若未来有安全 metadata sidecar 才允许原生下推 | filters/extensions 不能直接委托给看不到明文的 raw KV |

`extensions` 必须传到以上每个实现。默认实现忽略未知 key；某实现声明并消费自定义 key 时，
必须在该实现的配置/文档中定义语义，不允许不同后端对同名 key 给出相反含义。

FilterExpr 到“KV 可执行条件”的转换不能是一份固定查询字符串，因为各后端没有共同查询
语言。可复用边界分成三层：

1. **公共 AST 与校验**：继续由 `common.type_def.filter.normalize` 负责，把单 clause、旧 list
   和 dict DSL 收口成合法的 `FilterExpr | None`。
2. **公共树遍历**：复用 `common.type_def.filter.evaluate` 递归处理 `AND/OR/NOT`。
3. **公共 MemoryUnit 求值**：`matches_memory_unit(unit, expr)` 统一字段投影和叶子比较；
   当前 memory/sqlite/redis/encrypted 四个实现都用该兼容路径。后续后端如需原生下推，
   由各自方言编译 FilterExpr，不改变 `KVStore.list` 契约。

公共 `matches_memory_unit` 已从 retrieval UnitReader 的字段投影和叶子比较逻辑中提取，
统一 `tags/tier/source/lifecycle/unit_id/t_event/t_valid/t_invalid/metadata.*` 的取值、缺值、
集合和类型比较语义。Retrieval 真源复核与 KV 扫描回退都调用它，禁止各自复制一套比较逻辑。
“树形结构遍历”和“MemoryUnit 过滤语义”可以通用；“如何表达为 SQL、Milvus 字符串或
Elasticsearch DSL”必须由方言适配，不能伪装成跨后端通用查询语句。

`CloudEngine` 与 `InMemoryEngine` 的 List 能力必须对齐：

- `list`、`list_with_permission_contexts` 接受完全相同的
  `offset/limit/memory_types/extensions/filters`，返回相同的 items/count 语义。
- 两个 Engine 都直接调用同一个 `KVStore.list` 契约，不允许一个下推 KV、另一个
  在 Engine 内全量扫描。
- 两者都只反序列化 KV 返回的当前页 entries，并从同一批 MemoryUnit 构造逐项
  PermissionContext，避免 items 与鉴权上下文来自两次查询。
- `offset/limit` 校验、空 filters/extensions、稳定排序、count 和异常语义完全一致；公共
  逻辑提取到 Engine 共享 helper，两个实现不复制 `_list_page`。
- 唯一允许的能力差异是既有部署边界：`InMemoryEngine` 继续拒绝非空 `scope.space`，
  `CloudEngine` 支持命名 Space。该差异不改变 List 查询、过滤和返回协议。

默认执行顺序固定为：

```text
MemoryAPI
  -> 规范化 extensions/filters，完成请求级 READ 鉴权
  -> MemoryEngine 校验分页参数，不解释、复制或丢弃查询参数
  -> KVStore.list(
       scope,
       offset=offset,
       limit=limit,
       memory_types=memory_types,
       filters=filters,
       extensions=extensions,
     )
       -> memory_types AND filters
       -> count = len(全部匹配结果)
       -> t_ingest DESC, id DESC 稳定排序
       -> entries = matches[offset:offset + limit]
  -> Engine 只反序列化当前页 entries，生成 MemoryUnit + PermissionContext
  -> API 对当前页实际 MemoryUnit 二次 READ 鉴权
  -> MemoryListResult(items, count)
```

`MemoryListResult.count` 表示同一 Scope 下同时满足 `memory_types` 和 `filters` 的**分页前
总数**，不受 `offset/limit` 影响；本页数量由 `len(result.items)` 得到。bootstrap 响应中的
`count` 同步改为该总数，`items` 仍只包含当前页。请求级鉴权未通过时不得执行枚举或返回
count；实际资源二次鉴权未通过时整个请求失败，不返回部分 items 或可推断未授权数据规模的
count。

这一阶段继续以 KV 真源查询保证语义正确，不复用 search：list 是确定性范围枚举，不应受
相关性、召回通道、阈值、top-k 或披露策略影响。简单 KV 后端的兼容回退仍需扫描 Scope
下全部 `/memory/` 记录，复杂度为 O(N)，但扫描职责封装在 KV 适配器内，Engine 始终使用
同一个 `list` 契约。生产后端应在分页前完整下推 FilterExpr 并使用原生 count；
不能用“先取 limit 条再过滤/计数”的近似实现替代精确语义。

拒绝的方案：

- **继续返回裸 `list[MemoryUnit]`，另加 count 接口**：同一过滤条件会执行两次，数据在两次
  调用间变化时 items 与 count 不一致。
- **让 `count = len(items)`**：这是本页大小，不是调用方要求的符合条件总数。
- **先分页再过滤**：会造成空页、漏项和错误总数。
- **直接扩展通用 `KVStore.scan`**：该方法还承担 lifecycle/offboarding 的无业务语义字节
  枚举；强塞 MemoryUnit filters 会污染通用契约。新增专用 `list`，但参数和
  执行职责仍完整下推 KV 层。
- **Engine 全量读取后自行过滤**：能实现功能但 extensions 到不了自定义 KV，生产后端也
  无法使用原生 metadata filter/count，且所有 Engine 都会重复扫描逻辑。
- **复用 search 实现过滤 List**：会把确定性枚举错误地绑定到相关性检索语义。

验证覆盖：

- `extensions` 逐层透传、自定义 Engine/KV 可见、非字典输入拒绝且输入字典不被修改。
- dict DSL 与完整 FilterExpr 的各算子/逻辑组合，以及非法 Scope filter 拒绝。
- `memory_types AND filters`、过滤后再分页、稳定排序和 `/messages/` 不外泄。
- `count` 为分页前精确总数，空结果为 0，超出 offset 时 items 为空但 count 保持不变。
- filters/extensions 权限路由值与系统过滤绑定，当前页逐条二次鉴权仍然生效。
- 相同 unit id 在不同 Scope/Space 下的过滤和计数互不影响。
- Engine/KV 记录调用断言 offset/limit/memory_types/filters/extensions 完整透传。
- `memory/sqlite/redis/encrypted` 四个实现运行同一组 `list` 契约测试，覆盖 Scope 隔离和
  encrypted 解密后过滤。
- 公共 FilterExpr truth table 继续由 common/retrieval 单测覆盖；KV list 直接复用同一
  `matches_memory_unit`。
- `CloudEngine` 与默认 `InMemoryEngine` 分别覆盖过滤、extensions 透传、分页和 count；
  命名 Space 仍只由 CloudEngine 支持。

---

## 拒绝的方案

- **`security` 作为位置参数**：被拒。安全上下文必须与 target `scope` 保持不同的类型和
  参数角色；除 `check_write` 的历史兼容位置外统一强制 keyword-only，避免调用处误传或丢失
  认证信息。
- **Context 对象下沉进内核**：被拒。Context 是接口层的打包容器，下沉会让内核耦合「调用形态」；改为边界拆包，scope 独立下推，extensions 中的约定 key 由 API 边界解释，其余 extensions 透传。
- **接口层承担编排**：被拒。api 层只做 PEP + 参数装配 + 审计，所有编排（add 的规约/索引、search 的多路召回/融合/披露、evolve 的阶段调度）留在 `jiuwen_memory/control` 与各算子层，保证入口薄、可替换接入形态。
- **管理面也走 MemoryEngine**：被拒。engine 聚焦数据面；任务/策略/治理/授权直达对应控制算子，避免 engine 变成「什么都转发」的上帝对象。
- **同步实现整套内核**：被拒。内核选异步（适配 HTTP/MCP 高并发），同步入口用 `asyncio.run` 桥接；避免维护同步/异步两份实现导致语义漂移。
- **admin/全局 audit 按调用方自身 scope 鉴权**：被拒。这类操作无具体 target scope，按自身 scope 判权会让任意用户都「对自己有权」从而绕过管理面；改用根 scope 闸门统一表达管理员权限。
- **隐式按字段名共享装配依赖**：被拒（随 config/factory 重构）。共享改为「显式具名 + 引用」，`build_kernel` 用默认上下文复刻共享拓扑，用户只覆盖差异。

---

## 验证

- 历史基线：`pytest tests/unit/api` 全绿（exit 0）。
  - `test_build_kernel_config`：装配路径——默认上下文、用户 config 合并覆盖、`build_named` 具名共享、顶层名校验、kv 注入。
  - `test_search_context`：Context 边界拆包（scope、extensions 约定 key、其余 extensions）与 search 端到端。
- 鉴权/审计语义随控制层 `tests/unit/control/` 一并回归（PEP 在接口层，闸门行为在 `allow_all` 与真实 PermissionManager 下分别覆盖）。
- list 增量：API、handler、CloudEngine、四个 KV 实现、公共过滤求值相关单测通过；
  ruff、compileall 与 `git diff --check` 通过。
- HTTP / CLI 同名契约：`tests/unit/jiuwen_memory_entry/test_api_contract.py`、
  `test_http_server_security.py`、`test_cli.py` 覆盖全部方法与参数、嵌套对象和默认值、
  原返回值、未知/身份字段拒绝、认证上下文清理及本地/HTTP 调用。
- legacy dispatch 的 `target` 归一化、space 别名冲突与 `DispatchRequest` 边界由
  `tests/unit/jiuwen_memory_entry/test_handler.py` 保留覆盖，不再描述为 HTTP 兼容契约。

---

## 已知遗留

- **摄入取消不保证远端请求立即终止**：内置视频路径在 ASR 分片、视频模型调用及应用层
  重试前后检查同一任务取消信号；取消后不再发送下一分片或发起下一次视频模型调用，
  DashScope 上传/查询重试与轮询等待也会响应取消。当前已经进入的同步模型请求、SDK
  内部自动重试和 ffmpeg 调用仍允许收尾；本地停止轮询不代表远端任务停止计算或计费。
  第三方插件未接入检查点时仍以插件调用返回为边界。取消不回滚写入。
  legacy handler 只兼容状态展示，不新增取消动词；
  取消统一使用公开 job_cancel（HTTP / CLI / MCP / SDK）。

- **同步方法在活动事件循环内可用，但会阻塞该 loop**：`add`/`search`/… 内部走 `run_coro_sync`——无活动 loop 时等价 `asyncio.run`；活动 loop 内改在独立守护线程建一次性 loop 执行协程，调用线程同步等到协程结束，因此不再抛 `RuntimeError: asyncio.run() cannot be called from a running event loop`（Issue #378）。代价是该 loop 在此期间停摆，协程若依赖这个被占住的 loop 推进则互相等待；不设硬超时，避免在写入途中取消留下半写状态。异步调用方仍应优先 `add_async` 等协程入口或 `asyncio.to_thread`。`LoopRunner` 自有 loop 线程内例外，直接抛 `RuntimeError`；判定按「线程是否自有 loop」整体拒绝，不区分桥接协程是否真依赖该 loop（保守方向，避免同线程检查被桥接线程掩盖）。
- **security 不下沉 = 下游信任 target**：鉴权只在接口层做一次，下游算子信任传入的 target scope；若未来出现「下游需二次校验」的场景，需要显式传递鉴权上下文。
- **默认装配是本地 SQLite owner-only ACL**：`assemble()` 默认 `permission=sqlite(db_path=":memory:")`，owner 访问自己的 target scope 默认放行，同租户跨 scope 默认拒绝；测试或开发若要完全放行需显式装配 `allow_all`。
- **管理面闸门粒度粗**：admin/全局 audit 统一走根 scope，尚无更细的「按策略键/按 layer」分权；待真实 RBAC 后端细化。
