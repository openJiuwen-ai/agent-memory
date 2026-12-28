# Config 配置与装配指南

最近一次修订日期：2026-11-06

Agent Memory 的 Config 不只是把 YAML 字段传给某个构造函数，而是一套基于默认拓扑、
Producer 注册表、具名实例和依赖引用的轻量级装配机制。本指南说明配置如何组织、合并、解析
和装配，以及哪些字段可以在运行时晚绑定。

本文以当前代码为准，主要参考：

- [`config.py`](../../../jiuwen_memory/config/config.py)
- [`context.py`](../../../jiuwen_memory/config/context.py)
- [`defaults.py`](../../../jiuwen_memory/config/defaults.py)
- [`config_source.py`](../../../jiuwen_memory/config/config_source.py)
- [`project.py`](../../../jiuwen_memory/config/project.py)
- [`active.py`](../../../jiuwen_memory/config/active.py)
- [`binding.py`](../../../jiuwen_memory/config/binding.py)
- [`routing.py`](../../../jiuwen_memory/config/routing.py)
- [`factory.py`](../../../jiuwen_memory/common/factory/factory.py)
- [`assembly.py`](../../../jiuwen_memory/api/memory_api_impl/assembly.py)
- [`config_loader.py`](../../../jiuwen_memory_entry/core/config_loader.py)
- [`profiles.py`](../../../jiuwen_memory_entry/core/profiles.py)
- [`server.py`](../../../jiuwen_memory_entry/core/server.py)

## 1. 配置模型概述

配置主要分为四类：

| 配置类别 | 作用 | 主要生效时机 |
|---|---|---|
| 装配拓扑 | 选择组件实现、声明实例、连接组件依赖 | `assemble()` |
| 全局参数 | 向多个组件提供能力开关和公共参数 | 主要在 `assemble()` |
| `ConfigSource` | 晚绑定模型、凭证、连接地址和 Prompt | 运行时调用阶段 |
| `PolicyManager` | 管理生命周期、Space 等业务策略 | 运行时 |

配置的核心结构是：

```text
命名空间
  └── 具名实例
        ├── target
        ├── params
        └── new_instance
```

例如：

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
```

其中：

- `constructor` 是 `IndexBuilderProducer.TOP_NAME`，表示 IndexBuilder 配置命名空间；
- `default` 是具名实例名称；
- `hybrid` 是注册到 `IndexBuilderProducer` 的实现 target；
- `storage: default` 表示引用 `storage.default`；
- `chunker: default` 表示引用 `chunker.default`；
- `embedder: default` 表示引用 `embedder.default`。

因此，`target` 表示“当前抽象接口选择哪个实现”，不是构造函数参数。

## 2. 完整装配链路

SDK 和服务部署最终都会进入 `assemble()`：

```text
SDK
  Config.from_dict / Config.from_yaml
                 ┐
                 ├─> assemble
                 │     ├─ 注册全部 Producer target
HTTP / MCP       │     ├─ 清空本次装配的具名实例缓存
  load_layer     │     ├─ default_context + 用户配置覆盖
  -> load_config │     ├─ 先装配 ConfigSource
  -> memory_api ─┘     ├─ 装配 KV / Storage / IngestJob
                       ├─ 从根引用递归装配 Engine 及其依赖
                       └─ 返回 Kernel
```

`Kernel` 当前包含：

| 字段 | 作用 |
|---|---|
| `api` | 形态无关的 `MemoryAPI` 入口 |
| `kv` | 按 `kv_store.default` 装配的真源 KV 句柄 |
| `storage` | 上层统一使用的 Storage，默认是 `CompositeStorage` |
| `ingest_jobs` | 长耗时摄入任务控制器 |
| `space` | SpaceManager |
| `config_source` | 运行时晚绑定配置来源 |

组件并不是按 YAML 出现顺序创建，而是从 `ROOT_PARAMS` 中的根引用开始，根据各 builder 的
`dep()` 调用递归装配。没有被根组件或其他组件引用的具名实例不会自动创建。

## 3. 配置入口

### 3.1 SDK 方式

SDK 可以直接构造内核配置：

```python
from jiuwen_memory.api import assemble
from jiuwen_memory.config import Config

config = Config.from_dict(
    {
        "globals": {
            "vector_enabled": True,
            "graph_enabled": False,
        },
        "kv_store": {
            "default": {
                "target": "sqlite",
                "params": {
                    "db_path": "./data/memory.db",
                },
            }
        },
    }
)

api = assemble(config=config)
```

也可以从只包含内核配置的 YAML 文件读取：

```python
config = Config.from_yaml("./memory-config.yml")
api = assemble(config=config)
```

`Config.from_yaml()` 解析 YAML，并把字符串里的 `${ENV_VAR}` / `${ENV_VAR:-默认值}` 按进程环境
变量展开。若配置文本不在磁盘上（例如从配置中心或数据库取出），可用
`Config.from_yaml_str(yaml_text, DASHSCOPE_API_KEY="sk-...")`：展开优先级为**显式传参 >
环境变量 > `${VAR:-默认值}` 里的默认值**；传 `None` 等同没传，会继续向后回落。
只支持单层占位符：不支持嵌套写法（如 `${A:-${B}}`），默认值里不能出现 `}`，也没有产出字面
`${...}` 的转义写法——这类输入会在解析阶段抛 `ValidationError`，而不是静默给出错误的值。
`Config.from_dict()` 是纯数据入口，不做任何展开。

### 3.2 HTTP、MCP 和部署配置

部署配置在内核配置之外还有一层服务配置：

```yaml
profile: docker

