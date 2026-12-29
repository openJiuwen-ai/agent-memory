# config/ — 配置层

**规约文档**：[S08-config.md](../../docs/specs/S08-config.md)

> 本文档只记录相对稳定的模块本地规约。特性设计见 `docs/features/config/`。

负责装配配置解析/合并，以及运行时晚绑定配置来源 `ConfigSource`。

RoutingDomainStore 的共享画像编辑通过 `edit_shared_profile` 委托当前活动数据面；
活动插件未实现时保留可选契约的能力不支持错误，不回退普通编辑。
共享文档删除通过 `delete_md_file` 转发 `collective_path` 和授权的 `profile_scopes`。


RoutingDomainStore 的文档读取保留授权的 `collective_path`、团队坐标和内部 `body_contains` 块过滤，转发至当前活动数据面。未指定过滤时不向原读取实现附加该参数。

## 模块地图

| 文件/目录 | 职责 |
|---|---|
| `config.py` | `Config`：YAML/字典入口 → `AssemblyContext`（`from_yaml` 读文件、`from_yaml_str` 读文本，均展开 `${VAR}` / `${VAR:-默认}`，优先级 显式传参（`None` 视同未传）> 环境变量 > 默认值 > 空串；只支持单层占位符，嵌套与含 `}` 的默认值抛 `ValidationError`；`from_dict` 不展开） |
| `context.py` | `AssemblyContext` / `ComponentConfig` / `RawSpec`；保留 `params` 是否显式声明，合并只处理 globals 键和具名实例。`register_close` 由 Runtime 注入，不是配置项 |
| `defaults.py` | 内置默认装配拓扑与 `ROOT_PARAMS` |
| `host_schema.py` | `build_host_config_schema()` 统一生成受管字段、双语说明与模板绑定。内核默认段取自 `default_config_dict()`，宿主可传入内置的 `memory_api` 配置 |
| `host_snapshot.py` | 受管宿主快照校验、准入与热更新，维护实际装配基线、Desired 和 LKG |
| `encryption.py` | PR1-1 的 AtRestLocation / EncryptionPolicy / deployment_bindings / EncryptionBoundConfigSource：严格装配期开关、消费插件自注册的 at_rest_locations 核查部署声明及受保护位置变更拒绝 |
| `config_source.py` | `ConfigSource` ABC + `ConfigSourceProducer` |
| `auto_overlay.py` | `open_instance_overlay` 使用可信绝对路径与实例 ID 打开私有覆盖库。 `open_config_overlay` 是 HTTP 和 SDK 共用的定位规则，优先使用文档根，其次使用启动器实际加载的配置文件路径。无可用位置时返回不可用。`document_llm_instances` 列出配置声明的具名模型 |
| `managed_service.py` | 模型配置的完整候选校验、恢复覆盖、持久化和运行应用状态协调；不落盘、不应用的候选连接测试 |
| `managed_fields.py` | 根据可信装配提供的 LLM 实例建立可编辑字段列表，校验修改并将覆盖值合成到装配配置，保留其他参数 |
| `overlay_store.py` | 版本化覆盖持久化及受保护模型凭据引用存储，由托管装配绑定，宿主负责实例位置与授权 |
| `model_runtime.py` | 托管模型运行时：冻结整组模型配置；`build_model` 按当前完整快照创建具名／非共享句柄，与 apply 共用锁；原子切换完整客户端，在途调用持有旧客户端租约，模型上下文、端点输出硬上限、显式配置的输出额度及可用的 token 计数器通过租约读取；提供隔离构建临时模型的 `build_isolated_model` |
| `model_credentials.py` | 实例内部受保护模型凭据：信封加密存储与不可变引用，明文不进入配置覆盖 |
| `config_source_impl/` | `yaml_defaults` / `dict` / `overlay` 实现与自注册（当前实现：`yaml_defaults_config_source.py` / `dict_config_source.py` / `overlay_config_source.py`） |
| `keys.py` | 稳定 key 常量与拼接（`globals.*` / `prompts.*` / `<ns>.active`） |
| `project.py` | `AssemblyContext` → 扁平 key→str 投影 |
| `active.py` | `resolve_active_name` / `resolve_bound_value` |
| `binding.py` | 调用路径晚绑定：`resolve_endpoint` / `resolve_connection_url` |
| `routing.py` | `ActiveRouter`（含只读 `instances()` 快照）+ `RoutingEmbedder`/`RoutingLLM`/`RoutingReranker` + `RoutingKVStore`/`RoutingVectorStore`/`RoutingFulltextStore`/`RoutingGraphStore`/`RoutingFusionStore`/`RoutingFSStore`（F01 Store 级，向量/全文可选 `recall`、向量 `capabilities`（构造期按全部预装实例能力交集与白名单 `StoreCapability.BATCH_SEARCH` 静态固定，遵循 S09 §6）/`search_batch`、可选 `upsert` 及 `similarity_metric` 原样委托，不支持时透传对应异常）+ `RoutingStoreManager`/`RoutingDomainStore`（F02/F07：StoreManager 实例动态配置，`store_manager.active`；方案 A 手工注入） |

