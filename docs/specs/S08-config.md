# S08 — 配置层（Config Layer）与 ConfigSource

## 元信息

| 项 | 值 |
|---|---|
| 关联特性文档（文本模型） | [Anthropic Messages](../features/common/F14-anthropic-messages.md)、[网关请求头](../features/common/F15-llm-gateway-headers.md) |
| 关联模块 | `jiuwen_memory/config/` |
| 最近一次修订日期 | 2026-12-28 |
| Pod 级配置下发 | [受管宿主 / Pod 级配置下发](../features/config/F03-pod-level-config-delivery.md) |
| 关联特性文档 | `docs/features/config/F01-config-source.md`；Storage 实例动态配置见 `docs/features/config/F02-routing-storage.md`；Schema 抽取与更新装配见 `docs/features/construction/F08-entity-schema-extension.md`；Schema TemporalEntity 检索见 `docs/features/retrieval/F08-schema-temporal-entity.md`；SDK 运行日志接管见 `docs/features/api/F09-sdk-runtime-logging.md`；[个人记忆 Portal 设计](../features/entry/F01-personal-memory-portal.md)；写入真异步与批量编排见 `docs/features/control/F10-async-write-orchestration.md`、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md) |
| 关联特性补充 | [可配置的 HTTPS JSON 向量化](../features/common/F13-http-json-embedding.md) |

## 受管宿主快照

内核提供快照校验、发布与恢复、请求级模型租约、动态准入、日志级别和检索热配置。
首个接入方为 JiuwenSwarm EE 独立 HTTP 镜像。下文的 HTTP 端口、令牌和 Runtime 对账流程
由该镜像的 `docker/jiuwenswarm-ee/serve.py` 实现。

Runtime 合并集群与单 Pod 声明。Memory 只接收最终完整快照，省略的字段恢复部署默认值。
Push 和对账返回的非空快照必须包含 `release_revision`、`snapshot_hash`、`desired_config`
和 `pod_uid`，不接受其他字段。版本为正整数，摘要由 Runtime 提供。UID 必须是当前 Pod 的非空字符串标识，
缺失、为空或不匹配时拒绝下发。两条路径共用 `apply_host_snapshot()`。
UID 只用于本次投递，同名 Pod 重建后可以用新 UID 接收快照，也可以从原 PVC 离线恢复。
数据请求只读进程内已发布的视图，不向控制面发请求。

### Schema 与装配

受管 Pod 启动控制端口 8138 后即可用独立的 Bearer 控制令牌读取
`GET /internal/v1/config/schema`，无需等待首次装配。内核用 `default_config_dict()` 生成
`HOST_CONFIG_SCHEMA`。镜像通过 `build_host_config_schema(defaults)` 传入镜像内置
`docker/jiuwenswarm-ee/config.example.yml` 的 `memory_api` 段，不展开环境变量。
Schema 接口、状态摘要与快照校验使用同一份宿主 Schema，部署覆盖、模型凭据和下发快照均不参与生成。

| 字段 | 契约 |
|---|---|
| `schema_version`、`schema_hash` | 版本为字符串 `"1"`。排除顶层 `schema_hash`，对象键递归排序，保留数组顺序和非 ASCII 字符，使用紧凑 JSON（分隔符 `,` 和 `:`）的 UTF-8 字节计算 SHA-256，返回小写十六进制 |
| `groups` | 有序分组，每项含 `id` 和中英文 `label` |
| `properties` | 声明字段到 JSON Schema 约束的映射。每项含 `native_path`、`group`、`display`（basic / advanced）、`apply`（hot / restart_required）、`pod_override`、`label`、`help` 和 `unit`。后三项均含 `zh`、`en`，其中 `help` 为管理员提供操作说明，每种语言 1～35 个字符 |
| `deployment_paths` | 由部署管理的原生路径。存储拓扑、认证和监听地址等不随业务配置下发 |
| `system_defaults` | 从宿主内置配置派生的未托管路径到默认值或子树的映射。仅路径和值都匹配时可忽略，显式托管值即使等于默认值也保留 |

模型声明 `llm_template_id`、`embedder_template_id` 分别通过 `binding=model_template`、
`binding=embedding_template` 表明模板类型。宿主先解析引用，Memory 对收到的
`llm`、`embedder` 连接整组校验。模型地址须为带主机名的 HTTP(S) 地址，显式指定的端口
须为 1～65535。地址不得包含空白、控制字符、反斜杠、用户凭据、查询参数或片段。
向量模板仅支持集群级绑定。
`native_path` 标识受管字段对应的原生配置位置。除向量模板外，只有 `rerank_enabled`
需要重启。启动时仅将显式下发的开关写入 `memory_api.globals.rerank_enabled`。
省略时保留部署值，待重启判断也使用同一部署默认值。
按内核的 AgentEngine 依赖继承规则选择检索器和演进组件，保留显式空 `params` 的语义。
对 `rerank_enabled`，检索器实例参数优先于全局部署值，显式下发值优先于两者。
部署的 `auto_extract` 和 `rerank_enabled` 在环境变量展开后按布尔值解析。
`resolve_deployment_context()` 复用内核的原生配置合并规则。装配前按同一 Schema 校验实际检索器的
白名单、阈值和预算，类型或范围不合法时拒绝装配。检索器通过 `runtime_params()` 读取请求视图中的
类型化参数，未注入回调时沿用原生参数。
每个热更新字段必须有显式处理器，缺失时拒绝启动。

升级须兼容已发布的历史声明。所有期望副本在线且 `schema_hash` 一致时才可手工发布。
混跑或缺副本时仍可对账，数据面继续使用已生效快照。

### 版本与生效状态

| 操作 | 契约 |
|---|---|
| 首次装配 | 即使本地已保存同版 Desired，也必须完成全部组件装配和运行时启动，成功后才写入 LKG、开放数据端口 |
| 版本仲裁 | 低于已接受版本、同版异摘要、同摘要异内容或外部 UID 缺失、无效、过期返回 `409 STALE_REVISION`。比对内容时忽略对象键序，区分布尔值和数字。已装配的同版同内容重复请求返回当前状态。高版同摘要只推进版本，保留待重启或回退状态 |
| 配置校验失败 | 冷启动和热更新都不写快照、不推进已接受版本。未接受的版本可携修正后的摘要与内容重试 |
| 热更新 | 先准备客户端并持久化，再切换运行视图。构造或持久化失败时拒绝本次更新，保留此前的 Desired、LKG、客户端和生效状态。每个数据请求、后台任务分别用 ContextVar 固定一次配置视图和模型租约，结束时释放 |
| 需重启 | 以实际装配值计算 `restart_required_fields`。热更新部分照常发布。Desired 推进，LKG 和已完整生效版本不变。撤销待重启字段后可恢复同步 |

首期 `desired_config` 采用扁平字段。模型连接以对象整组替换。
`number` 字段及参与浮点运算的 `capacity` 必须能表示为有限浮点数。越界值在模型准备及持久化前拒绝，
不改变 Desired、LKG、运行视图或版本。

- `llm` 含 `enabled`、`target`、`model`、`base_url`、`api_key`。部署默认 LLM 为 Anthropic
  时也能热绑定 `openai`、`dashscope`、`anthropic`，解绑后恢复部署模型。禁用后新写入与演进请求返回
  `403 MODEL_DISABLED`。内置配置下，普通自动抽取未绑定模型时使用 `keyword`，绑定后使用
  LLM，解除绑定后恢复 `keyword`。切换与请求的模型租约同步。默认群体抽取需要结构化模型，
  仅有 `echo` 且未绑定时返回 `400 ValidationError`，提示需要绑定 LLM。
  部署实例指定 `llm_headers_env` 时，模板切换驱动也须保留原网关地址。Anthropic 使用
  `ANTHROPIC_CUSTOM_HEADERS` 或 `skip_tls_verify: true` 时同样绑定部署网关。
  完整 HTTPS 地址按 `gateway_url()` 规范化后比较，包含端口和路径。同址可轮换密钥或模型。
  兼容名 `agent_core` 与 `anthropic` 遵循相同规则。即使客户端延迟创建，发布前也须校验
  Anthropic 的 HTTPS 地址和目标提供方允许的温度范围。
- `auto_extract=false` 时，任何需要自动抽取的单条或批量写入返回
  `403 AUTO_EXTRACTION_DISABLED`。单条 `add` 提供 `system_metadata.sources` 时默认
  `infer=true`，显式 `infer=false` 的群体日记仍可写入。批量写入继承顶层
  `system_metadata.infer`，逐项显式值优先。`batch_add` 不接受 `defaults` 参数。
  首次接管、撤销和离线恢复时，省略的 `auto_extract` 沿用部署的 `globals.auto_extract`，
  省略的 `memory_types` 沿用当前检索器的 `params.memory_types`。显式空列表清除该白名单，
  请求自身的过滤条件仍然生效。
- `max_concurrent`、`capacity`、`refill_per_sec` 热生效。缩容保留在途请求，调参不重置已用令牌。
  宿主复用已装配的并发护栏和限流器。并发上限省略时使用本 Pod 的部署值。限流策略按实际装配的驱动处理，具名引用和内联配置遵循相同规则。
  `token_bucket` 逐项回退到部署值，`max_tracked` 始终沿用部署值。
  `unlimited` 在显式提供任一限流字段时启用令牌桶，缺省项取 Schema 默认值，两项均省略时恢复不限流。
  未声明令牌桶调整或临时替换能力的驱动保留原实例，收到任一限流字段时在发布和持久化前拒绝整份快照。
  并发超限返回 `429 RateLimitedError` 和 `Retry-After: 1`，停机拒绝返回 `503 BackendError`。
  错误体与 `X-Request-ID` 使用同一请求 ID，见 [S02](S02-memory-api.md)。
  `memory_types` 与原检索过滤取交集。`over_fetch_factor`、`over_fetch_floor`、`min_score`、
  `recall_max`、`rerank_max` 走请求内晚绑定。`log_level` 调整受管进程的 SDK 日志级别。
  首期下发不接受 Prompt、存储拓扑和部署参数。
- `rerank_enabled` 和同一 `embedder` 的地址、凭据变化须重启。仅首次装配且确认无索引的
  全新实例可选择新向量空间。存量索引接管、已有 LKG 或已运行的实例固定
  `provider + model + dimension`，即使当前索引为空也禁止切换。禁用或改变向量空间返回
  `422 EMBEDDER_MODEL_CHANGE_REQUIRES_REINDEX`。索引存在性未知不能视为无索引。
  SQLite 索引探测与实际写入共用路径解析，包含 ConfigSource 中的 `shadow_index.db_path`
  和 `markdown_store.root` 覆盖。文档模式使用影子索引，非文档模式使用引擎的
  `index_builder`（`constructor`）。未绑定时，按该索引实际使用的具名或内联 Embedder 解析部署身份，
  包含生效的模型名覆盖。`http_json` 使用实例命名空间下的 `model`，显式 `config_namespace`
  优先，未覆盖时回退到 `embedder_model`。受管模式无法解析非空模型名时拒绝装配，
  两份未知身份不视为匹配。绑定向量模板要求写入和演进使用的索引、查询解析器和去重组件统一引用
  `embedder.default`。任一组件引用其他实例、使用内联模型或缺省引用时，拒绝装配。
  绑定模板后，模型名、维度、服务地址和凭据整组取自本次启动的模板，直至重新装配。
  部署的 TLS 校验、CA 证书、超时和重试设置继续生效。
  向量身份中的维度须为正整数。PVC 随快照保存解析后的向量身份，包括使用部署默认值的情形。
  首次启动失败、尚无 LKG 时，
  仍须沿用已保存的接管基线。在线冷启与离线恢复均须
  在装配前核对该身份，失败时数据端口保持未就绪。旧 LKG 缺少 `last_known_good_embedder` 时，
  只能从其显式向量模板恢复身份。缺少模板则身份未知，禁止以当前部署默认值补齐。

### JiuwenSwarm EE 镜像接入