policies:
  scope.require_space: "true"

memory_api:
  globals:
    vector_enabled: true
    graph_enabled: false

  kv_store:
    default:
      target: redis
      params:
        url: "${REDIS_URL:-redis://redis:6379/0}"
```

| 字段 | 作用 |
|---|---|
| `profile` | 服务启动 profile，不属于内核组件命名空间 |
| `policies` | 传给 `PolicyManager` 的便捷策略配置 |
| `http.dev_identities` | HTTP 开发模式的测试身份映射，由 HTTP 启动器读取，不属于内核配置 |
| `memory_api` | 真正传入 `Config.from_dict()` 和 `assemble()` 的内核配置 |

HTTP/MCP 启动过程会：

1. 读取 YAML 或 JSON；
2. 展开 `${VAR}` 和 `${VAR:-default}`；
3. 合并服务配置层；
4. 只取 `memory_api` 段；
5. 构造内核 `Config`；
6. 调用 `assemble()`。

不能把包含 `profile`、`policies` 和 `memory_api` 的完整部署配置直接传给内核 `Config`，
否则 `profile` 等字段会被当成未知 Producer 命名空间。

### 3.3 HTTP 开发测试：配置多个身份

默认 `--auth-mode dev` 忽略凭据，使用固定的 `local/developer` USER 身份。
本人范围可访问；没有额外授权时，跨 org/user 的写入、检索返回 403。
测试空间管理、成员权限或多个用户时，可以在自己的部署配置文件中增加以下片段，
保留原来的 `memory_api` 存储、模型、引擎及权限配置，不需要额外创建专用配置文件：

```yaml
http:
  dev_identities:
    test-ops:
      actor:
        org: local
        user: ops
      role: admin
    test-u1:
      actor:
        org: local
        user: u1
    test-u2:
      actor:
        org: local
        user: u2
    test-agent:
      actor:
        org: local
        agent: a1
        session: s1
```

`http` 与 `memory_api` 同级，不能放进 `memory_api` 或 `globals`。
上面只是测试身份配置，不会自动创建空间、添加成员或启用归属判定。

```bash
bash scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8137 /path/to/config.yml
```

请求头 `Authorization: Bearer test-u1` 选择用户 u1；也支持 `X-API-Key: test-u1`。
两者都提供时优先使用非空 Bearer 值。标识只是服务端预设身份的选择键，不是生产 API Key。

| 配置项 | 约束 |
|---|---|
| 映射键，如 `test-u1` | 非空字符串，不含空白；由测试方自行命名 |
| `actor` | 仅允许 `org`、`space`、`user`、`agent`、`session`；值必须是字符串，`org` 不能为空白，`user`/`agent` 恰有一个非空 |
| `role` | 可选，默认为 `user`；可取 `user`、`admin`、`root` |

生效规则：

- 仅显式启用 HTTP `dev` 模式时读取；`required` 模式不会因存在此配置而切换为 dev。
- 未配置映射时保持固定身份；配置后必须携带有效标识，缺失或未知标识返回 401，不回退到 `developer`。
- 映射必须是非空对象，不能是 `{}`、`null` 或列表；非法配置在启动监听前报错。
- 配置在启动时加载，修改后需要重启；多配置文件的顶层合并规则见第 9 节，后一个 `http` 段整体覆盖前一个。
- 身份由认证头选择，修改请求体 `scope.user` 不能切换身份；`scope` 仍是业务目标。
- 固定和映射 DEV 均经真实 Authorizer 判定，不注入 allow_all。admin 受组织边界约束，
  不自动拥有空间内容权；代理操作使用有效委托，不以 user+agent 双主体表达认证身份。
- 已显式配置 memory_api.security 时保留该运行时，不被 HTTP DEV 便捷配置覆盖。

需要本地跨组织管理时，显式配置固定 ROOT（HTTP、CLI、MCP 均可加载此服务配置）：

```yaml
memory_api:
  security:
    default:
      target: standard
      params:
        authenticator:
          target: dev
          params:
            role: root
