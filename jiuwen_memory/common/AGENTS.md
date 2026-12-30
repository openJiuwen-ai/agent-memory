# Agent Memory Common（公共组件层）

**规约文档**：[S07-common.md](../../docs/specs/S07-common.md)；安全横切契约见
[S10-security.md](../../docs/specs/S10-security.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。

跨模块共享的可插拔插件与核心数据类型。提供工厂注册基础设施，定义跨层数据结构，是各层消费的共享依赖。

当前安全能力及部署边界见 [F04](../../docs/features/common/F04-security-interfaces-and-encryption.md)。

## 模块地图

`normalizer/normalizer_impl/video_normalizer.py` 从直接构造、配置字典和插件工厂统一装配
`video_compression.py` 的只读切片策略。后者只负责默认值、严格校验和 FFmpeg 视频参数。
`video_pipeline.py` 的串行与并行感知共用该策略，基础段和动态子段一律从已准入的原始私有副本
按原时间区间直接提取，禁止整片预转码或转码父片段。按最高 15 fps 依据显示时间戳选帧、按自动旋转
后的方向等比缩小到 480p 以内，不补帧。自适应抽帧只在压缩生效且帧率上限高于基础
采样频率时执行，在同一 FFmpeg 滤镜链中筛选已限帧、缩放的画面，不绕过上限或重排时间戳。
临时 MP4 只供 VLM，不能用于 ASR、事件时钟或回放定位。
提取后检查取消，Base64 前检查实际字节上限；启用清理时，提取失败、取消、超限和推理失败
均须回收临时片段。性能日志只记录片段标识、时间范围、字节数、尝试序号和耗时等非内容信息，
不记录路径、请求正文、响应原文或异常详情。

视频规约的 `normalizer/normalizer_impl/video_perception.py` 维护有界 VLM 工作池：
基础切片由完成回调独立补位，未消费窗口初始为并发数的两倍，不等待主线程事件处理；
动态细分优先于新的基础片段，两个子片段同时提交，共用工作池上限。
近期视觉结果只按完全相同时间范围复用，不将父片段描述套用到子片段；
只有主线程按视频时间顺序修改事件表和流文件。
`video_perception.py` 统一校验并发数、预取上限和事件优化开关。队首
未就绪时逐个扩窗，最高为并发数的三倍，所有工作线程空闲时逐个回收扩展额度。窗口不能提高活动请求上限。
`video_pipeline.py` 启用事件优化且未启用流恢复时，先用旧表、锚点和确认片段判断边界，
再按需从空表构建完整的新事件链。仅复用完整且无降级的同一候选链，拒绝切分、尾部缺少
确认片段、切点后移或片段内部细分时跳过无用的整链推理，按实际归属和前置表逐段更新。
确认归属后逐个片段更新事件表，后一片段以前一片段的结果为前置状态。
后台只对已确认事件的独立快照执行总结，继承调用上下文，最多一项未发布。
下一事件结束或退出前由主线程按序收集并写流，
异常退出仍等待在途工作结束。调度日志仅含阶段、计数、状态和耗时，不输出片段内容。
启用上述优化时，`video_prompts.py` 定义精简边界规则，`video_pipeline.py` 将实际候选时间、
片段区间与证据作为 JSON 传入。每次边界请求独立绑定并恢复 `chat_usage`。仅当输出校验失败
且服务标记截断时才精简后续请求的证据，保留时戳转写及缺少视觉摘要时的详细描述。
无截断标记时不得推测截断。保留重试上限、原预算递增与取消传播。
基础队列暂空不等于输入耗尽；细分占满执行槽位时，按序消费等待完成通知，只有输入读尽且
基础队列为空才结束。逐段临时 MP4 清理的 OSError 仅告警，不能丢弃成功结果或覆盖模型异常，
退出时仍由最终目录清理兜底。
二次细分若产生不足 5 秒的子片段，将切分点吸附到原片段最近端点，按已有片段划分事件并复用
已获得的视觉事实；初始化章节切分与延迟边界确认均执行此保护，不丢弃短区间内容。
每次提交单独复制 ContextVar 上下文，携带摄入取消信号；退出时取消排队任务并等待在途调用结束，
再释放模型快照及临时目录。并发模式视觉描述不读取动态事件表，串行模式保留弱连续性上下文。

`media/categories.py` 定义固定视频分类及旧值兜底；视频规约复用标签模型请求生成初始单选分类，不另发媒体。
`normalizer/normalizer_impl/video_model_runtime.py` 管理视频 VLM/ASR 的按次快照、热替换及退休客户端，绑定实际缓存的规约实例；
发布与关闭共用屏障。Embedding 配置只在装配期判定，缺失时视频规约拒绝处理，其他模态不受影响。

| 文件/目录 | 职责 |
|---|---|
| `relations/legacy.py` | 旧关系到候选证据关系的显式纯函数映射；相似/共指不升级为证据 |
| `relations/catalog.py` / `type_def/continuity.py` | 关系与职责启动目录、接续 DTO；职责与权限角色分离 |
| `base.py` | Plugin 基类：所有共享插件的自描述契约 |
| `bootstrap.py` | 统一触发各插件注册（per-layer bootstrap） |
| `errors.py` | 自定义异常（含组件能力不匹配的 `UnsupportedCapabilityError`） |
| `ingest_cancellation.py` | 摄入任务局部取消信号、检查点异常、可唤醒等待、提交检查点与按 Scope 递交已创建 ID 的回调；不依赖 control、不读取业务 metadata |

| `text_split.py` | 摄入与内容型 prompt 共用段落切分；可选 boundary 回调只向前调整硬切点，不扩大长度上限 |
| `redis_compat.py` | Redis KV 和锁共用的配置解析、脚本命令拒绝分类、客户端降级状态与 WATCH 并发控制。redis-py 按需导入。事务确认开启后方可发送业务命令。连接错误和提交结果不明须保留后端错误语义。 |
| `_support.py` | 跨层共用的小工具：配置值布尔归一（`as_bool`）、本地模型来源与 CPU fp16 降级解析（`resolve_model_source`/`resolve_effective_fp16`）、SSL 配置读取与装配期校验（`SslConfig`/`build_ssl_config`/`require_tls_scheme`/`require_ca_file`/`outbound_verify`/`read_ssl_config`/`reject_url_tls_params`）、scope 命名空间渲染（`SCOPE_NAMESPACE_VERSION="v2/"`/`SCOPE_DIMS`/`scope_segments`/`decode_scope_segment`/`scope_namespace`/`scope_namespace_max_length`/`scope_namespace_logical_id`/`scope_path_parts`/`scope_namespace_key`：段单射，`%`、`/`、`:` 可逆转义、空维占 `_`，维度取值不可作路径分量时抛 `ValidationError`；版本 token 含 `/` 与旧编码键空间结构上不相交，路径型后端以完整 scope 的 SHA-256 全长摘要（64 位小写十六进制）作目录分量以保证目录名 ≤255 字节且不依赖短指纹，图/融合按段长前缀拼接同一摘要）、后端异常归一（`wrap_backend`）；storage、lock 与出站客户端共用，避免各写一份 |
| `_import_support.py` | 导入容错样板的唯一归属地（`import_optional`/`import_required`/`import_required_attr`）：装配各 `*_impl` 包触发 `@Producer.register` 时逐个隔离可选依赖，单个缺失只让该插件缺席、不连坐同批其他插件、不阻断 `MemoryAPI` 构造。刻意与 `_support.py` 分家——后者讲配置值语义且连带 `type_def`/`Factory`/`errors`，本模块讲导入机制且**只依赖标准库**（51 个 `*_impl`/bootstrap 消费点各自 import 一次，自身须停在零项目依赖）；**不得**引入任何 `jiuwen_memory` 内部对象，以免装配期导入顺序反受各层先后影响。接入侧另有一份 `jiuwen_memory_entry/core/import_support.py`——Access 只允许依赖 `jiuwen_memory.api`（见 `tests/unit/api/test_access_api_boundary.py`），两侧不复用 |
| `log/` | SDK 运行日志入口：`base.py` 的 `get_logger` 用于获取日志器，`setup_logging` 设置当前进程共用的 SDK 日志输出，接收 `agent_memory.*` 和 `jiuwen_memory.*` 两种名称。`privacy_filter.py` 同时提供安全故障诊断（独立 StreamHandler 直接 emit 到 stderr，不挂日志器、不经过业务 Handler，失败返回状态并防止递归）、脱敏过滤器及 `install_privacy_filter` / `redact_for_log` / `metadata_for_log` / `scope_for_log`。输出前先脱敏，`log_filters` 按业务/内置分别编译和应用正文正则，每个输出拿到单独的日志记录；不修改业务进程的全局日志器、业务对象或 API 响应，仍保留字段结构和经调用点确认的 MemoryUnit 技术 ID |
| `time_utils.py` | 共享绝对日期、相对时间、日历偏移与查询时间窗，保留时间粒度；as_utc/epoch_ms 将无时区时间按 UTC 解释，有时区保持实际时刻；本地日界及来源日期使用部署时区，calendar_label_date 仅解码日历标签 |
| `plaintext.py` | 继承 BackendError 的内部非信封拒绝信号；不实现密码学算法或新增 API 错误结果值 |
| `type_def/` | 核心数据类型定义目录 |
| `type_def/memory.py` | MemoryUnit/Relation/Segment/Temporal/ContentLayers 等；MemoryUnit id 在完整 Scope 内唯一；KV key 前缀 `MEMORY_KEY_PREFIX`/`memory_key`（建索引记忆 `/memory/{id}`）。`ContentLayers`(l0/l1) 为分层披露标注，由 LayerAnnotator 对超阈 content 产出。`ImportanceCategory` 枚举（七个默认重要度类别，与 `MemoryTier` 正交）及 `system_metadata` 语义键常量 `ORIGIN_KEY` / `ORIGIN_ORIGINAL="original"` / `ORIGIN_INFER="inferred"` / `IMPORTANCE_KEY` / `MESSAGE_ROLE_KEY`（F16，同历史 `"role"` 均不向派生记忆传播） / `SYSTEM_T_EVENT_FROM_CONTENT_KEY`（正文推导 t_event 内核标记，不向派生传播） |
| `type_def/scope.py` | Scope：`org/space/user/agent/session` 五维归属；非空 `space` 是全局唯一的逻辑隔离标识且为 keyword-only，旧位置参数保持 `org/user/agent/session` 顺序。另有 `KERNEL_COORD_KEYS`（内核自带归属坐标实体名）、`SCOPE_DIMS`（由 `Scope` 字段动态派生并由 `common/_support.py` 再导出）、`HARD_PARTITION_SCOPE_DIMS`（由 `SCOPE_DIMS` 剔除 `KERNEL_COORD_KEYS` 动态派生）与纯空间判定 `is_pure_space_scope(scope)`；`scoped_unit_key` 以 `ScopedUnitKey` 返回用于巩固与存储匹配的完整五维 Scope 和单元 ID |
| `type_def/filter.py` | FilterClause/FilterGroup/FilterExpr 及 normalize/evaluate；统一 API、检索和存储的树形过滤契约。保留字段 `storage_shard` 是内置过滤字段（共享向量/全文索引的分片标签，由 storage 写入并覆盖同名输入，F09 D8） |
| `type_def/memory_filter.py` | MemoryUnit 字段投影与 FilterExpr 公共求值；供 retrieval 真源复核和 KV list 兼容实现共用。`memory_field_value(unit, field)` 公开只读取值投影（与过滤同源），供 F09 分片规则复用 |
| `type_def/memory_codec.py` | `MemoryUnit` ↔ bytes 编解码（`dumps`/`loads`）；当前 `_v=4`，分别序列化 `system_metadata` / `user_metadata`，拒绝未迁移的 `_v<4` MemoryUnit |
| `type_def/raw.py` | RawPayload（含交给 Ingestor 映射的 `assets` 资产引用）；KV key 前缀 `MESSAGES_KEY_PREFIX`/`messages_key`（未建索引 infer 原文 `/messages/{id}`） |
| `type_def/audit.py` | AuditEvent：记录 actor scope、target scope、action、decision、target_id 与 detail |
| `experience.py` | 经验记忆的效用域共用部件（mem2.0，F08）：效用/统计/复现作者/类别计数/基线/清除标记的键构造与 `UtilityStore` 读写、`AttributionEvent`/`ReproductionEvent`/`StatsRecord`、策略取值常量（证据权重、质量与排序参数、隔离期 7 天、复现上限 2）、质量分四函数（`weighted_count`/`validity`/`freshness`/`quality_score`）、`usage_ref` 编解码、效用事件聚合（`aggregate_utility` 从事件全量重算，`prior` 只带过聚合不产生的字段）。构建侧（写入）与检索侧（选取）共用——分家线是读者：效用域记录的读取方横跨两层，轨迹/判定记录等构建侧专用部件留在 `construction/experience.py` |
| `factory/factory.py` | Factory 基类：`TOP_NAME` 注册 + 三接口 `build`/`build_named`/`dep`；`registration_key` 提供不暴露注册表的 builder 身份比较；注册表属 Producer，InstanceCache 属 AssemblyContext；builder 内继承缓存上下文，根注入/查询显式传 ctx（配置数据结构在 `config/context.py`） |
| `loop_runner.py` | 实例持有的后台事件循环线程；惰性启动，`close` 停止循环并回收异步生成器、默认线程池和线程，关闭后不可重启 |
| `embedder/` | Embedder 插件目录（接口 + 实现）。OpenAI 模型名优先读取 ConfigSource，未配置时回退到装配参数和 `OpenAIEmbedder.DEFAULT_MODEL`。http_json_embedder.py 注册 http_json，装配及每批调用前核对声明的完整 HTTPS 地址，逐条按总时限发送，保持输入顺序并校验维度。实例复用有并发上限的线程池，通过 register_close 注册关闭回调。装配时校验并复制 request_template，逐条填充 text、model 和 request_id，禁止执行表达式。此实现允许通过实例参数 `params.skip_tls_verify: true` 开启测试例外，默认校验证书与主机名 |
| `chunker/` | Chunker 插件目录 |
| `tokenizer/` | Tokenizer 插件目录 |
| `normalizer/` | Normalizer 插件目录（passthrough / routing / video）；passthrough 只接已是 UTF-8 文本的 TEXT/CODE，DOCUMENT 需专用解析器；`ensure_normalizer_supports` 是共用模态能力门禁；`structured_modalities()` 声明哪些模态的规约结果是结构化中间产物（video 声明 VIDEO，routing 按分派汇总，其余缺省空集），接入层据此跳过预切分；视频 ASR 支持 OpenAI transcription 与 DashScope filetrans；内置视频文件读取统一经过 LocalMediaImports 准入及私有副本 |
| `feature_extractor/` | FeatureExtractor 插件目录 |
| `llm/` | 请求级 ChatUsage 仅记录数量与结束原因。LLM 插件目录（`echo` / `openai` / `dashscope` / `anthropic`，兼容 `agent_core`）；托管配置源提供 `build_model` 时，具名 builder 在读取参数前交回当前完整快照构造，普通配置源沿用原装配路径 |
| `reranker/` | Reranker 插件目录（`base.py` 契约：`rerank(query, units)` 入参为 `list[MemoryUnit]`，实现可消费 `unit.content/tier/temporal/tags/entities/provenance` 多字段；`rerank_texts` 为 str 兼容入口、`resolve` 为可选去重/冲突消解入口——`resolve(query, units, scores=None)`，`scores` 供调用方复用精排分避免二次打分，两者非抽象默认实现，另含 `RerankResolution`/`DuplicateGroup` 数据结构）。实现目录当前：`overlap` / `bge_reranker` / `api` / `llm`（F10，`llm_reranker.py`：LLM 打分 + 语义去重/冲突消解，裁决为确定性元数据规则、不靠 LLM 自由发挥；送 LLM 候选受条数上限 + 总字符预算约束，被截断候选只保留不丢） |
| `llm/llm_impl/anthropic_llm.py` | `anthropic` 负责装配和晚绑定，`_anthropic_messages.py` 按需加载官方 SDK，`llm/gateway.py` 校验地址、实例和 SDK 请求头 |
| `audit/` | AuditLogger 插件目录；内存 / SQLite 后端实现 ChainedAuditStore；`protected_audit_logger.py` 的 `ProtectedAuditLogger` 把 record 委派审计完整性 provider、query 透传，并在构造时校验 provider chain store 与 logger 是同一对象；经内核显式装配，写链失败锁存 degraded，mutation 预检失闭，detail 在写入边界过滤 |
| `security/protection/local_media.py` | `LocalMediaImports`：服务端落点 Scope 与本地媒体目录绑定，仅接绝对源路径；POSIX 校验配置根设备号/inode 并从根 dir_fd 逐段打开，每次暂存使用独立任务子目录，描述符通过显式上下文成对释放；空策略拒绝，不依赖 privacy，也不把身份下传给业务层。 |
| `egress.py` | 出站数据去向声明与清单（F17 D9）：`declare(namespace, target, remote, sends, endpoint_param)` 登记组件；`EgressInventory.from_settings` 从 `memory_api` 生成报告，未声明组件一律显示 `unknown`，本地组件显示 `local`。实现位于各出站组件的注册模块末尾，S09 不变量 16 要求新增出站组件必须声明。内置构建/控制类组件由 `_BUILTIN_LOCAL`（命名空间 → 内置 target）集中登记为本地，只按 target 放行，同类别的第三方插件未声明时仍为 `unknown`；新增内置实现须同步补表。 |
| `security/` | 安全能力的唯一归属地（设计维护页 F04，公开契约 S10）。PR1 已实装认证、保护与静态加密；`authentication/` 提供 Authenticator、PrincipalKeyStore 与 CredentialStatusRegistry，唯一实现目录是其内部的 `authentication/authentication_impl/`，包含 api_key / dev / trusted 三种认证器及凭据存储实现。进程内调用方经 `request_context.internal_context(authenticator)` 显式穿过认证边界，身份由传入的认证器产出、调用方不能自述身份（legacy 桥与公共 `ScopedAuthenticator` 均已删除，测试替身在 `tests/support/`）。PR2 在 `authorization/authorization_impl/` 提供 Standard/Routing/SpaceAware Authorizer 及 memory/SQLite GrantStore、DelegationStore；冻结约束是 MemoryAPI/Authorizer 唯一 PEP/PDP、凭据逐请求在线复核且旧 PermissionManager 不进入生产路径。`audit_integrity/` 注册可选 chained_hmac provider，提供版本化 HMAC、稳定快照增量验证及有界 CAS。`request_context.py` 提供受控上下文构造。安全注册入口统一使用 `import_required` 记录并重抛依赖导入错误。另含空间级授权事实与谓词纯函数（见 `docs/features/control/F07-collective-memory-design.md`）。 |
| `lock/` | LockProvider 横切接口目录：互斥原语（接口 + `redis` / `memory` 实现）。`MutexScope` 声明实现的互斥范围（`PROCESS` / `CROSS_INSTANCE`），装配据此拒绝「声明多实例却用进程内锁」；内存实现用 `threading.Lock` 包住全部读改写，保证跨线程/跨事件循环 CAS 原子。Redis 实现的 release/renew 走 token CAS 双路径（Lua 或 WATCH/MULTI/EXEC，`redis_lua` 开关 + 惰性降级，见 [Redis 无 Lua 兼容](../../docs/features/storage/F13-redis-no-lua-compat.md)）。**common 层唯一的异步契约**，只交付原语、不在业务路径加锁，见 [F06-distributed-lock.md](../../docs/features/common/F06-distributed-lock.md) |
| `security/_delegation_binding.py` | 私有服务端装配适配：凭据指纹绑定现有委托 ID，认证 actor 不变；启用绑定时直接复用 Authorizer 公开能力暴露的唯一委托真源，不另建或按默认名查找 Store；供 PEP/PDP 共用绑定复核，不注册新认证 target、不扩展冻结接口。本地凭据运维独立核对 ROOT 的委托绑定。 |
| `security/authentication/key_store.py` | PrincipalKeyStore 契约与可选 PrincipalRegistrationCapability，Trusted 无 Key 初始化采用增量能力。 |
| `security/_private_sqlite.py` | SQLite 凭据运维互斥、已存在模式和同 UID 私有文件检查。初始化由服务负责，运维沿用 SQLite 日志模式。 |
| `security/capabilities.py` | 增量公开协议：原子 Grant 管理、委托/凭据真源、空间事实、入口路由和安全依赖/关闭；具名根按对象身份去重拥有资源，旧 ABC 抽象方法集合不变。 |
| `security/_assembly_lifecycle.py` | 私有装配作用域：经 Factory 公开创建观察记录本次新建对象，启动失败回滚；成功将所有者显式绑定缓存纪元，保护借用依赖与较新装配。 |
| `trace/runtime.py` | 具名 Factory 插件、API/执行器策略绑定、后台独立作用域；资源由 runtime 收尾，详情见 trace/AGENTS.md |
| `trace/` | TraceCollector 横切接口目录：请求级处理过程追踪（`trace/trace.py` 接口 + ContextVar 作用域 + 调用树；模块级 `trace_event(component, stage, data)` / `trace_span` / `@traced` 零参数埋点，`simple < info < debug` 三级详细程度，debug data 支持惰性 callable；`trace_impl/` 四种内置实现 noop/memory/log/memory_log）。config `trace.default.target` 选默认实现，请求级 `extensions["trace"] = "<target>[:<level>]"` 覆盖（入口层在参数校验前剥离）；使用方法与边界见 [F11-new-trace.md](../../docs/features/common/F11-new-trace.md) |

TaskRequest 的 title/description/parent_task_id/query/top_k 追加在旧位置字段之后；
find 上下文参数成对校验，语义候选不代表选定任务或拥有来源读取权限。
创建带 parent_task_id 的任务时，continuity_task_parent 必须登记到 ENTRY_RULES 的内容 READ 轴，
与任务查询使用同一项目读取权限；不能落回条目级授权路径。
经验详情中的来源任务和会话按来源 Scope 单独授权，`experience_source` 登记为内容轴 READ。

### 安装凭据恢复

`InMemoryKeyStore.restore_user_key` 只供受信宿主在服务启动前恢复普通用户验证信息，不允许覆盖旧指纹或将密钥恢复为高权限角色。部署侧负责保护原凭据，不向 HTTP 请求开放恢复入口。

### 隐私与用户访问控制能力

`render_agent` 按已授权片段等级及 `reveal` 决定还原范围，校验已存清单、版本及正文摘要。
`credential_fields` 只为已授权执行器核验并提取指定凭据和可选邮箱。默认实现拒绝还原。
人类的一次性快照与 Agent 专用读取不共享认证状态。

`security/privacy/base.py` 定义独立的 PrivacyProtection/PrivacyProducer；
`privacy/privacy_impl/` 按规则目录、静态分类、等级体系和写入决策分层；
`regex.py` 承担现有保护边界的适配、内存不透明引用暂存及关联校验。服务端生成
privacy_rule_ids / privacy_categories 诊断摘要，客户端不可赋值。私有持久化
委托 storage 的 PrivacyStore，加解密由其 EncryptedPrivacyStore 装饰器调用密码学能力。
`privacy/disclosure.py` 由 MemoryAPI 用户访问控制入口委派，begin/finish 分别经 API.get
执行初次请求和人机认证后的资源判权；还原经 API 调用 Engine，并由 API 返回终端。
`security/human_authentication/` 定义独立 HumanAuthenticator，passkey 实现在选中时才加载
可选依赖。两者统一由 security/bootstrap 注册，未配置时不装配。私有 SQLite 状态的
构造失败清理由 `security/_sqlite_state.py` 统一处理，不加入 StoreManager 检索端口。

## 行为铁律

- `type_def/memory.py` 中 `DIRECT_KIND_KEY` 同时属于内核保留键和瞬态键。文档原文分类消费后不进入索引、编码或回执。

`type_def/memory.py` 的 `DIALOGUE_DUPLICATE_IDS` 和 `DIALOGUE_FORGET_IDS` 分别记录近期原文的
重复目标和待核对的遗忘目标。两者均为个人对话近期原文专用的内核保留键，
不允许从外部写入或随原文传播到派生记忆。沿用现有系统元数据列表编码。

视频 ASR 另支持 `asr.token_plan` 同步 DashScope 协议，复用本地音轨分段，段长最多 290 秒；
JSON Base64 音频有大小预算，句子毫秒时间戳加分段偏移后统一返回视频相对时间。
仅将 HTTP 400 的 CLIENT_ERROR 且消息为 ASR_RESPONSE_HAVE_NO_WORDS 的分段视为无语音，其余请求错误继续报错。有转写文字但无有效时间戳必须失败，不伪造覆盖全段的时间。旧 OpenAI 默认 600 秒分段不变，
具体远程服务可能有额外时长/文件大小限制。Token Plan 注册与协议实现在 `token_plan_asr.py`。

`token_plan_asr.py` 仅在可选词时间有序、位于句内且文字和标点完整匹配时，保留
`word_spans`（视频相对起止秒、句中字符结束下标）。`video_asr.py` 保留该索引供缓存复用。
`video_pipeline.py` 的章节、基础切点和静音合并仍使用原句。片段证据按词中点落入的
左闭右开区间切取原文，基础段和动态子段各自从同一索引读取。旧缓存和无有效词索引的句子
沿用整句相交规则。事件总结只拼接所属片段的时间窗、画面、环境和对白，不能回填父段转写。

- **委托真源单点选择**：委托存储由 Authorizer 选择。启用凭据委托绑定时，Security
  通过公开真源能力取得按对象身份去重后的唯一 Store；缺失或多个不同真源拒绝启动。
  `security.params.delegation_store` 不再接受，旧配置必须删除该项；未启用绑定时不要求
  Authorizer 暴露唯一委托真源，资源释放仍由统一生命周期根管理。

- **非信封拒绝**：密码学插件可声明 is_ciphertext，识别不等于认证；PlaintextDataError 仅用于中断读取并沿既有 BackendError 契约传播，不开启明文回退或新增 API 返回类型。MIGRATE_MEMORY 不接受 Grant/Delegation 扩权，USER 的 space（含空值）必须精确匹配目标，非空 agent/session 绑定继续约束目标。

- **固定个人主体声明**：安全 Runtime 与认证插件均须显式注册 `fixed_personal_owner`
  配置检查能力，自动配置托管不得仅凭 target 名推断；替换实现不继承旧声明。
  内联配置与具名引用都检查实际选定的认证插件。

- **静态保护能力注册**：Factory 的 config_inspectors 随 target 注册或替换，
  registration_scope 同时恢复 builder 与检查器，不改变 AssemblyContext 的缓存所有权。
  audit/permission 与 Grant/Delegation 的 SQLite 插件声明 db_path；内存 SQLite 仅免
  部署证明，其他持久化位置须匹配 at_rest。主体 SQLite KeyStore 声明并核对 path，凭据保留完整签发作用域。纯内存 Grant/Delegation 明确声明无持久化位置。

- **意外退出后的关闭**：工作循环已关闭时，LoopRunner.close 仍须允许等待线程退出；只忽略检查与停止请求之间循环刚好关闭的 RuntimeError，其他停止错误必须透出。

- **LoopRunner 显式释放**：持有者负责先完成业务任务收尾，再关闭 Runner；等待退出不能发生在所属线程内。关闭后不得通过查询或提交隐式重启线程。循环在工作线程内由标准库 `asyncio.Runner` 创建和释放，就绪信号覆盖初始化成功/失败；外层线程池上下文保证已进入的同步调用完成后线程才退出。

- **run_coro_sync 桥接**：同步入口一律经它桥接协程，不再直接 `asyncio.run`。无活动
  loop 时同线程走 `asyncio.run`（零额外线程）；活动 loop 时复制调用方 `contextvars`
  上下文，在独立守护线程建一次性 loop 执行，调用线程阻塞等待，异常原样回传。不设
  硬超时（写入途中取消会留半写状态）；协程依赖被占住的调用方 loop 时会互相等待，
  异步宿主应改用协程入口或 `asyncio.to_thread`。`LoopRunner` 自有 loop 线程内改为
  直接抛 `RuntimeError` 不桥接：那些 loop 是调度器/写入链路的后台宿主，阻塞它会与
  需要提交回它的桥接协程双向死锁。

1. **插件接口与实现严格分离**
   接口模块（`<plugin>/base.py`）定义抽象契约 + Producer 工厂类，零依赖实现。实现模块（`<plugin>/<plugin>_impl/*.py`）具体实现 + 尾部 `@XxxProducer.register("name")` 自注册。消费方只 import 接口层，不触达 `*_impl`。
   唯一例外是 `LockProvider`：`acquire`/`release`/`guard` 在接口层落实现，只抽象后端原语。重入记账与 guard 组合是契约级行为而非后端细节，下沉会在两个实现里分叉。新增组件不得援引此例外，除非同样能论证「行为属于契约本身」。

2. **工厂随契约（住在接口层）**
   每个插件的 Producer 工厂定义在其接口模块（`base.py`）中，与抽象契约同处一地。

3. **注册靠 import 触发**
   实现文件尾部 `@XxxProducer.register("name")` 注册 _build 函数；可随注册声明无副作用的
   config_inspectors，替换 target 必须同时替换检查器，不继承旧插件能力声明。
   临时替换测试通过 Producer.registration_scope 保存并恢复 builder 与检查器，不读取私有注册表；
   该边界不隔离实例缓存，也不提供并发注册事务。
   `*_impl/__init__.py` import 各实现模块触发注册，`bootstrap.py::register_plugins()` 在装配前统一触发（安全域转交 `security/bootstrap.py::register_security()`）。

4. **type_def 不依赖能力实现**
   `type_def/*.py` 只定义跨层数据与 ContextVar，可在 `type_def` 内部引用基础类型
   （如 `audit.py` 引用 `scope.py`），不得 import security/audit/storage 等能力实现。
   安全类型住 `security/types.py` 而非 `type_def/`：`type_def` 被所有层 import，身份
   类型放进去会让「谁能构造/改写身份」的边界消失。

5. **共享插件必须双侧同一**
   Embedder/Tokenizer/FeatureExtractor 必须在构建侧与检索侧使用同一实现/同一配置，保证同词表/同向量空间。靠配置里「具名 + 引用」显式表达共享：双侧 `dep` 引用同一具名实例 → `build_named` 命中同一缓存键 → 同一实例。

6. **MemoryUnit metadata 双命名空间**
   `MemoryUnit` / `RawPayload` 只使用 `system_metadata` 和 `user_metadata`，共用
   `MetadataValueType`；系统不解释用户命名空间。`Chunk` / `Relation` 等独立模型的
   `metadata` 保持自身契约，不机械改名。

7. **RawPayload 只承载资产引用**
   `RawPayload.assets` 是输入 Ingestor 的 `list[str]`，数据类型本身不解释如何分配给 MemoryUnit 或 Segment，也不限制模态。

8. **Normalizer 能力声明必须可执行**
   `modalities()` 不是说明性信息：显式 routing route 在装配时校验，真实 payload 在规约前校验。装配矛盾抛 `ValidationError`，运行时不支持抛 `UnsupportedCapabilityError`。它只决定“是否支持”，不决定 `RawPayload.data` / `uri` 的载体选择。`structured_modalities()` 同为可执行声明：命中的模态接入层不预切分（S01 第 7 条）；产出结构化包络的 Normalizer 必须声明，否则包络会被按长度切碎、下游解析失败（issue #294）；声明必须是 `modalities()` 的子集，消费方构造时经 `ensure_structured_modalities_declared` 校验，越界声明抛 `ValidationError`。Passthrough 只允许 TEXT 使用 URI 文本回退；CODE 只接 UTF-8 源码文本，DOCUMENT 与不支持的媒体不得借 URI 回退绕过能力门禁。

9. **普通运行日志默认脱敏**
   通过 `get_logger()` 获取的 logger 默认安装 `SensitiveDataFilter`；正文、用户身份、Scope
   实值、标签、模型原始响应和 metadata 叶子值必须先用对应日志标记函数包装。仅 MemoryUnit
   技术 ID 可由调用点显式列入可见集合；过滤器不得修改业务对象、持久化数据或 API 响应。
   脱敏普通异常必须在源日志器 Filter 和分发入口得到隔离；脱敏失败的整条记录不得进入 SDK 管理的输出，
   只报告不含正文、异常值和源码内容的诊断。不能用继续分发原记录的方式绕过失败。
   已接入 `safe_outbound_error` 的出站模型错误日志（当前为 OpenAIEmbedder、APIReranker）
   记录异常类型、HTTP 状态码与固定枚举的诊断类别（`diagnosis=`）。诊断类别由 code/type 与
   常见固定原因短语映射；无法识别时按 HTTP 状态码回落或记为 `unknown`。经校验且不复述
   本次请求正文的错误码/类型可附带输出；异常原文、响应原文和响应自由文本不得入日志，
   响应中的 message/detail 经请求正文回显过滤后仅可用于映射固定诊断类别，不得复制到输出。
10. **SDK 原有运行日志按配置选择输出位置**：SDK 各模块保留原来的打印语句，接管本身不删减
    打印点。SDK 接管从 `agent_memory` 和 `jiuwen_memory` 两个命名空间传播到分发器的
    运行日志。业务进程的全局日志器（Python root logger）和第三方库继续按各自配置输出。
    Trace 实例配置 `params.log_file` 后通过专用日志器直接写文件，记录在该日志器处停止
    传播，专用文件资源按 Trace 运行时生命周期释放。

    首次未指定 `log_output` 时默认使用 `builtin`。传入 `log_handler` 后，还需明确选择
    `business` 或 `both` 才会把日志交给业务处理器。`business` 模式下，SDK 自己的终端和
    文件输出不再启用，应去业务配置的目的地查看日志。日志级别限制、脱敏规则和业务处理器
    的过滤条件继续生效，因此两边最终可见的日志数量也取决于这些设置。
    SDK 管理的输出必须先检查 `globals.log_level`，再执行各处理器自己的级别和过滤条件；
    子日志器单独设置较低级别不能绕过 SDK 门槛，不覆盖业务处理器已有的级别。
    正文正则在日志初始化时校验并编译，按两路分别筛选；匹配脱敏后、填入参数的正文，
    不包括格式前缀和另附异常堆栈，不改日志模板和参数。业务处理前准备匹配内容，
    业务修改不得影响内置侧筛选。规则缺省不提前生成正文，匹配普通异常按输出隔离；
    配置结构、逐项继承和冲突规则见 S08，不修改业务 Handler 的 Filter 列表。

    业务处理器由调用方负责关闭。应用此前手工添加的 SDK 日志处理器会保留，不要把同一个
    处理器既手工添加，又通过 `log_handler` 传入。SDK 路由前置安装和失败回滚必须在 logging
    模块锁内发布新的 handlers 列表，不就地改写正在被其他线程遍历的旧列表，不调用业务
    Handler。分发期间同线程的嵌套 SDK 记录跳过全部 SDK 管理输出，不能只跳过业务端。
    每个输出使用单独的日志记录，字典、列表等
    标准容器分别复制；自定义业务对象仍可能共用，具体规则见 S02。业务处理器抛出的普通
    异常不能中断 SDK 操作，也不能阻止双路模式下 SDK 自己的输出。
    SDK 自建的终端和文件处理器在格式化或写入失败时，由分发器在处理器锁外报告安全诊断。
    `logging.raiseExceptions=False` 时，这两类处理器静默处理该错误。
    首次装配保留的外部流处理器和启用的业务流处理器仅对 SDK 命名空间屏蔽标准库默认错误回显。
    保留处理器身份、业务自定义错误回调以及共享处理器对其他命名空间的报错行为。

### Trusted 初始化本地约束

- 主体登记委派实际认证器持有的同一 Store；不生成 API Key、不从请求头读取角色。
- memory 显式登记与 Key 签发共享角色状态锁；同角色幂等、冲突拒绝，登记状态独立于
  最后一把 Key 的撤销。原本仅由 Key 建立的主体保持原有撤销行为。
- 不增加旧认证器/KeyStore ABC 的抽象方法，第三方插件通过可选能力选择支持。

## 与其他子目录的边界

**本模块管**：
- 共享插件接口定义与注册式工厂
- 核心数据类型（MemoryUnit/Scope/Context/Relation/Chunk/AuditEvent 等）
- 工厂注册基础设施（Factory 基类 + `TOP_NAME` 命名空间 + `build`/`build_named`/`dep` 三接口）
- 横切接口（Authenticator / PrincipalKeyStore / RateLimiter / WorkloadGuard / BindingPolicy / CryptographyProvider / KeyProvider / AuditLogger / LockProvider）
- 安全域契约（认证/密码学/保护与 PR2 授权已实装；PR3 提供可选链式 HMAC 与审计后端接线）
- 错误类型
- 工具函数

**不管**：
- 具体算子实现（归各层 `*_impl/`）
- 存储后端实现
- 业务编排逻辑
- 业务编排与空间/成员事实存取（归 `control`）；授权终局判断归本层 Authorizer

## 本地约束

- **LLM 错误契约**：OpenAI/DashScope/Anthropic 把 SDK 服务异常转换为 `LLMServiceError`，
  保留原始异常链，公开文案不含上游正文；`retryable` 由该领域类型统一分类，
  超时仍用 `LLMTimeoutError`。空 `choices`、`None`、空串和纯空白正文标记
  `empty_response=True`，交给统一重试入口限次处理；有效文本 `"[]"` 正常返回。

  有 choice 的空正文额外标记 `empty_content`，供明确允许空结果的业务路径识别；
  缺失 choices 不带该标记，不能按无候选吞掉。
- 内置 video ASR 分片、上传/查询重试、轮询和视频 LLM/VLM 应用层重试共享摄入信号；
  检查点取消须原样传播，不能被通用异常包装或重试吞掉。common 不反向导入 control，
  信号由控制器绑定和 reset；未绑定信号的直接插件调用保持原行为。

1. 继承 `Plugin` 的模型插件必须实现 `plugin_type()` 和 `health()`；横切能力不继承
   `Plugin`，只实现各自 `base.py` 的契约（例如 Authenticator 有 `health()`，AuditLogger
   没有 `plugin_type()`）。
2. 实现通过 `@XxxProducer.register("name")` 自注册。
3. 新增插件实现：在 `<plugin>_impl/` 下新建文件 → 实现接口 → 尾部注册 → 在 `__init__.py` 添加 import。
4. 重依赖实现在 `*_impl/__init__.py` 中用 `try/except ImportError` 包裹。
5. 两级命名空间配置驱动装配：每个 Producer 声明全局唯一 `TOP_NAME`（占配置顶层段），其下是若干具名实例（`target` 指定实现名、`params` 传参、`new_instance` 控制是否共享）。`_build(config)` 里用 `XProducer.dep(config, param_name=None, default=...)` 取子依赖（引用名→共享 / 内联 dict→匿名 / 缺省→默认匿名）。
6. LLM 的厂商扩展参数必须由对应 Provider Adapter 注入；构建、检索等内核业务调用点不得硬编码 `extra_body` 等传输层字段。
   OpenAI/DashScope/Anthropic LLM builder 必须从 `config.name` 推导实例晚绑定命名空间：空名与
   `default` 使用 `llm`，其他具名实例使用 `llm.<name>`。显式 `config_namespace` 只从实例
   `params` 读取，不从 `globals` 回退，必须是非空字符串；空白或非字符串装配期拒绝。
7. 横切能力（Authenticator / PrincipalKeyStore / RateLimiter / WorkloadGuard /
   BindingPolicy / CryptographyProvider / KeyProvider / AuditLogger / LockProvider / TraceCollector）
   不继承 `Plugin`、不进入 `PluginType`；接口统一在能力目录的 `base.py`（安全域为
   `security/<能力域>/`，`lock/` 因早于该约定沿用 `lock.py`，`trace/` 同理沿用 `trace.py`），实现统一在同级
   `*_impl/`，YAML 只能选择已经注册的 target 并传递 params。当前不从 YAML import
   Python 类，也不自动发现未被应用启动代码 import 的外部包。TraceCollector 的实现不得
   保存请求状态：请求级数据存于 ContextVar 容器（`begin_trace`/`end_trace`），实现只持有
   配置与线程安全 sink 资源，定义 sink 行为，不设 `fork()` 类协议。
8. 安全能力一律落 `security/<能力域>/`，不新开顶层目录。核心不得按 target 名或
   `mode()` 字符串分支——需要区分的行为差异由 capability 方法（如
   `requires_loopback_binding()`）显式声明，详见 S10。
   DevAuthenticator 固定身份默认 USER，配置 params.role 才能提权；非法角色启动拒绝。
   固定 actor/role 与 identities 映射互斥，映射每项独立决定角色，任何请求材料不能提权。
9. 出站 HTTP 客户端（LLM / ASR / Embedder / Reranker）统一接受 `<prefix>_ssl_verify` /
   `<prefix>_ssl_ca_cert`（默认关闭），经 `_support.read_outbound_ssl` 读取。开启时须调
   `require_https` 与 `require_ca_file` 在装配期拦截明文 scheme 和缺失证书，并只在此时
   注入 `http_client`。OpenAI SDK 相关实现必须使用 `openai.DefaultHttpxClient`，不得用
   裸 `httpx.Client` 覆盖 SDK 的连接池与重定向等默认值。`verify` 取值统一经
   `outbound_verify` 翻译，不在各实现里内联。缺证书回落系统 CA 而非报错，这是与
   storage 侧唯一的差异，详见
   [F05-model-service-ssl.md](../../docs/features/common/F05-model-service-ssl.md)。
   `anthropic` 使用 `_support.gateway_verify` 解析 TLS 策略。只有实例显式设置布尔值
   `skip_tls_verify: true` 才允许跳过校验，须告警并绑定显式 HTTPS 网关，禁止同时指定 CA。
   通过 [Anthropic Messages](../../docs/features/common/F14-anthropic-messages.md) 处理文本，
   仅依赖官方 SDK。预览入口与正式入口共用同一实现。加载 SDK 前校验 HTTPS 地址，
   并在每次发送前复查晚绑定地址。非空附加头只能发往装配时显式指定的网关。
   `anthropic` 与兼容名 `agent_core` 共用宿主能力声明，换模时须检查 HTTPS 与网关绑定。
   模型基址共用 `parse_model_url()` 校验，驱动再按协议限定 HTTPS 和路径。
   普通装配通过上下文注册模型的关闭方法，最后一个在途请求完成后回收专属循环。
   `params.llm_headers_env` 只读取实例配置。加载 SDK 前和发送前校验进程头，拒绝保留、重复及非法字段。
   实例与 SDK 请求头不得重名。认证仅使用当次绑定的密钥。禁止把凭据放入业务参数或调试日志。
   `params.llm_auth_mode` 仅按实例配置，默认沿用 SDK。兼容模式在 HTTP 发送前核对当次凭据，
   只发送一个 `X-Api-Key`，探活与重试遵循相同规则。
10. SSL 相关的公共件只在 `_support.py` 实现一份：`as_bool` / `SslConfig` / `gateway_verify` /
   `build_ssl_config` / `require_tls_scheme` / `require_ca_file` / `outbound_verify` /
   `read_ssl_config` / `reject_url_tls_params`。storage 层、lock 与 security 层均从此处
   引用，新增出站客户端不得再各写一份归一或校验逻辑。同理，scope 命名空间渲染
   （`SCOPE_DIMS` / `scope_segments`）与后端异常归一（`wrap_backend`）也只此一份，
   `storage/_support.py` 是再导出而非第二实现。
11. LockProvider 的契约是异步的。后端以 `is_distributed` 声明跨实例互斥能力，
    只读属性 `default_lease_ms` 返回获取锁时未显式覆盖的租期，供调用方计算等待预算。
    Redis 锁连接池按事件循环共享，释放与续期脚本对象按池惰性缓存。
    未显式保留的连接池由最后一个借用者关闭。
    常驻循环的所有者在该循环上调用 `open_connection()` 保留连接池，并在停机时调用
    `close_connection()`。自动关闭连接池的普通错误记告警并保留原操作结果；
    显式关闭空闲池的错误透传。
    锁只交付原语，本层不在任何业务路径上加锁；在哪些临界区取锁由各消费方自行论证。
    锁是基于租约的协调机制而非共识算法，依赖方必须能容忍偶发互斥失效或自备第二道防线。
12. `security/` 是安全域的契约层：消费方只 import 契约与值对象，不反向 import。旧
    `SecurityProvider` / `SecurityProducer` / `SecurityContext` / `KeySource` 仅保留一个发布周期
    的兼容导出，新代码统一走 `cryptography/` 的 `CryptographyProvider` / `KeyProvider`；契约
    异常从各能力子包取。
13. `RequestSecurityContext` 只经 `request_context.py` 的 `new_request_context` / `internal_context` 构造，不在各 surface 各自拼装；`auth_middleware.authenticated()` 已走该入口，PR2 PEP 已启用 `has_valid_origin()` 校验。request ID 只由受控适配层或构造入口生成，不得来自客户端 header、query 或业务 payload，请求结束必须 reset。`legacy.py` 与自述身份桥已删除；安全能力与后续更新统一归档到 `docs/features/common/F04-security-interfaces-and-encryption.md`，公开契约见 S10。
14. 安全域 `Grant` 在构造边界把动作迭代冻结为 `frozenset[Action]` 并拒绝非 `Action` 成员；`grant_id` 默认留空等待服务端生成，公共导出不得要求既有调用方预先提供服务端标识。
    `new_request_context` 复用 `validate_actor_form` 校验所有认证器的输出；缺 org、无主体或
    双主体不得获得来源证明。资源 Scope 的双主体表达不受此约束。
    memory/SQLite GrantStore、DelegationStore 对同 ID 活动记录执行全字段更新，对已撤销记录
    拒绝重放覆盖。内存 Store 复制可变 Scope，禁止读写对象别名绕过锁内目标绑定。
    SQLite 委托空间限制使用带版本标记的 JSON；旧逗号多项格式有歧义时 fail-closed，需由
    可信部署重新写入明确集合。Grant 管理使用独立公开能力，不探测私有钩子；create_grant
    原子创建而非覆盖更新，get_grant 返回独立真实快照，revoke_if_grantor 原子绑定目标。
    组合策略共用单 Grant 真源，singular/plural 是相同对象的兼容视图。原 ABC 方法保留，
    只读插件未声明管理能力时仍可判权；完整管理能力要求、声明校验和资源所有权见 S10。
    创建事务包括取消/中断回滚；装配根从解析依赖起观察创建，失败只清理本次新建对象。
    SecurityResourceOwner 分开短状态锁与资源清理锁；begin_close 只封闭拓扑，
    add_close_barrier 先停止使用者，失败时保留依赖；add_close_callback 是之后的通知。
    安全资源关闭错误继续处理其余安全清单后传播，失败项可重试，成功项不重复释放。
    Factory 的创建观察和纪元管理辅助不改变原 build/build_named/dep 签名；同纪元视图
    通过装配根绑定共享所有者；具名缓存归属 AssemblyContext，独立上下文不复用配置
    或关闭根。builder 内隐式缓存操作仅使用当前上下文，根操作须显式传 ctx；旧根
    关闭不失效其他上下文缓存，不因 health 故障盲重建。审计 Store 与完整性 provider
    声明的链 Store/KeyProvider 纳入同一去重关闭图，普通审计也关闭。
15. `RoutingFieldsProvider` 提供稳定路由字段声明，`EntryRoutingCapability` 声明入口实际
    采用的字段；子策略需要空间事实不得误抑制外层路由与系统过滤。迁移期
    `PermissionManager` 与 `Authorizer` 可共同实现该查询能力，但生产 PEP 只能把字段交给
    Authorizer 判定，禁止形成两套默认实现或两个终局 PDP。
16. 审计增量验证必须经 `read_stable_snapshot(after_sequence)` 在同一快照取得精确 checkpoint 与固定链头，并令每页 `scan(..., through_sequence=快照链头)`；缺 checkpoint、序号缺口或未到快照链头都返回 `incomplete`，不得从 genesis 盲接。`AuditVerificationLimits` 是服务端可信单次资源边界，PEP 仍须截断 provider 的超量 samples。`ProtectedAuditLogger` 构造时必须满足 `provider.chain_store() is audit_logger`。
    detail 词干过滤的非秘密允许列表只按精确键名匹配：credential_id、key_fp、content_id、
    token_count。未知前后缀或大小写变体不得继承例外；允许字段仍限长并在过滤后入链。
17. **OpenAI LLM/Embedder/ASR 出站等待策略显式可配**：OpenAI 兼容 LLM、Embedder 与
    `openai_transcription` ASR 必须复用 `read_outbound_call_policy` 并显式传入
    有限 timeout 和重试上限；默认 `300` 秒、`0` 次 SDK 重试，TCP connect 固定 5 秒。
    配置键为 `<prefix>_timeout` / `<prefix>_max_retries`（前缀 `llm`/`embedder`/`asr`），
    非法值在装配阶段报错；ASR 同一客户端的探活与各分片转写共用该策略；
    详见 [F05-model-service-ssl.md](../../docs/features/common/F05-model-service-ssl.md) 第八节。

### 树结构基础

- `type_def/hierarchy.py` 提供结构枚举、`HierarchyRef`、纯校验与索引六字段投影；不依赖存储与构建实现。
- `is_incomplete_snapshot` 识别 ACTIVE、无任何边且缺时的 Snapshot 提示；`validate_ref`
  显式允许该形态时可保留 None，仍检查已有时间类型。默认校验和 `validate_tree` 保持严格，
  不因写入允许缺时而放宽实际树节点的完整性要求。
- `MemoryUnit.hierarchy` 与 `tree_memory` 追加在已有字段末尾；后者仅存完整事实，不作为正文或索引输入。
- codec 保持 `_v=4`，坏结构整段降级，坏事实整组降级；完整 Scope 引用不可因损坏而重定向到 owner。
- 裸结构过滤字段读 HierarchyRef，显式 metadata 路径保持独立；数组/标量比较沿用现有过滤契约。


普通查询的 `type_def/retrieval_filter.is_retrieval_candidate` 排除 TIME 生成父；
该约束覆盖 Storage 和 Retrieval 的共用真源复核，不改变 get/list。


### 延迟依赖绑定

Factory.bind_named 绑定指定 AssemblyContext 与创建观察者；缓存和锁由该上下文持有，
全局 reset_all 不影响存活上下文，独立上下文的同名句柄互不共享。延迟构造经 build
继承 builder 的缓存上下文，观察者在退出或异常时必须恢复。
DeferredEmbedder 在首次调用时解析并共享实际插件，失败不缓存，不改变 Embedder 协议。

### 层级查询复核

`type_def/hierarchy_query.py` 定义纯查询校验与 matches_hierarchy；结构区间复用
common.time_utils.as_utc，naive 按 UTC 解释，不改变原输入对象。
`is_retrieval_candidate(unit, query, *, filters)` 接受 ParsedQuery，在三条存储路径
共用 lifecycle、valid/event-time、结构字段及用户过滤的真源复核。

RawPayload.event_time 是可选的 keyword-only 显式事件时间（含时区），独立于 occurred_at 消息时间；不通过系统元数据承载时间指令。

视频规约在已有描述与事件总结上调用文本 LLM 归纳可选标签；有界采样，不重复提交媒体。标签生成首次预算 2048 token，空正文或无效响应等失败最多以 4096 token 重试一次；有效空数组不重试。失败日志仅记录尝试次数、预算与异常类型，不记录模型原文或异常详情；最终失败不丢弃解析结果，取消信号立即上抛。
事件总结最多三次尝试，输出预算依次 4096/8192/16384 token；仅接受字符串字段及非空叙事正文。耗尽重试后按顺序拼接已有片段描述作为叙事，不保存未通过校验的模型原始响应；不产生额外语义推断，取消仍立即传播。事件表更新预算为 2048/4096/8192，事件边界判断为 4096/8192/16384；章节划分保持原预算。VLM 以 4096/8192/16384 最多三次尝试，并校验描述对象字段。片段抽取及 VLM 开始/结束写入 INFO 编号与时间范围；OpenAI 完成诊断使用 DEBUG 级别，仅记录模型、耗时、允许的结束原因、token 计数与正文长度，不输出正文或推理内容。

### 受管视频媒体原语

`media.resolve_executable` 将媒体工具解析为绝对路径，缺失时在启动子进程前明确拒绝；
纯单测同时替换工具发现和子进程边界，真实抽帧仍由有效视频集成测试覆盖。

`media/previews.py` 与 `media/storyboards.py` 提供有界 FFmpeg 密集预览、CLM 代表图片、清单哈希和持久发布原语，不调用模型或选择用户身份。LocalMediaImports.stage 的可选 max_bytes/reserve_bytes 在持有已准入文件句柄时限制复制量和可用空间；默认调用行为保持原样。

视频模型状态同时持有 vision/ASR 启停标记；租约入口拒绝停用的新任务，已有租约继续执行。
宿主绑定时恢复标记，单独启停只发布标记，不创建或退休客户端；配置尚未完整时也须独立发布标记，不能只持久化停用值。

媒体抽帧、FFmpeg 工具定位和图片发布位于 `media/media_impl/`；`media/categories.py` 仅定义共享分类。视频模型生命周期及热更新装配位于 `normalizer/normalizer_impl/video_model_runtime.py`，不作为公共模型契约导出。

首次配置尚无视频实例时，设置保存可显式延后到重启生效；不创建脱离实际摄入的规约实例。关闭、瞬时实例或多个视频目标仍拒绝热更新。

LLM 插件通过检查器声明宿主模板绑定能力。Embedder 的 `vector_identity` 必须遵守实际请求的模型解析规则。
`ModelDisabled` 和 `AutoExtractionDisabled` 由公共错误模块定义，避免不同路径产生不同的 HTTP 错误码。
受管宿主复用已装配的 `SemaphoreWorkloadGuard`，缩容不回收在途名额，停机等待已准入请求归还名额。
没有在途请求时误调用 `release()` 只记录错误，保持计数为零，避免覆盖请求原异常。
`TokenBucketLimiter` 原地调整容量和速率，先按旧速率结算，再按新容量封顶，保留 `max_tracked`。
令牌桶重配与宿主快照共用有限浮点数检查，拒绝超出范围的容量和补充速率，保留已有额度。
独立任务通过 `TraceRuntime.job_scope` 固定配置并计入排空范围，同步任务沿用已准入调用的快照。
见[Pod 级配置下发](../../docs/features/config/F03-pod-level-config-delivery.md)。