宿主默认模型通过 `ManagedConfiguration.update_defaults` 更新基础配置；用户覆盖
单独保存且优先，禁止把宿主同步写成用户覆盖。合并用户覆盖后按实际模型提供方校验
参数；校验或版本提交失败时，基础配置与继承登记保持原状。应用失败仍保留已提交状态
供重试。契约见 S08。

`update_defaults` 可在同一配置锁内执行可信调用方提供的条件回调；条件不满足时直接跳过，
不改变配置和持久化状态。配置层不定义宿主的选模或首次初始化规则，未传条件的更新行为保持不变。

## 行为铁律

1. **默认可运行**  
   未自定义时默认 `config_source.target=yaml_defaults`，行为对齐 `defaults.py` + 用户 YAML 合并结果。

2. **同实现凭证优先晚绑定**  
   model/api_key/base_url/url 在 Embedder/LLM/Reranker/Store 调用或取连接路径 `fetch`；`*.active` 仅用于异质实现互切。
   具名实例的晚绑定 key 必须包含实例身份：`default` 用 `<namespace>.<field>`，其他实例用
   `<namespace>.<instance>.<field>`。该实例作用域投影当前只对已迁移的 `llm` 启用；其他
   命名空间在消费 builder 接入 `instance_namespace` 前保留旧投影，不得提前生成无人读取的
   `<namespace>.<instance>.<short-field>`。投影与消费方共用 `instance_namespace` /
   `resolve_instance_namespace`。`config_namespace` 只从实例 `params` 读取，不从 `globals`
   回退，必须为非空字符串；空白或非字符串装配期拒绝。
   `default` 是主实例保留名，不为主实例改名场景生成兼容别名。
   **禁止**为同实现换 Redis URL / sqlite `db_path` 预装 `Redis_1`/`Redis_2` 等多具名实例再切 `kv_store.active`（装配期猜集群数；后来的集群应 `put(kv_store.url)`）。

3. **A/B 分离**  
   换 ConfigSource 实现或增减预装实例 = 装配/重建（A）；已注入来源上 `fetch` / 改 `*.active` = 运行时（B）。

4. **注册 ≠ 预装配**  
   Producer 已注册的 target 不等于进程内有实例；`*.active` 只能指向装配期已创建的具名实例，未知名抛 `ValidationError`。

5. **配置不进业务入参**  
   prompt 全文、api_key、base_url、Store 连接、能力开关的写入不经 `add`/`search`/`evolve`；`DictConfigSource.put` 仅供产品/配置中心侧。

6. **与 PolicyManager 边界**  
   lifecycle / `scope.require_space` 等已知策略键仍走 `PolicyManager`；六类动态配置走 `ConfigSource`。

