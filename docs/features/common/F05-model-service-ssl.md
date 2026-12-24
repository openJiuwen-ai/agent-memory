# F05 — 模型服务 SSL 与本地模型加载

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-10-14 |
| 影响范围 | `jiuwen_memory/common/_support.py`、LLM（openai / dashscope）、embedder（openai / bge_m3）、reranker（api / bge_reranker）、`deploy/docker/online/`、`deploy/docker/postgres/`、OpenAI 兼容出站调用等待策略、本地 BGE 模型离线加载与精排降级 |
| 测试基线 | `tests/unit/common/test_outbound_ssl.py` 44 passed；`tests/unit/common/test_model_call_timeout.py` 29 passed；`pytest -m unit` 1835 passed、8 skipped；全量 `tests/unit` 925 passed、2 failed、2 skipped（失败因环境缺少 `torch`，与本特性无关） |
| Refs | [S07-common.md](../../specs/S07-common.md)、[F03-storage-ssl.md](../storage/F03-storage-ssl.md) |

## 背景

出站模型服务（LLM / Embedder / Reranker）需同时支持两种部署：

- **公网端点**（DashScope 等）：证书由公共 CA 签发，系统 CA 即可校验
- **私有部署**：自签证书，系统 CA 校验必然失败，须显式给出 CA 路径

改动前三者只把 `base_url` 和 `api_key` 交给客户端，证书路径无处可传——私有部署一旦
启用 HTTPS 自签就无法接入。

同时开发侧有相反诉求：本地自测常用 `http://` 直连模型服务，快速验证链路，此时不应
被任何 SSL 要求阻塞。

OpenAI SDK 默认单次读取/写入/连接池等待为 600 秒，并默认重试 2 次。服务端无响应时，
一次客户端侧 300 秒超时的 HTTP 请求可能在服务端继续占用请求槽位，日志也缺少发起与
超时痕迹，难以区分模型慢和网关挂死。

## 决策

### 一、两个参数，语义与 storage 对齐

全局命名空间下按组件前缀区分：

```yaml
globals:
  llm_ssl_verify: "${LLM_SSL_VERIFY:-false}"
  llm_ssl_ca_cert: "${LLM_SSL_CA:-}"
  embedder_ssl_verify / embedder_ssl_ca_cert
  reranker_ssl_verify / reranker_ssl_ca_cert
```

分三组而非共用一组：三者可能指向不同端点、不同证书。配置里可都引用同一环境变量。

### 二、`ssl_verify=false` 是「不干预」，不是「跳过验证」

关闭时不向客户端传任何 TLS 参数：`http://` 明文直连（开发自测），`https://` 仍走
SDK/httpx 默认的公共 CA 校验（实测 openai SDK 默认 `verify_mode=CERT_REQUIRED`、
`check_hostname=True`）。

若把 `false` 定义为「跳过验证」，默认值就会把现在正常校验的公网连接悄悄改成不校验，
是安全倒退。共享配置保持原语义。[http_json 向量化](F13-http-json-embedding.md)
提供独立的实例测试开关 `params.skip_tls_verify`，默认为 false，始终要求 HTTPS。
生产环境须配置受信任的证书链。

### 三、`ssl_verify=true` 时强制 https

加密开关只存在于 `base_url` 的 scheme。若放行 `http://`，证书参数会被传入却不生效，
请求以明文发出而调用方以为已加密。生产配置误写成 `http://` 是本校验的主要拦截目标。

提供内置官方 HTTPS 端点的 SDK 允许省略 `base_url`。`http_json` 没有默认端点，必须显式配置完整的 HTTPS 地址。

### 四、缺证书时放行，回落系统 CA

这是与 storage 侧的**唯一矩阵差异**：

| `ssl_verify=true` 且无证书 | storage | 模型服务 |
|---|---|---|
| 行为 | **装配报错** | **放行**，用系统 CA |
| 依据 | 云厂商托管实例一律私有 CA，缺证书必然连不上 | 公网端点走公共 CA，缺证书是正常状态 |

统一表述是「`ssl_verify=true` 要求存在有效信任锚」，只是系统 CA 对两类场景的有效性
不同，而代码无法判断，只能按场景先验写死。

完整矩阵对照见下节。

### 五、证书文件缺失在装配期拦截