```

`role` 仅来自可信部署配置，可取 user/admin/root；省略时为 user，非法值（包括 null）
启动拒绝。固定 role 与同一个认证器的 identities 互斥；映射身份请逐项设置 role。
显式 ROOT 仍忽略认证头，任何能连接该端口的调用者共享其权限，因此仅限受控本地测试，
不能用于生产，仍强制回环绑定。依赖旧固定 DEV ROOT 的管理脚本须迁移到此显式配置。

#### 默认 USER 的管理入口迁移

角色收紧不只影响跨主体 add/search。下表中的方法名也是 CLI 命令名和 HTTP 的
`/v1/<方法名>`；MCP 工具加 `memory_` 前缀。HTTP `--auth-mode dev`、本地 CLI
`--auth-mode dev` / `InProcessClient(dev_authentication=True)`、MCP
`JIUWEN_MEMORY_MCP_AUTH_MODE=dev` 未配置 role 时均为 USER，升级后不会继续隐式获得管理权。

| 入口 | 默认 USER | 迁移权限与边界 |
|---|---|---|
| `audit` / `memory_audit` | 403 | `params.role: root`；READ_AUDIT 虽最低 ADMIN，但此入口查询系统根资源，ADMIN 也为 403，filters 不能扩大权限 |
| `verify_audit` / `memory_verify_audit` | 403 | `params.role: root`；通过授权后，无完整性 provider 返回 `unsupported`，不代表已完成验证 |
| `admin_get`、`admin_set`、`admin_all` | 403 | `params.role: root`；实际动作是根 Scope 的 ADMINISTER_SYSTEM，不是组织级 MANAGE_POLICY |
| `create_space` | 403 | `params.role: admin` 可在固定身份的 local 组织建空间；跨组织需要 root |
| `get_space_policy`、`set_space_policy`、`list_space_members`、`add_space_member`、`remove_space_member`、`update_space`、`archive_space`、`delete_space` | 不再有 ROOT 全局放行 | 启用空间授权时，按归属/有效成员治理轴、操作和授予上界判定；USER 有合法治理权仍可成功，ADMIN 身份本身不能代替空间治理权；恢复旧全局调试权限需 root |
| MANAGE_PRINCIPAL / MANAGE_POLICY 动作 | 角色闸门拒绝 | 动作契约最低 ADMIN，仅本组织；根资源/跨组织需 ROOT。它们不是已发布的通用主体管理网络接口，也不是上述空间成员/策略 API 的实际动作 |

仅需 local 组织建空间时，将上例的 `role: root` 改为 `role: admin` 即可；需要审计查询、
审计验证或全局运行时策略时保留 root。不要为解除 403 添加 allow_all、把角色放进请求体，
或误以为 admin 拥有所有空间内容权。修改角色后重启进程；映射 DEV 在各 identities 条目
配置 role，而不是同时配置固定 role。

将配置保存到已有服务配置（例如 `dev-management.yaml`），按接入形态加载：

```bash
# HTTP：同一服务配置，默认仍须 loopback
bash scripts/run-server.sh --auth-mode dev --host 127.0.0.1 dev-management.yaml
# 本地 CLI：不是仅添加 --auth-mode dev，还必须加载角色配置
bash scripts/run-cli.sh --auth-mode dev --config dev-management.yaml audit --filters '{}'
# MCP：工具使用本进程已装配的角色，不接受工具参数提权
JIUWEN_MEMORY_MCP_AUTH_MODE=dev bash scripts/run-mcp.sh dev-management.yaml
```

程序化本地 CLI 对应 `InProcessClient(["dev-management.yaml"], dev_authentication=True)`。
远程 CLI 的角色由 HTTP 服务配置决定，客户端 `--auth-mode dev` 不会为远程服务提权。

HTTP 标准启动器负责读取该配置；本地 CLI 的 `--auth-mode dev` 仍使用默认固定身份，
不会自动读取 `http.dev_identities`。远程 CLI 可通过 `AGENT_MEMORY_API_KEY=test-u1`
向 HTTP 服务发送对应 Bearer 标识。程序化接入可用公开
`build_dev_authenticator(identities=...)` 构造测试认证器。

DEV 严格回环监听，无环境变量旁路。容器若需 0.0.0.0，应使用 required 与声明
远程暴露能力的 API Key/Trusted 运行时。身份映射不是生产认证。

## 4. 配置基本结构

### 4.1 `globals`

`globals` 存放跨组件公共参数：

```yaml
globals:
  vector_enabled: true
  graph_enabled: false
  rerank_enabled: true
  layers_index_enabled: true

  embedder_dim: 1024
  chunk_size: 512

  llm_model: qwen-plus
  llm_base_url: https://example.com/v1
  llm_api_key: ${LLM_API_KEY}
  llm_timeout: 300
  llm_max_retries: 0
  embedder_timeout: 300
  embedder_max_retries: 0
```

OpenAI 兼容 LLM 和 Embedder 的单次出站调用默认等待 300 秒，不做 SDK 内部重试；
TCP connect 固定为 5 秒。`*_timeout` 必须是有限正数，`*_max_retries` 必须是不小于 0
的整数。慢思考模型应显式调大对应 timeout，而不是依赖隐式 SDK 默认值。非法值在装配期报错。

组件通过 `config.get(key, default)` 读取参数，优先级为：

```text
当前实例 params
  > globals
  > 实现代码中的默认值
```

例如：

```yaml
globals:
  embedder_dim: 1024

embedder:
  default:
    target: hashing
    params:
      tokenizer: default
      embedder_dim: 768
```

当 Hashing Embedder builder 查询 `embedder_dim` 时，实例参数中的 `768` 优先于全局参数。

只有 builder 主动读取的参数才会生效。`globals` 不是任意字段都能自动注入的通用配置中心。

### 4.2 `prompts`

Prompt 使用独立的顶层段：

```yaml
prompts:
  extract:
    preference: "抽取用户偏好并返回约定 JSON。"
  consolidate:
    preference: "判断候选是新增、更新、取代还是忽略。"
  reflect:
    preference: "落盘前检查候选。"
```

装配时，`prompts` 会进入 `AssemblyContext.globals["prompts"]`，供 `PromptRegistry` 使用。

调用侧通常只传 Prompt key：

```python
system_metadata = {
    "_extract_prompt_preference": "preference",
}
```

业务接口不应传递完整 Prompt 文本。

### 4.3 组件命名空间

每个 Producer 使用唯一的 `TOP_NAME` 对应一个配置命名空间：

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://localhost:6379/0

vector_store:
  default:
    target: milvus
    params:
      uri: http://localhost:19530
      dim: 1024

constructor:
  default:
    target: hybrid
    params:
      store_manager: default
      chunker: default
      embedder: default
```

常见命名空间：