7. **全局唯一 StoreManager 由 globals 指名；多套 manager 动态选用走 RoutingStoreManager（F02/F07）**
   `store_manager.default` 是统一 manager 实现（配置段名 F07 起从 `storage` 更名）；全局实例由
   `globals.store_manager` 指名，消费者不再逐个声明 storage 引用，统一经
   `StoreManagerProducer.resolve` 解析。manager 的 `kv_store` / `vector_store` / `fulltext_store` /
   `graph_store` 等端口由各命名空间的已声明实例全量聚合，manager params 不决定端口；
   `domain_stores` 段声明命名数据面及其真源/召回选择。Construction、Retrieval、Control 的组件参数经
   `params.<ns>_store` / `params.domain_store` 指名端口/数据面，不得直接引用 Store Producer。
   **禁止**运行时拆换**同一** `CompositeStoreManager` 实例的内部端口拓扑。
   **允许**装配期预装多套完整 manager，经 `RoutingStoreManager` + `store_manager.active`
   动态选用（F02/F07）；不注册默认 YAML `target: routing`。各实例内部的 Store 级 Routing /
   url 晚绑定仍归 F01。

8. **密码学提供者必须经具名引用装配**
   `security` 顶层段属于 `SecurityRuntimeProducer`；加密存储通过
   `params.cryptography` 指向 `cryptography.<name>`，Runtime 若需要同一 provider 也引用同名
   实例。AssemblyContext 独立持有 Factory 缓存，内核与 Runtime 在同一上下文命中，
   新装配不全局 reset、不复用其他上下文；禁止把同名有状态
   provider 构造成两份。旧 `security.*.target=local` / `params.security` 只在一个发布周期内由
   `AssemblyContext` 自动迁移并告警。

9. **启用 Encrypted 时 RoutingKV 须在加密层之内**
   EncryptedKV 支持显式 opt-in；统一开关开启时由 manager 装配保护全部 KV/FS。启用加密时：
   `RoutingKVStore` 挂在 encrypted 的 raw，禁止把 Routing 包在加密层外面（见 F01 §2.1.5 / S08）。
   未启用加密时，`RoutingKVStore` 可直接作为 `kv_store.default`。摄入任务的跨进程共享能力、
   条件写、批量条件续租及 TTL 查询均委托当前绑定的 KV，确保幂等映射、任务记录与租约位于同一后端。
   `RoutingStoreManager` 的 KV 端口在任务协调绑定期间固定所选管理器及其实际 KV。
   `auxiliary_key_max_chars` 与 CRUD 使用相同的绑定实例，未绑定时随当前活动存储解析。

10. **全后端静态加密是装配期开关**
    `globals.storage_encryption_enabled` 默认 false，严格接受 bool 或 true/false 字符串。
    开启后全部持久化索引及文件型 SQLite audit/permission（含 space_aware）、Grant/Delegation 及主体 KeyStore 须逐实例声明
    at_rest 的 method/reference/bindings；豁免必须由该插件的 at_rest_locations 明确声明。
    无检查器、同名插件替换后未重声明或未知位置均拒绝，不维护配置层 target 白名单。
    自动 KV/FS 包装可通过 storage_encryption_kv / storage_encryption_fs 选择 Producer target。
    绑定值须匹配实际配置；ConfigSource 初始覆盖或热切换受保护位置均拒绝，重核查后重装配。
    AtRestLocation 将位置约束与部署证明分开；SQLite :memory: 仅免证明，db_path 仍须固定，
    具名键和共享键均检查，豁免位置也参与多实例共享键冲突检查（契约见 S08）。
    关闭统一开关不拆除显式 encrypted target，不提供混读明文或自动数据迁移。