httpx 构造客户端时立即加载证书，路径写错只会抛出不带上下文的
`FileNotFoundError`。容器内路径与宿主机路径写混是常见配置错误，故在此
先行拦截并指明是哪个组件的哪个参数。

### 六、仅在需要时注入 `http_client`

openai SDK 自建的客户端保留大连接池与自动重定向等默认参数；裸
`httpx.Client` 的默认值并不等价。因此只有 `ssl_verify=true` 时才显式传入
`http_client`，且必须使用 `openai.DefaultHttpxClient(verify=…)`：既注入指定信任锚，
又保留 SDK 的默认网络参数。出站等待策略见第八节。

`verify` 的取值统一经 `outbound_verify` 翻译（有证书用路径、无证书用 `True`），
不在各实现里内联——三处内联曾是本特性初版的重复点。

### 七、与 storage 共用同一套公共件

两侧的归一与校验逻辑一致，故公共部分住在 `common/_support.py`，各自只保留自有策略：

| 共用（`common/_support.py`） | 出站客户端自有 | storage 自有 |
|---|---|---|
| `as_bool`、`SslConfig`、`build_ssl_config` | `read_outbound_ssl`（按 `<prefix>_` 前缀读） | `read_ssl_config`（缺证书即报错） |
| `require_tls_scheme`、`require_ca_file`、`outbound_verify` | `require_https`（薄封装，`allow_empty=True`） | `reject_url_tls_params`（redis-py 特有） |
| `OutboundCallPolicy`、`read_outbound_call_policy` | OpenAI 兼容 LLM / Embedder / ASR builder 按前缀读等待策略 | — |

`require_tls_scheme` 的 `allow_empty` 参数即为本特性引入：`base_url` 未配置时要回落
SDK 内置端点，而 storage 侧不允许空连接串。

`common/_support.as_bool` 同时收编了 `common/security` 早先的私有副本，全仓归一逻辑
只此一份。

### 八、OpenAI 兼容调用等待策略

LLM 与 Embedder 的 OpenAI 兼容实现（含 DashScope LLM）及 `openai_transcription`
ASR 显式传入有限等待策略：

| 配置键 | 默认值 | 校验 |
|---|---|---|
| `llm_timeout` / `embedder_timeout` | `300.0` 秒 | 有限正数 |
| `llm_max_retries` / `embedder_max_retries` | `0` 次 | 不小于 0 的整数 |
| `asr_timeout` | `300.0` 秒 | 有限正数 |
| `asr_max_retries` | `0` 次 | 不小于 0 的整数 |

配置可写在 `globals` 或对应具名实例 `params`。装配期校验失败抛 `ValidationError`。
客户端使用 `openai.Timeout(timeout=..., connect=5.0)`：300 秒约束读/写/池等待，
TCP connect 固定为 5 秒，避免连接阶段的失败被放大。

ASR 探活与各分片转写共用同一客户端策略；本项不改变 `dashscope_filetrans` 的轮询与
任务超时。这里的 timeout 约束单次请求的读/写/池等待，不是整段视频或含重试调用的
总耗时上限；慢转写服务需显式设置 `asr_timeout`。

默认不重试，由调用方按公开的可重试错误语义决定退避。显式设置 `max_retries > 0`
表示启用 SDK 策略：SDK 可采用有效的服务端 `Retry-After`，否则按指数退避和抖动等待。
它不保证供应商的秒级 RPS、分钟级配额或长期额度限制会恢复。应用层长退避与集中并发
控制需要独立的延迟预算、跨实例配额与写操作幂等设计，本次补齐 ASR 策略时不叠加实现。

每次 chat/embed 发起时记录模型、批量大小、timeout 和 retries；不记录 message、输入
文本或模型原始响应。`APITimeoutError` 单独记录 elapsed、配置上限与重试数后原样抛出。
连接错误与 API 错误沿用现有错误日志。

## 两侧矩阵对照

| # | `ssl_verify` | 连接串 | 证书 | storage | 模型服务 |
|---|---|---|---|---|---|
| 1 | false | 明文 | — | 放行，明文 | 放行，明文 |
| 2 | false | TLS | — | 放行，客户端默认校验（系统 CA） | 放行，SDK 默认校验（系统 CA） |
| 3 | true | 明文 | — | **报错** | **报错** |
| 4 | true | TLS | 无 | **报错** | **放行**，系统 CA |
| 5 | true | TLS | 有 | 指定 CA | 指定 CA |

