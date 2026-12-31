# S11 — 跨 Agent 接入、关系扩展与任务接续契约

## 元信息

| 项 | 值 |
| --- | --- |
| 状态 | 2026-11-05 设计修订已实现：两档模式、接续参数并入 `add`/`batch_add`/`search`、关系真源改存 Registry KV、`list` 过滤下推、接口改名与删减；2026-11-24 增加参与 Agent 自绑定与凭自身有效绑定关闭任务的权限；2026-12-03 本机 MCP 固定使用安装项目 Scope，不再让 Agent 填写；2026-12-30 本机 MCP 将普通记忆与任务接续拆成五工具并在桥入口校验参数，`task_search` 支持只凭 `task_id` 读取任务背景，`task_add` 的 `unknown` 回执通过同事件键精确查询自动核对恢复，多个 unit 必须具备 `_part`/`_parts` 并按分片完整还原后恢复；事件恢复只认 `continuity_operation_id`、不保留旧 `continuity_event` 幂等键格式。剩余实现差距见 [F11 12.2](../features/construction/F11-role-memory.md#122-实现差距)。真实产品 G0 联调、外部 Agent 记忆统一导入与真实存量验收待完成 |
| 关联模块 | jiuwen_memory_adapter/、jiuwen_memory_entry/、jiuwen_memory/api/、jiuwen_memory/control/、jiuwen_memory/common/、jiuwen_memory/storage/ |
| 最近一次修订日期 | 2026-12-31 |
| 关联特性文档 | [F11-role-memory](../features/construction/F11-role-memory.md) |
| 关联规约 | [S02](S02-memory-api.md)、[S03](S03-control.md)、[S04](S04-retrieval.md)、[S06](S06-storage.md)、[S07](S07-common.md)、[S09](S09-plugin-development.md) |

## 范围 / 边界

### Swarm LocalService 生命周期

Swarm Worker 可通过 `jiuwen_memory_entry.local.swarm.SwarmLocalService(home)` 启动并持有
专属实例。`start(timeout=...)` 不接管已运行的服务；内部所有权栈只用于该 Worker。
`request_stop()` 释放所有权锁，`closed_status()` 非阻塞核对，`close(timeout=...)` 有界等待。
超时后通过原始进程句柄强杀仍存活的托管子进程并等待退出，返回 killed。进程已退出且无确认时返回 unconfirmed。
启动仍在进行时，`closed_status()` 返回 `None`，即使此时尚未登记子进程句柄。
启动已经结束且从未创建子进程时，关闭可直接返回 `closed` 和空的 `pending`。
已登记的子进程全部退出但未取得本次启动确认时，关闭返回 `unconfirmed`，即使退出码为 0。
清理成功要求原始子进程已退出、服务锁已释放，且 `swarm-result.json` 的 generation 和
instance_nonce 与该句柄一致，state 为 closed、pending 为空；failed 或未完成项不报告成功。
底层 `ensure_service(..., swarm_worker=stack, swarm_process=callback)` 可向宿主提供原始
子进程句柄。启动期间即登记锁释放回调，失败与取消不会将服务转为无主的独立实例。

Provider 的 Local 连接支持可选 `local_home`；缺省仍按既有环境解析服务目录。
Provider.shutdown 只释放本客户端租约和连接，关闭期间不再自动重连。
Swarm 没有启动并托管的实例由原宿主管理，Swarm 不停止它，也不据裸 PID 终止进程。

#### 0.2.2 文档记忆兼容

专用服务将同一 Swarm 数据目录中的 0.2.2 `managed-http` 库合并到 `memory/agent-memory`。Local 库已有记忆、已有空间权限或此前已原地绑定均支持迁移。禁止调用推理改写记忆。合并校验成功后清理旧目录，失败时保留来源。流程见 [F17 D12](../features/construction/F17-local-memory-service.md)。
共享经验按稳定 ID 合并，正文与配套元数据一起校验，迁入项目空间并保持空间级归属。旧个人 HTTP 的 Portal 配置与配套密钥仅私有归档，不覆盖 Local 的生效配置。

迁移以唯一的 Swarm 安装身份和项目空间为目标，文档、团队成员关系、任务和后续读写共用该身份。不得覆盖现有成员权限或重新激活已离开的成员。

### 数据接口边界

规定三方接入需要提供的认证、事件、任务绑定、历史导入与回写语义，以及 agent-memory 负责的任务登记、职责关系扩展和结构化视图。本规约定义跨模块边界；接续能力以**可选参数**扩展 `add` / `batch_add`（`continuity`）与 `search`（`duty` / `task_id` / `anchor` / `view_budget`），参数缺省时两者行为与改动前完全一致；`get` 签名不变。专用入口只保留任务登记（`continuity_task`）、关系登记（`continuity_relation`）、核对恢复（`continuity_recover`）与治理（`quarantine_source` / `release_source`）。不规定产品内部任务系统，不提供通用工作流或自动执行锁，不提供跨空间发布与增量同步游标。

首版从已保存记录恢复任务背景，前任可以离线；不要求交接单或接收确认。多个授权参与者可贡献记录，本规约不定义执行所有权或外部任务锁。

## 不变量

1. 调用身份来自认证链，`product`、职责名称、会话 ID 和业务字段均不能替代认证。每个连接配置映射到可信主体及连接标识；绑定标识不是访问令牌。
2. 全局任务属于一个组织内的项目空间。任务绑定和来源引用不授予原记忆访问权限，所有读取仍按真实 Scope 判权。
3. 本地会话是上下文，不与全局任务简单等同。一任务可关联多个会话；同一会话涉及多任务时必须显式选择绑定或事件范围，不按标题或时钟自动合并。
4. TaskRegistry 是任务 ID、绑定及背景引用的唯一真源；客户端缓存、记忆摘要和产品侧任务列表都不能覆盖登记结果。
5. 职责只选择关系扩展策略，不授予权限；图路径不自动证明结论，关系类型/方向必须明确，共现不能冒充因果。
6. 旧 MemoryUnit 只要有合法 Scope、ID 且可读，就可被精确引用；职责标签、task_id 和向量索引不是引用资格的前提。
7. 视图中的未知、缺证和部分失败必须结构化表达；空列表不等于完成检查。受限记录的身份、数量或 Scope 不得借缺口说明泄露。
8. 登记状态更新和回执要先持久化再返回成功。普通聊天的 best-effort 写入不能作为可靠写入确认。
9. 角色入口与其他公开方法一样向 PEP 传递完整 `RequestSecurityContext`，先验证来源、时效和凭据撤销状态；不能只传 actor。项目空间成员授权由 `space_aware` Authorizer 执行。
10. 角色入口沿用同步 MemoryAPI 契约；异步宿主通过工作线程调用（MCP 已如此接线）。关系修订和恢复判权使用已读取的关系记录与端点 MemoryUnit 的同一快照，不为判权额外读取另一版本。
11. 接续能力分两档：`continuity`（接续模式，不需要图存储）与 `role`（角色模式，需要图存储）。档位由配置显式声明，运行期不自动升降档；接续模式下不得伪装具备关系扩展（见[模式与能力矩阵](#模式与能力矩阵)）。

## 模式与能力矩阵

两档是叠加关系而不是二选一：角色模式包含接续模式的全部能力（多 Agent 接续），另加关系登记与按职责展开。下文标注"角色模式"的能力只在 `mode: role` 下可用。

配置键 `continuity.default.params.mode` 取 `continuity` 或 `role`，**必填**；出现 `continuity` 命名空间而缺 `mode` 时启动失败。

- **接续模式（continuity）**：任务登记、可靠写入（含历史导入）、任务背景检索、来源治理、可选派生构建。不需要图存储。若同时配置了 `graph_store`、`relation_index_builder`、`role_view`、`relation_associator`、`conflict_resolver`、`relation_types*`、`duty_policies*`，启动时忽略并输出一次 warning，列出被忽略的键。
- **角色模式（role）**：接续模式全部能力 ＋ 关系登记、职责扩展、证据图投影、关系覆盖清单、可选候选关系发现与冲突消解。缺 `graph_store`、后端不支持有向邻接查询或条件投影、或缺 `role_view` 时启动失败；`graph_store` 必须是显式配置——默认 `graph_store` 是易失内存图，装配期不校验就等于让关系投影在重启后静默消失。仅在显式声明 `allow_ephemeral_graph=true`（明确接受易失图）时允许省略；该开关只影响图，Registry 的持久性与单写者约束不受影响（`allow_ephemeral` 仍是 Registry 侧开关，语义不变：允许易失 Registry 并放弃单写锁，仅用于测试）。

| 能力 | continuity × 普通写入 | continuity × 文档模式 | role × 普通写入 | role × 文档模式 |
| --- | --- | --- | --- | --- |
| 任务登记 / 绑定（`continuity_task`） | ✓ | ✓ | ✓ | ✓ |
| 可靠写入（`add` / `batch_add` 的 `continuity` 参数） | ✓ | ✓ | ✓ | ✓ |
| 任务背景检索（`search` + `task_id`） | ✓ | ✓ | ✓ | ✓ |
| 来源隔离 / 解除 | ✓ | ✓ | ✓ | ✓ |
| 派生构建 | 可选 | ✗（无精确元数据查询，配置即启动失败） | 可选 | ✗（同左） |
| 关系登记（`continuity_relation`） | ✗ `UnsupportedCapabilityError` | ✗ | ✓ | ✓（关系真源在 KV，不受文档模式影响） |
| 职责扩展（`search` + 非 general `duty` / `anchor`） | 降级：普通结果 ＋ 非阻断 gap | 同左 | ✓ | ✓ |
| 候选关系发现 / 冲突消解 | ✗ | ✗ | 可选 | 可选 |

接续模式下 `search` 带非 general `duty` 或带 `anchor` 时不抛错：返回正常的任务背景与语义检索结果，`gaps` 追加非阻断 `relation_expansion_disabled`，`view_meta.mode="continuity"`。仅关系的入口（`continuity_relation`、`continuity_recover(kind=relation)`）返回 `UnsupportedCapabilityError`。MCP、JiuwenSwarm provider 与远程桥在接续模式下不注册 `continuity_relation` 工具；服务端能力发现返回 `continuity_mode`。

## 数据结构

本节给出字段级定义，含义、用法和示例见 [F11 第 5 节](../features/construction/F11-role-memory.md#5-数据结构)，两处小标题同名。公开 DTO 定义在 `jiuwen_memory/common/type_def/continuity.py`，经 `jiuwen_memory.api` 重导出；标为"内部"的结构是持久控制记录，不是公开 DTO，KV 路径为 `/continuity/{tasks,events,relations}/<key>` 与 `/continuity/coverage/relations`。

### `MemoryRef`

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `scope` | Scope（org / space / user / agent / session 五个字符串） | 必填 | 原记忆的真实五维 Scope |
| `unit_id` | string | 必填 | 实际 MemoryUnit ID，非空；不把 `/messages/` 原始来源 ID 冒充 unit ID |
| `content_digest` | string | 必填 | 64 位小写十六进制 SHA-256 |

摘要输入为 `segments` 的有序列表，每段仅含 content、assets（保留顺序）和 source 的枚举值；封装成键为 segments 的 JSON 对象，按键排序、无额外空白、保留 Unicode 字符而不做规范化，以 UTF-8 编码后计算 SHA-256。层级摘要、向量、生命周期和授权信息不入摘要，这些状态在每次读取时另行核验。旧记录不需先增加字段，首次关联时由服务端读取并计算摘要。读取时摘要不匹配报 `ConflictError`；被引用单元非 active 或不在有效时间内同样拒绝。

### `TaskRequest`

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `operation` | string | 必填 | create / get / find / bind / unbind / attach / close |
| `request_id` | string | `""` | 除 get、find 外必填；同键重试须内容一致 |
| `task_id` | string | `""` | create 由服务端生成；其他定点操作必填 |
| `expected_revision` | int | `0` | 非负；create 用 0 |
| `connector_id` | string | `""` | bind、find 使用；须是已配置连接 |
| `context_id` | string | `""` | bind、find 使用 |
| `context_source` | string | `"native"` | native / adapter |
| `binding_id` | string | `""` | unbind 指定要撤销的绑定；非创建者 close 时必须指定自己在该任务上的有效绑定 |
| `background` | MemoryRef[] | `[]` | 随 owner 变更登记的背景引用，提交前逐个读取校验；非创建者 bind/unbind/close 不得携带 |
| `required` | bool | `true` | 本次 background 是否为必需证据 |
| `reason` | string | `""` | 解绑原因 |
| `title` | string | `""` | create 登记任务标题；创建者 bind 可补齐旧记录空标题，不覆盖非空值；非创建者 bind/unbind/close 不得携带 |
| `description` | string | `""` | create 登记说明；创建者 bind 可补齐空说明；非创建者 bind/unbind/close 不得携带 |
| `parent_task_id` | string 或 null | `null` | 仅 create 使用；父任务须存在于当前项目且调用者具备项目 READ；`continuity_task_parent` 登记为内容轴 READ 入口，与任务查询采用同一项目读取判定 |
| `query` | string 或 null | `null` | find 的可选任务描述查询；精确 binding 无结果时才用 |
| `top_k` | int | `5` | find 描述候选数，范围 1–100；不截断已有上下文的精确结果 |

`find` 的 connector_id/context_id 须成对提供或成对省略。提供时先查开放任务的有效 binding，
有任意精确结果即返回；无结果且 query 非空时才按标题/说明检索开放任务。
仅提供 query 时直接检索描述候选；没有 query 时保留原精确查找行为。
返回 `{tasks: [...]}`，每项包含 task_id、revision、title、description、state、match_type；
match_type 为 context_exact、description_semantic 或 description_bm25；后两者另含 score，
分别为余弦相似度和 BM25 分数，量纲不同，不能跨检索方式直接比较。
两种匹配均排除已关闭任务；关闭任务仍可通过 get 查看。
描述查询未配置 Embedder 时使用 BM25；已配置的 Embedder 调用失败时仍返回原错误，
不静默回退。精确查询不依赖 Embedder。
项目 READ 是任务元数据的读取门槛，候选不会授予背景来源权限。
宿主须让用户确认语义候选后才 bind；切换至尚未绑定的其他任务时使用 query-only 查找。

### TaskRecord 与 Binding（内部）

TaskRecord（`/continuity/tasks/<task_id>`）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `task_id` | string | 由负责人摘要与 create 的 `request_id` 计算 |
| `owner` | string | 创建者身份摘要；owner 管理任务元数据、背景和全部绑定。非 owner 只能使用自己的 connector 自绑定、解绑自身绑定，并凭该任务上的自身有效绑定关闭任务 |
| `revision` | int | 每次变更加一；事件提交关联背景时也递增 |
| `state` | string | open / closed；closed 后拒绝变更和新事件 |
| `title` / `description` | string | 任务标题与说明；历史缺值按空串读取；空描述记录不被自动猜测匹配 |
| `parent_task_id` | string 或 null | 不可变直接父任务；根任务为 null |
| `root_task_id` | string | 根任务为自身 task_id，子任务继承父任务 root_task_id；旧记录缺值按自身 task_id 读取 |
| `bindings` | Binding[] | 见下 |
| `background` | `{ref: MemoryRef, required: bool}[]` | 内部派生关联另存 `derivation_event`、`derivation_build`；按完整关联去重 |
| `receipts` | `{request_id: {digest, revision}}` | 最多 256 条，超出按修订号淘汰最旧；淘汰后的旧修订请求仍因修订号不符被拒绝 |

Binding：`binding_id`（由任务与 bind 的 `request_id` 计算）、`connector_id`、`context_id`、`context_source`、`created_by`、`active`；解绑后增加 `revoked_by`、`revocation_reason`，记录保留。

### `ContinuityWrite`

`add` 与 `BatchWriteItem` 的可选参数 `continuity`，表示"这是一条要可靠登记到任务的事件"。缺省时写入行为与改动前一致。

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `task_id` | string | 必填 | 非空，任务须 open |
| `binding_id` | string | 必填 | 当前有效的绑定 |
| `event_id` | string | 必填 | 在该连接和绑定内稳定，重试复用；幂等键 = 连接、绑定、事件 ID 的摘要（即 `operation_id`） |
| `kind` | string | `"unclassified"` | observation / statement / judgment / result / experience / correction / unclassified |
| `classification_confidence` | string | `"unknown"` | low / high / unknown；low 时 `kind` 强制改为 unclassified |
| `evidence_refs` | MemoryRef[] | `[]` | 写入和重试时逐个核验 |
| `claimed_author` | string 或 null | `null` | 原文声称的作者，不是已认证作者 |
| `context_id` | string 或 null | `null` | 产品会话或上下文 ID |
| `source_locator` | string 或 null | `null` | 原始消息、工具输出或导入文件位置；写入 `MemoryUnit.source_ref` |
| `schema_version` | string | `"continuity-write/1"` | 其他值拒绝 |

字段映射：正文取 `add` 的 `content`；原始时间取 `add` 的 `event_time`（写 `temporal.t_event`），`occurred_at` 保持消息时间（t_message）语义；职责背景取 `tags`（`duty:<id>`），不产生权限；`kind` 写 `continuity_kind`，原始事件统一 `tier=episodic`（不经 classifier 改写）；其余字段由内部写路径注入 `continuity_*` 系统元数据（`continuity_task`、`continuity_binding`、`continuity_event`（业务事件 ID）、`continuity_operation_id`（内部事件幂等键）、`continuity_connector`、`continuity_confidence`、`continuity_evidence_refs`、`continuity_claimed_author`、`continuity_envelope_digest`）。公开调用方不得直接设置 `continuity_*`。

本机 JiuwenSwarm Hook 为新原始事件附加 `source_app`、`project` 和文档 `memory_class`。来源取认证安装，项目取已校验的任务空间；分类限定为 `daily_memory` 或 `long_term_memory`，缺少有效判定时用 `daily_memory`。这些字段随原写入请求冻结并参与请求指纹，重试须原样复用。文档分类不改变任务事件的正文、层级和事件类型。

带 `continuity` 的写入：scope 必须是项目空间（user、agent、session 为空）；连接由认证链解析并核对属于该项目；只有这类写入使用幂等键，普通 `add` 不变。

### `ContinuityEvent`（交换格式）

`ContinuityEvent` 只作为 Adapter 的历史导入交换格式（JSONL 一行一个事件），由适配器或导入工具映射为 `add` / `batch_add` 的参数：`content` → `content`，`occurred_at` → `event_time`，`duty_ids` → `tags`，其余字段 → `ContinuityWrite`。

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `task_id` / `binding_id` / `event_id` | string | 必填 | 同 `ContinuityWrite` |
| `content` | string | 必填 | 非空，不含凭据 |
| `kind` / `classification_confidence` / `evidence_refs` / `claimed_author` / `source_locator` | — | 同 `ContinuityWrite` | 同 `ContinuityWrite` |
| `duty_ids` | string[] | `[]` | 职责背景，不产生权限 |
| `occurred_at` | string 或 null | `null` | RFC 3339，必须带时区；不用于决定全局顺序 |
| `schema_version` | string | `"continuity-event/1"` | 其他值拒绝 |

首版不提供来源内位置（`source_position` / `previous_position`）与增量同步游标，见 construction/F11 §12.3。

### 事件回执（内部）

`/continuity/events/<幂等键>`，幂等键为连接、绑定、事件 ID 的摘要（即返回的 `operation_id`）。

| 字段 | 说明 |
| --- | --- |
| `digest` | 事件全部字段的摘要；同键不同摘要返回冲突 |
| `status` | unknown / partial / committed |
| `refs` | 已保存的正文 MemoryRef 列表 |
| `connector`、`task_id` | 提交时的可信连接与任务 |
| `association_status` | 启用关系发现时：committed / partial |
| `relation_candidates` | 启用关系发现时：已记录的候选关系，重试复用，不重新发现 |
| `build_id`、`build_plan` | 启用派生构建时：构建批次标识和冻结的构建计划 |
| `derived`、`derivation_status`、`derivation_conflicts` | 启用派生构建时：实际输出、派生状态和冲突项 |

返回语义：`add` 返回类型仍为 `list[MemoryUnit]`。committed 时返回本次（或同键重放时已保存的）正文单元；同键异内容返回 `ConflictError`；回执为 unknown 或 partial 时抛 `WriteIncompleteError`（`PartialFailureError` 子类，HTTP 409），携带 `operation_id`、`status`（unknown / partial）、`refs`（已确认保存的 MemoryRef）与 `retry_action`。`partial` 的 `retry_action` 为 `retry_original_write`；`unknown` 通常为 `recover_then_retry`，恢复核对发现分片不完整、分片元数据冲突或摘要/内容不符时为 `recovery_conflict`，没有候选查询能力或零条不能确认不存在时为 `recovery_unavailable`。

提交顺序：先保存 unknown 回执 → 写正文 → 保存引用并转 partial → 把引用加入任务背景并递增修订 → 转 committed。这不是跨记录事务：背景已保存而最终回执未保存时，同键重试复用引用，按值去重补齐背景，不重写正文；任务修订号可能多递增一次。未保存可靠引用时保持 unknown，必须通过恢复接口核对。关系发现失败不撤销已提交事件，只把 `association_status` 置为 partial 并记录不含原文和异常消息的错误类别。

`unknown` 且 `refs=[]` 的同事件键重试不直接重写正文：`query_event` 以 `system_metadata.continuity_operation_id == operation_id` 在当前 Scope 与调用者权限下分页取回全部可见候选 unit，并返回 `EventBodyLookup(units, absence_confirmed)`。查到候选不是“确认存在可重写”，而是只能进入恢复核对：每个 unit 的操作 ID 与信封摘要必须匹配；单个 unit 直接核对正文；多个 unit 必须具备完整、连续的 `_part`/`_parts`，据此排序，缺失、重复、混合或分片总数不符即冲突；只有排序后的分片可按实际切分边界（空串或 `\n\n`）完整还原冻结 envelope 的正文时，才把全部引用补入原回执并按既有路径提交。零条只有 `absence_confirmed=true` 才能证明正文不存在并最多重放一次原写；零条但后端不能确认不存在时保持 `unknown` 并返回 `recovery_unavailable`，不得重写。查询异常保持 `unknown` 并返回 `recover_then_retry`。文档模式可以通过同步影子索引给出正命中，但因其通用元数据查询不保证写后完整，`absence_confirmed` 仍为 `false`，且不影响派生构建对精确能力的判断。已有 `partial` 引用完全沿用原重试逻辑。手工 `continuity_recover(kind=event)` 与自动重试共用同一摘要、排序、内容和引用校验。事件幂等身份只认 `continuity_operation_id`，`continuity_event` 仅承载业务事件 ID。

派生构建：原始事件持久化之后，抽取、去重、巩固和关系发现作为第二阶段。回执另记 `build_id`（事件幂等键 ＋ 构建器与模型版本摘要）、`derivation_status`（pending / committed / partial / failed）、冻结的构建计划，以及 `derived` 列表（每项 `{output_key, ref, action}`，`action` 为 created / reused）。计划持久化前禁止任何派生写入；已有计划则复用、不重新调用模型，没有计划时允许重新生成；同一 `build_id` 只能以"尚无计划"为条件写入一份计划（由单写者 Registry 串行保证）；新构建器或模型版本发起的重建产生新的 `build_id`。created 新建输出在系统元数据带 `continuity_build`、`continuity_output`；reused 保留目标既有标识。核对入口对 created 校验批次、输出标识与计划摘要，对 reused 校验冻结目标引用及其摘要，不接受其他内容版本。恢复规则：created 以 `system_metadata.continuity_output` 在真源上做精确等值查询（不依赖向量或全文索引），查到已存在且摘要一致则采用，否则新建，摘要不一致标冲突；reused 的来源关联以"事件 ＋ 被复用记忆"为键，集合语义。前置能力：写入链须保证系统元数据等值查询写后可读，缺失时不得启用派生构建。首版不提供 updated（原地更新已有记忆），也不依赖 KV CAS 或带期望摘要的条件更新，见 construction/F11 §12.3。`continuity_recover` 另支持 `kind=derivation`（只核对、不写新内容）。零条派生视为 committed；派生记忆来源指向原始事件引用；派生失败不影响原始事件已提交的结论。

### `RelationRecord` 与 `RelationStatus`

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `relation_id` | string | 必填 | 非空，不得以 `continuity:` 开头 |
| `source` / `target` | MemoryRef | 必填 | 不允许自环；修订不能更换 |
| `relation_type` | string | 必填 | 关系目录中已注册的类型；修订不能更换 |
| `revision` | int | `1` | 正整数，须等于 `expected_revision + 1` |
| `status` | RelationStatus | `candidate` | candidate / confirmed / needs_review / revoked；读取时 proposed→candidate、retracted→revoked |
| `evidence_refs` | MemoryRef[] | `[]` | confirmed 时必须非空 |
| `conditions` | string[] | `[]` | verifies 时必须非空 |
| `schema_version` | string | `"memory-relation/1"` | 其他值拒绝 |
| `model_version` | string | `"memory-relations/1"` | 其他值拒绝 |
| `batch_id` | string | `""` | 补建批次，供按批撤回核对 |
| `conflict_kind` | string | `""` | factual / temporal / advisory / 空 |
| `resolution` | string | `""` | prefer_a / prefer_b / both_valid / escalate / defer；仅 contradicts 可填且须有 `resolution_reason`；advisory 不得为 prefer_a / prefer_b |
| `resolution_reason` | string | `""` | 裁决依据说明 |
| `resolution_origin` | string | `""` | 由服务端设置：显式提交裁决为 human，自动策略为 automatic，模型候选为 model_candidate；客户端填写的值不作为信任依据 |
| `resolution_refs` | MemoryRef[] | `[]` | 自动选胜者时依据的正向支持关系（同条件、已确认、带证据的 `supports`）引用；每次使用回查其当前状态，被修订或撤回后裁决失效。`verifies` 只说明做过验证、不编码结果，不能单独作为选胜依据 |

写入主体、时间及关系真实归属由服务端保存。端点的 `continuity_kind` 须在关系类型允许的端点类别内。后续自动修订未提供裁决时，保留此前的人工裁决。

### 关系头与修订历史（内部）

关系真源存于 Registry KV，**不是** MemoryUnit（construction/F11 §4.1 的例外，理由见 §4.1 与第 10 节）。项目 Scope 隔离：

| KV 路径 | 内容 |
| --- | --- |
| `/continuity/relations/<relation_id>` | 关系头：`revision`、`digest`、`payload_digest`、`status`、`connector`、`current` |
| `/continuity/relations/<relation_id>/rev/<n>` | 第 n 修订的完整 RelationRecord，写入后不可变 |

| 关系头字段 | 说明 |
| --- | --- |
| `revision` | 当前修订号 |
| `digest` | 本次请求关系的摘要；同修订同内容重试只补投影 |
| `payload_digest` | 实际落盘的关系内容（含服务端补充的裁决字段）的摘要，供投影核对 |
| `status` | projecting（真源已提交、投影未完成）/ committed |
| `connector` | 提交该修订的可信连接；连接停用或隔离时该关系不可用 |
| `current` | 当前修订完整 RelationRecord（含服务端裁决字段与写入主体、时间） |

写入顺序：先写不可变修订记录，再原子替换关系头（单记录原子替换即真源提交点，不再有 unknown 状态），然后条件投影，投影完成后置 committed。并发沿用单写者 Registry（`claim_single_writer`）与 `expected_revision` 校验，不依赖 KV CAS。

读取判权：调用方对项目 Scope 有 READ，关系两端及证据均可读，提交连接未停用、未隔离。关系不进入普通 `search` / `list` / `get` 的候选集，也不进入 Evolve。

图投影：节点 ID 为 `continuity:memory:` 加 Scope 与 unit ID 的摘要，边 ID 为 `continuity:relation:<relation_id>`，边属性保存 `relation_id` 与 `revision`（不再保存关系 MemoryRef），视图回查 KV 关系头核验当前状态。投影由 `evidence_graph` IndexBuilder 以 RETRIEVAL_ONLY 模式完成；撤回时删除对应边。旧的无前缀投影不再作为角色关系使用，需要重建；存量关系 MemoryUnit 由一次性迁移搬入 KV 并重建投影（F11 12.2）。

### `EvidenceRelation`

内置六类：supports、contradicts、possible_cause_of、verification_method_for、verifies、requires，语义与端点约束见"关系记录与职责扩展契约 / 关系模型"。

### `RelationCatalog`、`RelationTypeSpec`、`TraversalRule`

`RelationTypeSpec`：

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `name` | string | 必填 | 非空，全局唯一 |
| `display_name` | string | 必填 | 展示名 |
| `description` | string | 必填 | 给模型和人工审阅的说明 |
| `direction` | string | `"forward"` | forward / backward / both |
| `symmetric` | bool | `false` | 为 true 时 direction 必须为 both，反之亦然 |
| `transitive` | bool | `false` | 首版有界展开，不做传递闭包 |
| `valid_source_kinds` / `valid_target_kinds` | string[] | 全部类别 | 非空，取自 observation / statement / judgment / result / experience / correction / unclassified / method / plan / action |

`TraversalRule`：

| 字段 | 类型 | 默认值 | 约束 |
| --- | --- | --- | --- |
| `edge_type` | string | 必填 | 已注册的关系类型 |
| `direction` | string | `"both"` | forward / backward / both；forward 对应出边，backward 对应入边 |
| `priority` | int | `1` | 非负，越小越先展开 |
| `max_depth` | int | `2` | 1–4 |

`RelationCatalog` 在装配 `continuity.local` 时由 `relation_types` 与 `duty_policies`（内联字典）或 `relation_types_path` 与 `duty_policies_path`（YAML 文件）构造，同一项不能同时用两种方式。内置六类关系只能覆盖 `display_name`、`description`；职责策略为 `{名称: {traversal: [TraversalRule...], budget: ViewBudget}}`，每个策略强制追加 `TraversalRule("contradicts", "both", 0, 4)` 与 `TraversalRule("requires", "forward", 0, 4)`，配置无法删除或削弱。未知关系名、未知端点类别或策略引用未注册类型时启动失败；运行时不动态注册。`version` 为配置内容摘要，作为视图的 `policy_version`。构建侧与查询侧注入同一实例。

### `Duty`

内置 general、diagnosis、testing、execution，默认展开规则：

| 策略 | 规则 |
| --- | --- |
| general | 所有已注册类型，both |
| diagnosis | possible_cause_of both；supports backward |
| testing | verification_method_for backward；verifies backward |
| execution | requires forward；verifies backward |

查询 `duty` 为一个策略名，或去重后 1–4 个策略名的列表，可取配置新增的策略名；任一未注册返回 `ValidationError`，不静默忽略。业务 `duty_ids` 与经验适用职责可多值，查询 duty 只选择遍历策略，不是业务身份，也不授予权限。配置可用同名职责覆盖内置策略的展开规则，强制检查仍会追加。

多职责规则：每个职责保留自己的 TraversalRule，不合并成一张表；第 k 跳的边被职责 d 允许，当且仅当 d 的某条规则匹配其类型与实际方向且 k 小于该规则的 `max_depth`；被至少一个职责允许即展开，`step.matched_duties` 按此逐职责计算。遍历单位是路径状态（节点，以及每个仍有效职责的剩余深度）；同一节点上，若 S 的有效职责集合包含 T 的且对 T 的每个职责剩余深度不小于 T，则 S 支配 T，被支配状态不展开、可被替代，互不支配的状态都保留；有效职责集合为空后，后续每跳沿任一职责在当前跳数下仍允许的边前进，路径有效职责保持为空，跨职责状态每节点只保留剩余深度最大的一个；单节点至多保留 k＋1 个互不支配状态，这是主动截断上限，达到时须报告 `unchecked_dependencies` 并把受影响职责标为 truncated；正文按 MemoryRef 去重为一个 视图条目，后续到达追加 `path_ids` 与 `valid_duties`；边的真源回查与判权结果缓存复用，不用全局已见边截断路径。`path.valid_duties` 为各步允许职责的交集，可为空（跨职责路径照常返回）；视图条目 的 `valid_duties` 为到达路径之并。预算共享：生效预算 = 请求预算与各职责策略预算中最大者取较小值；总预算优先：边预算 B ≥ k 时每个职责先获得 ⌊B/(2k)⌋（至少 1 条）的最低配额，B < k 时按传入顺序轮转每职责至多 1 条直至用完，未分到预算的职责为 not_started；剩余预算按合并优先级轮转分配；共享边的回查、判权和预算只计一次，但计入所有允许它的职责的覆盖统计；`meta.duty_coverage` 给出每个职责的 `status`（complete / truncated / not_started）、展开边数与截断原因；complete 只表示本次有界展开未被截断，不表示证据已完整覆盖。任务背景、anchor、语义候选、强制检查产生的反证与风险标记 `common=true`，与全部缺口一起始终保留；按单职责还原时保留 `common` 条目、全部缺口和 `valid_duties` 含该职责的路径，结果不保证与单独查询完全相同。

### `search` 的接续参数与 `ViewBudget`

`search(query, context, ..., duty: str | list[str] | None = None, task_id: str | None = None, anchor: MemoryRef | None = None, view_budget: ViewBudget | None = None)`。`duty`、`task_id`、`anchor` 均为空时与改动前行为完全一致；任一非空即进入任务 / 职责视图路径，此时 `query`（去空白后）、`anchor`、`task_id` 至少一项非空，仅给 `task_id` 或 `anchor` 时 `query` 可为空串，`duty` 缺省解析为 general。首版不支持跨空间职责视图：`context.extensions` 带 `spaces` 键且同时给出 `duty` / `task_id` / `anchor` 时返回 `ValidationError`。

`ViewBudget`：

| 字段 | 默认值 | 上限 |
| --- | --- | --- |
| `max_depth` | 2 | 4 |
| `max_nodes` | 30 | 200 |
| `max_edges` | 60 | 500 |
| `max_paths` | 60 | 500 |
| `timeout_ms` | 1000 | 10000 |

均为正整数；生效预算取请求值与职责策略预算的较小值。内置职责策略未单独配置预算时取默认值 2 / 30 / 60 / 1000，此时请求更大的值不会生效；需要放宽须在职责策略中配置 `budget`。`timeout_ms` 只限制继续展开，不强行中断已进入的同步存储调用，部署还须配置底层 I/O 超时。

### 职责视图结果（`role-view/2`，`RetrievalResult` 可选字段）

职责视图不再是独立返回类型，而是 `RetrievalResult` 与 `RetrievedItem` 上的可选字段，仅当 `duty` / `task_id` / `anchor` 给出时填充；普通检索这些字段为 null。MCP/HTTP 传输适配必须保留其语义，Markdown 只是附加呈现。

| `RetrievalResult` 新增字段 | 类型 | 约束 |
| --- | --- | --- |
| `paths` | RelationPath[] 或 null | 有依据且已授权的扩展路径；接续模式为空列表 |
| `gaps` | Gap[] 或 null | 视图路径下必填（可为空列表）；不能省略 gaps 来表示"不知道" |
| `view_meta` | ViewMeta 或 null | 视图路径下必填，见下 |

`RetrievedItem.view: ViewAnnotation | None`：视图路径下每个条目必填。原 role-view/1 的 facts / judgments / experiences / open_issues / risks 分组改由 `view.kind` 与 `view.status` 表达，客户端按需分组。

`ViewAnnotation`：`kind`（observation / statement / inference / suggestion / decision / experience / open_issue / risk）、`status`（observed / reported / candidate / supported_in_conditions / needs_review / refuted / unknown）、`classification_confidence`、`evidence_refs`、`conditions`、`duty_ids`（经验适用职责，非作者身份）、`discovery`（background / anchor / relation / semantic_candidate）、`path_ids`、`valid_duties: string[]`、`common: bool`。条目身份为 `RetrievedItem.unit_id`。`reported` 仅表示来源陈述；经验条目默认 `candidate`；无证据时不得标为 supported_in_conditions，该状态的 conditions 非空。

排序：background → anchor → relation → semantic_candidate，组内按原检索得分；`top_k` 截断 items 时追加非阻断 `budget_exhausted` gap，且必需背景不被语义候选挤出。

supported_in_conditions 由已确认 `supports` 关系提升其语义 target 的 inference 或 experience 条目：关系、两端及证据均可读，且 evidence_refs 与 conditions 非空。反向遍历不颠倒被支持者；条目携带该关系的条件、证据与路径。多条支持路径保留各自条件，不拼成无条件结论。`verifies` 本身不编码结果是支持还是否定，不能仅凭该关系提升状态。待复核反证及未解决冲突优先降级为 needs_review，明确反驳保留 refuted；关系撤回后重新计算。

`RelationPath`：`path_id`（视图内唯一）、`anchor`（MemoryRef）、`valid_duties: string[]`、`steps`（有序列表，每步含 `relation_id`、`revision`、`relation_type`、`direction`（in / out，遍历方向，不改变关系固有方向）、`source`、`target`、`status`、`evidence_refs`、`conditions`、`matched_duties: string[]`）。关系真源在 KV，步内不再携带关系 MemoryRef。路径可共享节点；正文按引用去重，不从摘要重新抽取。

`Gap`：`code`、`message`（经脱敏）、`blocking`、`affected_item_ids`（取 `unit_id`）。code 取 missing_input / reference_unavailable / unchecked_dependencies / budget_exhausted / retrieval_partial / environment_unconfirmed / review_pending / unresolved_conflict / conflict_escalated / relation_coverage_unknown / graph_unavailable / relation_expansion_disabled；reference_unavailable 不对无权者区分不存在和受限；relation_expansion_disabled 仅在接续模式出现，非阻断。

| ViewMeta 字段 | 类型 | 约束 |
| --- | --- | --- |
| `schema_version` | string | `role-view/2`；未知主版本拒绝解析 |
| `mode` | string | continuity / role，本服务的接续档位 |
| `task_id` | string 或 null | 无任务的记忆扩展返回 null |
| `anchors` | MemoryRef[] | 实际使用的可读起点 |
| `based_on_handoff` | MemoryRef 或 null | 基于哪个明确交接；null 不等于整个历史已检查 |
| `generated_at` | RFC 3339 string | 生成时间，不是三方同步水位 |
| `registry_revision` | integer 或 null | 本次任务登记修订；无任务时 null |
| `duty` | string | 实际解析的职责；多职责时为列表第一个 |
| `duties` | string[] | 实际解析的全部职责 |
| `duty_coverage` | object[] | 每个职责的 `duty`、`status`（complete / truncated / not_started）、`expanded_edges`、`reason`；接续模式为空列表 |
| `policy_version` / `model_version` | string | 所选策略（组合）及关系模型版本；接续模式为空串 |
| `effective_budget` | object | 生效的深度、节点、边和耗时上限 |
| `relation_coverage` | covered_for_requested_scope / partial / unknown | 仅描述已登记关系的构建与投影范围；无登记关系或接续模式为 unknown，登记关系全部投影追平为 covered_for_requested_scope，否则 partial |
| `completeness` | complete_for_requested_scope / partial | 首版固定 partial：遍历结束不能证明摄入覆盖或环境已核实，不依据 gaps 为空升级 |
| `continuation_ready` | boolean | 必需证据及已声明环境条件是否满足；首版不提供环境核验，固定 false。仅为信息就绪提示，不授权执行 |
| `unchecked_scope` | string[] | 语义范围，例如 additional_history / relation_coverage / environment；不是未授权空间 ID 列表 |

首版不提供 `ViewMeta.review` 复核聚合与影响传播（见 F11 12.3）。

### `Resolution` 与 `ConflictResolution`

`ConflictResolver.resolve(memory_a, memory_b, edge, context) -> Resolution`，定义在 `jiuwen_memory/construction/conflict_resolver.py`。

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `decision` | ConflictResolution | prefer_a（source 胜）/ prefer_b（target 胜）/ both_valid / escalate / defer |
| `reason` | string | 裁决理由 |
| `candidate` | bool | 默认 false；true 表示模型候选，落库时 `resolution` 记为 escalate、`resolution_origin` 记为 model_candidate |

`context` 由构建侧提供已核验的事实：两端来源连接与事件时间、是否显式纠正、同条件下是否存在已确认的正向支持（`supports`）证据、证据检查是否完整、是否存在多方冲突。`verifies` 只说明做过验证，不编码验证结果，不能单独作为选胜依据；失败或不确定的验证结果不算正向支持，失败应以 `contradicts` 或撤销 `supports` 表达。胜负只对当前条件下的视图生效：不全局删除原记忆，也不删除反证边；被裁定失败的一方在该条件的视图中标为 refuted。advisory 差异一律 defer；冲突类型未分类、证据检查不完整或存在多方冲突时 escalate；模型结果只能是 both_valid 或 escalate。

### `ContinuityRecovery`

`continuity_recover` 的入参，覆盖未知写入核对与投影修复（MemoryAPI 没有公开的索引重建入口，关系投影修复也经此）。

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `kind` | string | event / relation / derivation；relation 角色模式可用，接续模式返回 `UnsupportedCapabilityError` |
| `operation_id` | string | event、derivation 为回执的 `operation_id`；relation 为 `relation_id` |
| `refs` | MemoryRef[] | event 时非空，必须位于当前项目 Scope；relation、derivation 可为空 |

事件恢复核对每个引用的 `continuity_operation_id`、信封摘要，按 `_part`/`_parts` 排序（缺失、重复、混合即冲突）后验证分片可按切分边界完整还原原正文，一致时把排序后的全部引用置入 partial 回执，返回 `next_action=retry_original_write`；调用方用原写入请求重试完成背景关联。关系恢复从 KV 读取关系头与当前修订，核对 `payload_digest` 后补建投影并置 committed（关系真源单记录提交，不需要客户端提供引用）。派生恢复只核对已保存计划和输出标识，不写业务正文。不匹配返回 `ConflictError`；恢复不创建第二份内容，也不自动认定写入失败。

### `continuity_connectors`

服务端配置 `globals.continuity_connectors`，类型为 `{连接名: {actor, projects, enabled, source_app}}`：

| 字段 | 类型 | 约束 |
| --- | --- | --- |
| `actor` | 五维身份 | 必须与该连接的认证主体完全一致 |
| `projects` | string[] | 允许绑定和写入的 space |
| `enabled` | bool | 缺省视为启用；false 时拒绝该连接的新事件，并在普通读取、搜索、列表和视图中隐藏其来源内容（规则见[来源治理与列表过滤](#来源治理与列表过滤)） |
| `source_app` | string | 本地安装写入的宿主标识；存在时覆盖 continuity 写入中的同名展示字段 |

它是服务端身份映射，不是认证器，也不授予空间权限；不是 dict 时装配失败。
可信宿主可在运行期通过已装配 Runtime 的 `space_maintenance.register_continuity_connector(connector, actor, project, source_app=...)` 注册新安装：仅在已装配接续能力时可用，要求非空连接、项目、来源及有效用户或 Agent 身份。既有连接的主体、项目覆盖、启用状态及来源必须一致，不覆盖禁用或冲突配置，也不扩大项目集合。调用方负责保存安装配置以供重启恢复；该进程内维护能力不开放给模型、浏览器或通用 HTTP 请求，不替代空间鉴权。
`source_app` 只用于展示、分面与筛选，不参与鉴权；历史记录缺少该字段时，Portal 可按
记录中的 `continuity_connector` 或作者安装身份做历史兼容解析，不要求当前安装登记
仍然存在。格式匹配不是安装身份证明。个人来源搜索与列表、详情使用同一记录解析
语义，只有精确匹配的来源记录计入 10000 条候选预算，详见 [F17 本地来源归因归一化](../features/construction/F17-local-memory-service.md#本地来源归因归一化)。

### 导入清单（manifest）

| 字段 | 说明 |
| --- | --- |
| `batch_id` | 导入批次 ID |
| `product` / `version` | 来源产品及版本 |
| `method` | user_supplied / native_export |
| `context_id` / `context_source` | 来源上下文 ID 及来源（导入时为 adapter） |
| `file_sha256` | 源文件摘要 |
| `record_count` | 事件数 |
| `missing_fields` | 缺失的可选字段（如 occurred_at、claimed_author） |
| `coverage` | 当前固定 selected_events_only |

## 本机服务的接续策略与只读回执（本机记忆服务 F17）

Hook 的请求级 `project` 对应安装授权范围内的 `Scope.space`，用于任务绑定、待处理轮次和重试定位。JiuwenSwarm 普通轮次的 `scene.project` 是该空间内的业务项目键，不参与空间选择或授权。Work 空键表示无业务项目，文档和摘要不回退到安装空间名。Code 和 Team 要求非空键，Team 的群体项目坐标若存在必须与该键一致。业务项目键是单个目录名，UTF-8 编码上限为 255 字节，禁止路径分隔符、控制字符、Windows 设备名及与 Memory 保留目录和文件冲突的名称。capture 沿用 recall 留存的场景。任务查找、绑定和任务文档仍使用安装空间。绑定后，任务视图检索普通文档时使用 `scene.project`，Work 空项目不附加项目坐标。未传场景的宿主沿用安装空间名作为检索坐标。Work 空键保持现有普通检索策略，Local SQLite 文档索引无项目谓词时仅匹配无项目行。任务空间补召独立按授权执行。

同一连接、安装空间、会话和轮次的重复 recall 保留首份输入和注入内容。场景或任务绑定冲突返回 HTTP 409，显式任务绑定操作仍可更新绑定。Swarm capture 可携带 `scene_route`，取场景中除 background 外非空字段的 SHA-256 摘要（Python JSON 默认 ASCII 转义、键排序、紧凑分隔符）。摘要仅用于比对，不能指定写入目标或授权。发生冲突后，未提交轮次必须携带匹配原场景的摘要；未发生冲突的旧客户端可省略。操作记录保留摘要用于回放检查。

本机连接按客户端实例续租和释放服务。多个使用同一安装身份的 SDK 客户端各自持有租约，关闭其中一个时，其他实例可以继续使用服务。

本机 MCP 和 Swarm Local 客户端收到 HTTP 401 后，可从原安装目录重读令牌。仅当令牌已变更，
且通过原服务实例的 `/local/status` 核实安装 ID、连接器、主体和项目均未变时，才能换用新令牌。
认证失败不触发重新接入或授予权限。检索、读取和租约续期最多重试一次。写入和轮次 Hook
还须有[认证阶段拒绝标志](S10-security.md#本机安装令牌local_token本机记忆服务-f17)
`before_dispatch: true`。无法核实身份或写入是否已执行时，保留原认证失败结果。

本机 `ensure_service(home)` 默认只返回已运行的服务，发现失败时抛出 `ServiceUnavailable`。
用户显式启动或重启服务时传入 `allow_start=True`。`service ensure` 只查状态。
本机 MCP、Codex Hook、Hermes Provider、DSH 插件和普通 Swarm Provider 均不能启动或重启服务。
本机 MCP 只重连同一实例，服务退出或换代后本机 stdio 桥自行结束。远程与 HTTP Portal 连接行为不变。

`ensure_service(home, swarm_worker=worker)` 接受 Worker 持有的 `contextlib.ExitStack`，
在同一 Local 目录中复用独立服务或启动随 Worker 退出的服务。返回值
`Discovery.started_by_worker` 仅在本次调用启动新实例时为真。借用用户独立启动的服务不接管生命周期。
打包 Worker 借用服务时只通知同一可执行文件、同一服务实例对应的 Local MCP 桥随栈退出。
用户独立 Python 进程中的 MCP 桥继续访问该服务。
Worker 释放锁或异常退出时，其启动的服务停止接入，仅撤销并还原该次新增或自动恢复的第三方接入。
保留用户原有的连接、凭据及配置。暂时断开不改变原连接主体、
项目和已有任务绑定。恢复须有该实例的明确授权，复核原连接和项目访问权限，换发新令牌。
主动解除接入后禁止按旧授权恢复。仅导入历史不会建立恢复授权。
恢复目标固定为授权时的宿主实例。Worker 未继承自定义目录时沿用该实例的目录。
显式目录冲突、实例变更或授权失效时不得自动写入。只有宿主接入项被修改且原安装、项目、接续配置
和恢复授权仍有效时，自动恢复返回当前只读替换计划，用户确认后才能在锁内按 token 复核并替换目标项；
替换继续原安装恢复，保留安装 ID、主体、项目、同步、Hook 与恢复授权。取消、token 失效或计划期间
配置再次变化不得写入，也不能把待确认记为恢复失败。独立的同步进度变化不影响授权。

关闭该栈仅通知本次启动的服务停服。普通 Provider 的 `release()` 只释放本客户端租约。
启动确认和退出结果必须匹配本次 Worker 和服务实例。`closed` 表示正常退出，
`failed` 表示服务异常，`pending` 记录已知未完成项。缺少退出记录时无法确认清理结果。
待清理的安装仍占用原配置，Portal 显示“待清理”，禁止验证和重接。托管服务允许重试清理。
扫描把暂挂和恢复失败的安装列为 `suspended`，保留用户的接入与忽略决定。
手动重连在确认后才换发令牌。确认前失败或取消保留原安装、接续配置及同步授权。
用户可离线撤销同步授权，删除已导入内容仍需服务在线。
自动恢复仅在 Worker 启动的服务内执行，与服务重载互斥。恢复成功的实例可立即在 Portal
修改恢复选择。后续扫描仍发现该实例时保留已连接状态，未发现时显示未验证。
已接入但恢复设置保存失败时单独提示 `restore_not_saved`。
退出期间，仍在监听的服务以 HTTP 503 拒绝新请求。`/local/health` 的停服响应保留
原 PID、目录和实例随机标识供核对，无法证明服务身份时禁止强制停止。
进入停服后到达的请求不参与排空。运行锁释放后方可确认停服完成并重新启动。
Worker 启动的 AM 服务子进程进入停服后最多收尾 30 秒。重载期间持续检测 Worker，
即使旧运行时关闭受阻，也要在检测到失联时开始计时。正常重载本身不触发停服时限。
超时尽量写入 `failed`，
`pending` 包含 `shutdown_timeout` 及已知未完成项，随后仅该子进程自行异常退出。
下次启动按中断恢复，不能把超时当作配置已还原或在途写入已完成。用户独立启动的服务不受此期限约束。
保留同步授权的暂挂、恢复失败及待清理安装不参与定时同步。待清理期间禁止更改该安装的 Hooks。

本机服务（本机记忆服务 F17）新增 `admin_manage_tasks`（默认关闭）与 `self_bind`（默认开启，与现行接续端口一致）两个开关；既有 SDK / HTTP 部署不配置时行为不变。

本机 Hook 用连接、项目、宿主会话和轮次标识召回及写入。有效任务绑定进入任务接续，确认未绑定进入普通召回。

`capture=off` 只召回，`task` 写已绑定任务，`all` 也写未绑定轮次。写入使用召回阶段冻结的目标，目标变化时拒绝写入。任务创建、绑定和解绑经 `continuity_task`；Hook 请求无需传入 `continuity`。

Swarm 插件的普通场景保留 Work、Code 和 Team 策略。已认证的 `/local/status` 返回当前请求的主体 `actor`、连接器 `connector_id` 和项目 `project`。无法解析安装记录时，连接器和项目为空字符串。仅当安装已连接且无暂挂或待清理标志时才返回非空的 `install_id`。接入期间已登记但尚未确认的令牌不能用于替换运行中客户端的凭证。本机 Team 管理只允许已连接的 Swarm 项目所有者操作该项目中的团队成员，且不把管理权限授予长期安装令牌。其他宿主及通用 HTTP 接入不继承这项能力。

Swarm 本机 Provider 使用同一安装令牌调用轮次 Hook 和显式 /v1 操作。任务工具开放 find、get、create、bind、unbind、close。绑定请求的 context_id 与轮次 Hook 的 host_session_id 相同；绑定经 `/local/hook/bind-task` 同步选择本轮目标。Swarm 使用记忆插件启停自动轮次和显式工具。

用户确认整体任务完成或完整上下文表明已完成时，宿主调用任务工具 `close`，经 `/local/hook/complete-task` 提交 `{host_session_id, turn_id, task_id, reason}`（reason 可省略）。服务仅接受当前安装项目、会话和轮次已绑定的任务，回执返回 `{success: true, status: completion_pending, task_id, message}`，说明完成请求已接受、将在本轮对话结束后自动更新状态，不携带易混淆的 `state=open` 快照。该回执不提前修改任务真源；正文提交后再关闭。文档分类只决定记忆类别，不判定完成状态。

宿主工具执行可能与 recall 位于不同异步上下文。Local 客户端优先使用宿主显式提供的轮次；若工具上下文缺少轮次，只能从当前客户端已成功非后台 recall、尚未发起回写的该会话唯一活动轮次补取。后台召回不创建 pending，不新增活动轮次，也不移除同 ID 的前台活动轮次。多个候选时拒绝操作，不能取其他会话或最近历史轮次；回写发起后移除该活动记录。服务仍精确验证 pending 和绑定，不放宽校验。任务工具透传响应 `message` 或 `error` 中的安全错误原因，不把校验失败仅显示为 HTTP 400。

完成意图与本轮 capture 请求一起持久化：正文提交成功后，经原主体的标准 `continuity_task(close)` 与当前修订号更新 Registry 为 closed；权限仍由内核判定。关闭失败保留非终态操作，恢复先核对已提交正文回执，再完成关闭，不重复正文写入。正文已提交的回执不能代替任务关闭结果。登记完成意图后该轮不得切换任务。Portal 的列表、详情、已完成筛选和计数读取同一任务真源，无独立状态副本。单个步骤完成不关闭整体任务。

Swarm 的安装策略由插件开关控制。接入时省略 `--capture` 或传入 `all` 均使用该策略，`off` 和 `task` 返回校验错误。本机任务工具以 `{"success": false, "error": "…"}` 返回可展示的客户端错误，服务端的结构化回执保持原格式。

第三方本机 MCP 的 `continuity_task(close)` 不再一律禁止，但必须指定当前安装连接自己的有效 `binding_id`，创建者也不能省略此条件。桥只读核对绑定，并拒绝随 close 夹带背景、标题、说明或父任务修改；`attach`、为其他连接 bind/unbind 仍不可用。提交继续使用安装固定项目、原身份、稳定 request_id 与 expected_revision，内核在 Registry 锁内重新校验显式绑定。MCP Agent 先用现有 add + continuity 写入最终任务结果并确认成功，再 get 最新修订后 close；partial/unknown 写入必须先恢复，不能先关闭。关闭后自动 Hook 不再向该任务补写新事件，Portal 直接读取相同 Registry 状态。

- `TaskPolicy.self_bind`（模板 `memory_api.continuity.self_bind`）：连接可为**自己的连接名**
  `bind`，或移除自己连接上的绑定 `unbind`；为其他连接 bind/unbind 仍按 owner 规则拒绝。
  连接名由 `continuity_connectors` 中 actor 的 `continuity_task` 自述解析得到。
- `TaskPolicy.admin_manage_tasks`（模板 `memory_api.continuity.admin_manage_tasks`）：项目空间
  治理轴 `UPDATE` 的持有者可对他人任务执行 `close`/`attach`/`unbind` 等；非治理者回落 owner
  判定，且治理探测被拒只留审计记录，不改变最终错误类型。`create` 仍要求空间写权限；
  `get`/`find` 仍只要求读权限。
- `LocalMemoryAPI.continuity_receipt_status(scope, task_id, binding_id, event_id)`：本机服务使用的
  **可信进程内**回执探针，不是 `MemoryAPI` 方法、不经 `/v1`、不进入 Agent 工具列表。它不做 PEP、
  不返回正文，返回 `ReceiptStatus(status, operation_id, refs, retry_action)`；`refs` 是
  `MemoryRef` 序列化后的字典列表。服务在推进非终态操作前用它只读核对内核进度：已提交则不再
  重写，partial/unknown 保留回执不重试，探针失败时 fail closed（不写入）。回显前仍逐个 `get`
  校验调用方读权限。
- 本机 hook 的冻结、写入判定与恢复语义见本机记忆服务 F17 D8/D9。宿主适配器只转发，不自行判定写没写。
- **召回注入标记**：宿主适配器把自动召回注入宿主上下文的文本整体包在 `<agent-memory-context>` 与
  `</agent-memory-context>` 之间；拼接前把记忆正文中出现的这两个字面量替换为
  `‹agent-memory-context›` / `‹/agent-memory-context›`，避免正文提前闭合或伪造标记块。本机服务的
  capture 与宿主记忆同步在入账前用 `strip_context_blocks` 剥除完整标记块、未闭合块（至文本末尾）与
  孤立闭标记，宿主原样记下的注入内容不会被写回或导入（F17 D16 第 7 节）。三个内置适配器
  （Codex、Hermes、DSH）各自定义同名常量，一致性由单测核对。

### 本机宿主同步的预览与并发

- `POST /local/sync` 的 `dry_run=true` 仅在已授权来源范围内读取并生成冻结计划，
  不创建或修改持久同步账本，不因安装同步锁或目标空间写锁被占用而拒绝预览。
- 实际同步、`POST /local/sync/recover`、`POST /local/sync/resolve`、
  `POST /local/sync/mirror` 和 `POST /local/sync/revoke` 保留写入互斥。
  未传 `task_id` 的实际同步保留原协议：正常完成返回 HTTP 200 和同步报告，
  同步锁忙返回 HTTP 409，`error` 说明已有同步操作；不归类为 HTTP 500。
  镜像新增与删除的锁忙响应同时保留 `conflict: true`。
- 显式提供 `task_id`（32 位小写十六进制串）的实际同步使用后台任务，持久化后返回
  HTTP 202。提交期间的容量不足、同安装已有活动任务、任务身份冲突返回 HTTP 409。
  同一 task ID 必须绑定相同安装和 plan ID；合法重复提交仅返回原任务，原计划已消费
  时也可返回。不同安装不得查询或重用其他安装的任务结果。
- `POST /local/sync/task` 仅接受 `task_id`，由原安装凭据查询。任务状态为 `queued`、
  `running`、`completed`、`partial`、`failed` 或 `interrupted`，结果和进度持久化。
  worker 开始和逐项写入边界复核当前凭据（含撤销、轮换和主体）、安装状态及同步授权。
  进度以实际处理的来源条目计数，包括跳过、受阻和失败条目，不代表成功写入数；
  扫描完成前仅报告 `phase=scanning`，之后报告 `phase=processing_sources` 和实际总数。
- 安装锁、来源锁或空间锁忙的同步请求保留原计划供后续重试。已返回 202 的任务
  以 `failed`、`error=ConflictError`、`result.retryable=true` 报告，锁释放后可以新 task ID
  复用原 plan ID。重试仍须核对授权版本及来源内容；来源变化以 `error=PlanChanged`、
  `result.changed=true`、`result.retryable=false` 要求重新预览。成功执行会消费计划，
  合法重提同一任务不会重新写入。

- 新版 CLI 提交后台任务并轮询到终态；中断等待后可用 `sync task <host> <task-id>` 恢复查询。
  提交、预览和状态查询沿用 10 秒默认 HTTP 等待；定时同步保留同步入口，
  定时写入和 `sync recheck` 使用 120 秒。该值是网络等待时间，不是服务端任务截止时间。
  等待超时不取消已开始的处理，也不代表没有写入；客户端应明确提示并引导先查看状态，
  不因单次请求超时自动重发同一写入。
- 定时同步明确被拒绝时不更新本周期执行时间，下一次调度检查可以重试；网络超时的
  受理结果未知，保留周期等待，不能把它当作未写入立即重发。
- 服务重载停止受理并等待运行任务结束后再释放 Runtime；进程重启将遗留活动任务
  标为 `interrupted`，禁止自动重放。

## Adapter 接入契约

### 认证与能力声明

| 项 | 必须提供 | 不满足时 |
| --- | --- | --- |
| 认证 | 远程连接使用 TLS 和服务端可验证的 Bearer/API 凭据；本地桥接从受控凭据存储取得同等身份上下文。凭据不写入事件/提示词 | 拒绝业务调用；不得切为匿名或 dev 身份 |
| 连接身份 | 服务端登记的 `connector_id` 及其所属主体；产品本地账号映射由可信配置确认 | 不以用户提供的产品名推导主体 |
| 工具调用 | 能以接续参数调用写入与检索（`memory_add` / `memory_search`）、任务登记/绑定查询，角色模式下还能登记关系，并接收结构化结果 | 不能标记为具备接续能力 |
| 上下文绑定 | 原生上下文 ID，或由适配器生成并持久化的上下文别名；同时标明 ID 来源 | 不声称别名是产品原生会话 ID |
| 记录可靠性 | 稳定事件/重试键、写入结果及失败状态可取得；无法自动采集时由显式工具提交 | 不把未回写的执行结果列为已交接 |
| 历史能力 | 声明 `native_export`、`user_supplied` 或 `unsupported`；记录实际覆盖范围 | 不承诺完整历史；不阻断从新任务开始的在线接续 |
| 生命周期钩子 | 声明是否有前置读取、轮次回写和结束钩子 | 无钩子时使用显式工具调用，不虚构自动捕获 |

上述能力在连接配置/版本确定后声明；临时认证或网络故障作为操作失败，不通过修改能力声明掩盖。Agent 主动工具模式需要用户或接入指引明确触发；未发生工具调用时，不能认为事件已被捕获或交接已完成。

### 事件与回写信封

事件体即 `add` / `BatchWriteItem` 的正文与 [`ContinuityWrite`](#continuitywrite)（历史导入时由 [`ContinuityEvent`](#continuityevent交换格式) 映射而来），认证上下文与事件体分开。

服务端从认证链和绑定解析可信连接、提交者、任务与落点；若请求显式携带这些字段，须核对一致，不能覆盖可信值。稳定事件键的作用域包含组织、目标空间、可信连接与绑定；同键同内容重试不得增加独立证据计数，同键异内容返回冲突。

回写结果至少区分 `committed` / `partial` / `unknown` / `rejected`：`add` 以返回值（committed）、`WriteIncompleteError`（partial / unknown）与普通错误（rejected）表达，`batch_add` 在每个 `BatchWriteOutcome` 的 `continuity_status` 上表达；均返回已确认保存的 MemoryRef 与结构化错误，原始来源和派生单元引用分开。`unknown` 先用 `continuity_recover` 核对再重试。不能仅返回 Markdown、“已记住”或一个后台 job ID 充当持久化确认。

### 批量可靠写入（`batch_add`）

外部 Agent 历史导入与高频回写使用 `batch_add`，`BatchWriteItem.continuity: ContinuityWrite | None` 逐项声明。

- 批级 `scope` 与逐项 scope 必须是同一项目空间；同一批可包含不同任务。
- 已有 `BatchWriteItem.idempotency_key` 与 `continuity` 同时出现时，两者须一致，否则该项拒绝；以 `continuity` 幂等键为准。
- 分阶段处理：① 批量写入全部项的 unknown 回执 → ② 正文走现有批量写入链（批量向量化与索引）→ ③ 批量转 partial 并保存引用 → ④ 按任务分组，每个任务**只追加一次**背景并递增一次修订 → ⑤ 批量转 committed。派生构建与关系发现按项排入后续阶段，不阻塞批写返回。
- `BatchWriteOutcome` 新增 `operation_id` 与 `continuity_status`（committed / partial / unknown / rejected）。被拒绝的接续项给 `continuity_status="rejected"`；`operation_id` 按回执回填；鉴权拒绝及连接校验之前的失败不回填（事件键需先查绑定，有键/无键会泄露绑定是否存在），连接校验通过后的失败带回事件键；单项失败按 `continue_on_error` 处理，不中断其他项；`continue_on_error=false` 时其后未执行的项 `continuity_status` 为空、`error_type="Skipped"`（没执行，可原样重放，不冒充 rejected）。
- `Continuity.record_batch` 的逐项语义对两档实现一致（含契约默认回退）：可归因到单条、需先修正再提交的失败（事件摘要冲突、引用缺失、校验或权限拒绝）返回 `{status: rejected, operation_id, error}`；状态可原样重试的故障（后端不可用、搬迁中、限流）仍向上抛，由批次级失败处理，不得降级成 rejected。`continue_on_error` 是该契约的一部分：覆盖 `record_batch` 的插件必须接受它；`continue_on_error=false` 时其后的项返回 `{status: skipped}` 且不再写入，已写入的前缀仍如实报告成功——不得用抛错把整段记成同一个错误。
- **插件接口升级（S09 §14）**：`Continuity.record_batch` 新增 `continue_on_error` 关键字参数。继承默认实现、没有覆写该方法的插件不受影响；覆写者必须在签名中接受该参数。调用方在**调用前**按插件方法签名判定一次：能以关键字接受该参数（或声明 `**kwargs`）就带参数调用；同名但仅限位置的参数不算接受，否则退回不带该关键字的调用并输出一条 warning；该路径不提供逐项 rejected/skipped 语义。判定只在调用前发生，**不得在失败后重试**——整批可能已写入一部分，重试会重复执行。无法自省签名时按新契约调用、让插件如实报错。插件升级完成后删除兼容入口，不长期保留两套事实来源。
- **任务变更插件契约（S09 §14）**：`Continuity.task` 要求 `connector_policy` 策略回调，在 Registry 单写锁内按同一任务记录完成 owner、绑定归属、回执归属与绑定状态判定；connector 配置校验由 API 以策略回调注入。装配期校验 `task` 签名接受 `connector_policy`，未迁移的实现直接装配失败，不提供旧签名回退或兼容方法；`binding_connector()` 保留原签名供接续事件等调用方使用。内置 `ContinuityService` 提供完整语义，参与者回执记录服务端提交主体与确认 connector；仓外实现须迁移到新版端口后再装配。
- **事件恢复插件契约（S09 §14）**：`Continuity.record` 的 `query_event` 回调返回 `EventBodyLookup(units, absence_confirmed)`，把候选命中与零条确认分开。查到 unit 时可进入现有恢复核对；零条只有 `absence_confirmed=true` 才可按明确不存在重试原写。`query_event=None` 或零条但 `absence_confirmed=false` 时保持 `unknown`，不得重写正文。
- 整批重放安全：已 committed 的项返回已保存单元，partial 的项补齐背景，unknown 的项须先核对。不同项的提交不构成事务，任务修订号可能比项数少（按任务合并），也可能因重试多递增一次。

### 历史导入交换格式

Adapter 交付 UTF-8 JSONL：每行一个 [`ContinuityEvent`](#continuityevent交换格式)，导入工具按批映射为 `batch_add`；附批次清单，包含来源产品和版本、导出/采集方式、上下文 ID 与来源、事件范围、批次 ID、文件摘要、记录数及缺失字段。原生导出为每会话一行时由适配器拆成事件并保留原文件及行内定位。

本地无稳定事件 ID 时，使用固定导入批次标识＋源文件摘要＋行/事件序号生成可重试键，不能用文本相同推断是同一事件。用户手工提供片段标为 `user_supplied`，不能宣称完整会话或可信工具执行反馈。源文件变化作为新批次，跨批去重需来源映射，不保证自动识别所有重复。

导入只增加记忆，不改变任务管理权或恢复验证状态。覆盖缺口、冲突和失败清单随结果返回。

### 外部记忆导入契约

外部 Agent（OpenClaw、Hermes、WorkBuddy、DeepSeek Harness 等）自有记忆读入 agent-memory 时遵守本契约，流程与取舍见 [F11 第 8 节](../features/construction/F11-role-memory.md#8-外部-agent-记忆迁移)。

- **适配器输出**：一份[导入清单](#导入清单manifest) ＋ 一份 `ContinuityEvent` JSONL（UTF-8，每行一个事件），由导入工具分批调用 `batch_add` 写入。
- **字段映射**：原始位置写入 `source_locator`（产品、批次、文件摘要、行号或事件序号）；原文作者写入 `claimed_author`；原始时间写入 `occurred_at` 并带时区，未知则为 null 并列入清单的 `missing_fields`；能判断的类型写入 `kind`，判断依据不足时为 unclassified 或 `classification_confidence=low`。
- **事件键**：产品有稳定事件 ID 时使用之；没有时用批次 ID、源文件摘要、行号或事件序号计算，不能用文本相同推断同一事件。
- **服务端要求**：原文作为来源保存；派生内容进入统一的抽取、去重、巩固、关系发现与冲突消解；独立来源计数在去重后保留，同一来源的多次导出或转述不计为多个来源；导入者为认证主体，`claimed_author` 不升级为认证身份；每批可按批次 ID 追溯与回滚，回滚不删除批次之后他人新增或修订的数据。
- **实现状态**：配置派生构建后，导入事件进入统一抽取与精确去重；未配置时只保存原文，语义巩固未接通，产品原生格式转换器尚未提供。实现细节与差距见 construction/F11 §8.3、§12.2。

## TaskRegistry：任务登记与上下文绑定

### 任务记忆只读投影

`continuity_list_tasks` 读取同一 Registry 中的开放和关闭任务，返回 `TaskSummary`（ID、标题、说明及登记状态）；`continuity_read_task` 按完整 ID 点查同一摘要。`continuity_read_task_records` 返回任务摘要和 `TaskMemoryRecord` 序列（稳定记录键、正文、受信来源、`t_ingest`），不返回内部回执或原始 Scope。可选 `record_key` 只读命中的关联和判定其可见性所需的依赖，不受整批条数上限影响。三者要求组织、空间坐标及该空间的内容 READ 权限；`find` 的开放任务发现行为不变。未装配该能力时返回 `UnsupportedCapabilityError`。

记录从任务 `background` 逐条按五维地址通过现有 ACL、依赖、来源、有效期和摘要检查，直接或间接引用均不得越出任务登记空间。无法解析的背景引用和回执来源引用不参与投影，其余引用仍正常核验。任务内按记录身份去重；同一条可属于多个任务。任务记忆只采用同一事件最近一次提交的派生构建，不因执行中或部分失败的构建切换。提交时移除该事件被替代的背景关联，保留历史正文和其他独立关联。引用读取上限只计当前且可解析的关联。仅当该构建的派生输出仍在授权记录内时，才隐藏该事件对应的已覆盖源记录，包含去重复用的输出。超出目录或记录读取预算时抛 `TaskMemoryBudgetError`，不返回不完整的精确计数。

### 对外操作语义

| 操作 | 行为 | 权限与错误 |
| --- | --- | --- |
| 注册任务 | 创建稳定 task_id，保存组织、项目空间、负责人及目标引用；初始为 open，可同时登记背景引用；绑定需另行 bind | 需要项目 WRITE；背景引用逐个读取校验 |
| 绑定上下文 | 将可信连接＋本地上下文及 ID 来源关联任务，返回 binding_id | 创建者可绑定任意合法且启用的 connector；非创建者只能绑定认证主体自己的 connector，且不得同时修改任务元数据或 background。均须验证 connector 属于本组织并覆盖该项目 |
| 查询任务/绑定 | 按 task_id 或连接＋上下文读取有权查看的映射及当前修订 | 多个匹配不得默选；背景引用按源权限裁剪，不暴露其他项目绑定或私有来源 |
| 解除绑定 | 软撤销映射，记录操作者、原因和修订，历史关联仍可审计 | 创建者可解除任意绑定；非创建者只能解除属于当前认证主体且在提交时仍活跃的绑定，不能夹带 background/标题/说明修改。解除不等于删除历史或撤销源记录授权 |
| 关联已有记忆 | 将有权引用的 MemoryRef 挂到任务的背景清单，标注用途和范围 | 校验任务管理权和来源读取权；不复制正文、不改源 Scope，不授予他人读取权 |
| 关闭任务 | 标记 closed，保留历史；新事件不能隐式重开 | 创建负责人可通过管理 API 无绑定关闭；非治理调用显式携带 binding_id 时（包括创建者）必须使用自己在该任务上的有效绑定，不能借用他人的绑定。非创建者还不能夹带 background/标题/说明修改；绑定归属与活跃状态在提交时按同一任务记录判定，新的显式绑定 close 还要求 connector 当前启用并覆盖项目，历史请求重放除外；均带 expected_revision。本机 MCP 始终要求自己有效的 binding_id，不开放无绑定管理关闭 |

非创建者的 connector/绑定提交判定失败统一返回 `PermissionDeniedError`，不通过错误类型或文案暴露全局 connector 配置或绑定存在性。owner 保留未配置、停用、跨组织、未覆盖项目及绑定失效的细分错误用于排障。

任务标识由 agent-memory 生成，用户或脚本负责显式绑定；Adapter 负责解析并回传绑定，产品无需实现“跨产品任务等价”API。一会话多任务默认使用不同绑定，未提供绑定而无法唯一解析时拒绝。解除后重新关联创建新绑定，不能让迟到事件被静默写入另一个任务。

背景清单在控制真源中区分必需与可选引用。对外查询按源授权裁剪，不意味着内部删除引用：视图和可选背景快照的受信任核验仍检查必需集合。任何必需引用因无权或缺失不可用时，返回不含引用身份的通用 blocking gap，continuation_ready=false；不得通过先过滤、再对剩余集合宣布完整来绕过条件。可选引用未能读取时仅显示不泄露来源身份的覆盖限制。

对外任务背景仅使用独立关联和各事件最近一次完整提交的派生关联。相同五维 Scope 和记忆 ID 只返回一次；同一有效引用的 `required` 取各关联的逻辑或。不同正文摘要分别核验，失效的必需引用继续上报缺口，不会使当前版本变为必需。

TaskRecord 与 Binding 的字段见[数据结构](#taskrecord-与-binding内部)。首版绑定归入任务控制记录一并持久化；按本地上下文反查的索引（若建立）仅是可重建投影，缺失或滞后时回查控制真源，不能据旧索引接受已经解除的绑定。记录不得包含第三方登录凭据。

### 首版存储和部署约束

这是 **control 管理的数据域**，通过公开 TaskRegistry 端口访问；不把登记记录当普通 MemoryUnit 交给抽取、向量检索或 dreaming。数据经 StoreManager 的显式具名持久端口保存，不能在 Adapter 私建数据库。管理域必须执行同组织/项目授权、审计和保留策略，生命周期由装配根管理；这些是 S09 统一门面例外所需的明确边界。

首版采用**一个有权写入的 Registry 服务实例**，按 task 串行处理修订检查及持久写入；持久端口需保证单任务控制记录原子替换和故障后可读。现有通用 KV 接口不声明 CAS，不能把“先 get 再 update”包装成跨实例原子保证。首版禁止多个写实例；无法保证单写部署或持久能力时拒绝启用。多写实例支持需另增条件写/租约等契约，本期不承担。

跨产品、跨进程接续调用指向同一个 agent-memory 服务中的 Registry 写入口。
单 Agent、同一宿主进程的 SDK 接续可由 Adapter 共享一个 runtime：固定 SQLite Registry、
single_writer=true、mode=continuity；同路径的配置或认证主体不兼容时返回冲突。
共享池只管理资源与在途调用，每个 Provider 仍为每次请求取得独立可信安全上下文。
SDK 的 search、任务操作、add 和 recover 共用有界执行池，不按读写分配独立线程。
装配配置 globals.sdk_max_workers 为正整数，默认 16；globals.sdk_max_queue_size 为
非负整数，默认 256，0 表示不预留等待容量。工作与等待槽位合计至多 272（默认值），
等待 Registry 锁的调用也占用工作线程。满载时新请求在执行前抛 RateLimitedError，
不会执行或改变在途计数；等待超时/取消的已准入操作仍保留槽位直到实际结束。
实际结束指底层函数成功返回或抛异常退出，不代表调用方已收到结果；排队中的操作
不会因等待方退出而移除，仍按原调度执行一次，不自动重试。底层调用若一直不退出，
其容量持续占用，故存储或远程客户端仍需配置自身 I/O 超时。
参数变更需关闭旧实例后重装；同 Registry 的并发参数不兼容时报配置冲突，省略与显式默认值兼容。
Registry 修改的读改写仍由同一实例锁保护，不允许通过调大线程数绕过它。
查询使用的组件须支持并发读取与读写交叉；索引快照不构成跨存储事务快照。
调用方需要读到某次写入时须先等待该写入完成，不能依赖读写入队顺序。
最后使用者释放且已提交操作实际结束后才关闭 runtime；关闭期间新申请等待，关闭失败的实例禁止复用。
符合 S02 条件的 SDK 文档 Runtime 按 Markdown 目录和 SQLite 索引共用 Portal。
共用 Runtime 的 Provider 在配置页对应同一个 `instance_id`。服务内可重载的 Runtime 重建
HTTP 表面时，必须复用同一个浏览器会话注册表和 cookie 身份；只有服务进程真正退出时才清空会
话。其他接续 SDK 的本地 Portal
跟随 Runtime 的共享生命周期。每个 Provider 签发的浏览器授权
绑定该 Provider 自己的可信安全上下文来源。签发链接和处理请求时，来源的认证主体须与
Provider 取得 Runtime 时相同。每次请求还要复核角色、凭据及委托权限。Provider 退出时撤销
其自身会话的授权来源，其他 Provider 的会话仍可使用。关闭 Runtime 前，先注销它的页面
请求来源并等待在途请求结束。文档库共享页在最后一个注册来源退出后关闭，进程内页面在
最后一个 Runtime 使用者退出后关闭。已关闭的 Portal 不得报告可用，再次打开可重新启动页面。
进程内 Portal 启动授权必须在签发时保存具体 Provider key。省略 key 仅在唯一来源时兼容，
否则返回 ValidationError；显式 key 未注册时返回 PermissionDeniedError。
未绑定来源的浏览器会话不得根据当前注册表选择其他来源，其请求返回 401。
HTTP 失败不切到本地 SDK；多个独立 runtime 不能同时写同一 Registry。

修改已有任务的请求须携带 expected_revision 和稳定 request_id；创建请求以调用身份、项目和 request_id 形成稳定创建键，避免重试创建多个任务。同修订并发更新只有一个成功，其余返回 conflict；在声明的回执保留窗口内，同一已提交请求返回既有结果，同 request_id 不同操作或内容返回冲突。回执状态在建立 connector/绑定归属后才向参与者披露；参与者回执在同一原子提交内记录服务端提交主体与确认的 connector 标识，缺少归属信息的存量回执不能作为参与者重放依据。回执过期后旧修订请求仍拒绝，不能当成新操作重新执行；调用方改为查询当前状态核对。重试也须重新认证授权，不回显已失去权限的内容。状态及操作回执作为同一任务控制记录提交，不能先报告成功再异步落盘。审计记录请求和实际结果，不把失败请求记为完成。

具名持久 KV 须声明单记录原子替换（`persistent_atomic_records`），并支持 `claim_single_writer(namespace)`，持有到 Store 关闭。SQLite 用独立文件锁拒绝第二写者，仅限单机文件系统，不支持跨主机网络文件系统多写；`allow_ephemeral` 仅用于测试。

SQLite 单写声明在 POSIX 使用非阻塞 flock，在 Windows 使用 msvcrt 非阻塞字节锁；
重复写者立即收到 ConflictError，锁在显式 release/close 或进程退出时释放。
continuity 档的任务背景在 top_k 截断前按必需背景优先、其余背景登记倒序排列；
角色档排序保留原行为，超预算仍追加 blocking=false 的 budget_exhausted。

任务描述查找复用装配上下文中的共享 Embedder，以 TaskRecord 的 title/description
生成可重建的进程内向量缓存，查询前重新扫描当前项目的开放任务；缓存不作为任务真源，
重启或文本变化时重新生成。实际语义能力取决于 Embedder 配置，hashing 仅提供词项相似度。
`continuity.default.params.embedder` 默认引用 `default`；显式设为 `null` 时，任务描述查询
改用 BM25（k1=1.2、b=0.75），通过 `tokenizer` 参数引用共享分词器（默认 `default`）。
BM25 每次在当前项目开放任务的标题/说明上计算，不新增数据库或持久索引，仅返回正分候选，
按分数倒序、同分按 task_id 排序后取 top_k。默认分词器对英文小写化、中文逐字切分；
可配置 jieba 改善中文词语匹配。此配置只控制任务描述查询，不关闭普通记忆链路的 Embedder。
旧任务可通过精确 find 找回；其他 Agent 可用自己的 connector/context 自绑定后接续，只有 owner 能在 bind 时补齐空标题/说明。任务完成后，创建者或已绑定参与 Agent 均可关闭任务。
新增请求字段全部缺省时保留旧变更请求的幂等摘要，既有回执可继续重放。

装配与生命周期：角色模式下 Continuity 查询使用的 GraphStore 与关系投影写入的 GraphStore 必须是同一对象：两者由同一装配上下文按具名依赖解析，Continuity 装配时校验投影器实际持有的图与视图使用的图是同一对象（对象身份，端口名只用于声明依赖、不能仅靠字符串比较）；不一致即启动失败。IndexBuilder 以公开能力声明支持的写入模式（契约见 S05 `supported_write_modes`），只声明 RETRIEVAL_ONLY 的构建器（如关系投影器）配到主写入链位置时启动期拒绝，判断依据是能力声明而非 target 名或具体类型（S09 §9；能力声明已落地，主写入链的装配期拒绝检查仍未接入 Engine 装配）。Registry KV（含单写锁）、证据图及其 KV 由装配根持有，`runtime.close()` 按"停止接续准入 → 关闭 Continuity → 关闭图存储 → 关闭底层 KV"释放，共享 KV 只关闭一次（按对象身份去重），单写锁随 KV 关闭释放，关闭后同进程可重新装配；借用资源不由当前装配根关闭；装配中途失败只释放本次创建的资源与本次获取的单写锁。显式配置的可选组件（关系发现、LLM 冲突策略）启动期 health 失败即启动失败，运行期失败显式降级（`association_status=partial` 或 escalate）。重新装配与同一图对象校验已落地并经验证（`runtime.close()` 后重装成功、投影器/视图图不一致启动失败）；装配中途失败回滚与借用资源区分仍待验证。

图存储后端（角色模式）：角色图要求 GraphStore 支持有向邻接查询、同一对端点多条边、五维 Scope 隔离和单次写操作原子提交；首版须提供至少一个满足这些要求的真实图数据库后端用于集成测试和部署（Neo4j），不能只以 KV 投影或内存实现验收。不同后端须通过同一套 GraphStore 契约测试。关系投影采用按修订的条件投影（GraphStore 可选能力，见 S06）：单事务内按确定性边 ID 比较修订，新于当前则创建或原地更新，相等视为完成，旧于当前拒绝覆盖；撤回仅删除修订不新于撤回修订的边，不删除节点；普通 insert 保持重复 ID 报冲突。真实后端验收须覆盖连接中断、提交确认丢失后的条件重放与重建、事务回滚和关闭后重新装配。

## 无交接接续与并发语义

新产品取得授权并绑定任务即可查询，不需要前任在线、prepare 或 accept。可选背景快照是普通有引用的记录，不转移执行权。任务背景缺失时返回 gaps，不能把未知当作未做或已完成。

Registry 的修订检查只保护映射和背景清单。多个绑定可并发写观察，事件按稳定键幂等；互相冲突的结果分别保留并标注，不按最后写入覆盖任务事实。已撤销绑定拒绝新事件；关闭任务后仅允许授权的历史查询和显式管理操作，不因迟到结果自动重开。任务变更的 owner、绑定归属、回执归属与绑定状态在 Registry 单写锁内按同一任务记录判定：已提交请求的回执重放先于 connector 启用与 binding active 检查，成功 bind/unbind/close 后即使 connector 停用、绑定撤销或任务关闭，相同请求仍返回 `replayed=true`；对已撤销或他人绑定的新请求先于修订检查统一拒绝，非 owner 的新 close 仍要求 connector 启用且覆盖当前项目。正文保存与关联登记非跨库事务，部分失败返回已保存引用和未完成关联，按回执核对后重试。

## 关系记录与职责扩展契约

### 关系模型

下列类型是新增的证据关系语义，不声明与已有 RelationType 同名值兼容；适配必须核对方向及端点含义，不能直接混用。关系类型先定义、版本化；具体关系后续增量生成。首版端点使用 MemoryRef，实体索引作为定位入口，其规范实体标识需解析成受权记忆引用，不能直接冒充记忆 ID。

| relation_type | source → target 含义 | 端点约束 |
| --- | --- | --- |
| supports | 证据 → 判断 | 不能由相似度自动判定支持 |
| contradicts | 证据 → 判断 | 双向等价；保留条件，按下述消解契约处理 |
| possible_cause_of | 原因假设 → 观察到的问题 | 始终保留假设性质，确认关系不等于确认因果 |
| verification_method_for | 方法/用例 → 问题观察、判断或方案 | 描述如何验证，不表示执行过 |
| verifies | 结果 → 问题观察、判断、方案或用例 | 需注明验证条件及结果依据 |
| requires | 方案/行动 → 前置条件 | 是执行约束，不表示条件已满足 |

RelationRecord 字段与状态见[数据结构](#relationrecord-与-relationstatus)。确认表示关系经可定位依据或有权责任方确认，不把端点推断升级为外部事实；模型抽取默认 candidate，缺证不得自动 confirmed，candidate 只在显式未核实区呈现，不作为已验证路径。自定义关系名为字符串，启动目录校验未知类型、端点类别及策略引用；内置语义不可覆盖，只允许改展示名和说明。冲突消解：advisory 差异不自动合并；无法证明条件可比、存在多方冲突或证据检查不完整时不自动选胜者；模型结果是候选，即使高置信也不能代替独立依据；模型发现与冲突分类属于可选装配，不开启时可显式登记与复核。

未知类型、无效方向/端点、模型版本不兼容拒绝写入；端点未能解析保留为待处理项，不生成虚构边。真源关系记录先持久化到 Registry KV，再以 relation_id/revision 幂等更新图投影。关系修订保留历史，撤回和源隔离立即通过真源核验阻止使用；投影滞后只能降低完整性，不能恢复旧状态。关系与两端及证据均须可读；无权节点不可作为中间桥梁，响应不得泄露隐藏路径或节点数量。

涉及本次新内容的关系采用两步写入：先以带 `continuity` 的 `add` 取得服务端返回的正文单元并构造 MemoryRef，再通过 `continuity_relation` 提交 RelationRecord（签名见 S02，角色模式）。首版不接受客户端临时端点。第二步失败不回滚第一步；返回正文引用、关系提交状态与幂等回执，按 relation_id/revision 核对后重试，图投影失败另行修复，不重复抽取正文。关系登记与修订需校验真实归属的操作权和端点读取权，expected_revision 冲突拒绝。

### 查询输入与策略

下列为 `search` 的接续参数（`view_budget` 即下表 budget）：

| 字段 | 约束 |
| --- | --- |
| query | 非空文本，可选；用于向量/全文/实体定位起点 |
| anchor | MemoryRef，可选；存在时直接点读作为起点，不强制再做语义搜索 |
| task_id | 可选；指定时必须读取获授权的任务共同背景 |
| duty | 服务端注册的策略名，或 1–4 个策略名的列表；内置 general / diagnosis / testing / execution，其中 general 为缺省解析值且可显式传入，枚举之外取值报错 |
| view_budget | 可选 max_depth / max_nodes / max_edges / max_paths / timeout_ms；正整数，不得超过服务端上限 |

query、anchor、task_id 至少提供一个。仅 task_id 时以登记背景为起点；同时给 query 与 anchor（或任务背景）时，anchor 与背景固定起点，query 只用于发现与起点没有连边的职责经验候选，不参与排序。anchor 与 task_id 同传不自动创建关联。响应报告实际解析到的职责、策略版本和生效预算；配置默认职责与显式值的优先级为“显式值 → 连接默认值 → general”，均不影响授权。

业务 duty_ids 与经验适用职责可多值，查询 duty 只选择遍历策略，不是业务身份。团队自定义职责通过启动配置新增遍历策略；多职责查询按"数据结构 / `Duty`"中的合并规则执行一次展开。

职责策略映射为“关系类型＋遍历方向＋深度/数量限制”，不要求每条边写 duty。diagnosis 从问题沿 possible_cause_of 入边找假设，再沿 supports/contradicts 入边找证据；testing 沿 verification_method_for/verifies 入边找方法和结果，再找方法的 verifies 入边；execution 从已选方案沿 requires 出边找条件，并沿 verifies 入边找执行验证。问题没有明确方案关系时报告缺口，可另做语义候选检索，不能虚构问题到方案的连接。

需要跨任务经验且没有已知关系时，可从已授权任务目标/query/anchor 正文做有界语义候选发现。返回条目的 `view.discovery` 为 semantic_candidate，path_ids 为空；不得编造与原起点的关系，可将候选作为附加起点继续展开。无可用文本报 missing_input；候选与图共用总预算，额外候选不挤掉必需背景。

general 使用同一关系集合的有界通用展开。所有策略对返回判断/方案的直接反证、必要条件执行共同检查，共用总预算；不足时明确 unchecked_dependencies，不宣称完整。按 Scope/ID/摘要去重节点，按关系 ID/版本去重边，访问去重防环。固定模型和数据下，相同 anchor 不同 duty 应体现路径选择差异，而不是只重写摘要。

声明支持该能力的查询实现须支持端点解析、类型/方向筛选、逐跳授权、路径返回和预算限制，不可用私有 extensions 隐藏必需契约。图通道临时失败可返回起点及明确背景的 partial 结果；未装配能力返回 unsupported，不能伪装无结果。无图覆盖与确实无匹配边通过 coverage/gaps 区分。

覆盖清单由构建/查询流程维护（`ContinuityService.relation_coverage`），记录 `model_version`、已登记关系数量与投影数量、关系真源摘要的 `source_digest`、图投影水位 `projection_watermark` 与状态；清单持久于 Registry 的 `/continuity/coverage/relations`。只有已登记关系全部有真源引用且投影状态 committed（投影追平）才返回 covered_for_requested_scope；存在部分失败/未投影为 partial；无任何登记关系为 unknown（无可证明清单）。该状态只证明登记范围被处理并投影，不证明自动抽取无遗漏或外部世界无其他关系。

### Agent 能力发现与工具暴露

显式远程 MCP 与原生适配器的 `memory_search` 工具 schema 描述 query/anchor/task_id/duty/view_budget 及错误语义；接续模式下 duty 说明标注"当前服务未启用关系扩展"；工具说明明确“定位记忆并按职责扩展关系”，暴露支持的 duty 与缺省行为。系统提示词或 Skill 仅补充何时调用：恢复任务先读取背景、缺证时展开、形成结果后记录。不得仅靠一段提示词宣称已实现工具能力。

工具命名：内核 MCP 沿用 `memory_<方法名>`（`memory_add`、`memory_search`、`memory_continuity_task`、`memory_continuity_recover`，角色模式另有 `memory_continuity_relation`）；JiuwenSwarm 适配器为 `agent_memory_<方法名>`。服务端无法报告 `continuity_mode` 时适配器按接续模式注册（少注册优于误注册）。

第三方 Local Agent 经 stdio 桥只暴露五个模型工具：`memory_add` / `memory_search` 负责普通记忆，`task_add` / `task_search` / `task_manage` 负责任务事件、任务背景检索与任务管理。两类名称不得互换或共享旧混用入口；`task_add` 缺少任务或绑定身份时不能降级为 `memory_add`，`task_search` 缺少 `task_id` 时不能降级普通检索，`task_manage` 缺少当前操作必填字段时直接拒绝。`task_search` 只要求 `task_id`；`query` 可省略，省略或传空串时只读取该任务登记背景，提供 `query` 时才追加语义检索结果；普通 `memory_search` 仍要求非空 `query`。`task_add` 返回 `unknown` 时模型以完全相同的 `content`、`task_id`、`binding_id`、`event_id` 重试，由后端按事件幂等键核对正文并恢复，不新增恢复工具，也不得改用 `memory_add`。Local 桥不注册关系与恢复工具，二者继续由远程 MCP、原生适配器或内部接口提供。独立 HTTP Portal 的能力仍限于普通记忆，但模型入口统一使用 `memory_add` / `memory_search`；显式远程 MCP 工具与行为不变。

共享 `jiuwen-memory` Skill 同时服务 Local 与独立 HTTP Portal。两种模式统一使用 `memory_add` / `memory_search` 完成普通记忆；Local 另提供 `task_add` / `task_search` / `task_manage`，HTTP Portal 不提供任务工具。Skill 让模型先检查当前会话实际工具，缺少任务工具时不执行或伪造任务调用，也不把任务进展描述成可降级为普通记忆。

Local 工具的公开 schema 与桥入口使用同一组必填、可选和互斥字段规则。桥在调用现有 `add` / `search` / `continuity_task` 前拒绝缺参、空白值、错误类型、未知字段和当前 `task_manage.operation` 不允许的字段，错误信息必须指出工具、字段和期望值；`task_search` 的 `task_id` 必填、`query` 可选且允许空串，`memory_search` 的 `query` 保持非空，`task_manage(find)` 至少提供 `query` 或 `context_id`，`bind` 使用当前安装的连接器，模型不填写连接器、`scope` 或搜索 `context`。现有后端仍负责绑定归属、权限、修订号、幂等和恢复检查。

Provider/MCP Adapter 只负责注册、可信上下文、参数转换及结构化回写，不执行图算法。已固定职责可经连接配置提供默认值；多职责 Agent 可显式选择。宿主不能表达所需 schema 时由适配器显式转换并测试，不静默丢弃职责或路径。Agent 不需掌握全部边类型，关系策略由服务端维护。

本机 MCP 适配器绑定一个安装，Scope 固定为该安装的 `org + project`，与 hook 使用同一解析来源。工具 schema 不暴露 `scope` 或 search 的 `context`，桥在调用服务前自动注入；调用方绕过 schema 携带这些字段时必须拒绝。显式远程 MCP 不绑定本机安装，仍由调用方按要求传 Scope；两种模式不得互相回退。

## 结构化职责视图（role-view/2）

结果字段、条目状态规则、缺口码和元信息见[数据结构「职责视图结果」](#职责视图结果role-view2retrievalresult-可选字段)。关系覆盖没有可信全量水位时返回 unknown，不虚构 covered；遍历队列耗尽只表示本次有界展开结束，不能证明摄入覆盖或环境已核实。

所有引用和内容在返回前判权；无权信息不得以 item ID、计数、Scope 或缺口说明回显。必需交接引用不可用时 continuation_ready=false；可选经验通道失败可返回 partial，但必须说明实际可继续的边界。

## 来源治理与列表过滤

来源治理入口为 `quarantine_source(scope, source_key, reason)` 与 `release_source(scope, source_key)`，归入治理组（SDK、HTTP 和 CLI 提供，继续执行 `MANAGE_SPACE` 判权；内核 MCP 不暴露）。不可用来源集合 = 配置 `enabled=false` 的连接 ∪ 当前项目被隔离的连接。

- `search`（含视图路径）：不可用来源的条目在候选阶段过滤，关系的提交连接不可用时该关系不参与展开。
- `list`：不可用来源集合作为系统过滤谓词 `NOT system_metadata.continuity_connector IN {不可用连接}` 下推到 Engine，在分页与 `count` 之前生效，保证 `count`、`offset` / `limit` 一致；不得在取页后逐条抛 `PermissionDeniedError` 导致整页失败。
- `get`：单条命中不可用来源时返回 `PermissionDeniedError`，不区分不存在与受限。
- 隔离与解除即时生效，不改写正文，不删除关系；解除后恢复可见。

## 验证基线

- 每种产品独立认证和工具注册；伪造 duty、actor 或 binding 不得扩大权限。
- 前任离线且无交接单时，新产品能恢复已保存背景，未采集历史明确为缺口。
- 相同 query/anchor 不同 duty 返回正确关系类型与方向；对照纯向量、标签重排和无职责图展开，检查路径正确率及成本。
- candidate（兼容旧 proposed）、反证、环、超预算、失效端点、撤回边、图滞后、缺失通道、权限中间节点均有可验证行为。
- 任务映射重启可读；并发修订、事件重试、绑定撤销及任务关闭不误关联或重开。
- 不同主体或不同 context 不能复用服务端状态；非创建者可自绑定自己的 connector、解绑自身绑定，并可凭自身 active binding 关闭任务，但不能修改任务元数据或 background，也不能借用其他主体的 binding 关闭任务。
- 实际存量无需职责标签即可点读；关系补建幂等、可撤回，不改原正文，不误删后续关系。
- 结构化响应包含 view_meta.anchors / paths / gaps 和策略版本；工具 schema、默认职责与显式职责一致。
- `search` 不带接续参数时结果与改动前一致；接续模式下带 duty 返回普通结果与 relation_expansion_disabled。
- `batch_add` 导入：每任务一次背景追加；整批重放不产生重复正文；单项失败不影响其他项。
- `list` 在存在隔离来源时分页与 count 一致，不整页失败。
- 关系真源在 KV：普通 search / list / get 不返回关系，撤回与隔离立即生效。

## 与其它 spec 的关系

S02 是公开 API 和鉴权入口，登记 `add` / `batch_add` 的 `continuity` 参数、`search` 的接续参数、`continuity_task` / `continuity_relation` / `continuity_recover`、治理 `quarantine_source` / `release_source` 及 surface 覆盖。S03 承载 TaskRegistry 编排，S04 承载职责关系扩展与 `RetrievalResult` 可选字段，S06 明确具名管理端口及持久能力，S07 承载最终 DTO/编解码。S09 约束装配、能力、错误、health 和关闭。本规约不自动赋予现有插件这些能力。

逻辑 DTO 经统一 HTTP/CLI 契约解析；MCP 保留嵌套 schema。远程产品桥只转发到同一服务，不在产品内装配第二个 Registry。配置与可执行接入步骤见[示例](../../examples/role_memory/README.md)；正式产品联调和真实历史样本不由协议替身测试代替。

### 派生构建能力与依赖判权

写入链通过 `supports_exact_metadata_lookup` 声明真源系统元数据等值查询的写后可读能力。派生构建启用前必须验证；不支持的实现（含文档模式）默认 false，此时配置派生构建即启动失败。派生输出以 `continuity_source_refs` 保存原始事件 MemoryRef 的 JSON 列表，读取正文前重新验证源摘要与读取权限；普通搜索不能验证依赖时不得返回该输出。

`ContinuityRecovery.kind=derivation` 核对已保存计划和输出标识，不写业务正文；回执置 partial 并要求重试原写入完成后续关联。已有计划的普通重试不因当前模型版本变化而重跑；显式新批次重建仍是独立能力，且只产生 created / reused。

### 时间映射与字段信任边界

接续时间映射：带 `continuity` 的写入，`event_time` 写入原始事件所有分片的 `temporal.t_event`，优先于正文日期推断；缺省时沿用摄入时间抽取规则。`occurred_at` 仍写入 t_message。

接续字段信任边界：`continuity_*` 仅由接续内部写路径注入，普通公开写入/更新不得设置；`add` 的 `continuity` 参数经 DTO 验证后由内部写路径注入，经 Command/Engine/RawPayload 传递；Ingestor 不解析信封，信封摘要仅作持久核对依据。

派生时间边界：`event_time` 只设置原始事件 t_event；created 派生输出不自动继承来源时间，按自身正文日期推断，无法推断则为空。reused 保留目标既有时间。来源时间检索不保证召回派生结果，查询侧不自动沿来源引用扩展时间谓词；同事件声明驱动的继承与来源时间联查均为后续能力。

### 缺口码

| 码 | 含义 | 阻塞 |
| --- | --- | --- |
| `relation_expansion_disabled` | 接续模式不展开关系（仅当调用方要求非 general 职责） | 否 |
| `budget_exhausted` | 视图结果超过 `top_k` 被截断 | 否 |
| `task_not_found` | 给定 `task_id` 未登记 | 否 |
| `background_unreadable` | 任务背景引用无法解析（不披露条目标识） | 按存储的 `required` |
| `background_unavailable` | 任务背景条目不可读（不披露条目标识） | 按存储的 `required` |

### JiuwenSwarm Adapter 调试日志

启用 continuity 后，Provider 的 INFO 日志包含 `[continuity.request.start/success]` 和 `[continuity.prefetch.start/result]`。任务请求记录 operation、task_id、当前 Session 的有效 binding_ids、request_id 与 revision；预取记录 items、gaps、blocking_gaps 和 gap_codes，不输出正文、查询描述和凭证。成功返回不代表宿主已接受或注入背景；该阶段由宿主自己的日志确认。

异常记录 `[continuity.request.failed]`；HTTP 错误响应记录 `[continuity.request.unconfirmed]`，保留 status/operation_id/retry_action。日志不是恢复真源，恢复仍读取冻结请求及结构化结果。

共享 SDK 池记录 `[continuity.runtime.created/reuse/release/closed]` 的 runtime_id、使用计数和在途数量。等待超时或取消记录 `wait_timeout/wait_cancelled`，不表示底层操作已终止。