11. **Schema 是装配期开关**
    `globals.schema_enabled` 默认 `false`；它只在 `build_kernel` 装配期决定是否注册
    Schema target，不是可经 ConfigSource 热切换的运行时能力开关。改值后必须重新装配。
    开启后默认启用 canonical Entity Resolution，但 Property Merge 仍由
    `use_property_merge=false` 保持关闭；canonical Entity 使用独立的
    `vector_store.schema_entities` / `fulltext_store.schema_entities` 命名端口。

12. **Schema TemporalEntity 与 Schema 抽取分别门控**
    `globals.schema_temporal_enabled` 默认 `false`，仅控制 Retriever 是否装配
    只读时序选择器；它不隐式开启 Schema 抽取或改写 Extractor/Evolver target。
    `schema_temporal_auto_enabled` 默认 `false`，否则必须由单次查询的
    `RetrievalQuery.schema_temporal` 或兼容扩展键显式启用。正式输出按实体投影，
    Source-first fallback 在最终结果阶段按预算融合。

13. **覆盖库无法首次创建时允许回退，已有状态读取失败时报错**
    `open_document_overlay` / `open_file_overlay` 仅在覆盖文件尚不存在时把创建失败
    （如只读目录）降级为返回 `None`。有其他候选位置时继续尝试，否则以启动配置运行。若覆盖文件已存在
    但无法打开，仍抛 `BackendError`，不得静默忽略已保存版本。无法确认文件是否存在时
    按已存在处理。
    共用同一个配置库时，覆盖快照的版本和凭据查询、清理均按 `instance_id` 执行。
    旧单行覆盖库和凭据迁入 `default` 并保留原版本和加密上下文。

14. **模型配置整组生效且凭据只存引用**
    更换模型服务时，网址、API Key 和模型名必须在同一次保存中提交。只改模型名可以沿用
    现有 Key。恢复启动地址使用配套的启动 Key。保存模型设置时保留配置库中的其他字段。
    Portal 保存的 Key 与服务来源一起加密。加载时，缺少绑定、地址不匹配或设置被宿主锁定
    导致无法配套的模型使用启动值，原保存记录仍保留。页面通过 `ignored_endpoint_fields` 说明。
    托管模型应用必须一次替换模型名、地址、凭据和默认参数的完整快照；在途调用持有
    旧客户端租约，结束后才能释放。修改或恢复 target 时按最终提供方清理不适用的
    DashScope enable_thinking 覆盖，不能只处理显式 changes。凭据原文只经受保护存储写入，普通覆盖、读取响应、
    预览和日志只出现引用或已配置状态；凭据能力不可用时该字段只读并说明原因。
    继承实例无法保存完整连接时明确返回只读原因，不省略 Key 保存残缺连接；非连接参数仍可编辑。
    延迟创建和 `new_instance=true` 也必须由当前已应用快照构造，不能将原装配参数与
    新端点拼接；具名句柄构造与登记和 apply 共用锁，不改变通用工厂或原 Prompt 行为。
    持久化后的应用异常只记录版本与异常类型，诊断日志不得携带异常正文。
    模型连接测试基于草稿候选覆盖，不写入覆盖或凭据、不提交版本也不改变运行句柄；
    复用保存的字段/端点/出站校验和 `health()` 探测。临时客户端在锁外探活并关闭，
    新输入的 API Key 只在内存候选上下文中使用，失败只返回 `ok: false`，不记录或回传
    异常正文和凭据。试连不继承候选配置的 `llm_timeout` / `llm_max_retries`：临时客户端
    固定 15 秒超时、0 次重试（短于共享 Portal 的 300 秒转发期限），单个配置服务最多同时
    执行 4 个探测，满额返回限流错误，不排队占用请求线程。

## 与其他子目录的边界

**本模块管**：装配合并、ConfigSource 契约与默认实现、active/晚绑定解析辅助、多实例 Routing（`Routing*` / `RoutingStoreManager`/`RoutingDomainStore`）。

**本模块不管**：业务编排、Policy 策略语义、调用级 options、Store 数据迁移、配置中心 invalidate API。


### TIME 构建预设