五格中四格一致，仅第 4 格按场景先验分化。

### 九、本地 BGE 模型离线加载与精排降级

本地 BGE 模型的部署契约收敛为：部署期提供本地目录或完整 HuggingFace 缓存，
运行时只解析本地来源，不做自动下载。`BGEM3Embedder` 与 `BGEReranker` 统一经
`resolve_model_source()` 解析来源后再交给 FlagEmbedding。repo id 只代表已存在的
本地缓存，不再通过运行时环境变量切换在线/离线模式。

精排是可选增强能力：已配置 reranker 但其 `rerank()` 抛 `BackendError` 时，检索
继续使用未精排候选并走未校准阈值路径，同时在轨迹中记录
`reranker_unavailable` 和脱敏后的错误；其他异常继续抛出，避免掩盖编程错误。
FlagEmbedding 依赖缺失也归入 `BackendError`，避免本地模型目录已经就绪时检索仍被依赖问题中断。

拒绝的方案：
- **运行时自动下载权重**：离线环境必然长时间重试，且模型下载属于部署与制品管理职责。
- **运行时设置 `HF_HUB_OFFLINE`**：相关依赖在 import 时读取并缓存该状态，不能可靠改变
  已导入库的行为，还会污染进程全局环境。
- **捕获所有 Reranker 异常并降级**：会掩盖分数长度错误、数据错误和程序缺陷；只对
  `BackendError` 这一明确的后端不可用契约降级。

## 拒绝的方案

| 方案 | 拒绝理由 |
|---|---|
| 只加 `ssl_ca_cert`、不加开关 | 无法表达「开发用 http 自测」与「生产强制 SSL」的意图差异，也失去第 3 格的配错拦截 |
| `ssl_verify` 默认 true | 现有 `.env` 未声明该参数，用 `http://` 自部署模型服务的部署会突然装配失败 |
| `false` 表示跳过校验 | 默认值会把现在校验着的公网连接改成不校验，安全倒退 |
| 三者共用一组参数 | 可能指向不同端点与证书；共用后无法分别配置 |
| 继续保留 SDK 600s 默认等待 | 客户端超时后服务端继续占槽，且挂死与慢模型不可区分 |
| 默认开启 SDK 重试 | 单次挂死读会被放大为多次等待；重试应由部署层按幂等策略决定 |
| 只在 chat 调用时传 timeout | health 与客户端级等待策略需要统一；配置面也应同时覆盖 Embedder |
| 同时修改 ASR | ASR 是同类风险但不在本次定位链路，单独跟踪和验证 |

## 验证

- `tests/unit/common/test_outbound_ssl.py` 44 项：布尔归一、前缀隔离、空串归一、
  verify 取值翻译、https 强制、证书缺失拦截，以及四个组件 × 四种装配状态。
- `tests/unit/common/test_model_call_timeout.py` 29 项：LLM / Embedder / DashScope 的
  默认值、显式覆盖、非法值装配失败、客户端参数透传、发起与超时日志脱敏。
- reranker 侧经注入假 httpx.Client 断言 `verify` 的最终取值，并验证关闭时不传该参数。
- OpenAI LLM / Embedder 经替身工厂断言使用 `openai.DefaultHttpxClient`，自定义 CA 不再
  把 SDK 的网络默认值退化为裸 httpx 默认值；测试类方法均满足 G.CLS.07。
- 本地 BGE 测试使用临时目录与 mock，覆盖 `snapshot_download(local_files_only=True)`、
  `BackendError` 降级轨迹和普通异常继续抛出，不加载真实权重。

## 已知遗留

- **未覆盖 mTLS**：私有部署若要求客户端证书，需另加 `cert=` 参数（httpx 支持）。
- **无法跳过校验**：自签且暂时拿不到证书时只能改用 `http://`。这是有意取舍，见「拒绝的方案」。
- **embedder 在装配期即构造客户端**：与 LLM 的惰性构造不一致（缺 `api_key` 时装配即
  失败）。属既有行为，本次未改动。
- **ASR 仍使用 SDK 默认 timeout/retry**：同类风险需要后续单独修复。
- **模型权重仍由部署层准备**：运行时只解析本地目录或已存在的 HuggingFace 缓存，不负责下载。
