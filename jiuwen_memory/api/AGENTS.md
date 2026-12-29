# Agent Memory API（接口层）

专属 Swarm 启动迁移通过 `merge_swarm_documents` 调用存储层的离线合并操作。只处理经启动流程核验的目录和安装身份，不开放 HTTP 或 MCP 迁移入口。

**规约文档**：[S02-memory-api.md](../../docs/specs/S02-memory-api.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。
>
> **文档分工**：`docs/design/architecture.md` §6 = 已实现接口清单；本目录 = 已实现代码；S02 = 详细用法与方法总览（含尚未实现标注）；`docs/features/api/`（F01–F10）= 特性决策。尚未实现接口上库后须同步 S02 与 §6。

统一对外 Core API，所有接入形态（SDK/CLI/MCP/HTTP）最终映射到 `MemoryAPI`。本层是控制层的薄封装：做参数装配与鉴权，编排逻辑全部在 `jiuwen_memory/control`。

审计完整性接线保留返回快照判权、完整工具参数、授权插件能力和 Runtime 生命周期；
当前能力及部署边界见 [F04](../../docs/features/common/F04-security-interfaces-and-encryption.md)。

个人记忆纠正／遗忘先复核绑定与真源读取权限，再委托 MemoryAPI.update／delete 判定修改权限；纠正采用 SUPERSEDE，遗忘采用 FORGET。

个人 Portal 的可信浏览器上下文允许非委托用户管理本人范围内的未分享群体条目；列表、检索与单条操作沿用原有鉴权。普通工具请求仍执行群体可见性规则。

`continuity_list_tasks`、`continuity_read_task` 和 `continuity_read_task_records` 是可选进程内只读能力。先检查任务空间的内容 READ，再以记录的完整五维地址执行 `get` 安全检查。任务读取的空间上限也覆盖递归依赖，按键精确读取同样适用。

Portal 入口确定手动新增的范围和来源。实际写入由 `MemoryAPI.add` 执行授权。

个人列表的可选 `page_anchor` 只传给聚合层定位，不能用于选择授权范围、身份或放宽作者过滤。
个人列表的来源、Agent、文档项目、认知层级、记忆分类、生命周期及正文／标签子串筛选委托控制层在完整
授权集合上执行后分页；过滤字段不改变授权。来源优先读 source_app，并可对历史记录从
continuity_connector、author_agent 或 author_principal 的安装身份做兼容解析，不依赖
当前 connector 登记；格式匹配不是身份证明，也不从当前应用或任意 Agent 名称猜测。
Agent 使用 scope.agent，文档项目使用
system_metadata.project（缺失时回退 coords.project）；选项来自完整授权集合，不从当前页或应用名猜测。
memory_class 读取 system_metadata.memory_class，支持自定义分类和未分类；tier 使用完整
MemoryTier 枚举，两者独立，不把 archival 层级和 archived 生命周期混为一谈。
个人全量检索显式组合全部项目谓词（含缺失项目的旧 KV 记录），来源／作者谓词仍以 AND
约束；来源按与列表相同的记录解析规则识别，只有精确命中来源的记录计入 10000 上限，
再以 unit_id 收窄召回候选。新写入的来源由接入装配显式提供，普通 MemoryAPI.write
不按 Agent ID 格式推断。普通 MemoryAPI.search 的默认项目范围不变，不直接访问影子
索引或改全局策略。
每个检索子查询先通过 MemoryAPI.list 取得精确绑定 Scope 且满足来源／作者条件的
已授权 ID 集合，并以
unit_id IN 在召回截断前收窄，避免文档跨 session 召回与严格点查口径冲突；候选总量
超过 10000、快照不完整或候选 Scope 不匹配时拒绝，不吞掉回读错误。

HTTP 和 SDK 使用 `open_config_overlay` 定位配置库。文件路径由可信启动器提供，
必须来自实际加载的配置文件。`document_llm_instances` 只列出配置声明的具名模型，
读取和写入授权仍由宿主负责。
内置 SDK 适配器的 Portal 装配辅助函数只供仓库内接线。页面请求由已有公开 API 处理。
私有 `_should_write_document` 重导出现有配置归一函数，供内置适配器判断文档流程装配，
不新增 MemoryAPI 方法，也不公开底层配置对象。

USER.md 共享编辑按物理正文合并重复命中，对各 agent Scope 逐个 WRITE 鉴权后
注入内部 `_authorized_profile_scopes`；外部传入该键时拒绝，边界以 S02 为准。


共享文档删除通过内部查询端口的 `body_contains` 按实际 Markdown 块筛选候选路径，接口层不读取原始文件。跨行正文不得拆成索引行拼接判断；最终定位仍由存储写窗口复核。

## 模块地图

个人对话的显式遗忘由 write_ops.py 为非委托用户绑定当前 Scope 的 `ForgetAccess`。
读取和删除回调分别经过 list/search/get 与 delete 的 PEP 和审计。写入授权不能替代删除授权。
补充检索报告通道错误时终止本次遗忘。内部原子遗忘能力与公开条件删除能力分开校验。
公开删除与内部删除共用 query_ops.py 的鉴权和审计流程。内部准备回调在全部鉴权和审计预检
通过后、真源删除前执行。候选选择、调用 Evolver 和清理上下文由控制层编排，接口层不接收 Evolver。

`runtime_configuration.py` 提供公开的 `sdk_continuity_runtime_identity` 配置检查辅助，
只返回规范 Registry 路径与有效配置摘要；不构造 runtime、Store 或锁，不暴露 Config/SecretValue。

| 文件 | 职责 |
|---|---|
| `memory_api_impl/continuity_ops.py` | 角色接续 PEP、可信连接匹配、原引用/关系依赖核验；入口为 `continuity_task`/`continuity_relation`/`continuity_recover`/`quarantine_source`/`release_source`，可靠写入与职责视图分别并入 `add`/`batch_add` 的 `continuity` 参数与 `search` 的 `task_id`/`anchor`/`duty`/`view_budget`；`list` 下推不可用来源谓词，并对每页条目逐条复核依赖证据、剔除不合规条目（不整页报错）；`batch_add` 的相邻接续项按 scope 分组后各合成一次 `record_batch`，正文批写复用 `add` 的作者标记/`source_ref`/审计步骤，`search` 的视图组装委托 `Continuity.view_result`，本层只做类型转换 |
| `__init__.py` | Access 唯一公共导入面：重导出 Core API 所需类型、异常、装配函数、Trusted 初始化、SDK 本地视频导入预检与日志脱敏辅助函数；`assemble` 和 `assemble_runtime` 可用具名参数 `log_handler` 传入业务日志处理器；一次性维护工具用 `assemble_maintenance_ports` |
| `access_security.py` | 公开安全装配辅助。提供 dev Authenticator 与 `register_trusted_principal`，Trusted 初始化委派实际认证器。私有 `_build_security_runtime` 从同一装配上下文选择并检查 Runtime，公开 mapping helper 复用它。`fixed_personal_owner` 沿用 Runtime 选择规则并读取插件声明 |
| `managed_configuration.py` | `ManagedConfiguration`：通过可信宿主授权回调访问配置管理，不向页面暴露内核或存储 |
| `memory_api_impl/personal_memory.py` | 按认证身份判定个人范围和历史记录归属，复用 MemoryAPI 做单条读取和检索候选限制；仅接受宿主附加的 Operator 管理视图属性放宽同组织范围发现 |
| `memory_api_impl/shared_project_memory.py` | 项目共享 Scope 与过滤器构造、跨 Scope 名次合并；仅由 Local 受信接入和服务装配使用，公共函数由 `api/__init__.py` 统一重导出 |
| `collective.py` | SDK 和受信 HTTP 宿主的群体坐标绑定与子集验证 |
| `memory_api_impl/collective_ops.py` | 结构化来源写入和成员治理的 PEP；record_kind=daily + infer=False 的单源日记复用授权与写入流程，不调用抽取模型；读取成员事实后由 PDP 生成群体召回计划 |
| `_credential_maintenance.py` / `_credential_config.py` | 私有 Compose 运维入口，选择实际共享的 SQLite 认证配置，仅装配认证、审计及密码学。授权事件先写，结果事件落盘后才输出。 |
| `memory_api.py` | MemoryAPI 抽象接口：统一语义定义（add/batch_add/check_write/media_resources/search/list/get/update/delete/evolve/read_md_file/edit_md_file/admin/inspect/trace/audit/grant/revoke/space 管理）；另有写入回执的进程内可信探测（`supports_operation_receipt` / `operation_receipt` / `receipt_evicted` / `receipt_epoch`）和项目共享记忆装配能力（`supports_project_shared_memory`），均为非抽象默认成员、不进传输契约 |
| `memory_api_impl/` | 具体实现目录 |
| `memory_api_impl/assembly.py` / `managed_assembly.py` | 公开装配及托管配置注入（含写入编排：执行器、per-user 锁、`WriteOrchestrator`，并在 `deployment.multi_instance=true` 配进程内锁时装配失败）：assemble 返回 MemoryAPI；assemble_runtime 返回 api/authenticate/start/start_background/close 句柄，并在创建 SDK 时设置进程共用的日志输出；assemble_server_runtime 增量提供安全组合与共享 audit。私有 Kernel 持有原始端口。close 先停止准入，再等待 watcher/摄入/调度任务结束；wait=False 由单个收尾线程完成屏障与资源释放，wait=True 等待并报告异常；共享所有者统一关闭 shadow 和安全依赖 |
| `memory_api_impl/local_memory_api.py` | LocalMemoryAPI facade：构造、属性，公开方法由 mixin 提供 |
| `memory_api_impl/local_support.py` | 入口校验（含 F16 `message_role`/`role` 格式、与 `continuity` 互斥及更新 patch 拒绝）、过滤/谓词、空间投影等无状态辅助函数，以及私有可信预检目标值对象；不扩充公共接口 |
| `memory_api_impl/pep_ops.py` | PepOpsMixin：空间事实、`_authorize`、审计、`check_write`、`check_configuration_access` |
| `memory_api_impl/agent_view_ops.py` | AgentViewPorts 在内核构造时固定宿主读取策略和一次性凭据领取端口。credential_slots 只向已认证本人提供可引用的片段序号。AgentViewOpsMixin 复用资源读取判权并额外检查可信等级授权、当前版本和片段绑定。use_credential 仅消费可信宿主签发的一次性执行计划 |
| `memory_api_impl/human_view_ops.py` | HumanViewOpsMixin：可选 begin_human_view/finish_human_view 安全入口；Runtime 适配器转发到 API，API 内执行认证并经 Engine 返回用户访问正文 |
| `memory_api_impl/write_ops.py` | WriteOpsMixin：add/batch 与落点解析，鉴权后走 CommandService；`system_metadata.merge_extract` 在此剥离并校验，调用级开关与部署级开关取逻辑与，不进入 MemoryUnit；`add_async` 的 `@privacy_operation` / `@traced` 覆盖路由、鉴权与写入整段操作，三者经注入执行器分别走 llm / io 泳道 |
| `memory_api_impl/query_ops.py` | QueryOpsMixin：search/list/get/update/delete/evolve/batch_update，鉴权后走 Query/Command；无路由文档模式的 search 在 API 层把 project 坐标折算为收窄谓词；个人模式逐范围授权读取；Schema 更新对 Command 返回的计划逐项鉴权后提交；evolve 的 dreaming 三态分发委托 `DreamingCoordinator`；batch_update 编排唯一真源在此层——`engine.permission_contexts_for_update(selector)` 取候选鉴权后逐条走单条 update 的 prepare→鉴权→commit 链路（引擎不提供整批方法），`selector.limit`/参数 `limit` 统一正整数校验，逐条模式 limit 只做下界承诺不截断候选集 |
| `memory_api_impl/profile_ops.py` | ProfileOpsMixin：Dreaming 用户画像、个人及共享目录摘要的鉴权、整文档读写和生成回调；读写经 MdOpsMixin 的公开 Markdown 入口。条目进度确认后才并发生成目录摘要和画像。个人画像逐条校验来源，复用本人项目和团队非日记条目的巩固授权。 |
| `memory_api_impl/md_ops.py` | MdOpsMixin（F08）：`read_md_file` / `edit_md_file`，经 Engine 窄端口委托（非经 `_commands.write`/`_queries.get`）。鉴权对齐 `get`（READ 单段）/ `add`（WRITE 单段，edit 走继承式 SUPERSEDE 本质是写新记忆，D5）；`read_md_file` 的鉴权与审计 target 是折算后的空间级反查 scope（与写入侧对落点判权对称，空 space 不绕过空间轴判权），折算不出退回 raw scope 时判权/审计/反查三轴同轴；project 解析在 Engine 层 `project_from_context`，本层不拆 Context。返回前剥瞬态键（coords 等是路径解析依据，不是条目属性）。`edit_md_file` 经 `_ensure_space_writable`（与 `add` 同，装配空间级判定时由 `ENTRY_RULES` 登记 `edit_md_file` 触发状态校验） |
| `memory_api_impl/dreaming.py` | DreamingCoordinator + DreamingDriverJob：dreaming 编排（PEP 边界）——leader-only 注册、`CANCEL_REQUESTED` 持久化幂等注销、generation 隔离旧代 Driver、生命周期操作串行与短状态锁分离、按 leader 任期缓存恢复结果、每 tick 持续授权（`created_by` 复验）、fan-out 逐桶裁决；Coordinator 只持鉴权、提交、调度、注册表、Engine 候选 scope 枚举窄端口，不反向持有完整 API；驱动 Job 每 tick 经 `commands.evolve` 提交一次性 EvolveJob |
| `memory_api_impl/admin_ops.py` | AdminOpsMixin：任务、admin、治理、verify_audit、grant/revoke |
| `memory_api_impl/dreaming_security.py` | 私有注册身份快照编码；只消费受控上下文和服务端注册表，不接业务 payload、不保存原始凭据、不续期认证 |
| `memory_api_impl/space_ops.py` | SpaceOpsMixin：Space CRUD；`delete_space` 经 SpaceLifecycleService |

`human_view.py` 提供增量 HumanView/HumanViewRuntime 安全能力协议，Server 装配结果
可供 HTTP 接入组合；begin/finish 统一转发到 MemoryAPI 的可选用户访问控制方法，
不加入普通机器方法目录，也不向 SDK/MCP 暴露还原参数。
assembly 为处理、KV、构建及用户访问控制装配同一 PrivacyProtection，并绑定最终 AuditLogger。
启用前检查已有 KV 与文档 shadow 中的保护标记及策略。文档模式区分普通文档和已提交
的保护快照。个人及团队文本写入及受控编辑经过文档保护提交。监听器在写入影子索引前再次保护外部修改。
get_agent_artifact 先验证技能或个人摘要的归属、当前内容和清单，仅交付脱敏快照和版本。
Agent 专用读取授权仅由可信 Runtime 注入。人机认证、普通读取和 Agent 披露互不扩大权限。
API 边界保护路由预览、查询文本/上下文和批量回显；更新准备只校验并保留分级，允许
可信构建处理使用原文，落盘边界统一保护。用户访问控制 begin 和 finish
均复用既有 get PEP，分别检查初次请求身份与认证后人的身份。HTTP 传入延迟执行的
可信认证上下文，API 内才执行常规认证；人机认证也在 API 入口内委派。私有披露协调器
的还原回调返回 API，由 API 调用 Engine 的 HumanViewRenderer 并返回结果；离开 finish
上下文不得调用还原回调。不具备 Engine 专用能力时拒绝启用用户访问控制。
实现层 `bind_human_view` 仅供可信装配注入依赖并取得转发适配器，检查 Engine 能力且
拒绝重复绑定；还原回调只在 API 对象内部接线，不纳入 MemoryAPI 契约或机器路由。

## 行为铁律

- `write_ops.py` 只在个人文档单条写入完成身份与权限校验后读取系统绑定的 `document.direct_kind`。禁止通过来源标签、同步归属键或用户参数选择原文分类。回执和返回结果均剥除瞬态键。

- **个人空间经验点读**：以条目真源及返回快照的类型、作者和空间判权。成员表为空且只登记
  一个用户归属主体时，该用户本人可 `get` 本空间的系统经验。此例外仅适用于点读。

- **内核配置装配**：默认 AgentEngine 的依赖继承和运行模式选择由内核装配入口处理，
  JiuwenSwarm EE 镜像通过 `resolve_deployment_context()` 复用同一规则解析部署依赖，见 S08。
  独立安全 Runtime 和纯配置读取沿用通用数据合并。

- **明文拒绝边界**：加密读取遇到明文沿原 BackendError 异常契约失败，跨空间部分失败不能吞掉专用拒绝信号。MemoryAPI 签名、返回类型与公共导出不增加迁移或错误结果类型；维护工具独立位于 deploy/migration，不在 API、启动或后台读取中执行。

- **静态加密装配边界**：构建组件前核查部署声明，ConfigSource 安装位置变更门禁后
  回填当前上下文；公共 manager 解析执行保护清单准入，替代插件不得绕过统一开关。
  包装接线遵循同一装配作用域和上游资源所有权/失败回滚生命周期。

- **同步写入回执与条件删除**：`add` / `batch_add`（及其 `_async`）的可选 `operation_id` 标识一次逻辑写入：单条一张回执，批量整批一张（与单条同表、同键空间、同上限，回执 `scope` 为批级 `scope`（org 为空时补为调用方 org），未给则为 `Scope(org=调用方 org)`）。回执按认证主体与 operation_id 隔离、再校验目标 scope，不能跨空间探测；重放判据为正文一致（批量按各项正文顺序），不一致或同 ID 在途返回 `ConflictError`，单条与批量不共用同一 ID；重放返回首次的实际结果、不重写、不重试被拒项；`outputs[].created` 以 `t_ingest` 与本次调用起点比较，不设容差窗口。MCP `memory_add`/`memory_add_async`/`memory_batch_add`/`memory_batch_add_async` 透传 `operation_id`，HTTP/CLI 不暴露该参数。回执探测是 `MemoryAPI` 上**声明的非抽象能力**（`supports_operation_receipt()` 为真时 `operation_receipt` 和 `receipt_evicted` 可调用，`receipt_epoch` 为只读属性），ABC 默认 `False`，`WriteOpsMixin` 覆盖为 `True`（它持有回执表）——持有回执表的装配必须覆盖，否则同步引擎无法通过内核回执核对丢失响应的写入（`tests/unit/api/test_add_operation_receipt.py` 与 `tests/unit/jiuwen_memory_entry/local/sync/test_engine_real_receipt.py` 用真实装配锁住）；调用方先查能力再探测、不得按 `hasattr` 猜，且不进传输契约。创建归属键 `sync_created_by` / `sync_initial_digest` 由调用方经创建入口（add / batch_add 的批级与逐项 `system_metadata`）写入，`_reject_kernel_system_metadata(creation=True)` 只在创建边界放行；内核不据其判定，只在去重合并与 `update` 时保留，`update` / `batch_update` 改写它们返回 `ValidationError`；不为此另设写入端口。`DeleteSelector.expected_digests` 只在 `supports_conditional_delete()` 为真时可用，摘要比较与删除须同一事务；不支持的后端必须拒绝该参数。默认后端不支持原子条件删除。本机同步清理保留待删单元并记录原因，禁止退化为普通删除。
- **项目共享记忆能力**：装配器消费成对文档端口声明的 `StoreCapability.PROJECT_SHARED_MEMORY` 并结合文档写入开关，结果固定为 `supports_project_shared_memory()`；Local Service、Hook 与检索门禁只读取该能力，不解析 Markdown / Shadow 的 target 名。未声明、仅一端声明或未开启文档写入均保持原私有 Scope 行为。
- **关闭失败必须可观察**：Runtime 在变更状态前校验 Scheduler 关闭上下文，逐步隔离收尾错误。无法确认后台组件停止时不释放 leader 锁或存储；确认停止后，锁释放失败仍继续存储清理。等待关闭汇报单个异常或 ExceptionGroup，影子索引清理失败不得静默吞掉。

0. **写入 metadata 明确分区**
   add/batch/update 入口只接收 `system_metadata` 和 `user_metadata`。两者分别校验、
   分别合并并原样委托 Engine；用户过滤规范路径为 `user_metadata.<key>`。

1. **本层不做编排**  
   `MemoryAPI` 只做三件事：鉴权（PEP）、参数装配、委托 typed Control application ports。
   数据面经 `MemoryCommandService` / `MemoryQueryService`，治理经 `GovernanceService`，
   Space 删除事务经 `SpaceLifecycleService`。编排逻辑（write 路径、search/list 取数、
   evolve 调度、purge+delete）全部在 `control`，禁止在本层堆业务逻辑。

周期 HIERARCHY 的准入回调由 API 注入并绑定 home；每轮读取及每批写入前重新走 PEP、
刷新空间事实并检查可写状态，不沿用注册时许可。执行层只调用回调，不持有身份。

2. **调用方身份不下沉**
   身份取自 `security.auth.actor`；鉴权通过后只透传已鉴权的 target `scope`，`security` 及其中的 actor 不传入控制层/检索层/构建层/存储层。

3. **search 参数拆分在本层边界**
   `search(query, context, *, security, ...)` 中的 `context: Context` 在本层拆开：
   - `context.scope` 作独立轴穿透到 Engine
   - `context.extensions["max_tokens"]` 由 API 边界解析为 `RetrievalQuery.max_tokens`
   - 其余 `context.extensions` 写入 `RetrievalQuery.extensions`
   - `context.extensions["query_context"]` 校验为字符串序列、转为 tuple 后写入 `RetrievalQuery.query_context`；该 key 移除后不参与鉴权、硬过滤或插件透传

4. **admin_* 不经 Engine**  
   `admin_get/set/all` 直达 `PolicyManager`，不经过 `MemoryEngine`（Engine 中对应方法抛 NotImplementedError）。
   统一按根 Scope 的 ADMINISTER_SYSTEM 判权，需 ROOT，不是 MANAGE_POLICY。`audit` 的
   READ_AUDIT 也以根 Scope 判权，ADMIN 不足；`create_space` 仅本 org 可由 ADMIN 执行。
   空间成员/策略仍按既有空间治理轴和授予上界判断，不能用组织 ADMIN 取代空间事实。

5. **写入同步/异步桥接**
   `add` / `batch_add` 分别桥接对应协程入口；batch 在本层逐项归一化、鉴权、space 校验和审计后委托 Engine，默认按输入顺序返回 partial-success outcomes。同步方法内的协程桥接统一用 `common.loop_runner.run_coro_sync`，不得再直接 `asyncio.run`；活动事件循环内由它改经独立守护线程桥接，`LoopRunner` 自有 loop 线程内则直接抛 `RuntimeError`（见 `common/AGENTS.md`）。

6. **space 必须在 API 边界执行策略校验**
   `scope.require_space=true` 时，具体 target scope 缺少 `space` 的数据面/治理面操作必须在 `LocalMemoryAPI._authorize` 拒绝并记录 deny audit；`Scope()` 根管理面与 org 级 `list_spaces/create_space` 鉴权目标不受此策略影响。

7. **space policy 在 API 边界注入可信资源事实**
   已创建 space 的 `principal_path` 由 `SpaceManager.get_policy` 提供，`LocalMemoryAPI` 在调用
   `Authorizer` 前把它写入服务端构造的授权资源描述；调用侧 metadata 不得覆盖 space policy。

8. **list 对实际返回资源逐条鉴权**
   请求级 `memory_types` 鉴权通过后，API 必须调用 Engine 的
   `list_with_permission_contexts` 一次取得当前分页及其真源权限上下文，再逐条 READ 鉴权；
   不得把未指定类型解释为可绕过类型路由，也不得用两次分页分别读取上下文和内容。
   API 在委托前复制 `extensions`、规范化 `filters`，并把权限路由值作为系统过滤条件
   与用户过滤做外层 AND；返回 `MemoryListResult` 的 count 为分页前匹配总数。
   `inspect` / `trace` 同样逐条 READ 判权（包含每个祖先），权限上下文必须由本次返回
   MemoryUnit 的同一快照构造，不能另读一次上下文后返回旧内容。
   `get` 保留请求 ID 的前置鉴权，并在引擎选定版本后对实际返回快照再次 READ 判权；
   `as_of` 选中另一版本或同 ID 内容变化时，不能沿用预读的作者、Scope 或类型路由。

9. **Space 删除覆盖全部子 Scope**
   `delete_space` 鉴权后调用 `SpaceLifecycleService`：先 `MemoryEngine.purge_space`
   清理同一 `org + space` 下所有 user/agent/session 子 Scope 的真源和索引，再委托
   `SpaceManager` 清理 messages 与管理元数据，并汇总 `deleted_counts`。本层只做
   membership 缓存失效与入口审计，不得内联 purge+delete。装配在经验空间与
   `author_key` 都已配置时把按作者清除的登记回调经 `space_lifecycle.on_deleted`
   注入该服务（mem2.0 §2.5.2，见 F10）；条件不满足传 None，服务内部按缺省构造。

## PEP 鉴权流程

```
MemoryAPI.method(scope=target, security=RequestSecurityContext)
  → identity = security.auth.actor（actor 只能来自这里，不来自业务 payload）
  → 校验上下文来源、完整性、时效与需在线复核的凭据（必须先于任何业务端口访问）
  → 构造 PermissionContext（add/search/list 请求条件来自入参；list 实际 unit 与 get/update/delete 来自 Engine 真源元数据）
  → Authorizer.authorize(auth=security.auth, resource=<服务端事实>, action=<对应动作>, env=...)
    → 通过 → 委托 Command/Query/Governance/SpaceLifecycle 端口或 PolicyManager/Scheduler（仅传已鉴权 scope，不传 identity）
    → 拒绝 → 抛 PermissionDeniedError
  → 落审计事件（含 identity + action + target_id + 时间）
```

角色任务在项目 WRITE 之上还要执行任务级判权：owner 管理元数据、背景和绑定；非 owner 只能自绑定认证主体自己的启用 connector、解绑自身绑定，并凭自身 active `binding_id` 关闭任务。非 owner 的 bind/unbind/close 不得夹带任务元数据或背景修改，close 不得借用其他主体的绑定。owner、绑定归属、回执归属与绑定状态由 Continuity 在 Registry 单写锁内按同一任务记录判定，connector 配置校验通过 `connector_policy` 策略回调注入：owner bind 保留细分 ValidationError，参与者统一 PermissionDeniedError，已撤销或他人绑定的新请求先于修订检查拒绝。已提交 `request_id` 的重放先于 connector 启用状态与 binding active 检查；同 request_id 内容不同返回冲突，参与者回执在同一原子提交内记录服务端提交主体与确认 connector。旧 Continuity 插件必须迁移到带 `connector_policy` 的 `task` 签名，装配期校验缺失即失败。

## 与其他子目录的边界

**本模块管**：
- 统一对外接口定义（语义一致性）
- 鉴权执行（PEP）与入口审计
- 参数装配（context 拆分、RetrievalQuery 组装）
- 同步/异步桥接

**不管**：
- 编排逻辑（归 `control/MemoryEngine`）
- 记忆写入/落盘（归 `construction`）
- 检索链路（归 `retrieval`）
- 存储操作（归 `storage`）
- 策略存储（PolicyManager 实现在 `control`）

## 本地约束

- `job_cancel` 对 `ing_` 任务要求显式 scope，查询真实任务后执行 WRITE 判权、审计与
  完整性预检，再委托 IngestJobController；不得退到 Scheduler 或从调用者身份猜 scope。
  `job_status` 保留取消请求、部分写入及重试核对标记；终态取消不覆盖原结果。

- dreaming 驱动提交派生任务后须立即调用 `link_child`，两步之间不得让出调度循环，以便执行前绑定父任务取消生命周期。注销先持久化 `CANCEL_REQUESTED`，Driver 在 tick 开头和提交前复核 `state + generation + job_id`；阻塞式 Scheduler 调用不得发生在协调器短状态锁内。
- 主备模式仅将分布式锁竞争视为正常待命。Coordinator 串行处理竞选、恢复和周期写请求，Runtime 在调度器收尾前停止并等待竞选。
- 单实例仅在常驻启动恢复时有界等待残留租约，等待可由关闭请求中断。文件锁冲突、后端异常以及在线注册和注销不进入启动重试。获锁后重读注册表再换绑任务。
- dreaming 的 `created_by` 保留五维 actor，并由 API 写入私有 `_request_context_v1` 字符串快照。
  恢复只从服务端注册表读快照，保留原角色、到期时间、凭据复核能力及委托 ID；每 tick
  生成新的受控请求上下文，再走唯一 PEP。只有 actor 的旧记录跳过恢复，不能补猜身份。
1. `security` 为必填参数，类型 `common.security.types.RequestSecurityContext`；只能来自
   `auth_middleware.authenticated()` 或 `request_context.internal_context()`。不得从 payload
   或目标 Scope 自述身份（legacy 自述入口已删除，进程内调用方一律走
   `internal_context(authenticator)`——身份由认证器产出，`scope` 只作操作目标）。除
   `check_write(scope, security, *, ...)`
   为兼容旧第二位置参数外，其余公开方法均要求 keyword-only。
2. 授权面（`grant`/`revoke`）的公共类型是 `common.security.types.Grant`/`Action`；`control.types`
   只兼容再导出同一对象，不得定义第二套类型或结构转换。`grant_id` 由服务端生成，`revoke`
   按 ID 精确、幂等、单调撤销；管理入口与实际 Authorizer 判定必须使用同一具名 GrantStore，
   不得双写旧 `PermissionManager`。
3. 所有数据面方法（add/batch_add/search/list/get/update/delete/evolve）都需要鉴权，治理面（inspect/trace/audit）也需要鉴权。`LocalMemoryAPI._record_audit()` 先剥除 detail 中的 decision/request_id，再写入服务端真实判定与受控请求 ID；系统字段不占普通 detail 键数预算。
4. `verify_audit`（审计完整性验证，可选 provider 实现）是独立于 `audit` 的管理面入口：新入口按 `VERIFY_AUDIT` 对根 scope 判权；既有 `audit` 亦按目标动作 `READ_AUDIT` 鉴权（授权记录按 action 精确匹配，不与普通 READ 互认）。验证只收服务端参数（不接受调用方传入 digest/key/proof）；provider 与专用 `audit_verify_guard` 必须成对注入，全量验证占一个独立并发槽，耗尽抛 `RateLimitedError`。guard 耗尽发生在授权通过后，审计事件保持 `decision=allow`，并沿用 `workload_guard=exhausted` 表达容量准入失败，不得混入 `decision=deny` 的鉴权拒绝事件。guard 准入后先落验证尝试审计、再调用 provider，provider 抛完整性异常时仍须能追溯发起者与发生时间；成功或异常路径不重复写完成事件。`page_size` / `max_samples` 截到服务端 `globals.audit_verify_max_page_size` / `globals.audit_verify_max_samples` 装配出的可信 `AuditVerificationLimits`；装配边界只接受真正的整数（拒绝 `bool` 和字符串），并把非法类型或范围统一翻译成 `ValidationError`。provider 返回 samples 由 PEP 再截到有效上限。未装配 provider 时返回 `unsupported`，不降级成 clean。HTTP 在认证中间件产出可信上下文后通过同名 `/v1/verify_audit` 暴露原返回值，容量限流映射为 429；CLI 通过同名 `verify_audit` 命令和同一 JSON 契约暴露；MCP 经 `memory_verify_audit` 工具暴露同一契约（`after_sequence`/`page_size`/`max_samples`/`anchor_policy` 透传）；legacy handler 暂无一等入口。进程内调用必须显式传安全上下文。
5. 装配由 `assembly.assemble` / `assembly.assemble_runtime` / `assembly.assemble_server_runtime`
   完成，内部经 `_build_kernel`
   与各 Producer 的 `dep/build_named/build` 组装；Retriever 的 `domain_store()` 与内部
   `_Kernel.storage` 引用同一个全局 manager（`globals.store_manager` 指名，默认
   `store_manager.default`）。顺序铁律：
   ConfigSource → `store_manager.default`（composite 再 dep 各 Store，含 `kv_store.default`；
   若 default 为 encrypted target 则其 raw 指向具名实例）→ `_Kernel.kv = manager.kv(端口名)`。
   统一静态加密开关开启时，resolve 验证 manager 完整保护清单与 KV/FS 保护健康，
   替代 manager 缺少保护契约必须拒绝启动。`RoutingKVStore` 须作为 raw 落在加密层内；同实现换 Redis
   用 `kv_store.url` 晚绑定，不要为换 URL 预装多套 Routing 槽位（F01 §2.1.5 / S08）。
6. 实现类（LocalMemoryAPI）不对外暴露，外部只依赖 `MemoryAPI` 抽象接口。
7. `job_status` 统一查询 Scheduler 和长耗时 Ingest 任务；Ingest 任务必须显式传入
   target `scope`，由 API 对任务真实 Scope 执行 READ 鉴权并记录审计。
8. Access（`jiuwen_memory_entry/`、`jiuwen_memory_adapter/`）只 `import jiuwen_memory.api`，
   且不得 import `jiuwen_memory.api.memory_api_impl`。本包重导出协议转换所需的 DTO /
   枚举 / 异常 / `Credentials`；`LockTimeoutError` 重导出内核原异常类型，
   不暴露锁端口。另重导出 Access 日志脱敏所需的
   `get_logger` / `install_privacy_filter` / `metadata_for_log` / `redact_for_log` / `scope_for_log`；横切 trace 入口
   （`begin_api_trace` / `begin_trace` / `end_trace` / `trace_event` / `TRACE_OVERRIDE_KEY` / `TraceLevel` / `parse_trace_spec`；`trace_span` / `traced` / `trace_annotate` 从 `common.trace` 导入）。
   公开装配是
   `assemble` / `assemble_runtime` / `assemble_server_runtime`（接受 `dict | Config | None`），Access composition
   root 不 import `jiuwen_memory.config`。`Kernel` / `build_kernel` / `LocalMemoryAPI`
   不是公开包导出；`assemble_runtime` 不带 `kv` / `storage` / `space`。
   本地 CLI 通过 `assemble_server_runtime(log_kv_backend=True)` 记录 KV 后端和可用的本地路径。
9. `LocalMemoryAPI` 类体内禁止同名方法重复定义（后定义会静默覆盖先定义）。
   `add` / `add_async`（以及 `batch_add` / `batch_add_async`）是不同方法名的同步/异步入口，
   不属重复。静态检查见 `tests/unit/api/test_local_memory_api_methods.py`。
10. 数据面写经 `MemoryCommandService`，查询经 `MemoryQueryService`，治理经 `GovernanceService`，
    Space 删除事务经 `SpaceLifecycleService`。PEP、路由谓词回注、逐条鉴权仍在本层。
    不得把 `_purge_space_memories` 或内联 purge+delete 收回本类。
11. `build_dev_authenticator(identities=...)` 构造固定或预设映射开发身份，不是生产 runtime。HTTP / CLI / MCP
    的显式 DEV 入口通过 `with_local_dev_security()` 补齐完整配置；
    固定身份默认 USER，ROOT 必须在 dev 认证器 params.role 显式配置；适配器不注入
    `allow_all` PermissionManager。固定角色与 identities 映射互斥，公开 helper 签名不变。
    `build_configured_security_runtime()` 从普通 mapping 装配并健康检查
    Runtime，每次调用建立独立上下文；SDK 直接使用 Runtime.authenticate。缺失 `security`
    返回 `None`、多实例无 `default` 时拒绝歧义选择。Access 不得
    直接 import `common.security.*_impl` 或 Factory。DEV 身份经真实 Authorizer 放行；显式
    API Key / Trusted 部署仍按其 AuthContext 和授权事实判定。
12. 配置了 `security` 的 SDK 与 Server 装配均在 `_build_kernel` 内绑定实际认证器的
    issuer/KeyStore，并校验 Runtime 与 PEP 的 PDP 对象一致。Server AUTO 复用内核已建
    Runtime，其 close 由 MemoryRuntime 管理；显式注入另一个 Runtime 时回绑 PDP、替换
    Registry，禁止残留旧 issuer 或关闭已有 router 的空间治理。没有 security 配置时不猜测
    认证器或 KeyStore，未知 issuer 仍拒绝。MemoryRuntime 提供
    api/authenticate/start/start_background/start_background_jobs/close；authenticate 返回
    SDK 上下文并使用同次装配的认证器与预算，不要求再次构建配置。
    start_background_jobs 为固定树驻留范围（tree_home_scope，简称 home）注册后台建树。
    `assemble_server_runtime` 返回增量 ServerRuntime，另公开 security_runtime/audit；
    同源校验、回绑及共享关闭根由本包装配器完成，Server 不访问内核私有成员。旧手工构造
    MemoryRuntime-only 的 Server 不探测私有 audit，额外安全组合按公开 close 能力清理。
13. 代理代写不得改写 `AuthContext.actor` 或从目标 Scope 推导用户。PEP 通过私有
    `_resource_principal` 回委托真源推导作者与资源坐标，真实 actor 用于审计；
    `_delegator.` 前缀属性仅允许 PEP 从空间事实投影，调用方同名 metadata 必须剥离。
    委托人的当前内容权由唯一 PDP 复核，治理轴不借用委托，委托不自动创建 fallback 空间。
14. `grant/revoke` 通过公开 `GrantManagementCapability` 的 `create_grant/get_grant/
    revoke_if_grantor` 创建或原子绑定真实目标撤销；管理域只有一个 GrantStore，不扇出写入。
    旧只读插件未声明管理能力时返回 UnsupportedCapabilityError，显式完整管理部署在启动期
    拒绝缺能力。未知 ID 幂等，ID 不是授权凭据；已有 MemoryAPI 签名不变，
    Grant.for_revocation 可构造 ID 引用，其余请求字段不参与定位或归属鉴权。
    空间/入口路由/委托真源通过公开增量能力传递，不探测插件私有状态。
    无 SecurityRuntime 的 SDK 也由 MemoryRuntime 持有安全资源所有者；停止异常不跳过其余
    安全停止动作，未确认停止时保留依赖。与外层同一 SecurityRuntime 不重复关闭资源。assemble 返回的
    API 通过独立关闭能力委托其 Runtime；显式 Runtime 替换在装配期共享安全生命周期根，
    已关闭 Runtime 不再用于健康启动，配置辅助的新装配不得复用关闭句柄。
    PEP 保存本部署完整管理能力要求，显式替换 PDP 也复核；_build_kernel 在解析依赖前
    建立创建回滚作用域。失败清理不关闭借用实例；后台停止与共享关闭保持幂等和先后顺序。
    close(wait=False) 封闭准入并启动单个收尾线程，先请求 Scheduler 与摄入停机，再等待
    在飞任务结束；`_background_drained` 只在全部使用者及自有 loop 确认停止后置位。
    close(wait=True) 等待同一结果并报告异常；共享关闭通过独立屏障等待使用者，不 join
    可能正在等待资源根锁的收尾线程。额外注入的仅 close 组合也纳入同一资源根。
    文档模式同样先停止 watcher 准入与数据面工作；所有具名 shadow 端口列入共同所有者，
    后台线程不再访问连接后才释放 shadow。同步启动将 Observer 故障传回调用方，关闭后拒绝重启。
15. 成员/Grant 授予上界接收完整可信上下文，只有 ROOT 免除普通成员上界；不得从 actor
    的 Scope 形状推导特权。路由写入和跨空间查询必须区分后端故障与正常权限拒绝。
16. 创建 SDK 时，`assemble()` / `assemble_runtime()` 接收的业务日志处理器由调用方负责关闭。
    宿主退出前等待其持有的 Runtime 关闭，业务日志处理器用到的最后一个 Runtime 关闭后再释放它。
    同一进程共用首次成功初始化的日志设置；即使后续组件初始化失败，这套设置也会保留。
    后续实例可以不再传处理器，继续使用已有对象。关闭某个实例不会重置日志设置或关闭
    处理器。输出选项和配置冲突的处理规则见 S02、F09；本功能不自动接管 Server、CLI、HTTP、
    MCP 各自的入口日志。


### 显式建树边界

原 `evolve` 追加 hierarchy_options/reuse_existing，普通模式保留原 candidate/dreaming/
interval 与授权链。HIERARCHY 保留 WRITE+UPDATE 可信授权及空间可写检查；开启时
校验树参数、权限路由限制与父 metadata，关闭时忽略树选项并提交成功的跳过任务。
提交前执行与普通演进相同的审计完整性健康预检，故障不得先产生任务或建树副作用。
基础校验与树语义校验分离，缺少 hierarchy_options 不阻止关闭状态的成功跳过。
HTTP/CLI 从 MemoryAPI 反射原方法，MCP 只提供原 memory_evolve。

### 查询参数与树总开关

- 原 search 末尾追加树参数，签名直接声明 TIME/time_span/expand_depth=1/rollup=True。
  `_search` 使用内部 SearchOptions 参数载体，不再补默认值；显式 0/False 原样生效。
- 在可信来源校验后读取 hierarchy.enabled；关闭或缺失时先清除六个树参数再验证树语义，
  普通 filters/as_of/top_k/Scope/权限保持不变，普通召回仍排除生成的 TIME 父。
- Context 与参数快照不污染调用者；extensions 标准容器复制，不透明插件保留身份。
- 单/跨空间查询共用已归一化参数，不在后续分支重复读取树开关。
- 不再提供公开 search_v2/evolve_v2；HTTP/CLI/MCP 使用原接口和新增可选参数。
- 无有效 TimeSpan 时严格返回空结果，不回退到未挂树叶；搜索不触发建树。


### Runtime 周期注册

常驻宿主在 Runtime 装配前统一解析文档目录和画像周期，并补齐调度器与持久注册表的默认配置。
画像周期任务通过 evolve 的 MEMORY_CONSOLIDATE 分支登记，由 DreamingCoordinator 判断是否复用已有注册。普通巩固的个人范围绑定认证用户，项目、团队和 Agent 复用可信群体文档入口。个人摘要汇集该用户的可读文档，群体摘要沿目标目录读取获准作为摘要证据的子级记忆。读写候选分别按条目权限复核。API 通过已装配的算子执行巩固与目录摘要，并把逐次提交结果写入当前任务回执。

assembly 的 MemoryRuntime / ServerRuntime 提供异步 start_background_jobs，关闭屏障前后
检查注册状态，不在持锁时 await 调度器。装配期绑定 QueryOps._start_background_jobs
私有回调，Runtime 才公开同名注册能力；具体 API 不保留公开注册方法。内部入口只做固定 home 的
可信来源、WRITE/UPDATE、空间可写、审计完整性与权限路由校验，随后委托 Command；不增加 MemoryAPI
抽象方法或 Access 路由。周期由现有 Scheduler 自有循环承担，不改 watchdog 宿主循环。
注册完成时若已关闭，逐个尝试取消返回的任务；取消异常只记录日志，仍报告注册期间关闭，
资源释放继续受既有后台停止屏障保护。

Markdown 编辑同样在委托 Command 前执行审计完整性健康预检；健康故障或已锁存的
degraded 不得产生文件编辑或版本写入副作用。读取仍沿用既有 READ 判权与审计路径。


### 检索 pipeline 参数边界

query_ops 消费 retrieval_pipeline 扩展键并写入 RetrievalQuery.pipeline；先验证请求上下文来源，
再经 MemoryQueryService.validate_retrieval_pipeline 校验，最后才分流单/跨空间请求。
零候选空间不能跳过名称校验；不访问 Engine 私有白名单，不修改调用方参数袋。

### 接续写入与视图边界

接续原始事件写入透传发生时间（`event_time` → `t_event`）；派生构建只做 created / reused，不自动覆盖已有记忆。

带 `continuity` 参数的 `add` 返回类型仍为 `list[MemoryUnit]`，unknown/partial 抛 `WriteIncompleteError`（`PartialFailureError` 子类，HTTP 409）；`search` 的 duty/task_id/anchor 全空时行为不变，与 `extensions.spaces` 同传拒绝；视图路径沿用调用方的 `filters`/`as_of`（锚点、任务背景、关系端点与语义候选逐条判过）；接续模式保留任务背景与 anchor、只跳过关系展开：背景按存储顺序先合并去重（含已被语义召回的条目），再追加语义结果，`required` 取 `task_background` 返回的真实标记；`list` 把不可用接续来源作为系统过滤谓词在分页前下推，并逐条复核依赖证据后剔除，不整页抛 PermissionDeniedError。

公开写入/更新拒绝整个 continuity_* 系统元数据前缀；`_role_writer` 通过私有 `_add_impl` 注入接续字段，仍复用原有鉴权、作者归属与审计。`_continuity_add` 服务 `add(continuity=)`；`batch_add` 的接续项经 `_continuity_batch` 按项目分组后调用 `Continuity.record_batch`，正文经 `_add_many_impl` 一次批量写入并复用作者标记、`source_ref` 与审计；事件幂等键统一由 `Continuity.event_key`（连接, binding, event）计算；回执摘要另含完整请求指纹（正文/来源/资产/标签/metadata/时间），改内容后重试必须冲突。`batch_add` 混合批次按输入顺序推进（普通项成批、接续项冲刷前后批）。接续写入透传 `source`/`assets`/`system_metadata`/`user_metadata`/`occurred_at`，并拒绝 `infer`/`procedural`/`middle` 这类与「原文直落」冲突的系统键。add/add_async、batch_add/batch_add_async（批级与 BatchWriteItem 逐项） 的 event_time 必须含时区，经 `_reject_invalid_event_time` 统一校验，与消息 occurred_at 分离。

接续服务和可信连接映射由装配根通过 LocalMemoryAPI 构造参数注入，不在构造后改写其私有成员。一次性维护工具（如关系迁移脚本）走公开的 `assemble_maintenance_ports`，不 import 内核私有装配函数。

文档画像的 LLM 在装配层按配置注入。具名引用按需解析，与其他组件共享对应实例。

Trace 装配为每个 API、Scheduler 与摄入执行器绑定独立策略及具名插件，Access 通过
begin_api_trace 选择本实例策略。成功装配才更新进程内 begin_trace 的 legacy 默认值。
trace 文件插件与其他 runtime 资源共同在后台屏障后释放，装配失败关闭新建 sink。
普通 Runtime 通过 `AssemblyContext.register_close` 接收插件关闭回调，覆盖延迟创建的模型。
托管快照仍由配置源释放，装配根不依赖具体模型实现。

经验按作者清除在回调运行时发现同组织的经验效用空间，不依赖预先配置空间清单；周期整理仍由任务注册范围和逐桶鉴权约束。

### 原生视频归档接线

装配计算只读 `media_resources.capabilities().video_embedding_configured` 能力；未配置时视频预检与受管摄入拒绝，不更改普通文本能力。
资源服务的模型更新器只绑定本次装配中已缓存的共享视频目标；接入层通过 `media_resources.video.archive`使用它，
不读取 Engine 或模型插件私有属性。Embedding 保存不更新该运行时能力，必须重启重新装配。

LocalMemoryAPI 的 add/add_async 与 batch_add 路径在鉴权后调用视频资源服务准备副本。写入成功回执先独立保存，再通知归档；失败或未知提交状态保留对账标记。`api.media_resources.video.archive` 是受信宿主使用的可选能力，未装配返回 None。资源契约位于 control/video_resources.py；api 仅导出 VideoResourceService、VideoResourceError、VIDEO_RESOURCE_PREFIX 与可信宿主工厂 create_video_resources，不导出实现模块。入口不得导入 control/common 实现路径。

视频支持查询和导入预检同时复核已装配视频资源服务的运行时启停状态；不从浏览器字段自述推断实际状态。

视频资源宿主工厂与原生 Runtime 均经 VideoResourceProducer 配置装配；API 不直接构造 VideoLibrary。

可信宿主使用 open_instance_overlay 打开独立模型覆盖库，借用 _document_index_probe 检查固定文档索引是否已有记忆。接入层不直接构造存储后端。

`resolve_deployment_context()` 对外提供与装配根一致的依赖合并结果。
`validate_collective_input()` 统一校验群体来源与正文、附件、模态、接续参数的互斥规则。
`ManagedAssemblyPlan` 根据宿主的 `host_managed` 标记配置源。装配根将同一源绑定到宿主、
调度器及摄入任务的 `job_scope`。声明 `host_switchable` 的部署抽取器按固定的请求视图
与 LLM 抽取器切换。内置群体抽取器在缺少真实模型时明确拒绝，显式日记不调用抽取器。
受管宿主允许以 Anthropic 为部署基线热绑定模型。普通 Portal 保持原有模型列表，不启用宿主快照下发。
见[Pod 级配置下发](../../docs/features/config/F03-pod-level-config-delivery.md)。

## 媒体直接写入约束

`media_resources.py` 定义公开媒体协议，`memory_api_impl/media_resources.py` 持有同次装配的
图片、音频服务和可选视频归档。`MemoryAPI.media_resources` 为非抽象可选属性。上传绑定后
复用 `add`，资源读取通过 `get` 鉴权。视频预检走 `media_resources.video.prepare_ingest`，即使未启用归档也能独立使用。三种模态的写入能力统一从 `media_resources.capabilities()` 获取。


图片/音频/视频统一直接 add；HTTP/MCP 不创建摄入任务。公开 submit_ingest 已删除；内部控制器仅保留恢复和排空用途。

## 图片流水线约束

IMAGE 使用原生 add；media_resources.image.original 先执行公共 get 的完整 READ，再读取匹配 media_revision 的 bytes，不提供 Base64 JSON 原件。图片字段为 media_asset_id/media_revision/media_sha256，旧项级结构须显式迁移。

图片单条及批量 add 对既有来源复用旧快照的 READ 校验；替换额外要求 UPDATE。请求级授权绑定必须传递到 Ingest，缺失时拒绝复用，换图保留原作者归属。

- media_resources.image.upload 是可选 SDK bytes 入口，绑定可信上传请求后复用 add 编排；media_resources.capabilities().image 报告完整装配。media_resources.image.preview 与原件读取共用 READ、完整 Scope、生命周期和 revision 校验，不自动暴露为 JSON verb。


## 音频流水线

`media_resources.audio.upload` 绑定可信字节，`media_resources.capabilities().audio` 表示写入能力。
`audio.evidence` 和 `audio.original` 读前读后均鉴权，账本、版本和双附件读取委托
Control 的 `AudioQueryService`。原件读取继续以有效事项 READ 为锚点。