`defaults.py` 提供构建 profile 与各层静默预设，不包含查询参数或后台调度周期。
周期和 Snapshot 回看归 JobFactory，双开关归 PolicyManager；显式构建不使用静默封口。
层级总开关仍由 policy 控制，自定义 policies 完整替换默认表。
ConfigSourceProducer.get_cached 必须走 Factory 绑定缓存上下文，确保旧运行实例
在延迟解析树模型时仍读取原配置源。装配期不强制解析未用的可选 Embedder。

trace 的 globals.trace_max_nodes / trace_max_value_chars / trace_max_depth 在装配期严格
校验正整数或 null；trace_jobs 引用已声明的 trace 具名实例，完整保留插件参数。

受管宿主未指定 Schema 时使用 `HOST_CONFIG_SCHEMA`。校验、默认值和状态摘要共用宿主选定的 Schema。
启动时检查热更新处理器覆盖全部热更字段。配置校验失败不推进版本，不写 Desired 或 LKG。
快照按 Schema 声明校验基础类型、数值范围、枚举与白名单条目，模型连接单独校验。
待重启差异比较重排开关和向量模板，省略时沿用部署默认值。
受管检索的部署默认值按 Schema 校验。通过 `AssemblyContext.retrieval_params` 注入读取回调，
配置层负责按请求视图解码，检索插件不读取宿主协议字段。
并发和限流以本 Pod 安全运行时的装配实例为基线。令牌桶保留部署的 `max_tracked`，
撤销覆盖时恢复原策略。限流参数在持久化和切换前检查浮点范围，未声明能力的限流器拒绝覆盖。
模板连接独立装配。向量模板的模型名、服务地址与凭据按启动版本整组发布，热更新保持该版本。
`host_snapshot.py` 串行处理受管宿主完整快照与新请求准入，业务执行期间不持有发布锁。
`ManagedConfigService.publish_host()` 与其他配置写入共用服务锁，读取基线、分配运行时版本和发布在同一临界区完成。
宿主发布前按目标驱动校验模型地址和生效温度。携带网关附加头或跳过证书校验时，
按部署基线核对含路径的完整网关地址。
首次装配解析部署默认值后，`_activate()` 统一合并默认值和显式快照，再发布抽取限制、
检索白名单和准入参数。该合并只用于运行时，不改写 Desired 或 LKG。
PVC 将 Desired、LKG 和已确认的向量身份写入私有临时密文文件，同步后原子替换。
即使首次启动失败、尚无 LKG，加载时也须读取已保存的向量身份。
损坏快照只记录异常类型，向量身份置为未知，保留控制面等待重新发布，确认空索引后才可接管。
单份旧快照只作 Desired，旧 LKG 缺少向量身份时
仅可从其显式模板恢复。无 PVC 不留 LKG。在线和离线启动均先核对保存的向量身份，未知身份不能通过校验。待重启字段与实际装配值比较，只有完整装配
成功的版本可作 LKG。离线恢复待重启版本时按 Schema 取 LKG 的启动字段和 Desired
的热更字段。恢复失败时回退 LKG 并继承 Desired 中的模型禁用限制。
状态查询和发布回执在锁内记录版本，解锁后探测索引。首次接管的向量身份核验仍与发布串行。
首次激活在同一发布锁内判定，解锁后才通知宿主记录该次发布的实际状态和版本。
`restore_last_good()` 仅在本次调用启动服务时返回 True，已有服务时返回 False。
`ModelRuntimeSource.pin()` 固定配置与模型租约，延迟创建的句柄也使用该次作用域的模型。
同步任务沿用有效的外层租约。继承上下文的工作线程在外层退出后按调用持有和释放模型。
在锁内释放租约。发布或恢复期间，宿主释放发布锁后统一关闭无租约的旧客户端和未启用的新客户端。
后台任务完成清理后再退出停机计数。见[Pod 级配置下发](../../docs/features/config/F03-pod-level-config-delivery.md)。