| 分类 | 命名空间 |
|---|---|
| 共享组件 | `tokenizer`、`chunker`、`embedder`、`llm`、`reranker`、`normalizer`、`asr` |
| Ingest | `ingestor` |
| Storage | `store_manager`、`domain_store`、`recaller`、`kv_store`、`vector_store`、`fulltext_store`、`graph_store` |
| Construction | `extractor`、`classifier`、`constructor`、`dedup`、`evolver` |
| Retrieval | `query_parser`、`fuser`、`discloser`、`retriever` |
| Control | `engine`、`scheduler`、`permission`、`policy`、`lifecycle` |
| Security | `security`、`authenticator`、`authorizer`、`cryptography`、`key_provider`、`privacy`、`privacy_store`、`human_authenticator` |

具体可选 target 以各层 API 文档和 Producer 注册结果为准。

### 4.4 Normalizer 能力路由

默认装配为 `normalizer.default=passthrough`、`ingestor.default=simple`。`simple` Ingestor
引用 `normalizer.default`，并在规约前以 `Normalizer.modalities()` 校验输入模态。

多模态场景可用 `routing` Normalizer 按模态选择实现：

```yaml
normalizer:
  default:
    target: routing
    params:
      fallback: passthrough
      routes:
        video:
          target: video
          params:
            asr_port: video
            llm_port: video_text
            vlm_port: video_vision
```

`routing` 在装配时检查每个 route key 是否包含在目标 Normalizer 的 `modalities()` 中；
例如把 `video` 路由到只支持文本化模态的 `passthrough` 会使 `build_kernel()` 抛出
`ValidationError`。运行时输入不属于已装配能力集合时抛出 `UnsupportedCapabilityError`，
且不会进入 MemoryUnit、Storage 或索引写入。`passthrough` 当前只支持已经是 UTF-8 文本的
`TEXT` 和 `CODE`：CODE 输入必须是源码文本，不读取源码文件；只有 TEXT 保留无 data 时的
URI 兼容回退。PDF/Office 等 `DOCUMENT` 原件需要专用解析型 Normalizer。完整视频依赖配置见
[`examples/config_multimodal.yml`](../../../examples/config_multimodal.yml)。

### 4.5 隐私分级与用户访问控制

隐私片段通过 `privacy_store` 装配：`encrypted` 包装 `sqlite`，加解密由 Store 调用
密码学模块；`privacy.default.params.privacy_store` 引用该实例。旧 `vault_path` 与
`cryptography` 仍自动装配同样的保护链。此 Store 不进入普通记忆召回端口。

隐私保护与普通存储的静态加密分别配置。`globals.privacy_enabled` 控制脱敏和用户访问控制，
`globals.storage_encryption_enabled` 控制普通存储介质保护；开启任一项不会自动开启另一项。

默认 S1 公开采用 `allow`，S2 个人隐私及 S3 凭据采用 `redact`；所有等级的 `reveal` 默认
开启，但仍须每次人的证明和资源授权。`allow` 是直接写入豁免，可进入普通模型和响应；
`redact` 保护的片段在持久化正文和索引生成前脱敏，普通召回返回脱敏内容，原文经独立
用户访问控制流程还原。规约、分类、抽取、摘要和去重属于可信处理，可使用本次原文；本能力
不隔离处理插件、LLM/Embedder 外部服务及其日志。默认摄入切分保留已识别敏感跨度，
单个跨度超过 max_unit_chars 的正数上限时拒绝，不通过拆开敏感值绕过落盘识别。

1. 安装 `pip install -e ".[security]"`，准备显式密码学依赖及独立敏感区状态路径。
   完整叠加配置见 [privacy-human-view.yml](../../../examples/privacy-human-view.yml)。
   用部署密钥管理注入示例中的 `JIUWEN_PRIVACY_MASTER_KEY`，不要把真实密钥写入仓库。
2. 将示例叠加到现有认证/授权配置。HTTP/MCP 保留顶层 `memory_api`；直接装配 SDK 时
   只传该段内容。开启前，已装配逻辑 KV 的记忆与原始消息须为空或已受控迁移，不能
   只更换请求 Scope 绕过检查；当前不提供旧库自动迁移。
3. 需要查看原文时配置 `human_authenticator.default`，使 `rp_id` 与公开 origin 的主机名
   一致。仅 `http://localhost[:port]` 可使用 HTTP，其他地址须固定 HTTPS origin，反向
   代理保留 Host，禁用响应缓存及正文日志。服务端不要求 Windows Hello 或交互桌面。
4. 可信部署方生成至少 32 字符的高熵一次性登记码，只将其小写 SHA-256 摘要与固定 USER
   Scope 放入 `enrollment_invites`，经独立渠道把码交给本人。默认空列表不提供新邀请；
   机器 API Key 不能登记人。被绑定用户仍须拥有目标记忆的正常读取权限。
5. 本人打开 `/security/privacy`，用邀请登记设备 Passkey；宿主将目标 Scope、unit ID 和
   可选的 `system_metadata.privacy_revision` 带入查看请求。HTTP begin/finish 统一转发到
   MemoryAPI.begin_human_view/finish_human_view；常规认证在 API 内执行，再经 get 权限
   检查，由 Engine 查询脱敏快照，暂存后返回挑战及服务端 target。
   finish 将该 target 的 scope/unit_id/revision 展开到请求顶层，完成 Passkey 后复查
   权限、ACTIVE 状态和版本，再经 Engine
   专用查看路径还原首次快照，结果经 API 返回页面。关闭还原的片段仍保留占位符，
   更新或失效后须重新验证。
   暂存只在当前进程内，begin/finish 须路由到同一实例；重启后重新开始。