受管模式启动前须提供非空的 `POD_NAME` 和 `POD_UID`。
控制端口 8138 提供 `POST /internal/v1/config/apply` 和 `GET /internal/v1/config/status`。
两者均返回本 Pod 名称、UID、`schema_hash`、`accepted_release_revision`、`applied_release_revision`、
`apply_state`、待重启字段、`in_flight_requests`、`active_background_tasks`、Embedder 身份、
`uses_deployment_embedder` 和 `has_existing_vector_index`（布尔或未知时 null）。
只有状态为 `synced` 且两个版本均为目标版本才代表完整生效。端口隔离与令牌见
[S10](S10-security.md#企业版-http-记忆)。

数据入口先鉴权，再按公共请求契约解析 `add`、`batch_add`、`evolve`。参数类型、必填项或群体来源
与原始输入互斥校验失败返回 400，再对合法参数执行模型和抽取策略。未开放的异步写入仍在鉴权时拒绝。
直接调用受管模型和 HTTP 入口共用 `ModelDisabled`，自动抽取限制使用 `AutoExtractionDisabled`。

冷启立即向 Runtime 的 `POST /api/v1/config-plane/reconcile` 上报上述状态，运行后每 30 秒对账。
空响应对象保持当前视图。无可用快照时控制端口继续接收配置，8137 保持未就绪。
本地快照读取、解密、JSON 或结构校验失败时仅记录异常类型，清空本次加载的 Desired 和 LKG，
控制端口保持 `waiting`，上报 `embedder=null`、`uses_deployment_embedder=false`。
仅在确认无向量索引时可通过重新下发修复损坏快照，已有索引或无法确认时返回 422。
旧格式单份快照只能作为 Desired，须在线完成装配后才能成为 LKG。
有 PVC 的 Pod 等待 15 秒后可从上次完整成功的 LKG 启动。离线恢复失败时按 2、4、8、16、30 秒
递增重试，后续间隔保持 30 秒。未就绪期间仍每秒尝试与 Runtime 对账。
存在待重启变更时，使用 LKG 的
启动字段与 Desired 的全部热更字段，省略的热更字段恢复默认值。状态保持 `restart_required`，
已生效版本仍指向 LKG。合法配置启动失败或离线恢复热更字段失败时回退 LKG，保留 Desired 的模型禁用
限制并上报 `apply_failed`。无 PVC 不写本地快照，也不保留可供回滚或离线启动的 LKG。
在已准入请求内同步执行的任务沿用请求的配置、模型租约和并发名额。独立调度的任务在执行开始时
固定当时的配置并单独计数，即使执行上下文继承自请求也一样。
SIGTERM 后受管 Pod 状态为 `stopping`，停止新请求和独立任务准入，等待在途请求及后台任务结束后
关闭内核。独立 EE 入口沿用 HTTP CLI 的 SIGTERM 和 SIGINT 优雅停机流程。

## Portal 视频与 Embedding 模型配置

视频理解项可选 provider=openai/token_plan，旧配置默认 openai；GET 返回选择，POST 保存选择。
两者均使用 OpenAI 兼容视频输入协议，启动装配使用同一视频 LLM 实现及各自保存的地址、模型、凭据。

ASR 项可选 provider=openai_transcription/token_plan，省略沿用 OpenAI，GET 始终返回选择。
Token Plan 的 base_url 必须以 /api/v1 或 /api/v1/services/aigc/multimodal-generation/generation
结尾，须 API Key，不允许 no_auth；应用配置时装配相应原生 ASR 插件。OpenAI 继续默认按 600 秒
分音轨；Token Plan 自动将分段上限收紧到 290 秒，输入为 16kHz 单声道 WAV、每段最多 10 MiB，
以适应服务单次 5 分钟限制。用户不需要手工切分视频。

HTTP 宿主可注入独立持久化配置，开放 `/v1/portal-videos/settings`。只允许宿主授权
主体读写。GET 返回 available、version、requires_restart，以及 vision/asr 各自的
base_url、model、no_auth、key_configured；不得返回 API Key 或凭据引用。
POST 接收 `{version, models: {vision, asr}}`，也可单独提交 vision 或 asr；未提交项保留最新持久化值，不读取另一表单的草稿。每项必须包含 base_url、model、api_key、
no_auth。地址仅 http(s)，禁止 URL 内凭据、query、fragment、控制字符。空 Key 仅在
同地址且已有凭据时保留；否则须输入 Key 或显式 no_auth。CAS 版本冲突不覆盖其他保存。

Key 复用现有凭据加密存储，快照只持有不透明引用。此设置与普通 LLM 配置独立。
宿主绑定共享视频规约实例时，保存先构造完整 VLM/ASR 客户端，再以 CAS 提交快照并一起发布；
构造或 CAS 失败不替换当前客户端。视频/ASR 尚未配齐时允许独立保存，补齐后再一起热应用。每个开始处理的视频固定一组客户端直到结束，后续视频使用新组；
旧组在最后一个使用者结束后释放，宿主关闭等待在途配置发布，关闭后不允许再次发布。
GET 增加 video_hot_update、video_requires_restart、embedding_requires_restart；
requires_restart 为两个 restart 标记的并集。独立宿主未绑定热更新时保存后仍需重启。
当前热更新只支持一个已缓存的共享视频规约目标；瞬时实例或多个独立目标拒绝保存并提示重启，
不构造与实际处理无关的规约实例。保存成功不代表模型可连接或支持视频/时间戳 ASR。
普通文本 LLM 继续使用原有配置及生效规则。

宿主可选注入 embedding 默认配置；未启用时不开放此项。启用后 GET 的 models 增加
embedding，含 provider、local_path、dimension 以及上述脱敏连接字段。
POST 可独立提交 `{version, models: {embedding}}`，或与 vision/asr 一并保存；
未提交的模型配置必须原样保留，仍共享 CAS version。embedding 必须含 provider、
local_path、dimension、base_url、model、api_key、no_auth。
provider 仅 bge_m3/openai：前者 local_path 限制在容器 /models-local 的子目录内，
拒绝路径穿越，忽略远程连接字段且不保留远程 Key；后者沿用 http(s) 地址及凭据校验。
dimension 必须等于宿主声明的已有向量库维度，本机为 1024，不允许此入口修改向量库结构。
两种方式均在重启后装配；保存不调用模型、不证明路径或服务可用。更换模型需另外重建
已有向量索引，即使维度相同，也不得将新旧模型生成的向量当作相同语义空间。
新视频能力以运行时有效 Embedding 配置为前提，页面保存但尚未重启不解除门禁。
配置判定不调用外部服务探活；不会将配置存在等同于模型推理成功。历史视频的读取和管理不受此门禁影响。

## 范围 / 边界

**管什么**：

- 装配配置解析与合并：`Config` / `AssemblyContext` / `defaults` 与用户 YAML/字典的合并覆盖
- 可插拔配置来源抽象 `ConfigSource`：按稳定 key 提供晚绑定配置值
- 默认配置来源：与 YAML/`defaults.py` 对齐的内置实现
- 装配期将 `ConfigSource` 注入内核，供构建/检索/存储/共享插件在需要时取值

**不管什么**：

- 不负责业务编排（add/search/evolve）
- 不替代 `PolicyManager` 的少量已知运行时策略键（见 S03）
- 不承载调用级业务 options（见 S02 `Context.extensions` / 方法参数）
- 不做 Store 数据迁移、向量索引重建
- 不规定产品配置中心的推送/TTL/缓存失效运维接口（实现方可自管缓存，首版契约不要求 invalidate）
- **不**在未使用 `RoutingStoreManager` 时原地拆换同一 `CompositeStoreManager` 内部端口拓扑；Store 级异质切换落在各 `*_store.active` + `Routing*Store`（方案 A，F01 §2.1.5）
- **允许**装配期预装多套完整 `StoreManager`，经 `RoutingStoreManager` + `store_manager.active` 动态选用（config/F02 与 storage/F07，已落地）；**禁止**把「同实现换连接 / 只换某一 Store」误做成多套 manager + `store_manager.active`

## CLI、HTTP 和 MCP 服务装配配置

本地 CLI、HTTP 和 MCP 共用服务配置结构。顶层支持 `profile`、`policies`、`http`
和 `memory_api`，内核配置（如 `globals`、`kv_store`、`shadow_index`）放在
`memory_api` 对象下。合并后出现其他顶层键，或 `memory_api` 既非对象也非 `null` 时，
在装配前抛出 `ValidationError`。省略 `memory_api` 或设置为 `null` 时使用内核默认配置。
SDK 的 `Config` 直接接收内核配置。

固定个人 HTTP Portal 可用绝对路径 `http.local_agent_home` 指定 Agent 安装记录和凭据的存放根目录。默认在操作系统用户的本机数据目录下保存。回环地址、监听端口、启动配置文件路径列表和固定个人身份共同区分各实例的安装记录。没有启动配置文件时使用空路径列表，同一存放根目录、回环地址、端口和固定个人身份重启后复用记录。MCP 访问当前 HTTP 实例的回环地址，写入目标由该 HTTP Runtime 决定。

固定个人 HTTP 服务可通过 `http.agent_write_target` 配置第三方 Agent 的共同写入范围。配置为对象，包含字符串 `space`、`agent` 和 `session`，组织和用户取已认证的固定个人主体。省略配置时使用该主体的默认范围。HTTP MCP 新写入和 Portal 历史导入使用这份范围。配置了 `space` 时，HTTP MCP 检索也使用同一项目空间。宿主显式绑定了其他写入范围的浏览器会话只显示原有接入操作。

### JiuwenSwarm EE 的 Work 预取配置

仅 JiuwenSwarm EE 内部 HTTP 服务读取 `http.jiuwenswarm.work.prefetch_top_k`。
该值限制 [Work 前台自动预取主检索](S02-memory-api.md#jiuwenswarm-ee-的-work-自动预取)
返回的记忆条数。省略时取 `5`，允许 `1` 至 `50` 的整数，含两端。
为兼容环境变量展开，也接受上述整数的十进制字符串，限 ASCII 数字，无前导零、符号或空白。
显式 `null`、布尔值、浮点数和越界值均导致启动校验失败。
`http.jiuwenswarm` 与其下的 `work` 必须为对象，两个节点内未声明的键会导致启动校验失败。

策略在服务启动时确定，调整 YAML 后需重启 Agent Memory 服务。
该配置独立于检索候选数量、精排预算和模型上下文预算。
部署与版本兼容性见 [Work 自动预取设计](../features/retrieval/F02-retrieval-threshold-topk-design.md#jiuwenswarm-ee-的-work-自动预取)。

## Portal 配置保存与恢复

启动新的 SDK Runtime 时禁用 Portal，只使用启动配置，跳过 Portal 的配置库。旧库损坏时，
也可以按启动配置继续运行。
jiuwenswarm 适配器按原有 JSON／YAML 规则解析 `config_path`，将配置内容和实际加载的
文件路径传给 Runtime。文件路径用于定位配置库，字符串中的环境变量占位符保留原样。

可信宿主提供可管理的具名 LLM、配置存储、地址策略和授权回调。模块在创建模型前先
校验并加载保存的修改，未修改的参数和依赖引用继续来自启动配置。普通 ConfigSource
只负责读取，不因为打开 Portal 就自动成为可持久写入的配置源。

内置实现用独立的 SQLite 配置库保存修改和版本。SDK 和 HTTP 共用定位规则，优先使用
已有本地绝对文档根下的 `memory/.shadow/portal-config.db`。其次按实际加载的配置文件
路径和顺序，在最后一个文件旁确定配置库。两处都不可用时，页面无法编辑配置。只传配置
字典且没有可用文档根时，自动装配会使用启动配置。可信宿主也可通过公开装配接口提供配置存储。

跨进程共享 Portal 的配置库固定使用文档根下的 `portal-config.db`。配置库按稳定的
`instance_id` 保存覆盖、版本及加密凭据引用。省略 ID 时使用 `default`。同一页面可选择
不同实例，保存时检查所选实例的版本，并将设置应用到该实例。其他实例可以同时保存相同
字段。新版首次打开旧配置库时，在同一事务中迁移整张表，已有版本、改动和凭据归入
`default`。迁移前先停掉仍在访问该库的旧版 SDK 或 HTTP 服务，或停用它们的配置管理。
使用不同实例 ID 的设置仍在同一张表中，均使用迁移后的表结构。
接续 SDK 的多个 Provider 借用同一个文档 Runtime 时，应使用同一个 `instance_id`。
接续 SDK 的独立页面按同样的规则定位配置库。配置覆盖在启用 Portal 的 Runtime 创建时加载。
若 Runtime 创建时禁用了 Portal，后来启用 Portal 的 Provider 可复用该 Runtime 并管理记忆。
要允许编辑配置，需要启用 Portal 并重新创建 Runtime。
Provider 复用接续 Runtime 时，若启动配置定位的数据库与 Runtime 实际使用的配置库不同，
该 Provider 的 Portal 配置请求返回 409，记忆操作仍可通过这个 Runtime 完成。
接续旧设置的共享实例可以省略 ID。同一文档目录下仅一个共享实例能使用 `default`，
其余共享实例使用各自的 ID。独立 SDK 和 HTTP 也使用 `default`。若这些服务仍在管理
同一个配置库，共享 SDK 应使用其他 ID，以便分别管理配置。
macOS 和 Windows 上凭据绑定到数据库在磁盘上的实际路径。旧版如果用了不同的路径拼写，
例如 Windows 的扩展路径前缀，需要先沿用原路径启动一次。读取时会按实际路径重新加密，
保留原有引用和配置版本。

HTTP 只在安全配置声明固定个人身份，或宿主显式启用配置管理时访问配置库。
其他 HTTP 启动方式跳过旧库，继续用启动配置运行。若所有候选位置都无法创建配置库，
记忆服务继续运行，页面无法编辑设置。如果已有的配置库无法读取，启动会报错，
避免悄悄回退到启动值。启用统一静态加密时，内置配置管理不可用。

### 宿主默认模型热更新

可信宿主可调用 `runtime.configuration.update_defaults(changes, security=...)`，更新
受管模型的完整连接（target、名称、地址、API Key）。此能力仅在进程内开放，沿用配置
写权限校验，不新增 HTTP 接口。默认凭据由宿主配置提供，不作为用户覆盖另行落库。
默认值变化时递增配置版本并替换后续调用使用的客户端，正在执行的调用继续使用原客户端。
更新先合并用户覆盖，再按实际模型提供方校验参数。校验、读取或版本提交失败不改变
原基础配置和继承状态；提交成功但应用失败时保留新状态，允许重试应用。

用户覆盖的优先级高于宿主默认值。处于继承模式时，用户显式修改模型连接字段会保存
完整连接，防止后续宿主切换默认服务时混用地址与凭据；更换服务地址仍要求用户同次
提交完整名称、地址和 Key。恢复整组连接后使用最新宿主默认值。重启时，宿主重新提供
当前默认值，配置库恢复用户覆盖。未注册宿主默认值的实例保持原有配置行为。

### 允许编辑的字段

Portal 普通模型设置仅展示和提交 target、llm_model、llm_base_url、llm_api_key。
不提供高级参数入口；温度、输出上限、超时、重试次数和思考模式仍由底层受管配置
支持，已有保存覆盖不因页面读取而删除。页面不提交高级参数改动；切换提供方仍沿用
底层原有参数校验和清理规则，例如不再使用 DashScope 时清除 enable_thinking 覆盖。

支持的模型实现为 echo、openai、dashscope。底层受管配置只对宿主确认且实际创建的具名
模型开放以下字段，未知实现、锁定字段通过读取接口返回只读原因：

- target、llm_model、llm_base_url、llm_api_key；
- llm_temperature、llm_max_tokens、llm_timeout、llm_max_retries；
- OpenAI 和 DashScope 的静态参数 `llm_context_window` 为可选正整数，表示输入与输出合计的上下文窗口。长期摘要优先使用模型窗口，缺失时取摘要组件 `params.context_window`（默认 32768）。长期摘要输出预留取模型上限（缺失时 4096）、16384 和窗口一半的最小值。降低上限时同步限制该次请求的 max_tokens，不修改共享模型配置。
- DashScope 的 enable_thinking。

字段键使用 llm.<name>.target 或 llm.<name>.params.<parameter>。保留实例的配置命名
空间规则；多个实例共用名称、地址、Key 的命名空间时，不允许按单实例修改共享字段。
模型地址须遵守已有 TLS 约束，并通过宿主提供的地址策略。拒绝未知键和非法值。
模型服务的协议、主机或端口变化时，服务端要求在同一次保存中提交完整网址、非空
API Key 和模型名。切换提供方也要按实际服务地址执行该规则。恢复整组启动设置时，
使用启动地址及其配套的凭据。Portal 保存 Key 时会加密记录对应的服务地址。加载时，
旧 Key 缺少地址绑定或与实际服务不匹配，或宿主锁定字段使已保存的一组设置无法使用，
则该模型的服务设置回到启动值。保存记录保留，读取接口返回 `ignored_endpoint_fields`。
提交温度或更换提供方时，按最终使用的提供方校验保存的温度。OpenAI 兼容模式为
`[0, 2]`，DashScope 为 `[0, 2)`。切换时可以同时提交新的温度。

Portal 不编辑 Prompt、Embedding 模型与维度、存储、全局检索策略或组件依赖。原
ConfigSource／PromptRegistry 的读取规则和文档 agent_llm 内置模板使用原入口。

### 保存和应用

1. 页面预览与读取版本、草稿绑定；保存时比较版本并提交整份修改。冲突、校验或写入
   失败不改变已保存配置或运行配置。恢复启动值表示删除指定覆盖后再保存、应用。
   修改或恢复模型提供方后，以最终提供方判断参数适用性；不再使用 DashScope 时，
   同步移除 enable_thinking 覆盖，不因隐藏参数残留导致恢复失败。
   保存模型字段时保留配置库中其他未知字段。托管装配继续忽略这些字段。
2. 优先级为宿主明确锁定值、允许的保存覆盖、启动输入、默认值。SDK／HTTP 在创建
   模型前恢复保存值，不改环境变量解析或未修改字段的行为。
3. 支持字段的 apply_mode 为 next_call，requires_reassembly 为 false。模块内部替换
   模型客户端，不要求重启宿主；不支持编辑的实现保持只读。
4. 一次调用使用同一版本的名称、地址、Key 和默认参数。在途调用用旧客户端完成后才
   释放；延迟创建及 new_instance=true 的具名模型也按当前完整应用配置创建。新句柄
   创建、登记与应用切换共用互斥边界，不能将旧构造参数与新端点混用。
5. 保存成功但应用失败返回 applied=false，保留原运行配置；retry_publication 只读取
   最新保存版本重试。旧请求不能使运行版本倒退。应用成功只表示本地切换完成，不表示
   已访问远端服务。默认值不覆盖单次调用明确传入的 options。
6. 刷新配置或发生冲突后，旧预览失效；草稿保留，重新比较最新值后才能提交。前端禁用
   控件不能代替后端版本、字段和权限校验。

### 模型连接测试

保存仍不自动探活；用户显式调用 `test_model`（HTTP `POST /v1/test_config`）测试当前
草稿。请求为 `model`、可选的 `changes` 和 `restore`，每次调用要求与保存相同的
`write` 授权；字段只能属于被测模型且可写，`changes` 与 `restore` 互斥，其余校验规则
与保存一致（字段值、提供方温度、完整端点、出站地址策略与 TLS/CA）。

候选覆盖在内存中合并当前保存覆盖、草稿修改与恢复项，不提交版本、不调用应用发布、
不改变运行客户端。草稿 API Key 只在内存候选上下文中使用，不写入凭据库或配置库；
未提交新 Key 时沿用与地址匹配的已保存或启动凭据；更换服务地址仍须同次提供完整
网址、非空 API Key 和模型名。服务端在释放配置锁后构造临时隔离客户端并调用现有
`health()`（OpenAI 兼容/DashScope 为一次最小 chat 请求，echo 直接成功），随后关闭
临时客户端。试连不沿用保存或草稿中的 `llm_timeout` / `llm_max_retries`：临时客户端
固定单次 15 秒超时、0 次重试，且单个配置服务同时最多执行 4 个探测；满额时新探测返回
限流错误（HTTP 429），不排队占用请求线程。该时限须短于共享 Portal 的 300 秒转发期限，
避免页面先收到超时而后端探测仍在运行。成功返回 `{"ok": true}`，探活失败返回
`{"ok": false}`，不向上游或调用方回传异常正文、Key 或原始响应；字段、权限和请求结构
错误沿用现有错误语义。
连接测试不改变保存按钮及 `save_config` 的成功标准，探活成功或失败后仍可保存。

### 配置描述与结果

`ManagedConfiguration.read` 返回以下信息。HTTP 的 `/v1/read_config` 另加
`available`，能力不可用时只返回 `{"available": false}`。

| 字段 | 含义 |
|---|---|
| version | 已保存的版本，也是下一次提交的冲突检查依据 |
| applied_version | 当前运行配置的版本 |
| apply_state | applied 或 apply_failed，按保存版本与运行版本是否一致判断 |
| fields | 字段描述，含 key、base、saved、has_override、effective、effective_known、writable、reason、secret、configured、apply_mode、requires_reassembly、options、visible_for_targets |
| instance | 存储模式、Embedding 模型／维度和文档根等只读启动信息 |
| ignored_overrides | 未识别字段和未采用的模型服务设置数量 |
| ignored_endpoint_fields | 模型地址与 Key 无法配套时，跳过的字段名 |

字段读取区分启动值、保存值和运行默认值；无法确认时 effective_known=false。
API Key 不返回 base、saved 或 effective 原文，只返回 configured 等状态。模型服务地址
只显示协议、主机和端口。
save 和 retry_publication 返回 version、applied；应用失败时不返回可能包含凭据的
任意 builder 异常正文，页面提示未应用并允许重试。

### 模型凭据

API Key 在受保护凭据存储中保存，普通覆盖只保留引用；空输入保持原值。新凭据准备
完成后，与非密配置按同一版本提交。失败不改变旧引用，清理不影响在途调用。没有可靠
凭据保存能力时将 API Key 设为只读，并提供原因。继承实例显式修改连接需要保存完整
连接，因此也会拒绝并明确说明凭据不可用；温度等非连接参数仍可编辑。

读取、预览、错误与日志不出现 Key 原文。不借用入站单向认证库，不落明文旁路；内置
加密、密钥文件和部署保护边界见 S10 与既有 common/F04。

## 不变量

Local 与 HTTP 个人文档模板在 `classifier.agent_direct` 显式选择 `llm: default`
及 `classify_memory_class: true`，复用该服务具名模型的连接与配置更新。
仅该具名实例的局部参数能启用文档分类，不能由全局默认值或外部 pipeline 参数启用。
缺少专用配置或该实例的局部开关未设为布尔真值时不为原文增加模型调用。

1. **默认可运行**：未注入自定义 `ConfigSource` 时，行为等价于当前 `defaults.py` + 可选用户 YAML 合并后的装配结果。
2. **A/B 两层分离**：更换 `ConfigSource` 实现类或增减预装配组件属于装配/重建（A）；在已注入来源上 `fetch` 取值属于运行时（B）。
3. **注册 ≠ 预装配**：Producer 已注册的 target 不等于进程内已有实例；运行时 `*.active` 只能指向装配期已创建的具名实例。
4. **全局唯一 StoreManager 具名共享（F07）**：`store_manager.default` 选择统一 manager 实现
   （配置段名 F07 起从 `storage` 更名）；全局实例由 `globals.store_manager` 指名，消费者不逐个
   声明 storage 引用，统一经 `StoreManagerProducer.resolve` 解析。其下层 Store 参数使用对应
   命名空间的具名引用；六类 `*_store` 命名空间下所有非 `default` 具名实例自动成为 manager
   命名端口（声明即端口）。
   `security.default` 同样必须从根组件显式引用，使用户的安全参数覆盖实际作用于
   `EncryptedKVStore`，不得静默退回默认密钥文件。
5. **同实现多套凭证优先晚绑定**：同一 LLM/Embedder/Reranker/Store 实现上切换 model/api_key/base_url/url/hosts/uri，须在调用/取连接路径 `fetch` 对应 key；**不得**把同构多 Key/URL 的首选做成多具名实例 + `*.active`。`*.active` 仅用于异质实现互切或产品明确要求的实例隔离。
   对已迁移实例作用域命名空间的组件（当前仅 LLM），晚绑定 key 必须携带实例身份：
   `default` 使用 `<namespace>.<field>`，其他具名实例使用 `<namespace>.<instance>.<field>`。
   装配投影与消费方必须共用同一命名规则。其他命名空间的消费 builder 尚未接入该推导，
   投影不得提前生成看似可用但无人消费的 `<namespace>.<instance>.<short-field>` 键。
   显式 `config_namespace` 只从实例 `params` 读取，不从 `globals` 回退；值必须是非空字符串，
   规范化后作为覆盖命名空间，空白或非字符串在装配期抛 `ValidationError`。它是显式覆盖，
   不是避免实例间串读的必需项。
6. **配置不进业务入参**：prompt 全文、模型名、API Key、base_url、Store 连接串、全局能力开关的写入路径不得解释自 `add`/`search`/`evolve`/`list` 的调用参数；调用侧最多传 prompt **key**（含本轮 extract/consolidate/reflect 策略选用，见 F01 决策 2.2）、`memory_type`/pipeline 等业务选择子。
7. **key 稳定、值为传输安全字符串**：`fetch` 返回的值以 `str` 为主契约；布尔/数字由消费方解析。缺失 key 的语义由方法约定（返回 `None` 或抛错），实现须文档化且默认源与自定义源一致。
8. **双侧同配置**：Embedder/Tokenizer 等构建侧与检索侧必须观察到同一 `ConfigSource` 快照语义，避免两侧模型或开关不一致。
9. **与 PolicyManager 边界**：lifecycle / `scope.require_space` 等已有策略键仍走 `PolicyManager`；六类动态配置（能力开关、prompt、模型凭证、store 端点/`active`）走 `ConfigSource`。
10. **Schema 默认关闭**：`globals.schema_enabled` 默认为 `false`，只在
    `build_kernel` 装配期决定是否注册 Schema target。它不是运行时热切换键，
    改值后必须重新装配。开关开启不得自动改写 Extractor/Evolver target。
    开关关闭却出现 Schema target 配置时必须 fail-closed，即使它们曾在同一进程注册过。
11. **Schema TemporalEntity 是独立装配门**：`globals.schema_temporal_enabled`
    默认为 `false`，仅决定 Retriever 是否装配时序选择器。它不自动开启
    Schema 抽取，也不改写已选 Extractor/Evolver target。硬门开启后，
    单次查询仍需 `RetrievalQuery.schema_temporal`（或兼容扩展键）显式请求，
    或同时开启 `schema_temporal_auto_enabled`，且 Parser 已有时间窗或内置
    规则能从原始 query 解析出时间窗。
12. **同一进程共用一套 SDK 日志配置**：`globals.log_level`、`log_format`、`log_datefmt`、
    `log_file`、`log_output` 和 `log_filters` 在首次日志初始化成功后固定。后续实例省略的配置沿用已有值；
    相同配置可以重复使用，不会重复添加输出；换配置或换业务处理器对象会报错。不能通过
    `ConfigSource` 在运行中修改这些设置。日志设置完成后，即使后续组件初始化失败，
    这套设置仍然保留。

## 接口契约

### Config / AssemblyContext（既有，保留）

- `Config.from_yaml` / `Config.from_yaml_str` / `from_dict` → `AssemblyContext`
  （`from_yaml_str` 接受 YAML 文本 + 按变量名的覆盖参数；`from_yaml` 读文件后复用同一实现）
- 文本入口展开 `${VAR}` / `${VAR:-默认值}`，取值优先级：显式传参 > 环境变量 > `:-` 默认值 >
  空串；显式传参值为 `None` 时视同未传（继续回落），其余标量按 `str()` 落到字符串叶子；
  `from_dict` 是纯数据入口，不展开
- 只支持单层占位符：不支持嵌套（如 `${A:-${B}}`）、默认值不得含 `}`、没有产出字面
  `${...}` 的转义写法。含占位符的叶子展开后若仍残留 `${...}` 或花括号计数不配对，
  在解析阶段抛 `ValidationError`（不静默返回错值）。接入层 `load_layer` 遵循同一规则，
  两处实现由 `tests/unit/jiuwen_memory_entry/test_config_loader.py` 的 parity 用例锁定
- `AssemblyContext.merged` 按 key 覆盖 globals，同名实例整体替换。
  内核装配有一条例外。选用 `engine.default.target: agent` 时，省略 `params` 或写入非空
  `params` 会继承未覆盖的默认依赖。该规则也适用于 `engine: {default: agent}` 简写。
  此时未显式覆盖的 `constructor.default`
  在文档模式使用 `document`，非文档模式下开启向量用 `hybrid`，关闭向量用保留真源读写能力的
  `unified`。关闭向量时，未显式覆盖的 `dedup.default` 使用 `keyword`。
  显式写 `params: {}` 或 `params: null` 仍整体替换。若默认 AgentEngine 因依赖字段缺失
  或为 null 而绕过已声明的具名默认实例，装配告警列出配置路径和实际匿名实现。
  JobFactory 仍通过具名实例查找。
- `ComponentConfig.get`：实例 params > globals > 代码默认

装配拓扑（选哪个 `target`、有哪些具名实例、依赖引用）仍由上述机制在 **`build_kernel` 时**确定。
每个 AssemblyContext 持有独立具名缓存；同上下文显式引用才共享，新上下文即使
名称相同也不得复用旧配置的有状态实例。不得在装配入口全局 reset 破坏已有实例。
缓存属于该上下文的装配纪元，根关闭后不得复用其中已关闭的依赖。失败装配的回滚只能
清理本次新建对象，不能关闭先前借用的存活依赖；旧根关闭不能失效较新装配的缓存。
同纪元视图由装配根显式绑定生命周期共享协议；纪元与创建观察规则见 S07。此机制仅
服务装配/关闭，不将 health 故障解释为拓扑切换，也不增加 ConfigSource 热切换键。
`globals.schema_enabled` 是装配期扩展注册开关：为 `true` 时先注册 Schema target，
再按命名空间中显式配置的 target 解析依赖；为 `false` 时不导入该扩展。

### SDK 运行日志配置

下列字段放在 `assemble(config=...)` / `assemble_runtime(config=...)` 所接收配置的
`globals` 下。可以直接传 Python 字典，也可以先用 `Config.from_yaml("文件路径")` 读取
业务自己的 YAML 文件再传入。SDK 没有固定的日志配置文件，也不会自动查找文件。
首次日志初始化成功后，这些设置不再随运行中的配置更新而改变。

| 全局字段 | 默认值 | 语义 |
|---|---|---|
| `log_level` | `INFO` | SDK 管理的两路输出使用的统一最低级别，子日志器不能降低此门槛；业务处理器自身的级别限制和过滤条件也继续生效 |
| `log_format` | `[%(asctime)s] %(name)s %(levelname)s %(message)s` | SDK 自己的输出格式；业务处理器没有格式化器（`Formatter`）时也使用它 |
| `log_datefmt` | `%Y-%m-%d %H:%M:%S` | SDK 设置的日志时间格式；不覆盖业务已有的格式化器 |
| `log_file` | 空字符串 | SDK 自己的日志文件路径，使用 UTF-8 编码并追加写入；只在 `builtin` / `both` 模式创建 |
| `log_output` | `builtin` | 选择 `builtin`、`business` 或 `both`，含义见下文 |
| `log_filters.business.include` / `exclude` | 无限制 | 业务输出的正文包含、排除正则 |
| `log_filters.builtin.include` / `exclude` | 无限制 | SDK 终端和内置文件共用的正文包含、排除正则 |

`log_output` 的三个选项分别是：

- `builtin`：SDK 输出到终端的标准错误输出（`stderr`），配置了 `log_file` 时也写入文件。
- `business`：只交给 `log_handler` 指定的业务处理器，不创建 SDK 自己的终端或文件输出。
- `both`：同时使用业务处理器和 SDK 自己的输出。

首次调用没有指定 `log_output` 时，一律使用 `builtin`；传入业务处理器不会自动启用业务
输出。明确选择 `business` 或 `both` 却没有提供处理器，会初始化失败。后续创建 SDK 实例时，
可以省略 `log_handler`，继续使用首次注册的处理器。

业务处理器已有的格式、日志级别限制和过滤条件继续生效。SDK 也会保留应用之前手工给 SDK
日志器添加的处理器；选择 `business` 不会关闭这些已有输出。

重复初始化和配置冲突的处理规则见 [S02](S02-memory-api.md#sdk-运行日志接管)。完整的配置与
装配示例见 [F09](../features/api/F09-sdk-runtime-logging.md#配置文件和-sdk-装配示例)，由业务按示例准备自己的 YAML 和处理器。

#### 两路独立的正文正则过滤

```yaml
globals:
  log_output: both
  log_level: INFO
  log_filters:
    business:
      include: '超时|连接失败'
      exclude: '健康检查'
    builtin:
      exclude: '健康检查'
```

本例的业务处理器只接收正文包含“超时”或“连接失败”、且不包含“健康检查”的日志。
SDK 终端和内置文件只排除健康检查，其他达到级别门槛的日志照常输出。删除整个
`builtin` 配置块后，内置输出不再按正文筛选。设置规则不会自动启用对应输出，仍由
`log_output` 决定是否启用；业务处理器仍需通过 `log_handler` 提供。

- 配置结构必须是映射：`log_filters` 只接受 `business`、`builtin`，各输出块只接受
  `include`、`exclude`，未知字段和错误层级报 `ValidationError`。
- 首次初始化时，省略规则或规则值为 `null` 表示无此限制；空字符串、非字符串及非法正则
  均报 `ValidationError`。`null` 只能作为叶子规则值，不能代替整个配置块。
- `include` 不匹配则不输出，`exclude` 匹配则不输出，同时匹配时排除优先。
  使用 Python 标准 `re.search()`，允许在正文任意位置匹配，默认区分大小写。
  需要忽略大小写可写 `(?i)`；正则建议用 YAML 单引号包裹。
- 匹配脱敏后、日志参数填入后的正文，不含 Formatter 添加的时间、级别、路径，
  不含另附的异常堆栈。正文内原有换行保留，遵循 Python 正则默认换行语义。
  本次不提供按日志器名称匹配、正则替换或单独的 flags 配置项。
- 两路匹配依据在业务处理前准备，不受业务 Handler 修改记录影响。Handler 仍接收标准
  LogRecord 副本，SDK 不把原来的 `msg` / `args` 强制改成已拼接字符串。
- 规则、SDK 级别、目标 Handler 级别和其自有 Filter 必须全部允许。SDK 不修改业务的
  Filter 列表，也不对应用自行挂接的处理器施加这些正则。
- 初始化时编译所有显式规则，包括尚未启用输出的规则；错误提示指出配置路径和错误位置，
  不回显正则全文或日志正文。校验失败不会安装半套日志设置，已有设置也不会被覆盖。
- 进程共享设置按叶子规则继承：后续省略规则沿用已有值，相同原文可重复使用，
  不同原文或用 `null` 清除已配置规则报冲突。不根据正则语义判断等价，不支持热更新。
- 未配置规则的输出不提前生成匹配正文。准备正文或匹配中的普通异常按输出隔离，
  继续尝试其他输出；直接写到 `stderr` 的处理故障提示不参与正则过滤。

匹配同步执行，不新增匹配超时机制。业务应使用简洁规则；复杂正则可能增加 SDK 调用耗时。

Schema 构建参数中，`schema_entity_resolution_enabled` 与
`schema_entity_merge_decision_enabled` 默认均为 `true`，用于 canonical identity 的
精确名称、别名与 LLM CREATE/UPDATE 判断；`use_property_merge` 默认 `false`，只有显式
开启后才合并普通 set 属性。显式 delete 始终由 Schema Planner 消费并归档命中旧事实。
`schema_extract_max_tokens` 是单次属性抽取 LLM 调用的输出上限，默认 `8192`（与 LLM
客户端默认一致；评测配置显式设为 `16384`）；`conflict_consolidate_min_cluster_size`
是冲突巩固的最小簇大小，默认 `2`。

`vector_store.schema_entities` 与 `fulltext_store.schema_entities` 是 canonical Schema
Entity 的独立命名端口，避免 Entity 与普通 MemoryUnit 混索引。`schema_enabled=true`
时，IndexBuilder 维护 Entity → Property MemoryUnit ID 的 KV 派生反向索引；该索引可由
Property MemoryUnit 重建，不是事实真源。

`globals.schema_temporal_enabled` 是 Retriever 的装配期硬门。开启后，
Retriever 参数接受以下 Schema TemporalEntity 调优键：

| 参数 | 默认值 | 语义 |
|---|---:|---|
| `schema_temporal_auto_enabled` | `false` | Parser 已有时间窗或原始 query 可解析出时间窗时自动启用 |
| `schema_temporal_entity_top_k` | `20` | 独立 Entity 全文/向量路径的单路召回上限 |
| `schema_temporal_property_top_k` | `50` | Property 直达路径的召回上限 |
| `schema_temporal_property_top_n` | `25` | 直达 Property 进入晚融合的数量上限 |
| `schema_temporal_rrf_k` | `60` | Entity/Property 信号合并的 RRF 常数 |
| `schema_temporal_max_properties_per_entity` | `20` | 实体内二次裁剪的基准 Property 条目预算 |
| `schema_temporal_property_allocation_min_factor` | `0.5` | 小实体相对基准预算的下界因子 |
| `schema_temporal_property_allocation_max_factor` | `1.5` | 大实体相对基准预算的上界因子 |
| `schema_temporal_shrink_enabled` | `true` | 是否执行实体内 Property 预算裁剪 |
| `schema_temporal_property_rerank_enabled` | `true` | 是否复用 Retriever Reranker 做实体内 Property 精排 |
| `schema_temporal_direct_property_rerank_enabled` | `false` | 是否在 Property 直达路径 Top-N 前精排 |
| `schema_temporal_entity_rerank_enabled` | `false` | 是否对组装完成的实体结果做最终精排 |
| `schema_temporal_entity_rerank_max_chars` | `4000` | 单个实体送最终精排的最大字符数 |
| `schema_temporal_property_extension_step` | `3` | 命中属性前后各扩展的同属性条目数 |
| `schema_temporal_formatting_enabled` | `true` | 是否把每个 TemporalEntity 投影为一个正式结果项 |
| `schema_temporal_formatting_max_chars` | `16000` | 每个实体格式化后的独立字符上限 |
| `schema_temporal_source_fallback_enabled` | `true` | 是否保留受控 Source-first 兜底 |
| `schema_temporal_source_policy` | `missing_or_incomplete` | Source 策略：none/missing/missing_or_incomplete/always |
| `schema_temporal_source_top_k` | `20` | Source 兜底通道的最大保留数 |
| `schema_temporal_source_ratio` | `0.3` | 最终结果为 Source fallback 预留的预算比例 |
| `schema_temporal_source_max_chars` | `1200` | 单条 Source fallback 的字符上限 |

上述键是装配参数，不是业务数据；请求级的 mode、事件区间、
`knowledge_as_of`、属性白名单和归档可见性继续通过
`RetrievalQuery.schema_temporal` 表达；传输层可继续使用
`RetrievalQuery.extensions["schema_temporal"]`。

### ConfigSource（新增）

逻辑契约（模块路径以实现为准，落在 `jiuwen_memory/config/`）：

```text
ConfigSource
  fetch(key: str) -> str | None
  health() -> None   # 可选；健康返回 None，否则抛错
```

语义：

- `key`：稳定路径，建议使用点分名（见下表）。
- `fetch`：返回当前应生效的配置值；允许实现内部缓存，但**缓存策略不属于本规约强制部分**。
- 装配：经 Producer/依赖注入进入内核；默认 target 为 ``yaml_defaults``
  （``YamlDefaultsConfigSource``，YAML/defaults 投影）。

可选扩展（非首版必选）：批量 fetch、结构化 JSON；若增加，不得破坏字符串 key 主路径。

### 推荐 key 路径（首版规范表）

**权威完整清单（改值 / 改选用分列、落地状态）见** `docs/features/config/F01-config-source.md` **决策 2.1**。下表为契约摘要：

| 类别 | 改值 key（优先） | 改选用 key（次选） |
|---|---|---|
| 能力开关 | `globals.vector_enabled`、`globals.graph_enabled`、`globals.rerank_enabled`、`globals.layers_index_enabled`、`globals.schema_enabled`、`globals.schema_temporal_enabled` | — |
| 动态策略提示词 | `prompts.extract.<name>`、`prompts.consolidate.<name>`、`prompts.reflect.<name>` | — |
| 固定用途提示词 | `prompts.abstract.default`、`prompts.appraise.{feedback,outcome,attribute}`、`prompts.forget.{actions,advice,targets,retry}`（S05） | — |
| Embedder | `embedder.model`、`embedder.api_key`、`embedder.base_url` | `embedder.active` |
| LLM | `llm.model`、`llm.api_key`、`llm.base_url` | `llm.active` |
| Reranker | `reranker.model`、`reranker.api_key`、`reranker.base_url` | `reranker.active` |
| KV | `kv_store.url`（及 `dsn`/`db_path`/`host`/`port`/`db`/`password`，按后端） | `kv_store.active` |
| Vector | `vector_store.uri`、`vector_store.dsn` | `vector_store.active` |
| Fulltext | `fulltext_store.hosts`、`fulltext_store.dsn` | `fulltext_store.active` |
| Graph | `graph_store.working_dir` | `graph_store.active` |
| Fusion | `fusion_store.uri`、`fusion_store.working_dir` | `fusion_store.active` |
| FS | `fs_store.root` | `fs_store.active` |
| StoreManager 实例选用（config/F02 与 storage/F07） | — | `store_manager.active`（仅当 `store_manager.default` 为 `RoutingStoreManager`） |

说明：

- 具名 LLM 的端点键由实例身份决定：`llm.default` → `llm.model` / `llm.api_key` /
  `llm.base_url`；`llm.<name>` → `llm.<name>.model` / `llm.<name>.api_key` /
  `llm.<name>.base_url`。OpenAI 与 DashScope builder 在未显式配置 `config_namespace` 时
  按实例名推导该命名空间；匿名内联实例仍使用 `llm.*`。显式 `config_namespace` 只可写在
  实例 `params` 中，必须是非空字符串，不从 `globals` 回退；投影与该实例的读取都使用这个
  有效命名空间，空白或非字符串在装配期失败。不得把它当作非 default 实例正常工作的前置条件。
  `default` 是主实例的保留名：`llm.default` 使用共享 `llm.*` 键族；其他名称（包括被当作
  主实例使用的自定义名称）使用自己的实例键族，不生成别名。
- 具体后端连接字段名与装配 `params` 对齐，完整表与「已接线 / 待接线」见 F01 决策 2.1。
- `globals.memory_consolidation.memory_consolidation` 与
  `globals.memory_consolidation.long_term_summary` 分别选型普通巩固和目录长期摘要算子。两项均支持
  引用对应顶层命名空间的具名组件，或内联 `{target, params}`。支持相应存储能力时默认用
  `clustered` 和 `llm`。内置实现的 `params.llm` 引用具名 LLM，缺省为 `default`。
- 文档画像通过 `globals.memory_consolidation.llm` 选择具名 LLM 或内联组件，缺省引用 `llm.default`。
- 向量化实现 `http_json` 要求实例或全局配置显式声明完整 HTTPS 地址 `embedder_base_url`。装配时和每批调用前均拒绝 ConfigSource 覆盖为其他地址。允许按批解析凭据 `embedder_api_key` 和按需使用的 `embedder_model`。更换网关须更新声明地址及凭据并重新装配。用 `embedder_dim` 校验维度。自定义 CA 配置 `embedder_ssl_verify: true` 和 `embedder_ssl_ca_cert`，默认使用系统信任库。实例的 `params` 支持以下配置，示例见[可配置的 HTTPS JSON 向量化](../features/common/F13-http-json-embedding.md)。
  - `skip_tls_verify` 仅接受实例布尔值，默认 false。true 仅供受控测试，跳过证书链和主机名校验并发出警告，禁止同时设置非空 `embedder_ssl_ca_cert`。
  - `api_key_header` 默认 X-API-Key，直接发送密钥原值。`headers` 只配置非敏感的固定请求头，禁止与鉴权头及传输层保留头冲突。
  - `request_template` 声明 JSON 请求体，默认 `{text: {$var: text}}`。对象使用字符串键，数组按顺序保留元素，常量支持字符串、有限数值、布尔值和 null。根节点深度为 0，最多向下 8 层，变量节点视为叶子。
  - `$var` 必须单独构成一个对象。模板至少引用一次 `text`。`model` 引用本批绑定的非空模型名。`request_id` 仅在引用时逐条生成 UUID，同一请求内多处引用取相同值。装配时拒绝未知变量、无效结构及旧参数 `body`、`fields`。
  - `success` 可选，按 path 定位业务状态，与 equals 作类型和值的严格比较。`response.path` 默认空列表，表示整个响应。路径列表由对象键名和非负数组下标组成。布尔选项 decode_json_string、unwrap_single_row 默认为 false，开启时依次解析字符串中的 JSON 并解开单行向量数组。
- 对某实现无意义的 key（如 hashing 的 `api_key`）消费方必须忽略，不得当作错误。
- **Anthropic 认证方式**　`llm.<实例>.params.llm_auth_mode` 可选 `sdk`（默认，沿用 SDK 认证头）或 `x_api_key`（仅发送 `X-Api-Key`）。仅从实例参数读取，与附加头独立，非法值在装配时报错。两种模式均保留 SDK 的协议版本。
- **Anthropic 进程级请求头**　非空的 `ANTHROPIC_CUSTOM_HEADERS` 需要显式指定 HTTPS `llm_base_url`。装配后新增的头同样只能发送到装配时指定的网关。更换地址须重新装配。
- **Anthropic 模型的证书校验**　`llm.<实例>.params.skip_tls_verify` 仅接受布尔值，默认 `false`，不继承全局同名配置。仅限受控测试设置为 `true`，须显式提供 HTTPS 地址并留空 `llm_ssl_ca_cert`。开启后跳过证书链和主机名校验，变更网关必须重新装配。仅设置 `llm_ssl_verify: false` 仍校验系统信任链。
- **Anthropic 模型**　`llm.<实例>.target` 选择 `anthropic`，兼容预览入口 `agent_core`（仅支持 `Anthropic`）。加载 SDK 前即拒绝带空白或缺少主机名的地址，只允许 HTTPS。复用 `llm_model`、`llm_api_key`、`llm_base_url`、`llm_timeout`、`llm_max_retries`、`llm_ssl_verify` 和 `llm_ssl_ca_cert`。模型、密钥、地址按原有具名命名空间逐次绑定。`llm_max_tokens` 默认为 4096，调用可用正整数 `max_tokens` 覆盖。详见 [F14](../features/common/F14-anthropic-messages.md)。
- **Anthropic 模型网关请求头**　实例参数 `params.llm_headers_env` 指向保存 JSON 字符串映射的环境变量。禁止覆盖认证或协议字段。非空附加头要求显式指定 HTTPS 地址，只允许发往绑定的网关。详见 [F15](../features/common/F15-llm-gateway-headers.md)。

- **消费约定**：OpenAI 兼容 Embedder/LLM、API Reranker 须在每次业务调用路径解析 `model`/`api_key`/`base_url`；连接型 Store 须在取客户端路径解析连接类 key；凭证或连接串变化时重建客户端。
- PolicyManager 键（`scope.require_space`、lifecycle 目标等）**不是** ConfigSource key。

### 同实例晚绑定（优先）与多实例切换（次选）

`RoutingKVStore.auxiliary_key_max_chars` 取自当前绑定或活动的 KV。Schema 属性索引在
一次 Scope 变更内通过 `bind_coordination` 绑定存储，在同一实例上选择成员键格式和执行写删。
下次变更重新解析活动存储。该属性由后端提供，无需新增 YAML 配置。

```text
优先——同实例晚绑定：
  装配期仅预装一套 embedder.default → target: openai
  运行期 put/fetch("embedder.api_key"|"embedder.base_url"|"embedder.model")
  → 下次 embed() 使用新凭证/端点/模型，无需第二套具名实例

次选——异质多实例 + active：
  装配期：
    embedder:
      hashing: { target: hashing, ... }
      openai:  { target: openai, ... }
    # ConfigSource 初始值 embedder.active = "hashing"
  运行期：
    fetch("embedder.active") -> "openai"
    → 仅允许解析为已存在的具名实例名
    → 未知 active → ValidationError，禁止静默落到错误实例
```

### 与统一 StoreManager（CompositeStoreManager）的关系

- `store_manager.default` 是全局共享的统一入口（`globals.store_manager` 指名）：可以是单套
  `composite`，也可以是产品注入的 `RoutingStoreManager`（F02）；下层端口仍引用各预装实例内
  的 `kv_store` / `vector_store` / …。
- **Store 级**：ConfigSource 的连接改值 / `*_store.active` 作用于**端口背后的 Store**（含
  `Routing*Store`，F01）。`RoutingFulltextStore.recall` 每次按 `fulltext_store.active`
  选实例，原样转发 Scope、TextQuery（含 filters/extensions）及 output_fields，并原样传播
  `NotImplementedError` 与后端错误，由 KeywordRecaller 决定兼容回退，不在路由层自行 search/get。
- **StoreManager 级**：`store_manager.active` 仅当全局 manager 为 `RoutingStoreManager` 时，
  在已预装的完整 manager 实例间选用（config/F02 与 storage/F07）；二者诉求不同，勿混用。
- **EncryptedKV 为 common/F04 opt-in**（`258f398` 起）：`build_kernel` **不再**默认外包加密层；
  产品以 `kv_store.*.target=encrypted`（或等价）显式启用。启用时 `RoutingKVStore` 必须作为
  **raw** 包在 `EncryptedKVStore` 之内，禁止 Routing 包在加密层外。
- Store 级接线真值表见 F01 §2.1.5；StoreManager 实例动态配置见 config/F02 与 storage/F07。

### 与业务 API 的关系

| 通道 | 允许 |
|---|---|
| `ConfigSource.fetch` | 六类配置值的唯一读取路径（相对业务 API） |
| `admin_get/set/all` | 仅既有 PolicyManager 键 |
| `add`/`search`/`evolve`/`list` | 业务数据与单次 options；可含 prompt **key**、memory_type 等，不含配置机密与 prompt 全文 |

## 数据结构

### PR1-1 静态加密配置

| 配置 | 契约 |
|---|---|
| globals.storage_encryption_enabled | 默认 false；bool 或 true/false 字符串，其他值拒绝；装配期，不支持热切换 |
| globals.storage_encryption_cryptography | 共享 CryptographyProvider 具名实例，默认 default；用于自动 KV/FS 包装 |
| globals.storage_encryption_kv / storage_encryption_fs | 自动包装配置，形如 `{target: encrypted, params: {}}`；经对应 Producer 构建；原始依赖和 cryptography 由策略注入，不允许 params 覆盖 |
| globals.storage_encryption_max_plaintext_bytes / storage_encryption_max_ciphertext_bytes | 自动 FS 包装的大小上限；默认 64 MiB / 0（明文上限+4 KiB），与显式 FS 参数同语义 |
| 索引/文件型 SQLite 的 params.at_rest | method=volume/backend、非空 reference、bindings 映射；绑定受保护实际位置 |

bindings 覆盖 MariaDB 向量 dsn、ES hosts（ENTITY 兼容 endpoint）、Milvus uri、pgvector dsn、openGauss 向量/全文 dsn、
nano_graphrag working_dir、milvus_graph uri+working_dir、audit/permission/shadow_index/grant_store/delegation_store SQLite db_path、主体 key_store SQLite path、markdown_store root。具名和内联 SQLite KeyStore 均在打开文件前校验保护声明。
统一加密开启时 Markdown 必须显式配置 root，影子 SQLite 必须显式配置 db_path
（`:memory:` 仅豁免部署证明）；默认当前目录或跨命名空间派生路径不满足位置绑定契约。
space_aware 使用 SQLite，也检查 db_path；纯内存后端和 SQLite :memory: 无需部署声明，后者的 db_path 仍须固定。
持久化需求由各插件注册的 `at_rest_locations` 配置检查器公开声明，返回字段→实际位置的
映射；普通值等价于 `AtRestLocation(value, requires_declaration=True)`。插件也可返回
`AtRestLocation(value, requires_declaration=False)` 表达无需部署证明但仍须固定的位置。
所有声明的位置都进入 ConfigSource 初始覆盖与运行时变更检查（含共享键和具名键）；
只有 requires_declaration=true 的字段要求 params.at_rest.bindings。位置描述值不能为空，
requires_declaration 必须是 bool；不同实例复用同一晚绑定键时，豁免位置也参与冲突检查。
SQLite :memory: 必须声明 db_path 位置，不能用空映射豁免连接约束。空映射仅用于没有可
切换存储位置的纯内存或关闭插件。检查器必须无构建/写入副作用，且与 builder
共用注册生命周期。替换同名 target 不继承旧检查器；缺少检查器或返回无效位置一律拒绝。
配置层不按 target 名或通用地址字段缺失推断豁免，新增后端通过插件注册扩展。
permission.routing 只引用同命名空间具名依赖，自身无落盘，其依赖仍逐实例检查。
开启后检查所有具名/L0/L1 实例；关闭时保持原有配置行为。
运营方手写声明不等于远端磁盘的密码学证明，真实卷保护由部署管理执行。

EncryptionBoundConfigSource 拒绝受保护连接初始 override 和运行中变更。当前 namespace.field
晚绑定键为实例共享，开启时这些实例必须声明相同连接/目录；其他模型/prompt 键不受影响。
改变受保护位置须重核查并重装配，不执行自动迁移。相关决策见
[F04](../features/common/F04-security-interfaces-and-encryption.md)。
统一开关开启时 KV/FS 具名端口要求 new_instance=false，避免后续依赖匿名重建 raw 而绕过保护。

本规约不新增 MemoryUnit 字段。`ConfigSource` 为横切依赖，不进入 Scope/Filter 模型。

## 错误语义

| 情况 | 期望 |
|---|---|
| 必填配置缺失且无默认 | 装配期或首次使用期失败，错误明确指向 key |
| `*.active` 指向未装配实例 | 失败，不静默回退 |
| 自定义 `ConfigSource.health` 失败 | 探活失败，不得假装配置可用 |

## 与其它 spec 的关系

| 关联 spec | 关系 |
|---|---|
| S02-memory-api | 业务 API 不承载六类配置写入；调用级 options 边界 |
| S03-control | PolicyManager 与 ConfigSource 分工 |
| S05-construction | PromptRegistry / Evolver / IndexBuilder 消费 fetch |
| S04-retrieval | 能力开关、Schema TemporalEntity 装配参数与 rerank/embedder 晚绑定 |
| S06-storage | `store_manager` 选择统一实现（globals.store_manager 指名），Store 命名空间配置其下层端口与命名端口；连接/`active` 晚绑定不做迁移 |
| S07-common | 插件实现与 Factory 注册；配置数据在 `jiuwen_memory/config` |
| architecture.md §13 | 可配置化分层与落点 |


## TIME 构建与自动任务配置

`globals.hierarchy_profiles.time` 是构建配置：Snapshot→TimeSpan→Scene→Event，
TimeSpan 累计跨度 7200 秒，Scene 最大跨度 1209600 秒，Event 相似阈值 0.65；
各层 summary_mode=llm。摘录限额不截断完整事实或 LLM 输入，不能当作分组限制。
内置尾组静默为 TimeSpan 7200 秒、Scene 86400 秒、Event 259200 秒；
Scene 最大分组跨度与静默独立。该预设不包含查询参数或调度周期。

未指定 Evolver.params.hierarchy_composer 时，使用内置预设的延迟 Composer，
复用该 Evolver 的 IndexBuilder/LLM；embedder.default 在首次需要时解析。
显式引用或内联 Composer 配置优先；None/空字符串显式禁用装配。构建是否执行
仍由 policy 中 hierarchy.enabled 控制。自定义 policies 完整替换默认表，缺键关闭。

Factory.bind_named 绑定原 AssemblyContext 和创建观察者；缓存与锁归该上下文持有，
全局 reset_all 不影响旧实例，独立上下文不复用同名依赖。并发首次解析共享同一
上下文的具名实例，失败不缓存并恢复调用者上下文。
ConfigSource.get_cached 同样遵循绑定上下文，不串用后续装配的配置源。


| 配置位置 | 参数 | 默认值与含义 |
|---|---|---|
| globals.policies | hierarchy.enabled | "false"；树总开关 |
| globals.policies | hierarchy.auto_derive | "false"；与总开关共同控制后台注册及每轮执行，开启后仍须 Runtime 显式注册 |
| scheduler.default | target | 默认 in_process；自动建树须改为支持周期的 async_timer |
| scheduler.default.params | tick_interval | async_timer 默认 10 秒；任务间隔不得小于它 |
| job_factory.default.params | hierarchy_derive_interval | 1800 秒；正整数，后台运行间隔 |
| job_factory.default.params | hierarchy_derive_lookback | 604800 秒；正整数，仅筛选未挂父 Snapshot |
| job_factory.default.params | hierarchy_max_leaves / hierarchy_page_size | 5000 / 200；完整候选保护上限 / 读取分页大小，容量语义见下文 |
| job_factory.default.params | lock / hierarchy_lock_wait_ms | 可选具名锁 / 30000 毫秒；沿用显式构建互斥 |
| hierarchy_profiles.time.stage_options.TimeSpanMerger | settle_seconds | 内置 7200；自定义 profile 省略时沿用 gap_seconds |
| hierarchy_profiles.time.stage_options.SceneSegmenter | settle_seconds | 内置 86400；自定义 profile 省略时沿用 max_duration_seconds |
| hierarchy_profiles.time.stage_options.EventBuilder | settle_seconds | 259200；尾组静默 |

分组与静默参数属于构建 profile，可在 `globals.hierarchy_profiles` 内置预设或显式
Composer 的 `params.hierarchy_profiles` 配置；显式 Composer 不自动合并内置 profile。
静默仅影响自动尾组封口，显式建树不等待静默。周期/回看参数归 JobFactory，首次启用
注册时校验；双开关未开启时不解析未使用的自动任务参数。
策略可动态设置；调度间隔、回看和 profile 是装配配置，修改后重新装配并注册。

`hierarchy_max_leaves` 是完整读取的容量保护，不是分批处理数量，也不是分组切分阈值：

- 每层自动候选满足 `len(initial) + len(pending) <= max_leaves`。initial 包含当前时间内
  未挂父的合格输入（含尚未满足尾组静默条件的输入）；pending 专指 span_end 晚于本轮
  当前时间的输入。被跳过的缺时、迟到、过窗叶不占这项额度。
- 补齐候选的完整后代时，Snapshot 叶数量也受 max_leaves 约束；完整子树读取还有逐层
  子引用数量保护。父节点数量上限为 3 * max_leaves，自动水位扫描同样限制 home 中
  全部活动 TIME 父节点的数量，不只统计本轮新增父节点。
- 超限在候选收集阶段报告 FAILED，不截断后继续、不触发持续故障保护。下一周期仍会
  尝试，数量持续超限时可能连续失败；本轮此前成功持久化的下层结果保留。
- 显式建树也使用这些限额，不能保证一次重建就解除容量问题。可评估内存和读取成本后
  调高上限并重新装配，或合理划分处理范围；相交旧树仍须补齐全部后代，不得截断旧子树。


## 视频本地媒体目录配置

视频 normalizer 的 `params.chunk_seconds` 为基础切片目标秒数，缺省 30；
`params.vlm_concurrency` 为单次视频规约的 VLM 工作线程上限，缺省 2，接受 1～8 的整数
（不接受布尔值、字符串或小数）。基础切片和动态细分共用此上限；此配置不是跨视频或跨进程
的全局请求限流。设为 1 使用原有串行视觉描述及动态事件表上下文；大于 1 时并行提取片段内
视觉事实，视觉提示词的事件表为 null，事件更新与边界决策仍按时间顺序执行。因此并发模式
不保证与串行输出完全一致。改变配置须重建 Runtime，不属于 Portal 模型热更新字段。
取消会停止后续调度及应用层重试，但已发送的同步模型请求须返回或超时后才能回收工作线程。
视觉任务完成即在窗口内独立补位，不等待事件消费。未消费基础片段（含在途）最多为并发数的
两倍；当前细分对优先调度并共用活动请求上限，两个子片段可同时理解，但按前后顺序更新事件。
单任务缓存近期视觉结果，只复用完全相同起止时间的结果；新的子区间仍重新理解，不从父描述
推断子描述，零长度区间不调用模型。结果不提前写入记忆；异常退出取消排队任务并等待在途线程，再释放
模型快照与临时媒体。无源重跑或服务重启后的任务恢复语义不因并发配置改变。

`normalizer.<name>.params.local_media_roots` 是服务端配置的列表，每项仅包含 `scope`
和 `root`。`scope` 可声明 org/space/user/agent/session，org 必须为非空字符串，其他
省略维度按空串精确匹配；不支持通配符。`root` 必须是已存在的绝对本地目录，不能是
卷根目录或 UNC 网络路径。可为同一 Scope 配多个目录；无绑定时拒绝实际文件读取。
服务端必须按数据授权域分别配置，不能向所有租户共同开放含私有媒体的父目录。
匹配对象是最终落点 `RawPayload.scope`，不是认证主体。启用归属判定的部署会将落点
归一为 org/space，user/agent/session 为空，配置只填写 org/space；若配置 user 将无法
匹配。未启用归属判定时按实际落点的五维填写，仍非通配匹配。
POSIX 还校验打开根目录的设备号/inode 与装配时一致，更换根目录后须重新装配。

```yaml
normalizer:
  video:
    target: video
    params:
      local_media_roots:
        - scope: {org: acme, space: project-a}
          root: /srv/agent-memory/imports/acme/project-a
      temp_root: /tmp/agent-memory-video
```

`temp_root` 仅控制处理临时目录，不是源文件白名单。旧视频部署须先创建导入目录并新增
绑定；API 参数与正常视频处理流程保持原样。配置不能由业务 metadata 或请求体覆盖。
该准入能力不依赖隐私分级模块或其开关。

## 隐私配置

隐私策略在装配期生效，修改总开关、规则、密钥引用或认证器配置后须重建 Runtime；
不属于 `ConfigSource` 晚绑定或 PolicyManager 动态策略。与全后端静态加密总开关独立。

### 总开关与共享装配

| 配置条件 | 装配行为 |
|---|---|
| 未写 `globals.privacy_enabled`，无 `privacy` 段 | 关闭隐私能力 |
| 未写总开关，有 `privacy.default` | 启用该显式配置 |
| 总开关为 `false` | 保留策略，停止新保护和用户访问控制入口；不扫描或解密既有占位符 |
| 总开关为 `true`，缺少 `privacy.default` | 拒绝启动 |

总开关只接受真正布尔值。启用时 `privacy` 仅允许一个共享 `default` 实例，禁止
`new_instance=true`。没有人机认证器仍可脱敏写入及召回，但不能进行人类原文查看。开启前检查
已装配逻辑 KV 中的 `/memory/`、`/messages/` 及已受保护的文档记录。文档模式允许
既有普通 shadow 文档按原流程使用，新增视频消息中的文本按规则保护。同时启用 `globals.write_document`
时使用 local Markdown 和 SQLite shadow，根目录和数据库位置固定于装配配置。
`watch_document=true` 启动文件监听，对受保护文件的外部修改在索引同步前重新脱敏。
`agent_read_policy` 为受信任的运行时装配回调，不接受 YAML 或模型自报权限。
memoryVault 新安装默认启用使用保护、`read_enabled`、`read_s2` 和 `credential_use`，
默认关闭 `read_s3`。关闭原文读取时同时清除两个等级授权。四个出口 `model`、`tools`、
`responses`、`agents` 各自控制记忆使用，S2、S3 策略默认 `continue`。升级保留用户
已有设置，旧策略缺少的原文读取和凭据使用授权保持关闭，缺失的外发策略沿用 `ask`。
安装不接收记忆 ID、片段序号和目标之间的静态映射。凭据使用仍须逐次批准实际目标，
仅在受信任的工具执行端或已限定模型目标的认证头中注入。具体要求见 [S10](S10-security.md)。
常驻宿主继续按
既有配置调度 Dreaming，正文更新按目标快照决定是否走受保护提交。

### `privacy.default.target=regex`

下表字段位于 `privacy.default.params`。

| 字段 | 默认值 / 要求 | 语义 |
|---|---|---|
| `privacy_store` | 推荐显式配置 | 受保护的私有 Store 具名引用或内联定义；不进入普通召回端口 |
| `cryptography` | 兼容配置需填 | 未指定 privacy_store 时的密码学依赖；失败不回退明文 |
| `vault_path` | 兼容配置需填 | 未指定 privacy_store 时的独立 SQLite 路径，自动装配受保护 Store |
| `levels` | S1/S2/S3 | 自定义等级列表；显式列表替换默认等级 |
| `rules` | 内置规则 | 自定义列表；缺省沿用目录，显式列表保持替换旧语义 |
| `use_builtin_rules` | 按 rules 是否提供决定 | 显式 true 将自定义规则叠加目录；false 只使用自定义规则 |
| `category_levels` | `pii.* → S2`、`credential.* → S3` | 类别到配置等级的映射；精确项优先，其次最长 `.*` 前缀 |
| `rule_overrides` | 无 | 按内置规则名称覆盖 enabled / validator；未知规则或字段拒绝 |
| `rules[].group` | `0` | 完整命中或有效捕获组名称/序号，确定要保护的片段 |
| `staging_ttl` | `300` 秒 | 暂存片段的正数有效期 |
| `staging_limit` | `10000` | 暂存片段正数容量上限 |
| `regex_timeout` | `2.0` 秒 | 只接受 (0, 30] 内有限数值；单次文本/元数据保护的总匹配预算 |
| `llm_enabled` / `llm` | `false` / 无 | 保留分类开关及引用；开启分类明确拒绝，引用不解析、不调用 |

`privacy_store.<name>.target=encrypted` 的 params 包含 `cryptography` 和
`raw_privacy_store`；推荐后者选择 `target=kv`，其 params 包含内联 `kv_store` 定义及
`max_state_bytes`（默认 67108864，正整数，每个完整 Scope 的编码状态大小上限）。
内联 KV 支持既有 `memory`、`sqlite`、`redis`、`postgres`、`mysql`、`mariadb` target；分别填写对应后端
的 `db_path`、`url`、`dsn` 等参数，业务代码不变。后端必须声明原子条件写能力，
第三方不具备该能力时拒绝装配。**`max_state_bytes` 不得超过内联后端声明的单值物理上限**
（`KVStore.max_value_bytes`）：每个完整 Scope 的状态是单个 value，超过上限的配置在装配期以
`ValidationError` 拒绝，不会等到状态真的长大才暴露。MySQL/MariaDB 的 value 列是 `MEDIUMBLOB`，
上限 16,777,215 字节，因此这两个 target 必须显式配置更低的 `max_state_bytes`
（默认 64 MiB 会被拒绝）；加密包装会先扣除 ENC1 信封预留再与 raw 后端上限比较。
私有 KV 的递归 KV 依赖也必须内联，不能引用
`kv_store.<name>` 普通端口；密码学依赖仍可具名共享。
隐私模块只接受声明已保护的 PrivacyStore，直接选择未加密后端会拒绝装配。
`privacy_store` 的显式选择优先于旧 `vault_path/cryptography` 配置；旧配置和既有
SQLite 密文保持兼容，使用旧专用表时显式保留 `raw_privacy_store.target=sqlite` 及
`params.db_path`，或继续使用旧配置。新 KV 状态格式不读取、迁移或覆盖旧专用表，
示例使用独立文件；切换后端前由部署方完成数据迁移，不包含尚未支持的数据库驱动。
私有后端连接参数在装配时固定，不通过业务 KV ConfigSource 热切换。
片段值及清单主体加密，定位元数据和备份仍须部署侧保护；不声明整个 SQLite 文件加密。

自定义规则兼容原 `level/pattern/group`，并支持 `level_id`、`keywords`、
`patterns`。`level` 与 `level_id` 同时出现时必须相同；`pattern` 与非空 `patterns`
互斥。keywords 按不区分大小写的字面子串匹配；patterns 按大小写不敏感、
多行正则匹配。单项 pattern 不自动启用这两项，可使用 `(?i)`、`(?m)` 显式开启。
每项可配置 `name/category/enabled/validator`；缺省名称为 custom.<序号>、类别为
custom.rule。等级可直接指定或由 category_levels 推导，未知等级及空匹配配置拒绝。
名称和类别使用以字母起头、最长 80 字符的 ASCII 字母/数字/点/下划线/短横线标识。
validator 仅支持 `luhn`、`id_card_cn` 或 null，不从 YAML 加载代码；分类与替换逐个
使用同样的校验结果。即使用户规则给出更低等级，组合中的高敏内置命中仍保留。

内置规则目录覆盖手机号、身份证形态、邮箱、银行卡、护照、车牌、军官证、社保号，以及
AWS/GitHub/Google/Slack 凭据、JWT、含密码连接串、标记凭据和完整私钥块。
银行卡默认使用 Luhn，身份证继续按既有形态保护，不要求校验位正确。
姓名、地址、IPv4/IPv6 和宽泛微信密钥规则默认关闭；例如显式
`rule_overrides: {ip_v4: {enabled: true}}` 开启对应项。
injection.prompt 默认只产生分类依据，不改变等级或正文；显式映射其等级才参与保护，
不因此宣称能够隔离处理阶段的提示注入。新规则可能要求对已有未保护内容受控迁移。
默认目录不承诺全部语义隐私。
等级序号、保留秒数和匹配超时不接受布尔值；`reveal` 及总开关只接受布尔值。
规则必须引用已配置等级；重叠命中采用较高 `rank`。超时拒绝本次处理，该预算不替代
业务或 LLM 超时。可选 `[security]` 提供有界正则和 WebAuthn 依赖，选中实现时才加载。

| 等级字段 | 默认值 / 要求 | 语义 |
|---|---|---|
| `name` / `rank` | 必填且各自唯一 | 非空标识和非负整数敏感度；未命中使用配置中最低等级 |
| `label` / `description` | 空字符串 | 展示标签及说明 |
| `write` | 自定义等级缺省 `redact` | 仅 `allow`（完整直接写入豁免）或 `redact` |
| `reveal` | `true` | 允许经本次人的证明及资源授权还原，不表示免认证 |
| `sync_mode` | 自定义等级缺省 `none` | `full / none / index_only`，仅保留，TODO |
| `retention_mode` / `retention_seconds` | `keep` / `0` | `keep / purge_after_ttl` 及非负秒数，仅保留，TODO |
| `share_mode` | 自定义等级缺省 `no_share` | `shareable / internal_only / no_share`，仅保留，TODO |

内置 S1 为 `allow / reveal=true / sync_mode=full / share_mode=shareable`；S2/S3 为
`redact / reveal=true / sync_mode=none / share_mode=no_share`。均为 `retention_mode=keep`。
显式改写等级时须同步规则映射；关闭某等级 `reveal` 后相应片段继续显示为占位符。

### `human_authenticator.default.target=passkey`

字段位于该实例的 `params`；启用用户访问控制时同样只允许共享 `default` 实例。

| 字段 | 默认值 / 要求 | 语义 |
|---|---|---|
| `rp_id` | 必填 | 与 `origin` 的主机名完全一致，不含端口 |
| `origin` | 必填 | 固定 HTTPS origin，无路径/查询/片段/用户信息；仅 `http://localhost[:port]` 例外 |
| `credential_path` | 必填 | 人机凭据、公钥计数器及挑战的独立状态路径 |
| `challenge_ttl` | `120` 秒 | 范围 10～300 秒，一次使用，失败及过期不可重放 |
| `enrollment_invites` | `[]` | 每项为 `digest` 与 `actor`；空列表不提供新登记邀请 |

`digest` 是高熵登记码的 64 位小写十六进制 SHA-256；登记码至少 32 字符，经独立可信
渠道交给本人，不写入配置。`actor` 是服务端确定的具名 USER Scope（有 `user`、无
`agent`），不从机器 API Key、目标 Scope 或浏览器自述推导。

可选具名 `rate_limiter.human`、`workload_guard.human` 控制独立查看预算；未配置时分别
使用容量 10、补充 1/s 的令牌桶和并发 4 的信号量。限流按 HTTP 真实对端地址执行，代理
部署须评估共享对端的预算，不信任客户端转发头。

完整叠加示例见 [privacy-human-view.yml](../../examples/privacy-human-view.yml)，部署及
首次登记见[配置指南](../zh/API文档/config.md#45-隐私分级与用户访问控制)，协议见
[S10](S10-security.md#隐私保护与用户访问控制)。

## 逻辑分片装配（第一阶段已实现）

关联 [F09](../features/storage/F09-logical-sharding.md) 与 [S06](S06-storage.md)。

**当前实现状态**：`shard_resolver` 命名空间、KV / 向量 / 全文 / 实体 `shard_routed` target、
模板展开、能力与支持矩阵校验（Document Mode / FusionStore 拒绝，物理资源签名去重）已落地；
拓扑登记在 manager 装配期自动执行（仅对有稳定物理标识的后端）；`--relocate-shard` 提供数据
拷贝与登记更新；关联图 shared / split 已落地，证据图不分片。分片集合由解析器具名实例唯一声明，规则冻结于装配期。派生端口独立选择 shared/split：shared 只接受 inner，split 只接受模板及覆盖，两组互斥。模板由标准装配阶段展开成上下文内稳定内部实例，注册/安全校验/生命周期与具名实例一致，但不发布业务端口；不得由包装层另建配置系统。

定位能力经具名 KV 注入并共享对象身份，**由装配器在端口构建完成后绑定**（未绑定即运行期报不支持，不在运行期重新解析拓扑）。根统一登记自有和借用资源、按身份去重，先关闭使用者，启动失败仅清理本次资源。能力/版本、分片覆盖、物理身份冲突、前置过滤、向量评分兼容及连接预算均启动校验；不按具体 target 判断。split 各 shard 物理身份必须不同（KV / 向量 / 全文 / 实体 / 图统一校验），shared 明确共享。持久资源身份登记不含凭据，改变数据集必须经迁移，不得以晚绑定绕过。

**openGauss 连接池参数**：向量/全文的 `params.pool_min_size`（1）控制首次预建连接，`pool_max_size`（8）限制单池连接总数并保留健康空闲连接；`pool_timeout`（30秒，可为0）只限制容量排队，0为立即失败，超时抛BackendError。`connect_timeout`（10秒）独立限制建连，查询超时不由pool_timeout承诺。池参数在构造期固定，仅dsn晚绑定；换池等待旧lease排空，不强断在途事务。

**MySQL 与 MariaDB KV 连接参数**。两个注册名共用同一 KV 实现，按实际服务器选择。
`target: mysql` 的 `params.dsn` 为 `mysql://user:pass@host:3306/database`；
`target: mariadb` 支持 `mariadb://user:pass@host:3306/database` 及既有 `mysql://` 协议别名。
启用 TLS 校验时须同时配置 `ssl_verify: true` 和 `ssl_ca_cert`。只填写其中一项时，装配会报错。
DSN 中的 `ssl_*` 查询参数会被拒绝。
连接池参数与 openGauss 同名同义（`pool_min_size`/`pool_max_size`/`pool_timeout`/
`connect_timeout`），另有 `pool_ping_idle_seconds`（30秒，0=每次借出都 ping）做空闲
探活。DSN 查询参数支持 `charset=utf8mb4`、正整数 `read_timeout` / `write_timeout`（各默认 60 秒）。
后台摄入监控给出的 `kv_call_timeout` 预算在事务入口折算成期限，同时收紧取连接槽位、
`innodb_lock_wait_timeout` 和套接字收发等待（取 `min`，不放宽上面的 `read_timeout` / `write_timeout`），
事务退出前复原驱动配置；未设置该预算的前台调用保留 DSN 配置。
`auto_create_schema=true` 时表（及目标库不存在时的库）自动创建。预建表使用 InnoDB，主键依次为 `scope_org`、
`scope_space`、`scope_user`、`scope_agent`、`scope_session` 和 `key`。MySQL 键列使用
`utf8mb4_0900_bin`，MariaDB 使用 `utf8mb4_nopad_bin`。完整列定义见
[MySQL DDL](../../scripts/mysql_kv_schema.sql) 和 [MariaDB DDL](../../scripts/mariadb_kv_schema.sql)。
首次连接会校验预建表，库名和表名的匹配遵循服务器的
`lower_case_table_names`，附加唯一索引必须完整包含五维 scope 和 key。
自定义表名中的百分号按字面值处理；DSN 路径中的百分号使用 `%25`。KV 适配 MySQL Community 8.4（实测 8.4.13），兼容 MariaDB 10.11、11.8。
value 列是 `MEDIUMBLOB`，单值上限 16,777,215 字节，实际写入还受服务端 `max_allowed_packet` 限制；
该上限经 `KVStore.max_value_bytes` 对外声明，用作隐私存储时 `max_state_bytes` 必须配置为不超过它，
否则装配期拒绝（默认 64 MiB 不适用于这两个 target）。DSN 的主机、端口或库名在运行期变化
（晚绑定换位置）会拒绝旧实例，只有同位置的凭据轮换可以继续使用已建池。

**MariaDB 向量配置**。在 `vector_store` 下选择 `target: mariadb`，复用数据库 DSN、TLS 和连接池参数。
`dim` 须与嵌入维度一致，上限为 15,612（默认表结构的行宽约束）。`metric_type` 默认 COSINE。MariaDB 11.7 及以上可用；L2 在建池时探测原生距离的数值范围。
预建表的 `metadata` 必须声明为 `JSON NOT NULL`，或使用 `LONGTEXT CHARACTER SET utf8mb4 NOT NULL` 并添加
`CHECK (JSON_VALID(metadata))`。无论 `auto_create_schema` 是否开启，建池都校验既有表的约束。
`auto_create_schema: false` 支持仅授予目标表读写权限的应用账号。约束目录不可见时通过表 DDL 校验。
默认、L0、L1 和实体向量应分别指定表名，见[四端口配置](../../examples/mariadb-vector.yml)。

**MySQL 与 MariaDB 全文配置**。在 `fulltext_store` 的具名实例上选择 `target: mysql` 或
`target: mariadb`。MySQL 目标支持 8.4 系列的 Community 或 Enterprise，已实测 Community 8.4.13。
DSN、TLS 和连接池参数沿用上述 KV 约定。按需配置 `default`（正文）、
`layers_l0`、`layers_l1`。每个实例的 `params.table` 缺省为 `agent_memory_fulltext`，
同时启用多层时必须显式分表。随附 DDL 创建正文表及带 `_l0`、`_l1` 后缀的层表。

| 参数 | 缺省值 | 约束和用途 |
|---|---|---|
| `params.auto_create_schema` | `true` | 设为 `false` 时由管理员预建表。两种模式都在首次连接时校验既有表。 |
| `params.min_token_size` | `3` | 1–16 的整数。写入和查询都将短词补齐至此长度。补齐后的长度须在服务端可索引的词长范围内。 |
| `params.candidate_limit` | `1000` | 1–100000 的整数。限制每次检索按数据库相关度取回的候选行数，再按词重叠比例重排取 top-k。 |

[独立全文示例](../../examples/mysql-mariadb-fulltext.yml)读取 `FULLTEXT_DSN`，默认使用 MySQL。
MariaDB 设 `FULLTEXT_TARGET=mariadb` 并使用相应的 DSN。示例显式关闭自动建表，
需先执行 [MySQL DDL](../../scripts/mysql_fulltext_schema.sql) 或 [MariaDB DDL](../../scripts/mariadb_fulltext_schema.sql)。
更换分词配置时的重建要求见[全文索引设计](../features/storage/F15-mysql-fulltext-backend.md)。

**连接预算**：`globals.storage_connection_budget`（正整数，可选）是部署级总连接上限。装配期从端口表出发、按对象身份去重并沿 `BaseStore.connection_dependencies()` 递归（分片表 / 归属存储多为包装层内联实例，端口表看不到），累加各实例 `connection_budget()` 自报的上限；分片表各持一个池，这是分片数放大连接数的直接来源。超过预算即拒绝启动，未配置时只汇总并记日志。不暴露上限的后端（ES / Milvus / Redis 客户端池）不参与累加，不能按 0 估算成"安全"。

**自动搬迁（F09 D16）**：`kv_store.<name>.params.relocate_on_update`（布尔，默认 `false`）开启后，`update` 只写 `relocate_to` 标记，由运维 / 定时任务调用 `relocate_pending()` 执行。`relocate_stale_after`（秒，默认 900）是判定遗留 `moving` 的阈值；`relocate_min_age`（秒，默认 30）是 `relocate_pending()` 缺省的最小标记时长，须大于派生后端的可见延迟；`relocate_max_failures`（正整数，默认 5）是同一记忆连续搬迁失败后放弃标记的上限；`recover_stale=True` 只允许在维护窗口使用。装配期校验：开关打开时必须能经 `SHARD_PLACEMENT` 端口取到搬迁控制面，且所有 `shard_routed` 的向量 / 全文 / 实体 / 关联图端口都声明 `SHARD_RELOCATABLE`（向量 / 全文 / 实体读取完整枚举的内层还必须声明 `UNIT_RECORD_LOOKUP`），否则拒绝启动；未开启时这些校验和归属记录扩展都不出现。

向量、全文三层与实体默认 split，关联图默认 shared，各端口可显式覆盖；split 各分片必须声明互不相同的物理资源标识（Milvus 以 uri/collection 为身份），图不再需要额外的控制存储。Document Mode/Fusion 与本分片方案组合首版拒绝启动（依据能力声明判定，不按 target），Markdown 不拆分。未启用路由保持原装配行为。首版认证至 10 shard，更大部署显式放宽上限且重新评测。

## 写入编排与部署形态（F10）

新增顶层配置段（缺省值见 `config/defaults.py`）：

| 段 | 缺省 | 语义 |
| --- | --- | --- |
| `executor` | `default: thread_pool` | 阻塞执行器；`llm` / `io` 两条泳道。装配根经 `ROOT_PARAMS` 引用同一具名实例并注入三个引擎与 API 层（`LocalMemoryAPI`），不是各自新建 |
| `lock` | `default: memory` | per-user 写入锁；多实例部署必须为 `redis` |
| `write` | `default: grouped` | 写入编排器；参数 `lock`（引用 `lock.*`）、`concurrency`、`max_items`、`max_tokens`、`lock_name`、`lock_wait_ms` |
| `deployment` | 空 | 部署形态声明，进 `globals.deployment`，不注册为插件命名空间 |

`deployment` 字段：

- `multi_instance`（bool，缺省 `false`）：为真且锁实现的 `mutex_scope` 不是
  `CROSS_INSTANCE` 时**装配失败**（不是告警）。进程内锁只保证单进程互斥，声明多实例
  却用它等于放弃写入串行化。
  该开关同时启用异步摄入的共享任务协调。启用时，所有副本必须连接同一支持原子条件写、
  TTL 和批量条件续租的任务 KV。每个控制器复用 `ingest_max_workers + ingest_max_pending_jobs`
  限制在管租约数，可重试终态补写仍占名额。缺省关闭时，异步摄入继续使用进程内协调和任务 KV 的普通 CRUD。
- `merge_extract`（bool，缺省 `true`）：合并抽取的部署级开关；与调用级
  `system_metadata.merge_extract` 取逻辑与。

调用级开关在写入边界剥离，不进入 `MemoryUnit`；非法值（非 bool 且非
`"true"`/`"false"` 字符串）抛 `ValidationError`。

配置合并只能覆盖、不能删除实例：把某个具名实例写成 `null`（如
`lock: {default: null}`）表示从基线中删除它，用于「显式去掉锁」的部署校验路径。

## 文档模式开关

SDK 接入层可通过 `jiuwen_memory.api.should_write_document(raw)` 归一文档模式开关。
布尔值原样返回，空值为假，数字按是否为零转换。
字符串支持 `true/false`、`1/0`、`yes/no`、`on/off`，忽略首尾空白和大小写。
无法识别的值抛出 `ValidationError`。

## HTTP 视频临时源文件配置

HTTP 宿主可配置 http.portal_video.storyboard_mode=true；该兼容配置缺省 false，
不自动启用删除源文件。temporary_retention_seconds 默认 86400、最小 60，用于未提交/原生失败的
临时视频；不覆盖运行中任务，也不删除原生成功但尚未完成图片归档的源文件。
标准 HTTP/SDK 复用 Scope 队列推进单资源归档，HTTP 在认证后的资源操作中登记到期清理；不需要注入维护工厂，也不接受浏览器自报维护身份。配置重启生效，沿用已有持久卷。

## 视频资源归档配置

`globals.video_archive` 是可信宿主配置：False 禁用自动归档；对象包含绝对 `root`、按完整 Scope 指定的 `bindings`（每项 scope/root）、`storyboard_mode` 及可选 max_bytes、max_duration、reserve_bytes、temporary_retention_seconds。bindings 目录必须在 root 内且不能被另一个 Scope 的导入根覆盖。

未显式配置时，从有效 local_media_roots 推导同级的私有 `.memory-video-<配置指纹>` 目录及各 Scope 子目录；同时识别 normalizer 显式 params 中的导入根，将受管根追加到实际准入配置。无本地导入根时不启用。推导目录若被其他导入根覆盖，必须显式配置独立目录，不能降低隔离。关闭不改变原视频解析语义。

本机已有 Portal 部署将原 http.portal_video 配置作为 globals.video_archive 传入，复用原资源库与媒体卷，不迁移或删除旧视频记录。升级 SDK 包即可使用自动归档；Swarm 提交工具和参数不变。部署仍需 FFmpeg/ffprobe，并有可写目录。SDK Portal 负责展示，不作为归档任务的必要启动条件。

自动推导归档前先校验导入根及完整 Scope；无效 JSON、非列表、非法绑定或不可写的推导目录只禁用可选归档，
不让未成功启用的视频配置阻断文字能力。该降级不改变原生视频导入的权限和路径校验。
显式提供 video_archive 对象时，非法导入配置及目录错误仍拒绝装配，不能静默忽略宿主指定的存储。

### Swarm Local 的共享 Embedding

Local 默认文档配置的 Embedding 同时供影子索引、查询和去重使用。Portal 初始值按具名参数优先于全局参数解析，密钥只返回是否配置。固定索引通过存储插件的只读探针检查已有记录。保存与启动时均按提供方、模型名、服务地址、本地模型路径、维度核对编码空间，不把凭据纳入身份。维度不符或非空索引切换编码空间时拒绝应用。保存至重启间新增记录导致切换被拒绝时，保留原连接并返回 `embedding_rejected=true`。不具备固定索引定位能力时不开放共享模型修改。

视频设置按安装 ID、连接器、项目及作用域隔离。普通安装令牌只能操作当前绑定实例。本机 Operator 指定安装时也受目标限制。修复模式保留相同授权，禁用运行时开关。

### 视频理解与 ASR 启停

GET 的 vision/asr 增加 enabled 布尔字段；旧配置默认 true，Embedding 不接受此字段。
宿主存在单个已缓存共享视频目标时才报告 video_hot_update=true，并提供运行时开关；其余宿主仅提供配置入口。
POST 支持 `{version, models: {vision: {enabled: false}}}`，asr 同理；完整视频配置也可携带 enabled。
开关必须是真正的布尔值，启用前须已保存地址和模型名；未配置时页面先打开配置弹窗。
启停沿用配置授权和 CAS，拒绝时不提交，不重建客户端；持久化后发布到实际视频目标，关闭期间不得重新发布。
保存完整但尚未配齐的模型配置时，开关仍独立发布；未应用的客户端配置继续报告需重启/待生效，不能因开关成功而标为已应用。
宿主初始化模型设置服务时恢复开关，禁用状态必须有可绑定的共享视频目标；无目标不得静默忽略禁用配置。

停用保留连接与加密凭据，阻止新视频准入和规约。视频解析需要同时启用视频理解及 ASR，
已进入规约并持有客户端快照的任务继续使用原快照；既有卡片和图片读取不受影响。
页面采用图片理解、视频理解、音频理解、Embedding 四张内联卡片，各自保存，不合并主模型保存。
保存冲突保留草稿，须主动重新读取核对最新配置。Key 不回填，保存失败保留当前输入。

首次配置时若尚无活动视频目标且非瞬时装配，允许持久化视频和 ASR 连接，保留 video_requires_restart=true；不报告热应用成功。无目标时启停仍拒绝，前端保留禁用的开关并提示重启。

视频资源实现由 `video_resources` 命名空间声明（默认实例 target=local），以 `globals.video_resources` 选择具名实例（缺省 default）或内联 target/params。宿主工厂的可选 config 使用相同选择语义；目录、身份及准入配置只由可信宿主注入，不接收浏览器指定实现。未知实现拒绝装配，不降级为 local。

资源插件提供独立装配端口：prepare 在规约装配前准备配置并声明是否启用，build 在依赖就绪后交付服务。默认本地目录推导与导入根处理只属于 local 插件；其他实现无需配置本地归档目录。

## 图片 KV 版本装配

`globals.image_ingest`（也可在 ingestor.params 显式配置）接收 local_media_roots、max_bytes、
max_pixels，准入只在 Ingest 执行。`normalizer: image` 需要 vlm_port，支持 max_tokens 和
max_content_bytes，不再接受 max_items 或隐式缩图参数 max_edge。

主 constructor 选 image_revision，delegate 指向普通文字/视频构建器；embedder 和
vision_embedder 使用具名共享实例，media_kv_store 指向物理 KV。默认真源 KV 必须为
media_revision 视图，其 delegate 指向同一物理 KV，避免两份不同正文真源。
media_limits 包含 max_value_bytes、chunk_bytes、max_asset_bytes、max_revision_bytes；
allow_volatile 仅测试显式启用。云端可选 postgres + fixed_connection=true，使用 deploy
客户端依赖；固定连接不等于已验证某个部署的容量或持久性策略。

vision_embedder.clip 使用固定本地 model_path/revision/dimension，文字查询不静默截断。
变更向量空间须重建，不能混用旧空间。配置样例见 examples/config_multimodal.yml，统一声明图片、视频、音频路由及独立具名端口；图片 OCR 不宣称 Excel
原件解析，也不将图片版本正文写入两套 Markdown/KV 真源。

当前正则隐私插件未声明图片 revision 支持；装配时显式拒绝，不绕过已有隐私写入边界。图片 revision 的正文和媒体以 KV 为唯一真源；普通 Markdown 文档可共用同一 DomainStore，图片不复制到 Markdown/shadow。列表、计数及生命周期操作合并两类真源后统一过滤和分页。

### 图片模型与 Swarm 配置同步

专用 settings 的 models 包含 image、vision、asr 及宿主显式开放的 embedding，分别对应图片理解、视频理解、音频理解和 Embedding。image 不接受 enabled；保存后 image_requires_restart=true，重启后应用，不重解析历史图片。四项共用凭据加密、统一 CAS 和独立表单，普通模型列表不重复展示 image_vision/video_vision。
Swarm `models.vision` 透传 image_*，`models.video` 透传 video_*，`models.audio` 透传 asr_*；各来源指纹独立。宿主对应配置改变后更新 Portal；未变化时保留 Portal 的独立覆盖。Portal 不反写 Swarm。图片需要 image_clip_path 或 IMAGE_CLIP_PATH；缺失时保留普通记忆并关闭图片能力。托管服务复用原 content.sqlite3；已有自定义持久 KV 通过视图继续使用，不能无迁移切库。


## 音频直接写入与 KV 证据

音频使用 normalizer.audio 的 asr_port、extractor.audio_memory 的 llm_port、constructor.audio_evidence 和显式 audio pipeline。audio_ingest 控制本地准入/时长/字节/retain_original（默认 false）；audio_media_limits 包含 max_value_bytes（默认 1 MiB）、chunk_bytes（256 KiB）、max_asset_bytes（128 MiB）、max_revision_bytes（160 MiB），分别限制单值、块、单附件/原件及双附件与保留原件的总量；allow_volatile 仅测试显式开启。示例以固定 SQLite KV 持久化，云端可使用支持 CAS 的现有 KV 后端。

音频 audio_ingest.timeout_seconds（默认 1800 秒）从准入开始覆盖 ASR 各块、语义抽取及构建的累计耗时，不按阶段重置；可用已发布转录继续重试。总超时与取消通过同一写入异常和对账信息传播。协作式取消先排空正在进行的有界厂商调用，再清理本次临时目录，不返回模态任务回执。


Swarm 在 ASR 连接完整时追加 audio normalizer/profile，复用具名 ASR 厂商算子及默认文本模型；不替换图片/视频或经验 profile。自动装配使用独立持久 audio_media KV，engine.audio_ingest.kv_store 指向同一证据后端。配置不完整或导入根无效时保留普通记忆并关闭音频能力。Swarm 音频配置在宿主重新装配后应用；不宣称沿用视频专有热更新器即可更新独立音频规约器。


## 多模态 revision 扩展边界

image_revision 构建器支持 extractor 具名引用，目标 Extractor 必须声明 structured IMAGE 能力；不配置图片构建器时不强加图片模型或编码空间依赖。
