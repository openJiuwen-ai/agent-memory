# F05 — HTTP / CLI 与 MemoryAPI 一对一对齐

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 影响范围 | `jiuwen_memory_entry/http_server/`、`jiuwen_memory_entry/cli/`、`jiuwen_memory_entry/core/api_contract.py`、`jiuwen_memory_entry/core/error_response.py`、`docs/specs/S02-memory-api.md` |
| 测试基线 | entry / common security / API 相关单测 680 项及真实 HTTP 异步写入集成测试 4 项通过，共 684 项；修改的 Python 文件 Ruff、编译及本地 CodeCheck 结构预检通过，未重跑全仓 UT，未执行云端 CodeCheck。（2026-11-04 CLI 超时改动：`test_cli.py` + `test_cli_tool.py` 167 项通过；变更文件 `ruff check` / `ruff format --check` 通过） |
| Refs | #283（CLI 远程客户端固定 30 秒超时且无配置通道） |

## 背景

### 可选多模态失败隔离

Swarm 托管服务的多模态配置及组件装配属于可选能力。媒体设置恢复、媒体模型或组件
初始化失败时，从未经媒体改写的原始文本配置重新装配；不关闭普通记忆、Portal、
画像及经验能力，也不改动它们的认证、模型和持久存储配置。回退失败仍传播文本配置
本身的错误，不把鉴权或存储故障当成功。回退不改写用户保存的媒体设置，修复后重启
可重新加载；当前未加载的模态通过能力发现关闭，不提供可用工具或成功空回执。

紧凑配置的单个模态合并在副本上完成，失败不泄漏部分配置；实际运行时装配无法完成
时，托管宿主可以关闭本次全部可选媒体流程以保住文本服务。关闭媒体的回退装配不再
消费 ASR 等环境变量，避免重新启用同一失败组件。

改造前的 HTTP surface 已形成一套独立协议：范围使用 `target.tenant_id` / `target.scope`，
部分参数使用 `item_id` / `k` / `hard` 等别名，`add` 还能根据视频参数改调
`submit_ingest`，返回值统一包装成 `{ok, op, ...}`。同时，HTTP、CLI 和 MCP 共用的
legacy handler 只注册部分 verb，导致 `MemoryAPI` 已有方法不能自然从 HTTP 访问。

这套形态要求调用者同时学习 Python API 和 HTTP API，两套字段、默认值、返回对象及方法
数量也会独立漂移。目标是让 HTTP 只承担认证、JSON 转换和网络传输，不再表达第二套业务
语义。CLI 同样不保留旧命令与旧返回结构：当前尚无存量使用，无需引入双向兼容转换。

## 决策

### 1. 以 MemoryAPI 公开方法集作为路由注册表

HTTP 核心动词取自 `MemoryAPI.__abstractmethods__`，另显式注册 `audio_evidence`。每个方法暴露为
`POST /v1/<method_name>`。HTTP 层提供 `GET /healthz` 探活，离线包提供
静态 OpenAPI 3.1。部署依赖探活和独立进程停机见[单实例 HTTP 交付](../entry/F14-deploy-wiring-and-delivery.md)。

### 2. 请求契约从方法签名派生

请求体必须是 JSON object。除 `self` 和 `security` 外，字段集合、必填/默认关系及目标类型
由对应方法的 `inspect.signature` 与 `get_type_hints` 派生。JSON 只做以下机械转换：

- 数据类使用原字段名和原嵌套层级；
- 枚举使用枚举值字符串；
- `datetime` 使用 ISO 8601 字符串；
- `list` / `dict` / `set` / `frozenset` 递归转换为 JSON 对应结构；
- 省略可选参数时不在 HTTP 层补值，由 API 默认值生效。

未知字段、嵌套数据类未知字段和类型不匹配均在 API 调用前返回 `ValidationError`。服务端不
接受旧 `target`、`item_id`、`k`、`modality` 等别名。

### 3. security 只由认证边界注入

