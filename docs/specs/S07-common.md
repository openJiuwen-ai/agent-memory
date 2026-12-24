# S07 — 公共组件层（Common Layer）

## 元信息

| 项 | 值           |
|---|-------------|
| 关联特性文档（文本模型） | [Anthropic Messages](../features/common/F14-anthropic-messages.md)、[网关请求头](../features/common/F15-llm-gateway-headers.md) |
| 关联模块 | jiuwen_memory/common/ |
| 最近一次修订日期 | 2026-12-25 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md，docs/features/api/F09-sdk-runtime-logging.md |
| 规划中的变更 | 见 [F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md)「metadata 键」与「空间事实的传入通道」 |
| 关联特性文档 | [可配置的 HTTPS JSON 向量化](../features/common/F13-http-json-embedding.md)、docs/features/F01-system-spec-design.md，docs/features/api/F01-memory-api-impl-design.md，docs/features/api/F09-sdk-runtime-logging.md，docs/features/construction/F04-cc-memory-compat.md，docs/features/construction/F16-dialogue-message-roles.md，docs/features/common/F01-memory-layer.md，docs/features/common/F02-dashscope-llm-provider.md，docs/features/common/F03-scope-space-isolation.md，docs/features/common/F04-security-interfaces-and-encryption.md，docs/features/control/F02-control-isolation-and-audit.md，docs/features/retrieval/F03-metadata-filtering.md，docs/features/common/F05-model-service-ssl.md，docs/features/common/F06-distributed-lock.md，docs/features/config/F01-config-source.md，docs/features/ingest/F02-assets-ingestor-boundary.md，docs/features/construction/F12-importance-and-source-attribution.md，docs/features/common/F10-llm-reranker.md，docs/features/common/F11-new-trace.md，docs/features/common/F12-absolute-date-recall.md |

## 摄入协作取消

视频 ASR 的 `token_plan` 实现复用 `transcribe(audio_path, language, chunk_seconds)` 契约，
将本地音轨按最多 290 秒分段，使用 DashScope JSON Base64 请求，单段 WAV 上限 10 MiB。
句子 begin_time/end_time 毫秒转换后加分段偏移，再输出统一视频相对时间；缺失结果结构、
有文字无有效时间戳必须报错，显式空语音结果可返回空列表。仅当 HTTP 400 同时包含错误码 `CLIENT_ERROR` 和消息 `ASR_RESPONSE_HAVE_NO_WORDS` 时将当前分段视为无语音。视频继续视觉规约，音频分块计入成功覆盖。每次请求前后检查摄入取消；
POST 不做隐式重试，超时和 TLS 沿用 ASR 配置。提供方选择及 URL 契约见 S08。

摄入控制器绑定任务局部的取消信号，common 只提供检查与可唤醒等待，不依赖 control。
内置视频规约、ASR 共享同一信号；在分片、模型请求及应用层重试之前检查，调用返回后
再次观察取消。取消异常原样穿过规约与重试边界，由控制器记录 cancelled，不返回部分
规约结果假报成功。上传/轮询退避等待允许提前唤醒，不修改公共模型插件方法签名。
无信号时普通调用行为不变；SDK 内部重试、正在执行的同步请求或外部进程不保证中断，
停止本地轮询不保证停止远端任务或计费。临时目录仍由已有 finally/上下文管理器释放。

## 明文拒绝与格式识别增量

`CryptographyProvider.is_ciphertext(value: bytes) -> bool | None` 为非抽象可选能力。
true 仅表示格式可识别，仍须 decrypt 认证；false 表示拒绝非信封输入，不能据此授权
修复、迁移或把损坏密文降级为明文；None 表示未声明识别能力，旧 provider 解密行为不变，
维护工具不得据此声称能可靠扫描。具体格式由插件识别，核心不按具体实现或私有状态判定。
`common.plaintext.PlaintextDataError` 是继承 BackendError 的内部拒绝信号，正常读取继续
按既有异常契约失败，不新增公共 API 返回类型。错误消息不携带存储路径、内容、密钥或
未经授权的记录身份。

## Metadata 领域模型契约

`_direct_kind` 是内核保留的瞬态键，限定为文档原文写入的内部来源。
它不作为用户字段、索引投影、序列化内容、回执或返回值传播。

`MetadataValueType = str | int | float | bool | None | list[str]`。`MemoryUnit` 和
`RawPayload` 只提供 `system_metadata` / `user_metadata`，不提供混合 `metadata`。codec `_v=4`
分别序列化两者；`_v<4` 的 MemoryUnit 数据必须先离线迁移，运行时不猜测归属。

## 对话消息角色元数据