普通 SDK/MCP 和检索链路始终按写入策略返回内容，不接收人的解密权限。关闭总开关只
停止新保护和原文查看，保留策略和既有占位符；修改策略后重建 Runtime。未配置人机
认证器时可只使用脱敏写入与召回。

当前脱敏支持内联 TEXT/CODE。文档模式下，个人和团队的受控文本写入及编辑可脱敏，
视频衍生文字、经验、技能及 Dreaming 摘要正文复用同一脱敏策略。
启用 `globals.watch_document` 后，现有监听范围内的外部更改在同步到索引前重新脱敏。
memoryVault 的读取总开关、分级授权和凭据使用开关独立于写入策略。
部署方式见 [安全功能使用指南](security.md#13-隐私分级脱敏与用户访问控制)。
规则目录支持类别到等级
映射、逐项开关和命中依据；姓名、地址、IP 等高误报规则默认关闭。显式 `rules` 保持
替换默认目录的旧行为，`use_builtin_rules=true` 才叠加；组合取最高敏感等级，详见 S08。
默认正则不识别所有语义隐私。LLM 分类、分级云同步/分享/自动硬删除为
TODO，不能用作生效保障。私有状态路径、控制元数据和备份仍须由部署方配置访问保护，
真实设备和浏览器组合需要联调。参数默认值见 [S08](../../specs/S08-config.md#隐私配置)，
完整协议与信任边界见 [S10](../../specs/S10-security.md#隐私保护与用户访问控制)。

### 4.6 记忆投毒检测

投毒检测护栏在隐私脱敏之后、落盘之前扫描记忆正文，按严重度与来源可信度决定放行、
标记或阻断，防止注入的持久化指令随记忆落盘。它与 4.5 节的隐私保护独立配置、独立
开关：隐私控制内容里保留什么，投毒检测控制投毒内容能否落盘。

`globals.memory_guard_enabled` 控制启停，缺省按是否配置 `memory_guard` 段推断。
`memory_guard.default.target` v1 仅支持 `regex`（正则检测器，纯标准库实现、无额外
依赖），模型检测器为预留接口。`params.mode` 选 `enforce`（默认，真阻断）或
`observe`（灰度观察，阻断降级为标记，用于上线前评估误报影响）；`params.on_error`
控制检测器异常处置（`flag` 默认 / `allow` / `block`）；`params.rule_overrides` 按
规则名启停规则，v1 每条仅接受 `enabled: bool`，如
`{credential_exfiltration: {enabled: false}}`；未知规则名装配期拒绝，完整规则名
清单见 [S08](../../specs/S08-config.md#记忆投毒检测配置)。

1. 将 [memory_guard.yml](../../../examples/security/memory_guard.yml) 叠加到现有
   `memory_api` 配置，无需模型、数据库或额外依赖。
2. 写入含投毒特征的内容验证阻断：单条写入时整批不落盘、可安全重试；批量写入时阻断
   条目得 FAILED 回执、其余条目照常落盘，标记条目携带
   `system_metadata["memory_guard_verdict"]` 审计标记（检索侧 v1 不消费）。
3. 首次启用建议先 `observe` 灰度评估误报，再切回 `enforce`。

参数默认值见 [S08](../../specs/S08-config.md#记忆投毒检测配置)，协议与决策表见
[S10](../../specs/S10-security.md#记忆投毒检测护栏)。

## 5. 具名实例结构

### 5.1 完整形式

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://localhost:6379/0
    new_instance: false
```

| 字段 | 必填 | 作用 |
|---|---:|---|
| `target` | 是 | Producer 注册的实现名 |
| `params` | 否 | 实现参数和依赖引用 |
| `new_instance` | 否 | 是否跳过具名实例缓存，默认 `false` |

### 5.2 简写形式

没有参数时，可以直接写 target：

```yaml
kv_store:
  default: memory

fuser:
  default: rrf
```

等价于：

```yaml
kv_store:
  default:
    target: memory

fuser:
  default:
    target: rrf
```

## 6. 依赖引用方式

组件 builder 通过对应 Producer 的 `dep()` 解析依赖。

### 6.1 具名引用

字符串表示引用另一个命名空间下的具名实例：

```yaml
storage:
  default:
    target: composite
    params:
      kv_store: default
      vector_store: default
```

装配时分别解析为：

```text
KvProducer.build_named("default")
VectorProducer.build_named("default")
```

相同 Producer 下引用相同名称会命中同一实例缓存。这也是 Construction、Retrieval 和
Control 共享同一 Storage、Embedder、Tokenizer 的主要机制。

### 6.2 匿名内联实例

映射表示构造一个匿名实例：

```yaml
query_parser:
  default:
    target: simple
    params:
      tokenizer:
        target: whitespace
      llm:
        target: echo
```

匿名实例：

- 不需要在对应命名空间中提前声明；
- 不进入具名缓存；
- 每次解析都会新建；
- 不适合需要跨组件共享状态的 Store、Embedder 或 Tokenizer。

### 6.3 缺省依赖

如果 builder 调用：

```python
EmbedderProducer.dep(config, default="hashing")
```

而 `params` 没有配置 `embedder`，系统会匿名创建一个 `hashing` Embedder。

这虽然保证了默认可运行，但可能绕过用户声明的 `embedder.default`。因此覆盖依赖较多的实例时，
建议显式写全仍需使用的具名依赖。

### 6.4 字符串不一定是依赖

`params` 中的字符串只有在 builder 使用某个 Producer 的 `dep()` 读取时，才表示具名引用。

```yaml
params:
  storage: default
  collection: agent_memory_vectors
```

- `storage` 被 `StorageProducer.dep()` 或 `StorageProducer.resolve()` 读取，是具名引用；
- `collection` 被 `config.get()` 读取，是普通字符串。

配置解析器本身不会根据字符串内容推断它是不是依赖。

## 7. 实例共享

具名实例默认共享：

```yaml
embedder:
  default:
    target: openai
```

如果 Construction 和 Retrieval 都引用：

```yaml
params:
  embedder: default
```

两侧得到的是同一个 `embedder.default` 实例。

默认配置也使用这一方式共享：

```text
Kernel
  ├── storage.default
  │    ├── kv_store.default
  │    ├── vector_store.default
  │    ├── fulltext_store.default
  │    └── graph_store.default
  │
  └── engine.default
       ├── constructor.default -> storage.default
       ├── retriever.default   -> storage.default
       ├── evolver.default     -> storage.default
       └── lifecycle.default   -> storage.default
```

因此，默认情况下：

- Kernel、Engine 和 Retriever 使用同一个 `Storage` 实例；
- Construction 和 Retrieval 使用同一个底层 Embedder；
- 写入和召回使用同一组 Store；
- `CompositeStorage` 暴露的 Store 端口可能是授权代理，但代理背后仍是对应的具名 Store。

### 7.1 `new_instance`

```yaml
llm:
  isolated:
    target: openai
    new_instance: true
    params:
      llm_model: qwen-plus
```

每次引用 `llm.isolated` 都会重新构造实例，不进入具名缓存。

建议仅在组件明确需要实例隔离时使用。对有状态 Store 使用 `new_instance: true`，容易造成
写入侧和读取侧连接到不同实例。

## 8. 默认配置与用户覆盖

`assemble()` 首先创建内置默认配置，再合并用户配置。

默认配置是一套可离线运行的进程内组合：

```text
kv_store.default       -> memory
vector_store.default   -> memory
fulltext_store.default -> memory
graph_store.default    -> memory
storage.default        -> composite

embedder.default       -> hashing
llm.default            -> echo
constructor.default    -> hybrid
retriever.default      -> pipeline
engine.default         -> in_memory
```

用户通常只需要声明与默认配置不同的部分：

```yaml
kv_store:
  default:
    target: redis
    params:
      url: redis://redis:6379/0

vector_store:
  default:
    target: milvus
    params:
      uri: http://milvus:19530
      dim: 1024
```

默认 `storage.default` 已经引用 `kv_store.default` 和 `vector_store.default`，所以这里只替换
Store target 即可，不需要重新声明完整 Storage。

## 9. 合并规则

### 9.1 内核配置合并

内置配置与用户配置按以下方式合并：

- `globals`：按字段覆盖；
- 命名空间：按具名实例名称覆盖或新增；
- 同名实例：整个 `RawSpec` 被替换；
- 同名实例内部的 `params`：不做深合并。

例如默认配置：

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
```

用户配置：

```yaml
constructor:
  default:
    target: hybrid
    params:
      layers_index_enabled: false
```

合并后不会保留默认的三个依赖引用，只剩 `layers_index_enabled`。Hybrid builder 可能回退到
匿名默认 Chunker/Embedder，从而绕过用户配置的具名实例。

推荐写法：

```yaml
constructor:
  default:
    target: hybrid
    params:
      storage: default
      chunker: default
      embedder: default
      layers_index_enabled: false
```

如果参数本身是跨组件公共开关，更推荐放在 `globals`：

```yaml
globals:
  layers_index_enabled: false
```

这样不需要覆盖整个 `constructor.default`。

### 9.2 多个部署文件合并

HTTP/MCP 支持依次加载多个配置文件，但服务配置层只做顶层浅合并：

```text
base.yml
  memory_api: {...}

prod.yml
  memory_api: {...}
```

后加载的 `prod.yml.memory_api` 会整体替换 `base.yml.memory_api`，不会合并两个
`memory_api` 内部字段。

因此：

- 不建议把一个内核配置拆到多个部署文件；
- 多文件更适合覆盖 `profile`、`policies` 等服务层字段；
- 内核差异配置最好集中放在同一个 `memory_api` 段。

## 10. 后端配置示例

下面配置使用 Redis、Milvus 和 Elasticsearch，同时关闭图和分层索引：

```yaml
profile: docker

memory_api:
  globals:
    vector_enabled: true
    graph_enabled: false
    rerank_enabled: true
    layers_index_enabled: false
    embedder_dim: 1024
    chunk_size: 512

    llm_model: qwen-plus
    llm_base_url: https://dashscope.aliyuncs.com/compatible-mode/v1
    llm_api_key: "${LLM_API_KEY}"
    llm_timeout: 300
    llm_max_retries: 0

    embedder_model: bge-m3
    embedder_base_url: "${EMBEDDER_BASE_URL}"
    embedder_api_key: "${MODEL_API_TOKEN}"
    embedder_timeout: 300
    embedder_max_retries: 0

  llm:
    default:
      target: dashscope

  embedder:
    default:
      target: openai

  tokenizer:
    default:
      target: jieba

  kv_store:
    default:
      target: redis
      params:
        url: "${REDIS_URL:-redis://redis:6379/0}"

  vector_store:
    default:
      target: milvus
      params:
        uri: "${MILVUS_URI:-http://milvus:19530}"
        collection: agent_memory_vectors
        dim: 1024
        metric_type: COSINE

  fulltext_store:
    default:
      target: elasticsearch
      params:
        hosts: "${ES_HOSTS:-http://elasticsearch:9200}"
        index: agent_memory_fulltext
        text_analyzer: english
```

没有显式覆盖的以下组件继续使用默认拓扑：

- `storage.default=composite`；
- `constructor.default=hybrid`；
- `normalizer.default=passthrough`；
- `ingestor.default=simple`；
- `retriever.default=pipeline`；
- `engine.default=in_memory`；
- `scheduler.default=in_process`。

这些组件通过具名引用自动使用已经覆盖后的 Redis、Milvus、Elasticsearch 和模型实例。

## 11. 多实例配置

同一个命名空间可以声明多个具名实例：

```yaml
llm:
  default:
    target: dashscope
    params:
      llm_model: qwen-plus

  reasoning:
    target: openai
    params:
      llm_model: reasoning-model

extractor:
  default:
    target: llm
    params:
      llm: reasoning

classifier:
  default:
    target: llm
    params:
      llm: default
```

装配结果：

```text
Extractor  -> llm.reasoning
Classifier -> llm.default
```

新增具名实例不会自动生效，必须被其他组件显式引用。仅仅注册了某个 target，也不代表该实现
已经被装配。

LLM 的晚绑定端点 key 与实例身份绑定：

```text
llm.default   -> llm.model / llm.api_key / llm.base_url
llm.reasoning -> llm.reasoning.model / llm.reasoning.api_key / llm.reasoning.base_url
```

OpenAI 与 DashScope 实例会从实例名自动推导该命名空间。`llm.reasoning` 即使不配置
`config_namespace`，也会读取自己的端点键；显式 `config_namespace` 只用于主动选择其他
共享或自定义 key 族。

显式 `config_namespace` 只能写在实例 `params` 下，且必须是非空字符串；不会从 `globals`
回退，空白、`null` 或其他非字符串会在装配期报错。投影和读取共用该有效命名空间，因此
`config_namespace: custom.llm` 会把该实例的端点参数投影到 `custom.llm.*`。

`default` 是主实例保留名。`llm.default` 使用共享 `llm.*`；将主实例命名为 `primary` 时会
使用 `llm.primary.*`，不会额外生成 `llm.*` 别名。

## 12. 运行时 ConfigSource

装配拓扑由 `Config` 和 `AssemblyContext` 决定。拓扑构建完成后，部分配置可通过
`ConfigSource` 晚绑定。

### 12.1 默认 `yaml_defaults`

```yaml
config_source:
  default:
    target: yaml_defaults
```

该实现把合并后的装配配置投影为只读的 `key -> str` 快照。

常见 key：

```text
globals.vector_enabled
prompts.extract.preference
llm.model
llm.api_key
llm.base_url
llm.reasoning.model
llm.reasoning.api_key
llm.reasoning.base_url
embedder.model
embedder.api_key
embedder.base_url
kv_store.url
vector_store.uri
fulltext_store.hosts
```

`llm.<实例名>.*` 只在对应实例存在且未显式覆盖 `config_namespace` 时自动生成；这些键
对应实例自己的端点，不会与 `llm.*` 的 default 端点共享。显式覆盖 `config_namespace` 时，
投影键改用该实例的有效命名空间，不再生成原实例名下的端点键。当前只有 `llm` 启用这层
实例作用域投影；Embedder、Reranker、ASR 与 Store 尚未迁移。

它不会监听 YAML 文件变化。修改文件后必须重新执行 `assemble()`。

### 12.2 可变 `dict`

```yaml
config_source:
  default:
    target: dict
    params:
      values:
        llm.model: qwen-plus
        llm.api_key: initial-key
        llm.base_url: https://example.com/v1
```

装配后，产品侧可以更新已接线的晚绑定字段。公开 `assemble()` / `assemble_runtime()`
不返回 `config_source` 句柄；使用 `dict` target 时，由部署方持有同一
`DictConfigSource` 实例并调用 `put`，而不是从 Kernel 上取端口。

```python
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

source.put("llm.model", "qwen-max")
source.put("llm.api_key", "new-key")
```

下一次受支持的 LLM 调用会读取新值。

`put()` 是配置中心或产品管理侧能力，不属于 `MemoryAPI.add/search/evolve` 的业务参数。

### 12.3 `overlay`

`overlay` 先查 primary，缺失时再查 fallback：

```yaml
config_source:
  mutable:
    target: dict
    params:
      values:
        llm.model: qwen-max

  snapshot:
    target: yaml_defaults

  default:
    target: overlay
    params:
      primary: mutable
      fallback: snapshot
```

适合把配置中心的少量动态值覆盖在 YAML/defaults 快照之上。

需要注意，内置 `dict` target 在创建时也会先装载当前 `AssemblyContext` 的投影，
再用 `params.values` 覆盖。因此上例的 primary 通常已包含大部分 YAML 投影键，
fallback 主要处理 primary 中真正缺失的键；它不会把 `dict` 变成仅含 `values` 的稀疏配置源。

### 12.4 当前晚绑定范围

当前已接入运行时晚绑定的主要配置包括：

- LLM、Embedder、Reranker 的 model、api_key、base_url；
- Redis、PostgreSQL、Milvus、Elasticsearch、FS 等连接字段；
- 动态 Prompt。

以下内容仍然主要是装配期配置：

- `target`；
- 具名实例数量；
- 组件依赖关系；
- `vector_enabled`、`graph_enabled`、`rerank_enabled` 等管线拓扑开关；
- `CompositeStorage` 内部端口组合。

即使 `ConfigSource` 中存在 `globals.vector_enabled`，更新它也不会自动删除或新增已经装配好的
Recaller/IndexBuilder。此类变更需要重新装配。

### 12.5 `*.active`

代码提供 `embedder.active`、`kv_store.active`、`storage.active` 等解析能力，用于已预装实例之间
的动态选择。

但当前默认 YAML 装配没有注册通用的 `target: routing`。只有产品侧显式构造并注入
`RoutingEmbedder`、`RoutingStorage` 等包装器时，`*.active` 才能真正切换实例。

普通配置中切换实现仍应：

1. 修改对应 `default.target`；
2. 重新执行 `assemble()`。

## 13. PolicyManager 与 ConfigSource 的边界

以下配置属于业务策略，应交给 `PolicyManager`：

```yaml
policies:
  rerank.enabled: "true"
  lifecycle.expired_active.target: "forgotten"
  lifecycle.superseded.target: "forgotten"
  scope.require_space: "true"
```

也可以配置到内核 `globals.policies`：

```yaml
memory_api:
  globals:
    policies:
      rerank.enabled: "true"
      lifecycle.expired_active.target: "forgotten"
      lifecycle.superseded.target: "forgotten"
      scope.require_space: "true"
```

以下配置属于技术组件配置，适合 `ConfigSource`：

- 模型和凭证；
- Store 地址；
- Prompt；
- 运行时 endpoint；
- 已装配实例的 active 选择。

PolicyManager 和 ConfigSource 是两个独立机制，不应混用。

`rerank.enabled` 与 `globals.rerank_enabled` 也不是同一配置：前者是
`PolicyManager` 中的已知策略键，后者由 `PipelineRetriever` 在装配时决定是否注入
Reranker。当前实现中，运行时修改 `rerank.enabled` 不会自动重建检索管线。

## 14. 配置校验和错误时机

| 错误 | 发现时机 |
|---|---|
| 未知顶层命名空间 | `Config` 转为 `AssemblyContext` 时 |
| 具名实例缺少 `target` | 配置解析时 |
| 引用不存在的具名实例 | 递归装配该依赖时 |
| target 未注册 | Producer 构建该实例时 |
| Redis/Milvus 等必填参数缺失 | 对应 builder 装配时 |
| 外部服务不可连接 | 首次连接或 `health()` 时 |
| `*.active` 指向未预装实例 | Routing 组件解析 active 时 |

装配过程按根组件依赖递归进行。没有被任何组件引用的具名实例通常不会被构建，因此其错误
target 或缺失后端依赖可能不会在启动阶段暴露。

部署验收时应对已装配且对外暴露探活能力的组件显式执行 `health()`，
不能仅以 `assemble()` 成功作为外部服务可用的证明。

## 15. 使用建议与常见问题

1. 优先覆盖 `*.default`，除非确实需要多个具名实例；
2. 有状态 Store、Embedder、Tokenizer 使用具名引用，不使用匿名内联实例；
3. 覆盖同名实例时写全仍需保留的 `params` 依赖；
4. 跨组件能力开关优先放在 `globals`；
5. 部署配置只把 `memory_api` 段传给内核；
6. `${VAR}` 占位符只在 `Config.from_yaml()` / `Config.from_yaml_str()` 展开，`Config.from_dict()` 不展开；
   嵌套占位符与含 `}` 的默认值会抛 `ValidationError`；
7. 多个部署文件之间不要拆分 `memory_api`；
8. 运行时切换凭证或连接地址优先使用 `ConfigSource`；
9. 修改 target、依赖拓扑或实例数量后重新装配；
10. 不要把字符串 `"false"` 当成布尔值 `false`。

最后一项尤其需要注意。配置系统不会统一把所有字符串转换为布尔值，部分 builder 直接使用
Python 真值判断：

```yaml
globals:
  vector_enabled: "false"  # 非空字符串，可能被当成 True
```

应写成：

```yaml
globals:
  vector_enabled: false
```

通过环境变量控制布尔开关时，需要调用侧先完成显式布尔转换，或确认对应 builder 已使用统一的
布尔解析函数。

## 16. 当前方案总结

当前配置方式可以概括为：

```text
默认对象拓扑
  + 用户按具名实例覆盖
  + Producer target 注册
  + 字符串依赖引用
  + 具名实例缓存共享
  + ConfigSource 运行时晚绑定
```

它的主要特点是：

- 默认配置即可离线运行；
- 新实现只需注册 target；
- 后端和算法实现可以独立替换；
- 通过具名引用保证构建侧和检索侧共享组件；
- 不需要集中维护一个包含所有实现的巨大工厂。

使用时需要特别理解：

- 配置同时包含实现选择、依赖注入和普通参数；
- 同名实例的 `params` 不深合并；
- 字符串既可能是普通值，也可能是实例引用；
- 一部分错误只能在递归装配或首次连接时发现；
- `ConfigSource` 只能动态修改已接线字段，不能自动重建对象拓扑；
- Factory 具名缓存是进程级类变量，同一进程内不适合并发执行多个 `assemble()`。