`security` 仍是 `MemoryAPI` 的正式参数，但不是客户端可填写的业务数据。HTTP 从认证头构造
可信 `RequestSecurityContext`，再以 `security=` 传给同名方法。请求体声明 `security`、
`actor`、`actor_*` 或其他身份字段时直接拒绝。启动器默认 `required` 且未装配生产安全运行时
时继续 fail-closed 返回 503；显式 `dev` 模式仅供隔离功能测试，默认提供固定具名 USER 身份，ROOT 须由部署显式配置。
也支持可选的服务端预设身份映射，仍走同一认证上下文构造与授权链路；配置映射后，
缺失或未知测试标识返回 401。配置方式见
[Config 指南](../../zh/API文档/config.md#33-http-开发测试配置多个身份)。

HTTP 开发入口经配置适配器装配完整 `SecurityRuntime`，dev Authenticator、
`rate_limiter`、`workload_guard` 与 `binding_policy` 均走统一 Producer 装配。
认证模式按 `--auth-mode`、
`JIUWEN_MEMORY_HTTP_AUTH_MODE`、`required` 的优先级确定；CLI 本地模式只使用自己的
`--auth-mode`，不读取 HTTP 认证模式环境变量。

回环保护在 `HttpServer.serve()` 创建 socket 前执行，标准启动脚本经过该入口。
`handler_cls()` 只生成请求处理器：嵌入方自行创建 HTTP Server 时必须自行保证绑定策略，
不能把处理器视为独立的监听保护。第三方认证器未覆写 `requires_loopback_binding()` 时
同样要求回环绑定；缺少 `binding_policy` 的 Runtime 直接拒绝启动。HTTP 不读取任何 DEV
非回环例外环境变量，也不按 `Authenticator.mode()` 另开旁路。

### 4. 同名调用并返回原值

普通方法直接调用，`add_async` / `batch_add_async` 按 Python 协程约定等待执行并等待完成。
两类方法都只递归序列化原返回值，不增加 `{ok, op, result}` 包装，也不向成功对象插入
`request_id`。

`async def` 不等于 job API：异步写入仍分别返回 `list[MemoryUnit]` 与
`BatchWriteResult`。媒体写入同样返回原生结果。仅在接口本身约定时返回任务 ID，例如 `evolve`。

### 5. CLI 采用同一契约，不做旧格式转换

HTTP 和 CLI 都不再经过 `DispatchRequest` / shared handler。请求解析、同名 API 调用和
原返回值序列化放在 `core/api_contract.py`，领域错误状态与脱敏放在 `core/error_response.py`。
HTTP DTO 不再有独立文件，HTTP 与 CLI 不各自维护一套参数转换。

CLI 依据共享契约暴露同名命令；每个方法的参数由签名生成 `--<parameter_name>`，
保留原字段、默认值和 JSON 嵌套关系。`unit_id` 不改成 `item_id`，`patch` / `selector`
不再由 CLI 推导，字符串与枚举直接传文本，对象和集合使用 JSON。

- 本地：`InProcessClient` 装配一次 runtime，经认证边界直接调用 API；
- 远程：`HttpClient` 原样发送 JSON 到同名 URL，原样返回服务端 JSON；
- 返回列表、字符串、对象或 `None` 均保留原结构，不还原旧 `item` / `hits` envelope；
- `text` / `table` / `quiet` 直接消费原字段，只影响展示；
- `healthz` 与 NDJSON `batch` 是接入工具，后者复用同一个 runtime，不等于 API `batch_add`。

本地身份由注入的 Authenticator 产生，并经 `authenticated(..., surface=Surface.CLI)`
构造安全上下文；不能根据业务 scope 推导 actor。默认 `required` 未配置时返回 503；
显式 `--auth-mode dev` 才启用固定 `local/developer` 测试身份，仍执行 API 授权。
远程 CLI 的 `AGENT_MEMORY_API_KEY` 作为 Bearer 凭据发送，认证模式由服务器控制。
请求结束清理上下文，命令成功或失败均关闭 client/runtime。

方法集合、参数名和声明类型按 API 对齐；API 在类型注解之外接受的运行时扩展仍需单独核对。
四个记忆新增入口的请求级 `system_metadata.coords` 已支持按 `dict[str, str]` 单独校验，
其余元数据规则不变。用法与限制见
[写入归属坐标](../../zh/安装指导/SDK部署.md#写入归属坐标-coords)。
不应把该局部修复理解为允许任意未声明的运行时扩展。

MCP 和其他旧调用方的 legacy adapter 保留，本次不改它们的协议。这只保证仍调用
legacy handler 的入口；旧远程客户端不能因此继续使用已升级的 HTTP 协议。

## 拒绝的方案

### 保留旧 HTTP 并新增 `/v2`

拒绝。两套协议会长期保留字段和返回语义漂移，也与本次直接统一现有 HTTP 的范围不符。

### 继续扩充共享 handler 的 36 个业务分支

拒绝。逐方法手写参数和返回转换会再次复制 `MemoryAPI` 签名。HTTP / CLI 直接以公开 API
为契约，legacy handler 只服务 MCP 和需要它的旧调用方。

### 保留 CLI 的旧请求 / 响应双向转换

拒绝。当前仍处于开发阶段，没有存量 CLI 用户要兼容。保留旧命令会让调用方同时学习
两套接口，也会掩盖 `MemoryUnit`、`SearchResult` 等原返回类型；应一次统一到 API 格式。

### 把 `add_async` 转为提交任务并返回 202

拒绝。`add_async` 的原返回类型是 `list[MemoryUnit]`，改成 job 会改变 API 语义。任务能力
已经由 `evolve`、`job_status` 和 `job_cancel` 明确表达。

### 手写 36 份 HTTP DTO

拒绝。手写 DTO 能提供更细的定制错误消息，但字段、默认值和嵌套类型容易与 API 漂移。
签名派生配合契约测试能在 API 增删方法或参数时立即暴露差异。

## 验证

- JSON 数据面契约覆盖所有抽象方法和显式登记的 `audio_evidence`。
- 所有方法的请求字段集合与 API 签名精确相等（排除 `self`、`security`）；
- 覆盖 `Scope`、`Context`、`BatchWriteItem`、`MemoryPatch`、`DeleteSelector`、`Grant`、
  `SpaceSpec`、`SpaceMember`、枚举、集合及时间转换；
- 同步 `add` 与异步 `add_async` 均验证同名调用和原返回值序列化；
- 真实 HTTP socket 验证认证、fail-closed、错误映射、原返回值、健康检查及异步调用；
- 绑定边界验证固定/映射 DEV 的 IPv4/IPv6 非回环地址均在创建 socket 前拒绝；
  Runtime 缺失 BindingPolicy 也拒绝，环境变量不能绕过统一策略；
- `tests/integration/jiuwen_memory_entry/test_http_async_write.py` 经标准 `serve()` 启动真实
  HTTP，在 `in_process` / `async_timer` 两种调度配置下验证连续 `add_async`、
  `batch_add_async` 及后续 get/list；不替换 API、Engine、索引和内存存储实现。
  该成功基线不覆盖需要常驻事件循环的中期定时任务；
- 共享 JSON 契约测试统一命名为 `tests/unit/jiuwen_memory_entry/test_api_contract.py`，
  与 `core/api_contract.py` 对应；
- CLI 的全部命令、参数名与必填关系逐项对照 API 签名；未传可选参数不补默认值；
- CLI 本地与真实 HTTP 服务均验证增删改查、异步写入、旧参数与自述身份拒绝；
- 验证原 JSON 值不包装、actor 与业务 scope 分离、请求上下文清理、batch 共享实例及资源关闭；
- `examples/demo_cli.py` 使用显式 dev 认证和 API 原参数完成本地调用演示。

## CLI 远程客户端超时（2026-11-04）

远程 CLI 原先固定 30 秒且没有配置通道，慢 `add`、`evolve` 等操作可能在响应前被客户端
截断。默认值调整为 300 秒，参考 SDK 的 `llm_timeout` / `embedder_timeout` 单次模型
调用配置，见 [F05-model-service-ssl](../common/F05-model-service-ssl.md)。这不保证覆盖
包含多次模型调用的整个业务操作，长调用可显式调高。

配置通道为 `--timeout <seconds>` 与 `AGENT_MEMORY_TIMEOUT`，只接受有限正数，命令行
优先；非法配置按参数错误退出 2，环境变量错误明确标出变量名。显式 `--timeout` 仅远程
有效，未指定远程服务地址时按参数错误退出 2；本地模式忽略环境变量。`--config` 仅用于
本地运行时配置，远程模式拒绝该参数，因此不通过配置键设置客户端超时。
程序化调用使用同一校验逻辑，非法值抛出 `ValueError`。
超时返回 `(0, {"error": "ConnectionError", ...})`，CLI 写 stderr 并退出 1。回归测试覆盖
配置优先级、非法值、本地模式边界，以及真实慢 HTTP 服务的超时失败和成功响应。

该值约束 `urllib` 的 socket 阻塞，不是总 deadline；服务端持续返回数据时总耗时可超过
该值。NDJSON `batch` 按请求应用超时，整体没有总预算。客户端配置不改变服务端请求体
读取超时或业务执行预算，客户端超时后服务端请求可能继续执行。

## 已知遗留

- HTTP server 基于 `ThreadingHTTPServer`；`invoke_api` 对协程方法使用 `asyncio.run`，
  请求结束后关闭临时事件循环。这能返回当前写入结果，但不能保证后台 Task 跨请求存活。
  已在真实链路复现：`scheduler.default.target=async_timer`，向 `add_async` 传入
  `system_metadata={"infer":"true","middle":"true","middle_interval":1}`，并将调度器
  `tick_interval` 配为 1；请求返回 200、WORKING 记忆已写入，但定时 Task 被取消、所属
  loop 已关闭。直接 await 相同链路并保持调用方 loop 运行时，定时任务能正常触发。
  既有同步 `MemoryAPI.add/batch_add` 也使用临时 loop，因此不是仅 HTTP 新增的限制。
  本次补充普通真实异步写入回归并记录该问题，不修改事件循环架构；后续需统一处理 loop
  所有权、跨线程调度、后台任务及关闭生命周期，不能只改一处 `asyncio.run`。
  后续更换执行方式不得改变 URL、参数、返回契约或把异步写入改为额外 job 协议。
- `scripts/run-server.sh` 的默认 `required` 模式仍未自动装配生产 `security_runtime`，业务接口按
  安全约束返回 503。显式 `--auth-mode dev` 可以测试业务接口，但只跳过凭据校验，不跳过
  `MemoryAPI` 授权，也不得用于生产环境。
- CLI 的生产认证器尚未接入配置装配；程序内可显式注入 Authenticator，命令行功能测试
  使用 `--auth-mode dev`。默认内存后端不会跨 CLI 进程保留记录，连续调用需 batch、持久化后端或常驻 HTTP。
- 旧 HTTP URL、CLI 命令别名与旧返回 envelope 不保留兼容；调用方需要一次性迁移。
- 本仓库 `jiuwen_memory_adapter/jiuwenswarm/agent_memory_provider.py` 的远程客户端已迁移到
  当前 HTTP 契约：`POST /v1/<verb>`、嵌套 `scope`、`search` 读 `items`、`evolve` 返回裸 job_id。
  其独立的读写超时策略使用 `_READ_TIMEOUT=30` / `_WRITE_TIMEOUT=300`，
  `_build_client` 尚无超时装配配置通道；等待按 `httpx` 的 per-phase timeout
  语义生效，宿主外层调用预算仍可能更早触发。
  SDK 进程内模式不经过 HTTP，不受这组 HTTP 读写超时配置影响。

## Provider 媒体上传协议（2026-12-21）

`POST /v1/<verb>` 镜像核心抽象方法。`audio_evidence` 由 `AudioResourceService.evidence`
显式提供签名并复用统一认证与解析。媒体上传、原件、预览和能力探测不注册 JSON 动词。
Provider（Jiuwen Swarm 的 `AgentMemoryMemoryProvider`）需要跨机器交付图片/音频/视频字节，
因此 `http_server/media_ingest.py` 增加 `/v1/media` 前缀的四种专有操作，不恢复
`submit_ingest`/`job_status` 旧链路：

- `POST /v1/media/capabilities`：认证能力报告 `{protocol: 1, media: {image/audio/video:
  {available, max_bytes, ...}}}`。各模态取 `api.media_resources.capabilities()` 对应的写入能力。视频上传还要求
  VideoLibrary `upload_enabled` 且调用方完整五轴 scope key
  命中 `library.bindings`（与 Portal 上传同一规则，绑定在服务端配置
  `globals.local_media_roots`/`video_archive`）。可选请求体携带 `scope` 时必须与认证身份
  的 org/user 一致，否则 403。
- `POST /v1/media/uploads`：预约上传。服务端把引用（hex upload_id）绑定到认证主体、完整
  目标 scope、模态、文件名、字节数与 1800 秒有效期；每主体至多 8 个 pending、非视频
  缓冲上限 256 MiB。视频预约同时经 `library.create` 建立同 Portal 的磁盘预留与配额检查。
- `PUT /v1/media/uploads/<upload_id>`：一次性 raw `application/octet-stream` 传输。视频字节
  流式进入 VideoLibrary 托管存储（ffprobe 容器/编码/时长校验、sha256、盘配额）；
  图片/音频进入有界内存注册表。image/audio 可带 `X-Upload-Sha256` 请求摘要，不符即 400。
- `POST /v1/media/add`：提交引用执行原生写入并等待真实记忆 ID。视频走
  `library.submit`（`media_resources.video.prepare_ingest` → `add`，payload_id 幂等）；图片/音频走
  `api.media_resources.image.upload` / `api.media_resources.audio.upload`（可信 ContextVar 输入）。重复 add 回放
  已存回执，不二次写入。视频首次提交完成后由服务端调度已有归档流程，生成预览、
  雪碧图和片段截图，无需打开 Portal。调度失败不改变已提交的写入结果。

认证与引用安全：路由仅接受 Provider 凭据（Bearer / X-Api-Key），携带浏览器 Portal 会话
头一律 401；每个请求都重新认证。引用不是凭据——claim 时校验主体归属（他人引用 403）、
状态与有效期（未知/过期 410）；add 的 scope 必须与预约一致（403）。错误经
`error_response` 映射，`VideoResourceError` 用自带状态码，过期引用固定 410。

客户端契约（`_HttpClient`）：`supports_*_ingest()` 改为经认证能力发现（TTL 300 秒缓存），
404 表示服务端早于本协议——按模态 fail-closed 降级为纯文本，不影响文本记忆；
401/403/网络失败同样只关闭媒体工具。同步宿主读取 `get_tool_schemas` 时可直接发现能力。
异步宿主首次读取清单时若没有缓存，先声明视频、图片和音频工具，初始化时再认证并查询能力。
发现与提交使用相同 Scope，切换后丢弃旧缓存，认证或网络失败后不沿用旧能力。
非托管连接的媒体提交先按宿主配置的
`media_roots`（scope 绑定：非空轴必须相等、空轴通配）校验本机 `file:///` 路径，拒绝
符号链接与非常规文件，再走预约→传输→add 三步上传真实字节；托管 HTTP（Swarm 内置
监听）保留 `/v1/add` 直传 URI，由服务端配置的 trusted local roots 读取。视频 PUT
用有界异步分块流传输（AsyncClient 拒绝同步文件流），但必须携带显式
`Content-Length` 头——httpx 对生成器 content 默认改用 Transfer-Encoding: chunked，
服务端 `_octet_length` 契约（唯一 Content-Length、禁 chunked）会拒绝并断连。

配置对齐要求：Provider 的 scope payload（org/user = 认证身份、agent/session 由部署决定）
必须与服务端视频库绑定 scope 完全一致，否则 capabilities 如实报告 video 不可用。这是
配置授权，不是 URL 属性；跨机器部署把 `identity_org`/`identity_user` 指向服务端认证身份。

验证：`tests/unit/jiuwen_memory_entry/test_media_ingest.py`（协议边界）、
`tests/unit/jiuwen_memory_adapter/test_media_upload_client.py`（客户端解析与传输，
含视频 PUT 显式 Content-Length / 无 transfer-encoding 断言）、
`security-plans/http-media-e2e/`（独立进程真实模型端到端：能力发现、三模态提交、
单模态缺失降级、404 旧服务降级、重启后检索；结果与已知限制见其 `results.md`）。


### Local 接入与兼容性补齐

Local 共用上述传输协议，避免另建任务或令 Swarm 本机路径成为服务端任意读文件入口。Provider 首次发现能力时查找本机服务并以安装令牌读取实际主体、固定项目，再进行媒体能力发现；不再整体禁止 Local 视频或提前返回遗漏图片/音频工具。服务端对每次操作及回执重放重新核对安装连接、宿主、固定项目和主体；失效安装不能继续使用旧上传引用。

普通安装令牌的主体可能没有 `space`，而记忆归属判定要求主体与目标所在空间相同。
服务端核实安装后，使用固定项目构造本次请求的鉴权上下文，保留令牌的身份、角色和会话限制。
视频预约、文件传输及三种媒体提交均沿用该上下文执行写入检查。测试替身也须实际调用
`check_write`，以覆盖安装授权与内核写入鉴权之间的衔接。

同一引用的 project/Scope 禁止在 add 或完成重放时改写；并发 add 只允许一次进入流水线。注册表仍是进程内有有效期的上传状态，不提供跨进程完成回执恢复。Local 的模型、媒体 KV 和服务端视频 Scope 绑定由 service.yaml 配置，客户端目录授权仅允许读取 Swarm workspace/sessions，不修改服务默认配置。

Swarm external HTTP 通过原文本 Provider 的子类扩展媒体工具，仅媒体声明与调用委托给 Adapter。直接替换 Provider 会丢失 mem2 文本工具及 infer_turns/save_assistant_turns 行为，因此保留文本入口、轮次保存和原超时设置；Adapter 缺失仍降级为原文本 Provider。

验证覆盖客户端能力发现、真实 Local HTTP 端点、安装令牌、三模态 bytes 交付与原生写入回执、范围/项目越权、断开/撤销/改项目/改宿主、完成回放与并发提交，以及 Swarm builtin Local / external HTTP 装配兼容。确定性协议测试中的模型写入为替身，不等同于网页和真实模型验收。

能力响应只接受 protocol=1；拒绝未知版本或认证失败时清空旧能力缓存，避免异步刷新失败仍保留已启用的模态。Local 严格文档路由补齐图片 revision 的显式映射。真实 Local 模型验证中图片、音频各写入 1 条，视频写入 2 条，三种查询各命中 1 条，未覆盖网页上传交互。