不修改 `Segment` 结构、不升级 `memory_codec` 版本号（沿用 `_v=4`；`TreeFact` 增可选 `message_role: str = ""` 仅在非空时序列化，无角色树事实序列化字节级不变）、不向 `_BUILTIN_FIELDS` 新增裸名。在 `common.type_def` 定义统一常量 `MESSAGE_ROLE_KEY = "message_role"`，对话消息发言人标识作为标量字符串落于 `MemoryUnit.system_metadata[MESSAGE_ROLE_KEY]`：不限制为封闭枚举，开放为任意非空单行字符串（长度 `1..64`、无首尾空白、不含换行及控制字符，内置推荐标准值与校验规则见 [S02](S02-memory-api.md#对话消息角色)）；无角色时**不写该键**（绝不写 `""` 或 `None`），普通非对话记忆与派生事实缺省不含该键。`message_role` 表示发言角色，与实体抽取使用的发言人姓名字段（`speaker`）互补，与 `hierarchy_role` / `memory_role` / `entity_vector_role` 正交。

`message_role`、历史兼容键 `"role"`、凭据隔离键 `"is_credential"` 与系统默认生效时间标记 `SYSTEM_T_VALID_KEY`（`"t_valid_is_system_default"`）统一纳入公开导出的 `NON_PROPAGATED_SYSTEM_METADATA_KEYS`（`inherited_system_metadata`、建树流水线及 `VideoMemoryExtractor` 统一复用并自动剥离，防止派生事实、建树父节点与去重合并结果盲继承发言人角色、源单元凭据标记或默认 `t_valid` 标记；不做逐条重判的抽取、凭据合并、抽象与建树需保留隔离时由对应算子显式回写 `is_credential="true"`，去重 `UPDATE` 合并保留 `existing_unit` 自身的 `SYSTEM_T_VALID_KEY`）；写入（`add` / `batch_add`）由 API 边界校验 `message_role` 格式与 `continuity` 互斥，更新（`update` / `batch_update`）及 `evolve(HIERARCHY)` 的 `hierarchy_options.metadata` 禁止写入或篡改该键，且实质改写正文（`patch.content is not None and patch.content != old.content`）时由 `apply_memory_patch`（在 `system_metadata.update` 之后）自动清除。设计取舍见 [F16](../features/construction/F16-dialogue-message-roles.md)。

个人对话的近期原文可包含 `system_metadata["_dialogue_duplicate_ids"]`（`DIALOGUE_DUPLICATE_IDS`）。
值为 NOOP 关联的本 Scope 真实记忆 ID 列表。缺键表示无此关联，空列表表示存在无法唯一归属的
重复项，整条原文不参与后续抽取。该键同时属于 `KERNEL_SYSTEM_METADATA_KEYS` 和
`NON_PROPAGATED_SYSTEM_METADATA_KEYS`，沿用现有 codec，随原文淘汰。
同样受这两项限制的 `_dialogue_forget_ids`（`DIALOGUE_FORGET_IDS`）保存待核对的遗忘目标
ID 列表。只在删除授权后写入近期原文，不能单凭该键判定删除成功。原文退出上下文时清除此键。

## 范围 / 边界

**管什么**：
- 共享可插拔插件（Embedder/Chunker/Tokenizer/Normalizer/ASR/FeatureExtractor/LLM/Reranker）
- 核心数据类型定义（MemoryUnit/Scope/Context/Relation 等）
- 工厂注册机制（Factory/Producer 基础设施）
- 审计日志（AuditLogger）
- 安全域横切能力（认证、资源保护与密码学，归 `common/security/`，接口与实装齐备）
- 跨实例互斥横切接口（LockProvider）
- 请求级处理过程追踪横切接口（TraceCollector）
- SDK 运行日志的命名、脱敏和输出方式（`common/log/`）
- 安全域契约（授权、审计完整性、隐私保护、独立人机认证及请求上下文受控构造入口；现行契约见 S10）
- 错误类型（自定义异常）
- 工具函数（ID 生成/时间解析等）

**不管什么**：
- 不做具体算子实现（算子由各层 `*_impl/` 实现）
- 不做存储后端实现
- 不做业务编排逻辑
- 不承担业务入口的 PEP 编排或应用策略治理；安全域提供 PDP 与授权存储能力

## 不变量

1. **共享插件必须双侧同一**：Embedder/Tokenizer/FeatureExtractor 等必须在构建侧与检索侧使用同一实现/同一配置，保证同词表/同向量空间。
2. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。
3. **模型插件遵循 `Plugin` 契约**：继承 `Plugin` 的模型插件实现 `plugin_type()` 和
   `health()`；审计能力实现自己 `base.py` 的接口；认证、资源保护、密码学等安全能力
   统一归 `common/security/`，实现各自能力域的契约（见 S10）。
4. **type_def 不依赖能力实现**：`type_def/*.py` 可在目录内引用基础数据类型，但不得
   import security、audit、storage 等能力实现。
5. **工厂注册发生在 import 时**：实现文件尾部 `@XxxProducer.register("name")` 绑定构建函数，`__init__.py` 导入实现文件触发注册。
6. **LLM Provider 参数不上浮到业务层**：厂商专属请求字段只能由对应 Adapter 生成；消费 `LLM` 的算子只传递通用生成选项。
7. **CryptographyProvider 是字节级横切接口**：调用方在持久化字节写入前加密、读取后解密；接口不绑定 `MemoryUnit` 或存储后端，也不决定数据是否应该加密——是否启用由上层选择不同的存储适配器表达。
8. **授权域已接管、审计完整性可选装配**：认证 / 密码学 / 保护 / 授权四域已实装；审计完整性须经安全 Runtime 显式引用 provider，并与业务及入口使用同一审计后端。未装配返回 unsupported，不能降级为 clean；已装配时写入故障必须失闭。DEV 经真实 Authorizer 判权，不注入 allow_all。HTTP / CLI 默认 required；显式 dev 的固定身份默认 USER，ROOT 须由可信部署额外配置，映射身份按其角色判定。详见 S10。
9. **`RequestSecurityContext` 的受控构造入口**：`security/request_context.py` 的 `new_request_context` / `internal_context` 是唯一构造点——`request_id` 由服务端或受控适配层生成、`started_at` 取服务端时钟、`attributes` 只由系统组件写入；请求结束必须 reset。PEP 来源校验的正式接管归 PR2。
10. **标识唯一性分层**：非空 Space id 全局唯一；`MemoryUnit.id` 只要求在完整 Scope 内唯一。
11. **Scope 位置参数兼容**：`space` 可为空但只能按关键字传入；旧位置参数顺序保持
   `Scope(org, user, agent, session)`。
12. **出站客户端 SSL 声明即生效**：LLM / ASR / Embedder / Reranker 统一接受
    `<prefix>_ssl_verify` / `<prefix>_ssl_ca_cert`（默认关闭）。`ssl_verify` 只决定是否
    接管信任锚，不负责开启加密——加密开关在 `base_url` 的 scheme。关闭时完全不干预
    客户端（`http://` 明文直连、`https://` 仍走 SDK 默认校验）；开启后 `base_url` 必须是
    `https://`、证书文件必须存在，否则在**装配阶段**报错。缺证书不报错而回落系统 CA，
    这是与 storage 侧唯一的矩阵差异（公网端点走公共 CA 属正常状态）。
13. **LockProvider 是基于租约的协调机制，不是共识算法**：租约到期、进程停顿超过租约、
    Redis 主从切换丢失未同步写入都会导致短暂双持。依赖方必须能容忍偶发互斥失效，或自备
    第二道防线（幂等键、唯一约束、乐观并发控制）。重入以 `asyncio.current_task()` 为身份
    边界，`create_task` 派生的子任务不视为重入；重入记账与租约有效性正交，持有权状态一律
    以 `LockHandle.lost` 为准。后端不可用时 fail-closed 抛 `BackendError`，不静默降级为无锁。
14. **四条层次轴正交**：`ContentLayers`/`DisclosureLevel` 表示同一 unit 的 L0/L1/L2 披露；
    多模态 CLM/ELM（`system_metadata["memory_level"]` + `provenance`）表示单媒体源构建粒度；
    `MemoryTier` 表示认知角色；`HierarchyRef` 表示跨 unit 的树结构包含。
    结构模型、纯校验、TIME 父节点构造与树遍历已接入。任一轴不得推导或代替另外三轴。
15. **树结构引用一致**：`kind` 与 `role` 必须同时设置或同时缺省；
   空 `HierarchyRef` 等价于未启用树结构。非空结构**不得成环**；同一 kind 下采用单父
   严格树；父 `child_ids` 与子 `parent_id` 双向一致且子列表不得重复。
   **结构边的 scope 规则（非五维全等）**：
   - **硬边界**：相连节点必须同 `org` 且同 `space`；禁止跨 org / 跨 space 的结构边
     （与 F03 租户隔离一致；跨 space 共享走 grant / shared space，不走树边）。
   - **细粒度可放宽**：`user` / `agent` / `session` **不要求**与父节点五维全等。
     因此「同 scope 连接」**不是**要求 `Scope(org, space, user, agent, session)` 全部一致。
   - **典型允许**：同 user 跨多个 session 建 TIME 树；同 org+space 下跨多个 user
     （及各自 session）建树——后者须 compose profile / 策略显式开启，默认关闭。
   - **引用可解析**：因 `MemoryUnit.id` 仅在完整 Scope 内唯一，当子（或父）与持有边的
     unit 完整 Scope 不完全相同时，边必须携带可定位的子/父 Scope（见下方
     `child_scopes` / `parent_scope`）；二者皆缺省时退化为「与本 unit 完整 Scope 相同」。
16. **层级区间有效**：`span_start`/`span_end` 必须同时为空或同时存在，存在时 `span_start <= span_end`，父区间覆盖直接子区间；参与树的 `HierarchyKind.TIME` 节点必须有完整区间。
    未挂树的 ACTIVE Snapshot 允许保存缺时叶提示，默认结构校验仍拒绝此类不完整节点。
17. **引用语义分离**：`provenance` 只表示演进来源，`supersedes`
    只表示版本替换，`hierarchy` 只表示结构包含；生命周期归 `LifecycleState`，结构修正状态归
    `HierarchyStatus`。
18. **Scope 保持固定的可变 dataclass 契约**：`Scope` 是跨模块公共结构，PR1/PR2/PR3
    接口固定后不得在实现 PR 中改成 frozen 或可哈希。安全组件不得跨信任边界复用传入的
    Scope 引用：认证器、凭据 Store 和请求上下文必须按需创建防御性副本/来源绑定，防止
    「签发 key 后改原 actor，使已签发身份跟着变」的跨请求污染。
19. **OpenAI 出站等待策略显式可配**：OpenAI 兼容 LLM、Embedder 与 `openai_transcription`
   ASR 必须显式传入
   有限 timeout 和重试上限；默认 `300` 秒、`0` 次 SDK 重试，TCP connect 固定 5 秒。
   `<prefix>_timeout` 必须是有限正数，`<prefix>_max_retries` 必须是不小于 0 的整数，
   非法值在装配阶段抛 `ValidationError`。ASR 对应 `asr_timeout` / `asr_max_retries`，
   同时用于探活和每个分片转写请求，不表示整段视频的总耗时上限。
   显式启用重试时采用 SDK 的退避策略，不保证配额恢复；本层不叠加长退避或并发限流。
20. **本地 BGE 模型不在运行时下载**：`bge_m3` 与 `bge_reranker` 的模型参数可以是
    已部署的本地目录，或只代表已经存在于 HuggingFace 本地缓存中的 repo id。实现必须
    通过本地目录解析后再交给底层模型库，并以 `local_files_only=True` 查缓存；缓存缺失、
    依赖缺失或模型加载失败统一报告 `BackendError`，不得通过设置运行时环境变量或在线回退来下载。

21. **SDK 运行日志接管范围**。SDK 接收从 `agent_memory` 和 `jiuwen_memory` 两个命名空间
    传播到分发器的运行日志，业务全局日志器和第三方库沿用原配置。输出前继续脱敏。业务日志
    处理器抛出的普通异常不能中断 SDK 操作，也不能阻止双路模式下的另一边输出。
    处理器由业务创建和关闭，关闭某个 SDK 实例不会关闭它。脱敏步骤发生普通异常时，
    应拒绝向 SDK 管理的输出分发该条记录并报告安全诊断，不能输出未确认脱敏的内容，也不能向业务冒泡。

## 接口契约

### 普通运行日志

创建 SDK 时，可以通过 `assemble()` / `assemble_runtime()` 的 `log_handler` 参数传入业务
日志处理器（`logging.Handler`）。同一进程中的 SDK 实例共用这套日志设置。处理器已有的
格式、日志级别限制和过滤条件继续生效；SDK 不负责关闭它。

双路输出时，每边拿到一份单独的日志记录（`LogRecord`），避免一边修改记录后影响另一边。
哪些数据会复制、哪些自定义对象仍会共用，以及重复初始化时怎样处理配置，见
[S02](S02-memory-api.md#sdk-运行日志接管)。配置字段和默认值见
[S08](S08-config.md#sdk-运行日志配置)。

业务和内置输出可分别设置正文正则；未配置时不过滤。规则在初始化时校验和编译，
匹配脱敏后、填入参数的正文，不改原记录的正文和参数。正则匹配使用在业务 Handler
处理前准备的内容，业务改写记录不能影响内置侧的筛选结果。规则错误不能静默忽略，
运行中的匹配异常按输出隔离。字段、继承与错误约定见 [S08](S08-config.md#两路独立的正文正则过滤)。

应用此前手工添加到 SDK 日志器的处理器会保留。不要把同一个处理器既手工添加，又通过
`log_handler` 传入，否则同一条日志会收到两次。

Trace 的 `log` / `memory_log` 实例省略 `params.log_file` 或设为 `null` 时，日志进入
这套 SDK 分发流程。指定文件路径时，Trace 通过自己的处理器写入专用文件，记录在专用
日志器处停止传播。专用文件与 `globals.log_file` 配置的 SDK 内置输出各自管理。

### Plugin（基类，`base.py`）

```python
class PluginType(str, Enum):
    TOKENIZER / CHUNKER / EMBEDDER / FEATURE_EXTRACTOR / LLM / ASR / NORMALIZER / RERANKER

class Plugin(ABC):
    def plugin_type(self) -> PluginType  # 自描述
    def health(self) -> None              # 存活探测
```

### Embedder（`embedder/base.py`）

向量化能力：文本 → 稠密向量。

| 方法 | 签名 | 语义 |
|------|------|------|
| `embed` | `(texts: list[str]) -> list[list[float]]` | 批量向量化：每条输入产出一个向量 |
| `dimension` | `() -> int` | 返回输出向量维度（须与目标向量索引一致） |
| `embed_query` | `(text: str) -> list[float]` | 单条便捷方法 |

内置实现 `http_json` 对每条文本发起一次 HTTPS POST，按输入顺序返回向量。每条文本的建连及重试、发送和完整响应读取共用一个 `embedder_timeout` 时限。每个实例最多接纳 8 条未完成请求（含排队和执行），满额时返回 `BackendError`。调用方超时后，仍在建连的任务在退出时才释放名额。构建与检索共用实例声明的结构化请求模板、响应路径和业务成功条件（见 [S08](S08-config.md)）。按照 [S09](S09-plugin-development.md) 声明查询和文档的外发地址。HTTP 状态须为 200，每条结果须为一个与配置维度匹配的有限数值向量。失败时中止该批，禁止静默补齐或截断。默认校验证书和主机名，受控测试可通过实例参数 `skip_tls_verify` 显式跳过两项校验并触发运行时警告。HTTPS 要求保持不变。

### Chunker（`chunker/base.py`）

内容切分能力。

| 方法 | 签名 | 语义 |
|------|------|------|
| `chunk` | `(text, unit_id="", metadata=None) -> list[Chunk]` | 将 text 切分为有序 chunk，每块带上 unit_id 与透传的 metadata |

### Tokenizer（`tokenizer/base.py`）

分词能力：文本 → token 序列。

| 方法 | 签名 | 语义 |
|------|------|------|
| `tokenize` | `(text: str) -> list[str]` | 将 text 分词为 token 列表 |
| `tokenize_batch` | `(texts: list[str]) -> list[list[str]]` | 批量分词 |

### Normalizer（`normalizer/base.py`）

规约投影能力：多模态 RawPayload → 可治理文本 content。

| 方法 | 签名 | 语义 |
|------|------|------|
| `normalize` | `(payload: RawPayload) -> str` | 从原始负载提取/翻译为可治理文本 |
| `modalities` | `() -> list[Modality]` | 返回本 normalizer 支持的模态类型 |
| `structured_modalities` | `() -> frozenset[Modality]` | 返回规约结果为**结构化中间产物**（给下游程序整体解析的包络）的模态子集；缺省实现返回空集，非抽象，既有实现无需改动 |
| `video_targets` | `() -> tuple[Normalizer, ...]` | 宿主配置装配用的共享视频目标枚举；缺省为空，video 返回自身，routing 汇总子目标。仅查已有实例，不为热更新创建新规约实例 |
| `ensure_normalizer_supports` | `(normalizer, modality) -> None` | 公共能力门禁；支持时返回 `None`，否则抛含 capability/value/component 的 `UnsupportedCapabilityError` |
| `ensure_structured_modalities_declared` | `(normalizer) -> frozenset[Modality]` | 装配期门禁：`structured_modalities()` 必须是 `modalities()` 的子集，否则抛 `ValidationError`；消费方（如 `SimpleIngestor`）构造时调用并缓存返回值 |

`modalities()` 是“是否支持该模态”的单一能力声明，不描述输入使用 `data` 还是 `uri`。
`structured_modalities()` 是“该模态的 content 能否被接入层按长度切分”的声明：命中的模态由
接入层整体交付（S01 第 7 条），未命中的视为整块纯文本投影可预切分。声明归生产该格式的
Normalizer——`VideoNormalizer` 声明 `VIDEO`（JSON 包络由 `VideoMemoryExtractor` 整体解析），
`PassthroughNormalizer` 走缺省空集；`RoutingNormalizer` 的声明与其 `normalize` 分派一致：显式
route 的模态取 delegate 的声明，其余取 fallback 的声明。
`RoutingNormalizer` 构造时必须校验每个显式 route key 属于其 delegate 的能力集合，矛盾时按
装配错误抛 `ValidationError`；运行时真实 payload 不受支持时抛
`UnsupportedCapabilityError`。HTTP 视频入口缺少视频 Normalizer 时使用同一能力错误，
缺少 video Evolver 仍按装配错误处理。

装配后缺少有效 Embedding 配置时，内置视频规约在处理媒体之前拒绝新输入并抛 `ValidationError`；
TEXT 等其他模态维持原有行为。视频的 VLM/ASR 客户端按单次 normalize 固定快照，
运行时更新只影响后续处理；Embedding 配置仍由启动装配决定，不随视频客户端热替换。

`PassthroughNormalizer` 只支持已经是 UTF-8 文本表示的 `TEXT` / `CODE`。CODE 表示调用方
已经提供源码文本，不读取源码文件；只有 TEXT 允许在无 data 时把 uri 字符串作为兼容文本
回退。DOCUMENT 需要专用解析型 Normalizer，`IMAGE` / `AUDIO` / `VIDEO` 也不得通过
passthrough。UTF-8 解码失败抛 `ValidationError`，不得泄漏为未归一的解码异常。

### FeatureExtractor（`feature_extractor/base.py`）

特征抽取能力：文本 → 结构化特征（关键词/命名实体/标签，不含稠密向量）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `extract` | `(text: str) -> FeatureSet` | 从 text 抽取结构化特征 |
| `extract_batch` | `(texts: list[str]) -> list[FeatureSet]` | 批量抽取 |

### LLM（`llm/base.py`）

调用方可通过 `chat_usage` 在单次请求上下文中绑定 `ChatUsage`。OpenAI 兼容实现只回填服务提供的输入输出 token 数和白名单内的结束原因，缺失值为空，不改变 `chat` 返回文本的约定。后台任务通过 `current_job_id` 在独立上下文关联调用记录，结束时恢复上层上下文。

大模型调用能力（vLLM 部署 / OpenAI 兼容 chat 后端）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `chat` | `(messages: list[ChatMessage], **options) -> str` | 执行一次对话补全，返回助手回复文本 |
| `generate` | `(prompt: str, **options) -> str` | 单 prompt 便捷方法 |

`LLM` 的具名配置通过 `target` 选择 Provider Adapter，`params` 只由该 Adapter
解释。通用 Adapter 不得默认发送其他厂商的扩展字段，业务算子不得硬编码
`extra_body` 等厂商专属请求字段；健康检查与正常
`chat` 必须使用同一套 Provider 请求选项。

`ChatMessage.content` 支持纯文本 `str` 或 OpenAI-compatible 的多模态 parts
`list[dict[str, Any]]`；文本模型和视觉模型可装配为不同的具名 LLM 实例。

DashScope Adapter 的 `params.enable_thinking` 由 Adapter 转换为
`extra_body.enable_thinking`，缺省为 `false`；通用 OpenAI Adapter 不按 base URL
猜测厂商，也不自动注入该字段。

OpenAI 兼容模型的连接失败和上游 HTTP 失败转换为 `LLMServiceError`，HTTP 入口
返回 502 并提供安全原因（连接失败、鉴权失败、限流或上游状态码）；不返回响应正文、
请求内容、密钥或服务地址。SDK 响应校验及其余 API 异常同样转换为服务错误，
使用固定的响应异常提示，原始异常只保留在异常链中。`LLMTimeoutError` 在 HTTP 入口返回 504。

`LLMServiceError.retryable` 统一描述重试分类：连接故障、408、409、429 和 5xx 为 true；
其他状态及响应校验异常为 false。构建层按该属性决定是否继续原有有限重试，HTTP
错误包的 `retryable` 读取同一属性。仅有错误名称而无原异常信息时保守返回 false；
超时保持不可重试。此标记不增加重试次数，也不要求调用方自动重放写入。

空 `choices` 或正文为 `None`、空串、纯空白时，使用 `LLMServiceError` 并标记
`empty_response=True`、`retryable=True`，不交给业务层解析为参数错误。统一重试入口
在总预算内最多额外重试一次。仅当本次失败为空响应，且空响应重试机会或总尝试次数
已耗尽时，将同一异常的 `retryable` 置为 false，固定提示
`Memory model service returned an empty response; automatic retries have ended.`，
HTTP 返回 502。该限制不改变连接、限流、上游 5xx 的原重试分类，也不改变 SDK 的
`llm_max_retries`。有效文本 `"[]"` 不是空响应，抽取无新增事实时正常成功。
异常的 `empty_content=True` 仅表示存在 choice 但正文为空，缺失 choices 时为 false。
经验抽取可据此保留“空正文表示无候选”的语义；该标记不改变普通调用的重试分类，
也不扩展 HTTP 错误包字段。

**超时契约**：Adapter 必须把自家 SDK 的超时异常转换为 `common.errors.LLMTimeoutError`
（或内建 `TimeoutError` 子类）后抛出，原始异常挂 `__cause__` 保留定位信息。消费方据此
统一「超时不重试」——超时是确定性失败，重试只会把单次超时放大为 N×timeout；消费侧不得
依赖具体 SDK 异常类名识别超时（换用其它合法 LLM 插件后同类超时必须同样被识别）。

#### Anthropic 文本模型

现有 OpenAI 兼容后端和 DashScope 保留各自的入口。`anthropic` 通过可选的官方 SDK 处理非流式文本消息。Anthropic Messages 仅接受系统、用户和助手文本，至少包含一条非系统消息。只有原始停止原因为 `end_turn` 或 `stop_sequence` 的非空文本才可交付。截断、拒答和缺失结束原因映射为响应错误。装配和扩展边界见 [F14](../features/common/F14-anthropic-messages.md)。

认证凭据只来自当次请求绑定的 `llm_api_key`。默认沿用 SDK 认证头。实例选择 `x_api_key`
时，探活、业务调用及重试均只发送单个 `X-Api-Key`，遇到缺失、冲突或不匹配的认证头时拒绝发送。
SDK 的 `ANTHROPIC_CUSTOM_HEADERS` 禁止认证、协议版本和传输控制字段，拒绝重复及非法头。
加载 SDK 前和每次调用前都要检查进程级附加头。存在附加头时必须显式配置 HTTPS 网关，
且不得通过晚绑定切换主机、端口或路径。探活与业务请求走同一客户端创建路径。

实例可通过 `params.llm_headers_env` 配置[附加头](../features/common/F15-llm-gateway-headers.md)。
实例和进程级附加头遵循相同的保留字段规则，两者不得重名。调用参数不能覆盖实例头，换址须重新装配。

模型请求和健康检查默认校验证书与主机名。实例为受控测试显式跳过校验时，
必须指定 HTTPS 网关，发出告警，禁止与自定义 CA 同用。地址改变时须重新装配。

### Reranker（`reranker/base.py`）

重排能力：cross-encoder 精排 + 可选语义去重/冲突消解（F10-llm-reranker）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `rerank` | `(query: str, units: list[MemoryUnit]) -> list[float]` | 对每条 `MemoryUnit` 计算与 query 的相关性得分（顺序与输入一致）；实现可消费 `unit.content / tier / temporal / tags / entities / provenance` 等字段 |
| `rerank_texts` | `(query: str, texts: list[str]) -> list[float]` | `str` 入参的兼容入口（非抽象）：把每个 text 包成空 `MemoryUnit` 再调 `rerank` |
| `resolve` | `(query: str, units: list[MemoryUnit], scores: list[float] | None = None) -> RerankResolution` | 可选语义去重 + 冲突消解（非抽象）：默认 `keep_all`，仅 LLM 档覆写；`scores` 供调用方复用精排已算好的相关性分，避免重复打分 |

数据结构（与 Reranker 契约同处 `reranker/base.py`）：

- `RerankResolution`：`kept_indices`（保留的输入下标，稳定子序列）+ `duplicates`（`DuplicateGroup` 列表）+ `conflict_dropped`（冲突丢弃下标）；`keep_all(n)` 类方法构造全保留默认结果。
- `DuplicateGroup`：重复簇的 `representative`（保留下标）+ `dropped`（被去重下标）。

`kept_indices` 只做选择不合成内容——每个保留下标仍指向真源 `MemoryUnit`，`unit_id` ↔ 真源对应不断裂。

### AuditLogger（`audit/base.py`）

审计日志。

| 方法 | 签名 | 语义 |
|------|------|------|
| `record` | `(event: AuditEvent) -> None` | 写入一条审计事件 |
| `query` | `(filters: dict[str, str], limit=100) -> list[AuditEvent]` | 按 `action` / `layer` / `decision` / `target_id` / `actor_org` / `actor_space` / `actor_user` / `actor_agent` / `actor_session` / `target_org` / `target_space` / `target_user` / `target_agent` / `target_session` / `occurred_after` / `occurred_before` 检索审计留痕 |

治理层通过 `Governor.audit(filters, limit)` 提供对外查询入口；`AuditLogger.query(...)` 是控制层消费审计后端的内部接口，不直接暴露为用户 API。

基类**不**附带完整性方法（`verify_integrity` / `get_chain_head` 等一律不加）：完整性是
opt-in 的 `audit_integrity` 能力（见上文安全域契约表），经 `ProtectedAuditLogger`
（`audit/protected_audit_logger.py`，record 委派完整性 provider、query 透传）叠加，
不往公共基类塞默认空实现形成 fail-open 契约。wrapper 构造时要求
`provider.chain_store() is audit_logger`，以对象 identity 强制“记链与查询同一存储”的
不变量，不能只依赖具名配置或注释。

### CryptographyProvider（`security/cryptography/base.py`）

数据保护横切接口。调用方以 bytes 为边界接入：写入持久化字节前调用 `encrypt`，读取持久化字节后调用 `decrypt`。接口只表达数据保护能力，不绑定 `MemoryUnit` 序列化、不绑定 KV 后端、不决定是否启用加密。

| 方法 | 签名 | 语义 |
|------|------|------|
| `encrypt` | `(plaintext: bytes, *, context: CryptoContext, aad: bytes = b"") -> bytes` | 加密明文字节，结合 scope / purpose / object_id / 格式版本与 AAD 做租户隔离和完整性保护 |
| `decrypt` | `(ciphertext: bytes, *, context: CryptoContext, aad: bytes = b"") -> bytes` | 解密密文字节并校验完整性；失败一律抛错，绝不返回原始 bytes |
| `health` | `() -> None` | 存活探测；默认返回 `None`，具体实现可覆盖并抛出健康检查异常 |

`context` 是**必填 keyword 参数**：AAD 绑定的隔离维度不能靠调用方"忘了传"退化成无绑定。

密钥一律经 `KeyProvider`（`security/cryptography/key_provider.py`，`TOP_NAME` 为
`key_provider`）取得，实现不得自己读环境变量或配置文件里的根密钥。

`CryptographyProducer.TOP_NAME` 为 `cryptography`。具体 provider 的实现列表、target 名与
私有配置参数归 `jiuwen_memory/common/AGENTS.md` 与对应 feature 文档记录；本 spec 只固化
接口、上下文和错误语义，安全侧的装配不变量见 S10。

### LockProvider（`lock/lock.py`）

跨实例互斥横切接口，**本层唯一的异步契约**。只交付互斥原语，不在任何业务路径上加锁；
在哪些临界区取锁、锁多大范围由各消费方自行论证。

| 方法 | 签名 | 语义 |
|------|------|------|
| `build_key` | `(scope: Scope, name: str) -> str` | 拼锁键 `am:lock:v1:v2/:{五段 scope}:{name}`（`v2/` 为 scope 命名空间版本分量，含 `/` 以与旧编码键空间结构上不相交）；`name` 为空报 `ValidationError` |
| `default_lease_ms` | 只读属性 `int` | 获取锁未传 `lease_ms` 时所用的默认租期（毫秒），不表示当前锁的剩余时间 |
| `acquire` | `(scope, name, *, lease_ms=None, wait_timeout_ms=None) -> LockHandle` | 有界等待获取；超时抛 `LockTimeoutError`，`wait_timeout_ms=0` 表示只试一次 |
| `release` | `(handle: LockHandle) -> None` | 按 token 做 CAS 释放；重入时只递减计数 |
| `renew` | `(handle, *, lease_ms=None) -> bool` | 按 token 做 CAS 续期；`False` 表示已失去持有权 |
| `guard` | `(scope, name, **kwargs) -> AsyncContextManager[LockHandle]` | 获取 / 自动续期 / 释放的组合，推荐入口 |
| `health` | `() -> None` | 存活探测；异步，与其余组件的同步 `health()` 不一致 |
| `mutex_scope` | property -> `MutexScope` | 声明的互斥范围：`PROCESS`（进程内）/ `CROSS_INSTANCE`（跨实例）。装配层据此拒绝「声明多实例却用进程内锁」；实现不得谎报 |
| `open_connection` | `() -> None` | 常驻循环的所有者在操作循环上显式保留连接，重复调用幂等；无需维护连接的实现可沿用缺省空操作 |
| `close_connection` | `() -> None` | 在所属循环上释放保留的连接池。空闲池的显式关闭错误透传；若仍有借用者，由最后一个借用者退出时自动关闭 |

`is_distributed` 声明锁是否由共享后端提供。Redis 为 True，进程内实现为 False。

Redis 锁的 `params.redis_lua=off` 使释放和续租均使用 WATCH 事务，保留 owner token 校验，全程不发 EVAL、EVALSHA 或 SCRIPT 命令。默认 `on` 优先使用 Lua；只有脚本执行命令被明确禁用，才为该客户端切换到事务路径。无 Lua 模式支持 Redis 7.0 及以上的单节点客户端部署。

锁客户端须确认同一连接已进入事务后再发送释放或续期命令。按原始字节比较 token。所有者已变更或锁已到期时，释放为空操作，续租返回 False。WATCH 冲突后须重新核对所有者，单纯的 TTL 变更仍可能属于同一持有者。重试耗尽、权限不足和网络故障抛出后端错误；请求发出后丢失响应时，不能推断释放或续期的结果。详见[Redis 无 Lua 兼容](../features/storage/F13-redis-no-lua-compat.md)。

`LockProducer.TOP_NAME` 为 `lock`，**不设默认实现**——消费方必须显式配置，避免漏配时
静默退化成不跨实例的单机锁。内核基线 `config/defaults.py` 显式声明 `lock.default: memory`
（单进程基线）；多实例部署必须覆盖为 `redis`。进程内实现的全部读改写须跨线程/跨事件循环
原子。共享 Redis 锁 provider 也须支持来自不同事件循环的请求。连接池的 I/O 和关闭均在归属循环完成。
Redis 锁连接池自动关闭时，普通关闭错误记告警，保留锁操作的原结果或异常；协程取消继续传播。
直接访问 `RedisLockProvider.client` 时，首次在运行中的事件循环访问即绑定原始客户端；I/O 和关闭须在该循环执行。同步访问仅用于配置检查。

### TraceCollector（横切 Factory 插件）

TraceCollector 不继承 Plugin、不进入 PluginType。TraceProducer 继承 Factory，命名空间
为 `trace`，支持 register / build / build_named / dep；应用在装配前 import 外部插件注册。
YAML 只选择注册 target，不导入任意 Python 类。请求数据存于框架 ContextVar 容器，
共享插件持有配置与线程安全 sink；record 定义输出，buffers 控制响应调用树，enabled
控制是否采集。可选 close() 在 runtime 后台收尾后调用，必须幂等。

| 接口 | 语义 |
|---|---|
| `trace_event(component, stage, data, *, level=INFO, projection=None)` | 新增事件；data 为 Mapping 或零参数 callable，过滤后才求值；projection 为检索独立阶段字段 |
| `trace_span(component, stage, data=None, *, level=INFO)` | 建立父子区间并计时，异常只记录类型名 |
| `traced(stage, component=None, *, level=INFO)` | 同步/异步方法 span 装饰器 |
| `trace_annotate(data, *, level=INFO)` | 合并当前 span 数据，不创建事件 |
| `trace_enabled(level=INFO)` | 在昂贵数据构造前判断本次执行是否采集 |
| `begin_trace(target=None, trace_id=None, *, level=None, collector=None, limits=None)` | target 与 collector 互斥；显式完整插件实例优先；返回 opaque TraceToken |
| `end_trace(token)` | 同 context 配对关闭并恢复外层容器/策略，返回通用快照或 {} |
| `configure_default(collector, *, limits=None)` | 进程内显式调用的缺省策略 |
| `noop_collector()` | 返回禁用采集的 TraceCollector；不读取配置、不依赖插件注册，供未装配时屏蔽外层作用域 |
| `parse_trace_spec(spec)` | 解析 `<target>[:<level>]`；空 target 沿用默认 |
| `capture_trace()` | 局部捕获独立阶段字段；复用执行 ID/预算；不改变通用输出选择 |
| `begin_api_trace(api, target=None, *, level=None)` | 选择绑定本 API 的默认/具名策略；Access 从 jiuwen_memory.api 获取 |

详细程度为 `simple < info < debug`，默认 info。simple 记录关键计数、通道和耗时；info
增加阶段、路径及策略/降级原因；debug 增加请求、改写、抽取、召回语法与候选结果明细。
高级别包含低级别。过滤先于数据复制与惰性求值；被过滤 span 的符合级别子事件挂在外层。
info 节点省略 level，simple/debug 节点显式携带 level。异常文本和凭证不得作为普通数据写入。

record(trace_id, path, data, level) 在事件记录时及 span 退出时调用，path 是根到节点的
组件.阶段，以 / 连接；span 带 cost_ms 和可选 error 类型名。内置输出为 noop / memory /
log / memory_log；组合名称从 both 迁移，不保留别名。日志一律按 logger.INFO 写出，
trace 详细程度放在行内；普通统一日志的 handler 仍可过滤 INFO。
内置日志 sink 对查询、正文、过滤值、抽取结果等字段加现有隐私标记，不改变内存视图；
自定义插件负责其输出的隐私处理。自定义 record 故障仍传播，未引入吞错策略。

请求顶层 extensions.trace 在参数校验前复制并剥离，其余扩展继续校验。覆盖先匹配当前
API 的具名 trace 实例（保留完整 params），再按已注册 target 构建；不改变鉴权/路由。
显式级别 > 实例 params.level > info，params.level 不回退 globals。
API/执行器策略按装配绑定；显式 begin_trace() 缺省使用最近成功装配的进程默认值。
快照包含 trace_id / spans / 可选 dropped；字典响应加 trace，其余响应有快照时包为
result + trace；血缘 trace 动词不附过程快照。错误附带保持既有 surface 契约。

#### trajectory 与执行预算

保留 with_trajectory 与 TrajectoryStep。common 不依赖 retrieval；检索使用显式投影字段
stage / channel / candidate_count / 原精度 cost_ms / 独立 detail，不能从摊平 data 反推。
noop/log 可临时捕获阶段记录，不启用额外通用响应或 debug 明细。局部结束不关闭外层，
同名阶段逐条保留，分支与跨空间结果按兼容编排顺序组合。API search 覆盖延迟展开与
跨空间的完整预算，直接 Retriever 调用也建立捕获边界。

| 服务端配置 | 默认 | null |
|---|---|---|
| globals.trace_max_nodes | 128 | 不限制内存节点 |
| globals.trace_max_value_chars | 256 | 不截断数据字符串 |
| globals.trace_max_depth | 4 | 不替换深层容器 |

非 null 必须为严格正整数，bool/0/负数/小数/字符串装配期拒绝。策略在执行开始时固定，
target 覆盖不绕过限制。限制只裁剪数据，不改 component/stage/channel 等协议字段。
节点超限计数 dropped，trajectory 末尾增加 trace_truncated 步骤，detail 为
reason=max_nodes 与 dropped 字符串；同一次组合捕获只汇总一次。字符串追加
...[truncated]，深容器用类型标记替换。节点限制不限制日志行数，无总字节预算。
线程池逐次复制 context；容器计数/挂载/收尾使用锁，已关闭容器与局部捕获拒绝延迟写入。

#### 后台与文件生命周期

globals.trace_jobs.types[task_type] > globals.trace_jobs.default > trace.default；引用值必须
是已配置 trace 实例，显式 noop 不回退。Job.trace_type 显式声明稳定策略键，默认 default，
内置 evolve / middle_to_long / dreaming，摄入入口使用 ingest。实际执行入口建独立作用域，
不继承在线请求覆盖。trace ID 为固定维度与 job_id 的百分号编码拼接：
job|org=...|space=...|user=...|agent=...|session=...|job_id=...。
Job.run 根节点带 task_type / job_id / execution_id / parent_job_id、执行状态及耗时，
成功、失败、取消均收尾。memory 快照内部释放，不扩展 JobInfo。

log / memory_log 的 params.log_file 省略/null 时沿用统一日志；非空路径装配期创建并验证。
noop/memory 拒绝 log_file。专用文件使用 agent_memory 命名空间、统一格式和隐私 filter，
不向默认 sink 传播；同路径 handler 按引用共享，不同实例保持各自参数。runtime 在后台
屏障后关闭资源，失败装配回滚新建资源；end_trace 不关闭文件。文件为 UTF-8 追加。
设计、取舍、插件示例和限制见 [F11](../features/common/F11-new-trace.md)。

### 安全域契约（`security/`）

F04 安全能力总纲对应的契约层（认证 / 密码学 / 保护 / 授权 / 审计完整性 / Runtime 与公共安全值对象）。
认证 / 密码学 / 保护 / 授权已实装并接入 Server lifecycle；审计完整性已有可选的链式实现。
现有安全能力与部署边界见 F04；公开接口及插件协作契约见 S10。

| 子包/模块 | 契约 | 语义 |
|---|---|---|
| `security/types.py` | `Credentials` / `AuthContext` / `RequestSecurityContext` / `CryptoContext` / `Grant` / `Action` / `Role` / `Surface` | 协议无关的公共安全值对象与身份传播原语；`RequestSecurityContext` 是 `MemoryAPI` 公开方法的显式安全输入（PR1 已切到 `security=` 签名） |
| `security/request_context.py` | `new_request_context` / `internal_context` | `RequestSecurityContext` 的受控构造入口（见不变量 9）；认证中间件已走该入口，PR2 PEP 来源校验及进程内显式上下文已启用。`internal_context` 的 authenticator 必填，进程内直连不得自述身份 |
| `security/authentication/` | `Authenticator` / `PrincipalKeyStore` / `CredentialStatusRegistry` | 认证：凭据 -> `AuthContext`；key 真源与凭据状态 |
| `security/authorization/` | `Authorizer` / `RoutingFieldsProvider` / `GrantStore` / `DelegationStore` / `scope_covers` | 授权判定契约与授权真源（PR2 实装）；两代授权接口共享路由字段 capability；`grant_id` 是存储主键，撤销按 ID 且软撤销 |
| `security/capabilities.py` | 增量公开能力协议与 `SecurityResourceOwner` | 管理原子性、来源/空间/入口路由声明、拥有或借用的安全依赖和显式共享生命周期；旧 ABC 抽象方法集合不变，详细约束见 S10 |
| `security/cryptography/` | `CryptographyProvider` / `KeyProvider` | 密码学能力与密钥提供方 |
| `security/protection/` | `RateLimiter` / `WorkloadGuard` / `BindingPolicy` | 入口限流、昂贵操作并发预算与绑定策略 |
| `security/audit_integrity/` | `AuditIntegrityProvider` / `ChainedAuditStore` / `AuditAnchor` / `AnchorStatus` / `Proof` / `AuditVerificationLimits` / `AuditVerificationResult` | 审计链完整性契约（PR3）：链式 HMAC 证明、六布尔 `ChainStoreCapability` 行为声明与有界流式验证；`AnchorStatus` 固定锚点核对取值域并与 `AnchorState.checked` 交叉校验；`read_stable_snapshot(after_sequence)` 原子取得增量 checkpoint 与固定链头，`scan(..., through_sequence=快照链头)` 排除并发追加；可信 limits 与代码硬上限共同限制单页读取和 samples；`AuditLogger` 基类不加完整性默认方法，capability 不从 target 名推断 |
| `security/runtime.py` | `SecurityRuntime` | 跨能力装配根（authenticator / protection / authorizer 必填、crypto 与 audit_integrity 为可选装配位并纳入健康检查；PR2 默认装配真实 `StandardAuthorizer`，test-only authorizer 在生产装配期拒绝） |
| `security/legacy.py` | （已删除） | 原为 PR1→PR2 过渡桥 `legacy_request_context`：把调用方手上的 `Scope` 包成 `RequestSecurityContext`，属身份自述。PR2 已切换 `dispatch` 与全部进程内调用方到显式 `security=` / `internal_context(authenticator)` 并删除该文件——身份改由认证器产出，`Scope` 只作操作目标 |

`Grant` 保留旧公共构造形状：调用方只传 `grantor` / `grantee` / `actions` 即可，
`grant_id` 默认留空并由目标管理面服务生成。`actions` 在构造时统一冻结为
`frozenset[Action]`；传入非 `Action` 成员必须立即抛 `TypeError`，不得将错误延迟到
`GrantStore`。

配套的 bootstrap 接缝：`jiuwen_memory_entry/core/auth_middleware.py` 的
`authenticated(..., surface=None) -> Iterator[RequestSecurityContext]`（限流 ->
并发预算 -> 认证 -> 构造请求上下文）与
`jiuwen_memory_entry/mcp_server/transport_security.py` 的 `credentials_for_transport(...)`
（stdio 环境变量 / Streamable HTTP 逐请求提取，缺 Request Context fail-closed）。

## 数据结构

### 核心类型（`type_def/memory.py`）

| 类型 | 关键字段 | 语义 |
|------|----------|------|
| `MemoryUnit` | id / scope / tier / layers / segments / source_ref / temporal / provenance / supersedes / tags / system_metadata / user_metadata / lifecycle / entities / vectors / hierarchy / tree_memory | 记忆单元；id 在完整 Scope 内唯一；`content` / `assets` / `source` 是从 `segments` 折叠得到的只读视图；`vectors` 为 chunk 级向量投影（构建期按 Chunker+Embedder 管线填充，随本体经 Storage 领域接口下传，见 F06-unified-index-builder）。`hierarchy` 与 `tree_memory` 见下文“树结构” |
| `ContentLayers` | l0 / l1 | 分层披露标注（l0=50-100 字概要、l1=200-500 字要点 overview）；默认空串，extractor 对超阈 content 产出 |
| `Segment` | content / assets / source | 内容段；文本投影、原模态资产引用和来源模态一一对应 |
| `Temporal` | t_event / t_ingest / t_valid / t_invalid / t_message | 事件、摄入、有效期与消息时间字段 |
| `ChunkVector` | id / seq / vector | 与 Chunk 对齐的 chunk 级向量投影 |
| `Relation` | source_id / target_id / relation / score / metadata | 关联关系 |
| `Scope` | org / space / user / agent / session | 作用域（可变 dataclass，保持固定公共契约）；非空 `space` 是全局唯一逻辑隔离标识，空值为兼容域且该字段为 keyword-only；安全边界不得复用不可信调用方持有的同一对象 |
| `Context` | scope / extensions | API 调用上下文；`max_tokens` 通过 extensions 的约定键传入并在 API 边界解析，不是 Context 字段 |
| `Entity` | text / type / score | 实体 |
| `FeatureSet` | keywords / entities / labels | 特征集合 |
| `Chunk` | id / unit_id / seq / text / start / end / token_count / metadata | 切分块 |
| `ChatMessage` | role / content | LLM 对话消息；content 为文本或多模态 parts |
| `RawPayload` | id / scope / modality / data / uri / system_metadata / user_metadata / occurred_at / assets | 原始负载；`assets` 只承载待 Ingestor 映射的资产引用，不规定产出数量或 Segment 位置 |
| `FilterClause` | field / op / value | 原子过滤谓词；`EQ` / `IN` 正向匹配标量，`CONTAINS` 匹配数组成员，`NE` / `NOT_IN` 分别取反。内置字段白名单（`filter.py` `_BUILTIN_FIELDS`）含 `t_ingest`（摄入时间，epoch 毫秒，恒非空；2026-09-15 入册，dreaming 时间窗下推依赖，见 F13-dreaming.md D5） |
| `FilterGroup` | logic / children | AND / OR / NOT 逻辑节点 |
| `FilterExpr` | FilterClause \| FilterGroup | 跨 API、检索和存储层的过滤树 |
| `matches_filter_value` | `(object, FilterClause) -> bool` | 真源与内存索引共用的标量/数组/缺值比较 |
| `matches_memory_unit` | `(MemoryUnit, FilterExpr \| None) -> bool` | retrieval 真源复核和 KV list 共用的 MemoryUnit 字段投影与过滤求值 |
| `AuditEvent` | id / actor / target / action / target_id / layer / decision / occurred_at / detail | 审计事件；`actor` 与 `target` 均为 Scope，支持 actor_* 与 target_* 字段过滤；`detail` 可承载 `acting_user` / `role` / `credential_id` / `auth_method` 等认证审计字段 |

### 安全类型（`security/types.py`）

请求身份与加密上下文归安全域，不再住 `type_def/`——`type_def` 是被所有层 import 的
基础类型，安全类型放进去会让「谁能改身份」的边界消失。字段语义与不变量见 S10。

| 类型 | 关键字段 | 语义 |
|------|----------|------|
| `AuthContext` | actor / role / credential_type / credential_id / auth_method / credential_issuer / credential_status_required / authenticated_at / expires_at / delegation_id | 认证层产出的可信身份（`frozen=True`）；认证只回答「你是谁」——故意**不带** `acting_user` 之类的授权结果字段，委托由 `delegation_id` 携带服务端已验证的标识、由 `Authorizer` 回 `DelegationStore` 复核；`credential_issuer` 与撤销 capability 属 PR1 |
| `RequestSecurityContext` | auth / request_id / peer / surface / started_at / attributes | 把可信身份绑定到一次具体请求；公开 `MemoryAPI` 签名与 `dispatch` 均已切到 `security: RequestSecurityContext` 必填，进程内调用方经 `internal_context(authenticator)` 受控构造 |
| `CryptoContext` | scope / purpose / object_id / format_version / metadata | 一次加解密调用的安全上下文；前四项进 AAD |
| `Credentials` | api_key / headers / peer_address | 认证输入的原始凭据材料（`repr` 不打印敏感字段） |
| `Role` / `Surface` | 见 S10 | 服务端角色注册表与接入形态枚举 |

### 枚举（`type_def/memory.py`）

| 枚举 | 值 |
|------|------|
| `Modality` | TEXT / IMAGE / AUDIO / VIDEO / CODE / DOCUMENT |
| `LifecycleState` | ACTIVE / SUPERSEDED / ARCHIVED / FORGOTTEN |
| `ImportanceCategory` | IDENTITY / RULE / PREFERENCE / KNOWLEDGE / RELATION / DEFAULT / TRANSIENT（默认重要度类别；配置表可扩展自定义类别字符串，不强制枚举校验） |

`HierarchyKind`、`HierarchyRole` 和 `HierarchyStatus` 只在下节定义一次，
避免摘要表与精确枚举并存后发生漂移。

### 树结构

```python
class HierarchyKind(str, Enum):
    TIME = "time"
    TOPIC = "topic"
    DIRECTORY = "directory"
    CLUSTER = "cluster"
    CUSTOM = "custom"

class HierarchyRole(str, Enum):
    SNAPSHOT = "snapshot"
    TIME_SPAN = "time_span"
    SCENE = "scene"
    EVENT = "event"
    PROFILE = "profile"  # 画像组织角色；不进入 TIME 主树边，见下文
    ROOT = "root"
    NODE = "node"
```

`HierarchyRole.PROFILE` 表示画像类组织角色：产出的是独立 `MemoryUnit`（常建议
`MemoryTier.CORE`），**不**通过 TIME 的 `parent_id`/`child_ids` 与
snapshot/time_span/scene/event 互挂；TIME 主树角色仍是 snapshot→time_span→scene→event。
若用 TOPIC/CUSTOM 组织画像，须单独立项，不得把 TIME 节点挂为 profile 的结构子。

```python
class HierarchyStatus(str, Enum):
    ACTIVE = "active"
    DISMISSED = "dismissed"

@dataclass
class HierarchyRef:
    kind: HierarchyKind | None = None
    role: HierarchyRole | None = None
    parent_id: str = ""
    child_ids: list[str] = field(default_factory=list)
    # 与 child_ids 等长；空列表表示全部子节点与本 unit 完整 Scope 相同（兼容旧语义）。
    # 非空时 child_scopes[i] 为 child_ids[i] 的驻留 Scope，且必须与本 unit 同 org+space。
    child_scopes: list[Scope] = field(default_factory=list)
    # None 表示 parent 与本 unit 完整 Scope 相同；非空时必须同 org+space。
    parent_scope: Scope | None = None
    span_start: datetime | None = None
    span_end: datetime | None = None
    ordinal: int = 0
    status: HierarchyStatus = HierarchyStatus.ACTIVE

# MemoryUnit 末尾追加字段，保留已有位置参数顺序
hierarchy: HierarchyRef = field(default_factory=HierarchyRef)
tree_memory: TreeMemoryData | None = None
```

`HierarchyStatus` 只描述结构节点有效或被结构修正排除，不包含
`ARCHIVED`/`FORGOTTEN`；归档、遗忘与版本失效继续由 `LifecycleState` 表达。
`parent_id=""` 表示根或尚未挂接，`child_ids` 是直接子节点的稳定有序列表，
`ordinal` 是同一父节点下的排序提示。非 TIME kind 可以不声明区间；一旦声明，仍须满足
成对、顺序和父覆盖约束。TIME 的区间是结构覆盖范围，不替代
`MemoryUnit.temporal` 的双时间，也不替代 `RecallChannel.TEMPORAL` 的召回过滤。

`validate_ref` 与 `validate_tree` 提供无副作用校验；消费边界须在使用结构前调用。
`is_incomplete_snapshot(ref)` 仅识别 TIME/Snapshot、ACTIVE、无任何父子引用且缺少一个
或两个时间端点的形态，不能证明没有外部父引用。`validate_ref` 的关键字参数
`allow_incomplete_snapshot=False` 默认严格；显式启用时仅允许该形态的时间缺失，
仍校验已有端点为 datetime，不补齐或转换时间。`validate_tree` 始终使用默认严格校验。
`validate_tree` 先校验全部字段，再检查非空结构；集合外引用仍校验身份和边界，
仅跳过依赖外部节点内容的双向边、环与覆盖核对。默认允许跨 session，
非空 user/agent 不同须显式设置 `allow_cross_user=True`；org/space 始终不可跨。
时间比较按 UTC（朴素时间亦按 UTC），保留微秒精度。

校验不变量：

- 所有父子引用必须解析到**同 org + 同 space** 的 `MemoryUnit`；禁止跨 org / 跨 space
  结构边；禁止自环、祖先环。
- `user` / `agent` / `session` 允许按 compose profile 与本 unit 不同；此时必须用
  `child_scopes` / `parent_scope` 唯一定位，不得只靠裸 id 在错误命名空间里点读。
- `child_scopes` 为空时，每个 `child_ids[i]` 在本 unit 的完整 Scope 下解析；非空时
  `len(child_scopes) == len(child_ids)`，且每个 `child_scopes[i]` 与本 unit 同 org+space。
- 同一 kind 下每个节点最多一个非空 `parent_id`；当前契约不支持同 kind 多父。
- 对每条边 `P -> C`，`C.parent_id == P.id` 当且仅当 `C.id` 在 `P.child_ids` 中；若使用
  scope 覆盖，则 `C` 侧 `parent_scope`（或缺省的本 unit scope）必须与 `P` 的驻留 Scope 一致。
- 子引用以完整 Scope + id 去重，同名 id 可驻留不同 Scope；TIME 的构建顺序约定按区间起点或事件时间，其他 kind 按 `ordinal`
  与领域稳定顺序排序。
- 空结构定义为 `kind is None and role is None`；此时 `parent_id=""`、`child_ids=[]`、
  `child_scopes=[]`、`parent_scope is None`，且不得携带非空父子 id 或 span。旧数据没有
  `hierarchy` 时读取为空结构。
- `provenance`、`supersedes`、`hierarchy` 不互相回填；披露级、多模态粒度、tier 与
  hierarchy 也不互相推导。

单父限制是本 spec 当前有效的目标契约。未来若引入同 kind 多父，必须先修订本契约和
编解码/存储模型，再按
[F08-memory-tree.md](../features/common/F08-memory-tree.md) 的独立边存储
迁移条件更新实现；在此之前，多父输入必须被拒绝。

### metadata 保留键与瞬态键（`type_def/memory.py`）

`KERNEL_SYSTEM_METADATA_KEYS` 是内核占用的键名清单，写入路径据此拒绝调用方经 `system_metadata` 入参使用其中任何一个；`TRANSIENT_SYSTEM_METADATA_KEYS` 中的键只在内存中传递，编解码器序列化时剥除、不落盘。两者的作用域都是 `system_metadata`——`user_metadata` 不受这两份清单约束。

`system_metadata` 的派生语义键常量同处定义：`ORIGIN_KEY="origin"`，取值
`ORIGIN_ORIGINAL="original"`（原文）/ `ORIGIN_INFER="inferred"`（派生）；
`IMPORTANCE_KEY="importance"`，值为 [0,1] 两位小数浮点字符串，由类别经配置查表得出。
两键都不在不传播清单内，也不是内核保留键——调用方可显式传入，派生 unit 由产出算子
自行重写。

> control/F07 起：前者增六键——内核按调用方身份写入的两个作者标记键、判定算子写入的命中类别名（`memory_class`），以及三个后续阶段才写入、提前占位以防存量数据占用的溯源键；后者增判定上下文的透传键。此外，`is_credential`、`SYSTEM_T_VALID_KEY`（`"t_valid_is_system_default"`）与 `SYSTEM_T_EVENT_FROM_CONTENT_KEY`（`"t_event_from_content"`）均纳入 `KERNEL_SYSTEM_METADATA_KEYS` 与 `NON_PROPAGATED_SYSTEM_METADATA_KEYS`（均导出自 `common.type_def`）：`is_credential` 仅由内核抽取/合并/抽象/建树与文档同步/编辑兜底路径写入 `"true"`（外部入参禁止伪造或改写撤销隔离），并在 `memory_filter` 与所有检索/影子索引后端保持统一归一化语义：真值（布尔 `True` 或大小写/空白不敏感 `"true"`）归一为 `"true"`，非真值与缺失统一投影为 `None`/`NULL`（匹配 `NE`/`NOT_IN`、不匹配 `EQ`/`IN`）；`SYSTEM_T_VALID_KEY` 仅由内核在未指定 `patch.t_valid` 的版本替换、巩固合并及文档对齐编辑等路径以当前 UTC 时钟填充 `t_valid` 时写入 `"true"`，外部显式传入 `patch.t_valid` 时由 `apply_memory_patch` 清除，供去重 `time_context` 省略系统默认时钟、只向模型展示显式业务有效期；`SYSTEM_T_EVENT_FROM_CONTENT_KEY` 仅由 Ingestor 在 `t_event` 来自正文绝对日期推导时写入 `"true"`，`apply_memory_patch` 仅在实质改写正文且该标记存在时重推导 `t_event`（否则保留显式 `event_time` / 抽取器 / schema 时间锚），不向派生单元传播。两份清单均为扩充，条目结构与序列化版本不变。
>
> 其中作者主体是判定与检索谓词的判据，作者代理只是记录项。两者与全部收窄维标签键一律恒写入、取值为空也不省略键：过滤算子在字段缺失时的行为按算子而异，集合谓词判为不匹配即静默收窄，因此语义可预期的前提是键恒存在。判定标签键不是静态保留键，而是装配期由判定表配置解析得出的运行时集合。

### MemoryUnit 编解码（`type_def/memory_codec.py`）

真源 KVStore 存**字节**，`MemoryUnit` 对象只在写入（`dumps`）与产出结果（`loads`）两处出现。编解码与 `MemoryUnit` 同住 `common/type_def`，纯函数、无存储后端依赖。

- `dumps(unit) -> bytes`：`MemoryUnit` → JSON 字节，带 `_v` 版本号、枚举取 `.value`、时间取 isoformat。字段含 `segments`、`layers`（`{l0, l1}`）。
- `loads(raw) -> MemoryUnit | None`：逆 `dumps`；严格 UTF-8 解码，非 dict 返回 `None`（KVStore 中混有索引/跟踪等非 unit 记录，靠此过滤）。`UnicodeDecodeError` 不在 codec 内吞掉；存储读取层经 `load_memory_unit` 记日志并按不可解码记录隔离。
- **容错演进**：未知字段忽略、缺失字段取默认。加字段是兼容演进（老数据缺省读出，不升 `_v`）；改字段含义/结构才升 `_v` 并在 `loads` 按 `_v` 分支。当前 `_v=4`（`_v=2` 为 segments 列表化；`_v=3` 把 scope 从 `org/user/agent/session` 扩展为 `org/space/user/agent/session`；`_v=4` 将混合 metadata 拆分为 `system_metadata` / `user_metadata`，`_v<4` 数据须离线迁移）。
- `layers` 字段缺失时 `loads` 取空串 `ContentLayers()`——老数据无迁移读出。
- 空 `hierarchy` 不写出，缺失读为空；未知枚举、坏时间和坏 Scope 引用使整段结构降级为空并记诊断，正文保留。未知字段忽略；可解析但不自洽的结构交消费边界校验，codec 不调用 `validate_ref`。
- `TreeFact(source_id, source_scope, text, message_role="")` 保存完整 Scope 的来源事实（可选权威 `message_role` 为空时不写序列化键；非空时随 `RegexPrivacy` 脱敏与清单追踪，反序列化与渲染统一做单行可打印清洗）；`TreeMemoryData(facts)` 是独立构建材料，不进入正文、全文/向量投影或披露。`tree_memory=None` 表示未保存材料，空列表表示已保存但无事实；坏材料整组降级为 None，不能保留部分列表冒充完整事实。两字段保持 `_v=4`。
- 只有字段语义或结构发生破坏性变化时才提升 `_v`；增加可选枚举成员或可缺省字段不单独升版。

### 工厂注册机制（`factory/factory.py`）

装配由两块基石协作：**Config 只产出「配置数据」**（解析成 `AssemblyContext`），**Factory 管「实例生成与共享」**（按具名实例缓存）。配置形态是**两级命名空间**——顶层每段对应一个 Producer 的 `TOP_NAME`，其下是若干**具名实例**；共享关系由配置里「具名 + 引用」显式表达，不再隐式按字段名约定。

#### 顶层命名空间名（`TOP_NAME`）

每个 `XProducer` 声明一个**全局唯一**的 `TOP_NAME`（即它在配置里占的顶层段名）。`Factory.__init_subclass__` 把 `TOP_NAME → cls` 登记进全局表（重名报错），供 Config 解析期校验顶层段拼写。

| 工厂 | `TOP_NAME` |
|------|-----------|
| `KvProducer` / `VectorProducer` / `FulltextProducer` | `kv_store` / `vector_store` / `fulltext_store` |
| `EmbedderProducer` / `ChunkerProducer` / `TokenizerProducer` | `embedder` / `chunker` / `tokenizer` |
| `IndexBuilderProducer` / `RecallerProducer` | `constructor` / `recaller` |
| `NormalizerProducer` / `VideoAsrProducer` / `FeatureExtractorProducer` / `LlmProducer` / `RerankerProducer` | `normalizer` / `asr` / `feature_extractor` / `llm` / `reranker` |
| `AuditProducer` / `LockProducer` | `audit` / `lock` |
| 安全域各 Producer（`SecurityRuntimeProducer` / `AuthProducer` / `KeyStoreProducer` / `RateLimitProducer` / `WorkloadGuardProducer` / `BindingPolicyProducer` / `CryptographyProducer` / `KeyProviderProducer`） | 见 S10 |

#### Factory 基类

| 方法 | 签名 | 语义 |
|------|------|------|
| `register(target, *, config_inspectors=None)` | `@classmethod -> Callable` | 注册 builder 与可选的具名配置检查器；替换 target 同时替换全部检查器，未声明的不继承 |
| `registration_scope()` | `@classmethod -> ContextManager[None]` | 临时注册边界；正常/异常退出均恢复该 Producer 的 builder 与检查器快照，支持嵌套；不恢复实例缓存，不作为并发注册事务 |
| `registration_key(target)` | `@classmethod -> object or None` | 当前 builder 的 opaque 身份，只用于 `is` 比较；未注册返回 None；替换 builder 时改变，退出临时注册时恢复，不构建实例 |
| `for_namespace(namespace)` | `@classmethod -> type[Factory]` | 查命名空间的 Producer；未知命名空间抛 ValidationError，不构建实例 |
| `inspect_config(target, inspector, config)` | `@classmethod -> Any` | 执行插件注册的无副作用配置检查器；缺失能力抛 ValidationError，返回值契约由消费方定义 |
| `build(target, params, ctx, *, name="")` | `@classmethod -> T` | **接口 1（匿名）**：按 `target` 新建，**不入缓存** |
| `build_named(name, ctx)` | `@classmethod -> T` | **接口 2（具名/共享）**：按具名实例名取/建，按 `new_instance` 决定是否缓存共享 |
| `bind_named(name, ctx)` | `@classmethod -> Callable[[], T]` | 绑定指定装配上下文，首次调用前不查配置或创建组件；沿用该上下文的缓存、锁和绑定时的创建观察者，失败可重试 |
| `dep(config, param_name=None, default=None)` | `@classmethod -> T` | builder 内取依赖：引用名(str)→`build_named`（共享）/ 内联(dict)→`build`（匿名）/ 缺省(None)→`build(default)`（匿名默认） |
| `cfg_get` / `require_param` | `@staticmethod (config, key, ...)` | 读本组件参数（缺失给默认 / 必填缺失即抛 `ValidationError`） |
| `reset_all(*, ctx=None)` | `@classmethod -> None` | 只清指定装配缓存；省略 ctx 时使用当前 builder 上下文，builder 外仅清旧式默认缓存 |
| `put(name, instance, *, ctx=None)` | `@classmethod -> None` | 把外部实例预置进缓存（如显式注入的真源 kv） |
| `get_cached(name, *, ctx=None)` | `@classmethod -> T or None` | 只读指定上下文中的已有实例；builder 内缺省继承当前上下文 |
| `observe_builds(observer)` | `(Callable[[object], None]) -> context manager` | 观察本作用域由标准 build 新建的实例（含匿名子依赖）；不报告缓存命中/put；嵌套观察者均收到通知 |
| `cache_epoch(*, ctx=None)` / `reset_if_current_epoch(epoch, *, ctx=None)` | `() -> object` / `(object) -> None` | opaque 装配纪元；reset_all 切换纪元，旧所有者只能失效自己的当前纪元 |
| `bind_cache_lifecycle(owner, share, *, ctx=None)` | `(object, Callable[[object, object], None]) -> None` | 装配根声明本纪元生命周期所有者，同一具名图的新增视图显式调用给定共享协议，不跨独立纪元隐式去重 |
| `discard_created(instances, *, ctx=None)` | `(tuple[object, ...]) -> None` | 失败装配只移除新建对象的缓存条目，保留先前借用的缓存实例 |

- **接口 1（匿名）`build`**：查 `_registry[target]`，把 `params` 包成 `ComponentConfig` 交给注册的 `_build`，返回**新实例、不入缓存**。
- **接口 2（具名/共享）`build_named`**：命中 `ctx.instance_cache` 中 producer/name 对应的实例 → 返回缓存共享实例；否则 `spec = ctx.lookup(cls.TOP_NAME, name)`（用自己的 `TOP_NAME` 定位命名空间）→ `build(spec.target, spec.params, ctx)`；`spec.new_instance` 为假则存入缓存供共享、为真则每次新建。
- **`dep`** 的 `param_name` 缺省取 `cls.TOP_NAME`，仅当 builder 入参名与依赖 Producer 顶层名不一致时显式传。
- 装配根通过创建观察维护失败回滚清单，不在失败后探测具体插件的私有状态。成功发布后
  按具名依赖的公开所有权契约关闭；观察通知不能代替插件自身构造失败时的局部资源清理。
  关闭本纪元根失效其缓存，不能影响后来已重建的独立纪元。ContextVar 仅用于隔离装配
  观察作用域与 builder 的缓存上下文，不承载认证身份，不改变业务安全输入。
  注册表仍属 Producer，缓存和生命周期属 AssemblyContext；独立上下文不隐式共享。
  同上下文的具名并发构建串行发布，嵌套依赖可重入；全局 reset 不影响存活的上下文。

#### 配置数据结构（`config/context.py`）

| 类型 | 关键字段 | 语义 |
|------|----------|------|
| `RawSpec` | target / params / new_instance | 一个具名实例的纯数据 |
| `AssemblyContext` | globals / namespaces（`top_name → name → RawSpec`）/ instance_cache | 单次装配上下文；`lookup(top_name, name) -> RawSpec` 取具名配置，缓存不跨上下文共享 |
| `ComponentConfig` | params / ctx / target / name | 传给每个 `_build` 的 config 视图；`get(key, default)` 先查本实例 `params`，缺失回退 `ctx.globals`，最终给 `default` |

- `ComponentConfig.get` 实现跨切面参数「写一处、处处读到」：`embedder_dim` / `vector_enabled` 等写在 `globals`，具名实例 `params` 可覆盖。
- `AssemblyContext.lookup` 是具名共享的来源：`build_named` 经它取 `RawSpec` 后建实例并按名缓存。

#### 注册模式

```python
# 接口模块（如 jiuwen_memory/common/embedder/base.py）
class EmbedderProducer(Factory):
    """Embedder 的注册式工厂；TOP_NAME 即配置里的顶层命名空间。"""
    TOP_NAME = "embedder"

class Embedder(Plugin):
    ...

# 实现模块（如 jiuwen_memory/common/embedder/embedder_impl/bge_m3_embedder.py）
from jiuwen_memory.common.embedder.base import EmbedderProducer

@EmbedderProducer.register("bge_m3")
def _build(config: ComponentConfig) -> Embedder:
    model_path = Factory.require_param(config, "model_path", backend="bge_m3")
    return BgeM3Embedder(model_path=model_path)
```

**注册触发**：
1. 实现模块尾部 `@XxxProducer.register("target")` 注册 `_build` 函数
2. `*_impl/__init__.py` import 所有实现模块触发注册
3. 装配前调用 `common.bootstrap.register_plugins()` 确保注册完成

**共享语义**：
- 具名实例默认**共享**：多处 `build_named("main_vec", ctx)` 命中同一缓存键 → 同一实例
- 配 `new_instance: true` 的具名实例退出共享（每次引用都新建）
- 匿名 `build` 与内联实例（dict 依赖）天然不共享
- `reset_all(ctx=ctx)` 只清该上下文缓存；独立装配天然隔离，不以全局 reset 实现隔离

各 Producer 继承 `Factory`：
- `EmbedderProducer` / `ChunkerProducer` / `TokenizerProducer` / `NormalizerProducer` / `VideoAsrProducer` / `FeatureExtractorProducer` / `LlmProducer` / `RerankerProducer` / `AuditProducer`，以及 `common/security/` 下的安全域 Producer（见 S10）

## 错误类型（`errors.py` / `security/cryptography/base.py` / `lock.py`）

| 异常 | 含义 |
|------|------|
| `ConflictError` | 资源冲突（id 已存在） |
| `PartialFailureError` | 多步骤操作部分成功，须按 `retry_action` 重试 |
| `PermissionDeniedError` | 鉴权失败 |
| `PolicyError` | 策略错误（未知键/不可变配置） |
| `BackendError` | 后端不可用 |
| `HealthCheckError` | 健康检查失败 |
| `CryptographyError` | 加密或解密处理失败的基类 |
| `UnsupportedCapabilityError` | 组件不支持请求的能力值；携带 `capability` / `value` / `component` |
| `LockError` | 锁相关异常的基类 |
| `LockTimeoutError` | 有界等待耗尽仍未获得锁 |
| `LockLostError` | 租约续期失败、持有权已失效（由消费方按需抛出） |
| `InvalidMagicError` | 密文字节不符合当前 provider 期望的信封魔数 |
| `CorruptedCiphertextError` | 密文信封结构损坏、版本不支持或长度不完整 |
| `AuthenticationFailedError` | AES-GCM tag 校验失败，通常表示 AAD 不匹配或内容被篡改 |
| `KeyMismatchError` | 包裹的数据密钥无法用当前租户密钥解开 |

## 实现注册机制

```
jiuwen_memory/common/<组件>/
    base.py | <name>.py     # 接口 + Producer（横切组件用 <name>.py，如 lock.py；安全域在 security/ 子包内分层）
    <组件>_impl/
        __init__.py         # 重导出实现类
        <impl_class_snake>.py   # 具体实现 + 尾部 @XxxProducer.register("name")
```

安全能力多一层能力域：`src/common/security/<能力域>/{base.py, <能力域>_impl/}`。

注册由 `common.bootstrap.register_plugins` 统一触发（安全域的注册入口是
`common.security.bootstrap.register_security`）。`cryptography_impl/` 当前注册 `local`
CryptographyProvider 与 `local` KeyProvider。
`lock_impl/` 注册 `redis` 与 `memory` 两个 LockProvider 实现。

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S01-ingest_access | 接入层消费 Normalizer |
| S03-control | 控制层消费 AuditLogger 记录的审计事件，并通过 Governor.audit 暴露查询 |
| S04-retrieval | 检索层消费 Embedder/Tokenizer/FeatureExtractor/LLM/Reranker |
| S05-construction | 构建层消费 Chunker/Embedder/Tokenizer/FeatureExtractor/LLM |
| S06-storage | 存储层依赖本层的数据类型定义（Scope/FilterClause 等） |
| S10-security | 约束 PR1 认证、保护、密码学 capability，配置选择与启动安全不变量 |
| S08-config | 插件晚绑定 model/api_key/url 等由 ConfigSource 提供；装配拓扑仍走 Factory |
| F07-collective-memory | 保留键与瞬态键集合扩充（已落地）；两轴角色与身份推导落 `security/space_roles.py` 与 `security/principal.py`（已落地）；空间授权事实经安全层资源描述对象的结构化字段传入判定实现 |
| architecture.md 全文 | 本层承载全局共享的数据类型与工具 |

## 记忆时间的统一解释

消息时间、树区间、普通 temporal 索引字段与查询边界使用同一规则：无时区 datetime
按 UTC 解释；带时区 datetime 转为 UTC 时保持实际时刻。该约定不推测无时区输入的
真实地理时区，不读取部署机器本地时区。需要表达当地时刻的调用方应显式携带时区。

真源保留输入表示，业务派生仅包含明确的时间偏移；比较保留 datetime 微秒精度，
索引转换为 epoch 毫秒。缺值与未知/开放区间哨兵由字段自身契约决定。
自动生成的点状 Snapshot 满足 occurred_at、t_message、span_start、span_end 同值，
其时间索引也必须相等；显式传入的更宽区间不受点状约束。


## 本地视频文件准入契约

内置视频 Normalizer 在读取本地源文件前按 `RawPayload.scope` 精确匹配服务端
`local_media_roots` 的完整五维绑定；省略维度匹配空串，不表示通配。无绑定拒绝。
仅接受绝对本地路径或绝对 `file:` URI；相对路径不按进程 CWD 回退解析。不得跨绑定
目录、通过 `..`/符号链接逃逸或访问网络文件来源。匹配的是落点 Scope：归属判定开启
时只保留 org/space，其他三维为空，配置应与此一致。硬链接的来源限制见 F04 部署边界。
校验和复制必须基于安全打开的普通文件句柄，后续模型和子进程只读取
任务私有副本；副本随成功/失败清理。原资产引用、文件名与规约输出结构保持稳定。
可信注入的替代 backend 负责自身源访问，不由此获得内置文件读取能力。
配置契约见 S08，安全边界见 F04。不向 Normalizer 传递请求身份或新增公共 API 参数。

## 职责关系共享数据

公开 DTO 包括 MemoryRef、TaskRequest、ContinuityWrite、ContinuityEvent（仅导入交换格式）、RelationRecord、ViewBudget、ViewAnnotation、RelationPath、Gap、ViewMeta、ContinuityRecovery；`RoleViewQuery` 仍作为 `search` 视图路径传给 `Continuity` 的内部查询对象；详细字段及兼容状态以 [S11](S11-cross-agent-continuity.md) 为准。MemoryRef 按真实 Scope/ID 与规范化内容摘要定位，不要求旧正文先增加任务/职责标签。

TaskRequest 追加 title、description、parent_task_id、query、top_k；既有位置参数顺序保留。
find 的上下文参数成对校验；可选 query 扩展描述候选查找，不增加新的 operation 枚举。

RelationCatalog 是启动时验证的共享配置数据，不是每职责一个插件；`RelationTypeSpec` 与 `TraversalRule` 的字段见 [S11 数据结构](S11-cross-agent-continuity.md#relationcatalogrelationtypespectraversalrule)。构建与查询必须注入同一目录；未知名字失败，运行时不动态注册。职责字符串不是 SpaceContentRole，也不影响授权。

## 隐私与独立人机认证能力

PrivacyProtection 和 HumanAuthenticator 是独立安全横切契约，不加入模型 PluginType，
不扩展原 Authenticator 的机机 Credentials，也不让 mode/target 字符串决定人的身份。
配置命名空间为 privacy / human_authenticator；安全 bootstrap 在配置解析前注册。
策略按显式 rank 排序，不依赖等级 ID 的字符串顺序。
共享段落切分允许可选 boundary(text, limit) 回调，仅调整单段硬切位置，返回值必须在
(0, limit] 内；默认切分行为不变。隐私能力据此保留完整引用，不承载认证或授权状态。
完整契约、控制总开关、保留配置及故障语义统一见 S10/S08；实现地图维护在对应模块 AGENTS.md。

## 视频语义标签

视频规约包络增加单值 `category`：knowledge/life/entertainment/other。文本模型在同一次标签请求中返回 `{"tags":[...],"category":"life"}`，不额外发送媒体或新增推理请求。旧字符串数组响应仍兼容；缺失、非法分类或生成失败归入 other。构建侧将初始分类复制到每条 CLM/ELM 的 `system_metadata.video_category`，不修改来源对象；资源级人工分类由视频资源服务独立维护，见 S02。

视频结构化规约包络可包含 `tags: list[str]`，由文本模型依据已有描述和事件总结归纳；缺失或生成失败视为空数组，不使已成功的视频感知失败。最多 10 个模型标签，每个最多 20 字。构建侧将其与来源标签按手动优先合并、去重，仅补足到 20 个（已有来源超过 20 个时不截断来源标签）；CLM 和 ELM 均写入顶层 `MemoryUnit.tags`，不是元数据字段。

## 受控媒体复制与图片原语

本地视频归档复用按完整 Scope 绑定的安全文件句柄准入。可选复制上限在读取前检查文件大小、空间余量，并在复制过程中累计检查，阻止增长文件超过上限；不带上限的现有调用保持原行为。图片生成有界执行 FFmpeg，发布前检查清单、版本、字节哈希和预算，不通过图片处理额外调用理解模型。

视频规约模型租约在进入时复核运行时启停标记，停用后新的 normalize 拒绝，旧租约不重新读取开关。
启停发布与客户端发布复用关闭屏障；仅切换标记不创建客户端，宿主恢复禁用标记时不得绑定到不存在的共享目标。

## 单图可信输入与正文包络

ImageInput 是 Ingest 每次重新创建的可信 bytes/MIME/SHA256/source_ref 和受信快照，
不从客户端 metadata 反序列化。RawPayload.image_input 与 MemoryUnit.image_input 只在本次
内存中流转，memory_codec 不序列化原件或私有快照。返回 API 前清除该临时字段。

图片规范包络为 image-content/v2，严格只有 schema/content，content 为一份完整正文。
不接受 max_items/items/regions/relations/image_item_id/image_evidence_ref；输出过预算、
截断或不完整直接失败。Normalizer 的按次 NormalizationResult 与 structured_modalities
声明共同约束整体交付；不根据正文是不是 JSON 决定是否切分。


## 音频直接写入与 KV 证据

AudioInput 为请求局部可信类型，不进入 MemoryUnit 序列化。audio-envelope/v1 仅含版本身份及附件引用；audio_transcript/audio_semantics 双附件保留 utterances、coverage 和 evidence_spans。音频项级字段为内核保留元数据，调用方不得伪造。



## 多模态 revision 扩展边界

Embedder.space() 是图片 revision 使用的可选编码空间身份能力；默认拒绝不支持的实现，不影响未启用图片 revision 的文本流水线。图片装配要求明确该身份。
