# JiuwenSwarm 记忆适配

`AgentMemoryMemoryProvider` 提供 SDK/HTTP/本机服务（`connection="local"`）三种连接方式。工作模式使用默认 `scene="agent"`；Coding 使用 `scene="code", project="宿主生成的项目键"`，搭配 core 的 `JiuwenMemoryCodingRail`。

- 实施决策：[Coding 文档记忆](../../docs/features/F06-coding-document-memory.md)。
- 调用时机、开关、项目键及旧 AutoMemory 的独立运行由 Swarm 宿主负责。

SDK 必须注入可信 `security_provider`，文档目录由 `markdown_store.default.params.root` 指定。HTTP 必须使用已启用文档记忆、可正常认证的服务。两种方式都复用原 MemoryAPI，不新增 search/evolve 平行接口。

Swarm 的 Work/Code 使用配置的 `memory.builtin.jiuwen.agent_id`，默认 `main_agent`，记忆会话沿用 `session_id`。Team 使用宿主绑定的成员身份和空记忆会话。SDK 中同一作用域可跨 Work/Code 共享 `USER.md`，项目记忆按 project 筛选。独立使用 Provider 时，调用方传入 `agent_id`。


## 写入等待与错误处理

内置 SDK 装配将 `write.default.params.lock_wait_ms` 设为 `130000` 毫秒。
同一用户的抽取写入竞争写锁时，最多等待 130 秒；获取锁后立即继续，不固定等待。
调用方可通过 `config_dict` 的同名配置覆盖，`0` 表示仅尝试一次、不等待。
外部完整配置文件和 HTTP 服务端仍使用各自配置，不由客户端改写。

该参数只控制获取写锁的等待，不改变锁粒度、租约、抽取与落库流程。
等待锁及后续写入共同消耗宿主的调用预算；后台同步或工具的外层超时仍可能先触发，
取消等待也不保证底层写入已停止。修改配置后需重新创建 Runtime。

写入工具区分以下错误，不再统一显示为服务不可用：
- SDK 或 HTTP 服务端的写锁等待超时：提示等待记忆写锁超时。
- HTTP 请求超时：提示请求超时、写入结果未确认，不能据此断定没有落库。
- HTTP 连接失败：提示无法连接记忆服务；其他 HTTP 错误保留状态码。
未分类的 SDK 故障使用中性失败提示；错误正文不透传底层异常中的敏感信息。
HTTP 客户端写入超时为 300 秒，读取仍为 30 秒；写入等待覆盖服务端排队、抽取和落库。
该配置独立于 130 秒写锁等待和宿主调用预算；宿主外层超时仍可能先触发。


## Coding 参数与使用行为

Provider 构造参数：

| 参数 | 默认值 | 含义 |
|---|---|---|
| `scene` | `agent` | 内置 `agent` / `code` / `team`；未注册值抛出 `ValueError` |
| `project` | `default` | Code 项目目录键；禁止空值、点目录、路径分隔符及 NUL；Work 忽略此构造参数 |

身份通过 `initialize(user_id, scope_id, agent_id, session_id)` 绑定。session 显式值原样保留，
不自动绑定聊天会话 ID。SDK 文档读取匹配 session；影子索引搜索按 org/space/user/agent
过滤，跨 session 召回。HTTP 的身份映射见下节。

Code 工具统一使用前缀 `agent_memory_coding_memory_`，不接受旧 Work 工具别名。
项目由宿主绑定，模型不能通过工具参数改变项目或 Scope。

| 工具后缀 | 参数 | 行为 |
|---|---|---|
| `search` | `query`；`top_k=5`（1～50） | 精确搜索当前项目，不混入空项目 |
| `write` | `content` | TEXT + `infer=true`，由现有抽取器分类；不是整文件覆盖 |
| `read` | `md_filename`；`offset`、`limit` | 读取 USER.md、MEMORY.md 或 YYYY-MM-DD.md；行号从 1 开始 |
| `edit` | `md_filename`、`old_text`、`new_text` | 唯一文本替换；零次或多次匹配报错 |

USER.md 固定使用空 project，其他文件使用当前项目。write 调用成功返回 `success: true`，
包括正常抽取为空或去重的情况。调用失败返回 `success: false` 和 `error`。

`prefetch` 并行读取 USER.md 与项目 MEMORY.md；普通请求同时搜索项目，默认 `top_k=5`。
项目搜索为空、失败或超过 5 秒时，使用已读取的 MEMORY.md；背景请求只读文档。
各读取操作也有 5 秒超时，失败时对应部分为空。画像与兜底文档不受 `top_k` 限制。
`sync_turn(user, assistant)` 在 `user` 剥壳去空白且 `assistant` 非空白时按 `message_role="user"` / `"assistant"` 拆为两条经 `batch_add` 以 TEXT、`infer=true` 写入绑定项目（配合默认合并抽取仍单次送模）；
调用时机、后台排队及关闭由 Core Rail 决定。

分类复用 `user_profile / long_term_memory / daily_memory`，文件由内核确定：

```text
{root}/USER.md
{root}/memory/{project}/MEMORY.md
{root}/memory/{project}/daily_memory/YYYY-MM-DD.md
{root}/memory/.shadow/shadow.db
```

MEMORY.md 保存正文块，不是旧 Coding 的主题索引；不自动迁移旧主题文件。
看门狗、编辑后索引更新与检索授权沿用文档记忆内核。


## HTTP 文档服务

HTTP 模式由 agent-memory 服务进程持有 Runtime、Markdown、shadow.db 和看门狗。
Swarm 只创建 HTTP 客户端；不向服务传递 sdk 配置、模型凭据或本地文档根。

服务配置示例：[document-memory-http.yaml](../../deploy/local/document-memory-http.yaml)。
在服务进程的环境中设置以下变量，再从 agent-memory 仓库启动：

| 变量 | 含义 |
|---|---|
| `MEMORY_DOCUMENT_ROOT` | 服务端独立的绝对文档目录 |
| `MEMORY_LLM_BASE_URL` / `MEMORY_LLM_API_KEY` / `MEMORY_LLM_MODEL` | 抽取模型连接参数 |
| `MEMORY_EMBED_BASE_URL` / `MEMORY_EMBED_API_KEY` / `MEMORY_EMBED_MODEL` | embedding 连接参数；地址不带 `/embeddings` |

示例的 `embedder_dim=1024` 必须与模型输出维度一致。模型、目录和认证配置由服务端管理；
更换 embedding 维度时不要直接复用已有维度的影子索引。

```bash
# 使用已安装依赖的 Python 环境；dev 认证仅用于本机联调。
scripts/run-server.sh --auth-mode dev --host 127.0.0.1 --port 8137 \
  deploy/local/document-memory-http.yaml
```

该配置开启 `write_document` 和 `watch_document`，使用 agent 抽取器、文档存储及影子检索。
启动服务会监听服务端文档目录；Swarm 不另起看门狗。服务端未开启文档记忆时，
read/edit 的失败不能解释为“文件不存在”。远端部署使用既有正式认证配置，
Swarm 的 `api_key` 和 `identity_org/identity_user` 必须与服务端认证身份匹配。

Swarm 的配置片段：

```yaml
modes:
  code:
    memory:
      enabled: true
memory:
  mode: local
  engine: builtin
  builtin:
    provider: jiuwen
    jiuwen:
      mode: http
      base_url: http://127.0.0.1:8137
      api_key: ""                 # 本地固定 dev 身份可留空；认证服务填写对应凭据
      identity_org: local
      identity_user: developer
      user_id: my-user
      agent_id: main_agent        # Work/Code/Team 共用的记忆身份
```

`memory.mode=local` 是 Swarm 内置记忆门禁；`jiuwen.mode=http` 是连接方式，两者不冲突。
Work 和 Code 共用这组服务配置。四个 Coding 工具分别调用 `/v1/read_md_file`、
`/v1/add`、`/v1/edit_md_file`、`/v1/search`；普通回合后同步调用 `/v1/batch_add`（Team `sources` 路径仍调用 `/v1/add`）。

Swarm 个人版内置 HTTP 服务从路由配置 `user_id` 确定认证用户，未配置、空值或 `__default__` 使用 `developer`。
普通 Work/Code 工具和 Portal 原样使用记忆 `session_id`，默认空串。独立 HTTP 服务沿用 `identity_org` 和
`identity_user` 认证及原有逻辑用户到 session 的映射。
同一认证身份、user_id 和配置 agent_id 下画像跨 Work/Code/Team 共享，项目事实仍按 project 隔离。
不能把更换 user_id 当作完整的多用户查询隔离：影子搜索跨 session，用户边界应由认证身份区分。
切换 SDK/HTTP 不自动迁移数据或上传本地 Markdown。

修改 SDK 文档根（`sdk.markdown_store.default.params.root`）、Swarm 本地模型/embedding
或 agent 工作区配置，不重建 HTTP Coding 记忆客户端；
服务地址、认证信息、绑定身份或项目改变时重建。服务不可达不会回退原生编码轨或本地 SDK。
写入错误表示没有确认成功；HTTP 超时不保证服务端已取消，不应盲目重复提交。
示例把单次 LLM 超时设为 90 秒、重试为 0；现有 HTTP 写等待为 300 秒，
仍需为 embedding、去重和落盘留出时间。页面回答完成不代表后台同步已经完成。


## 场景扩展与装配

Provider 保留原有参数，并追加 Team 坐标及可选宿主 Runtime 持有者。Work/Coding 的工具、预取、项目归属、提示词和 SDK 配置要求由场景策略实现；Provider 保留身份、客户端、初始化与关闭，以及既有接续记忆路由。

| 模块 | 职责 |
|---|---|
| `memory_scene.py` | `MemoryScene` 协议、`MemoryWriteRoute` 与请求级 `MemorySceneContext` |
| `memory_scenes.py` | `SCENE_FACTORIES` 注册表，每次创建新的场景实例 |
| `work_memory.py` / `coding_memory.py` / `team_memory.py` | Work/Coding/Team 的场景行为 |
| `pipeline_profiles.py` | 普通文档的具名写入配置 |
| `memory_tools.py` | 共用工具定义、文档读取与编辑 |
| `agent_memory_provider.py` | 场景委托、身份、SDK/HTTP 客户端及生命周期 |

新增场景时实现 `MemoryScene`，在 `SCENE_FACTORIES` 注册接收项目键的工厂；复用现有行为时可注册已有策略的工厂。实例状态不得存入注册表。若接入 Swarm，还需在其 `jiuwen_rail_builder.py` 注册 Rail 装配工厂；Core 继续决定调用时机。

普通 SDK 顺序为“选择并加载配置 → 按原规则合并 → 应用场景配置要求 → 装配具名文档流程 → 创建 Runtime”。场景配置方面，Work 不追加 globals 覆盖，Coding/Team 仅覆盖 `globals.write_document=true`；覆盖在配置副本上完成，保留独立文件配置及 Portal 配置来源。HTTP 不应用本地 SDK 配置。

内联 `config_dict` 按原规则合并 Provider 默认配置；独立 `config_path` 按文件内容交给内核补默认值，不额外补入 Provider 的模型或端点。空内联配置仍可回退配置文件。

未开启接续时，Work/Code 可以同时创建独立 Provider、场景与客户端，并各自关闭。共享文档根仍遵循既有身份、项目过滤和资源锁；Provider 和场景始终独立；注入 document_runtime_holder 时按根目录共享 Runtime，未注入时各自持有。工具 schema 每次返回独立副本。

普通 Coding 使用默认 `continuity_enabled=false`。显式启用接续后，预取和回写优先走任务接续，
需要调用方传入项目 scope、task_id、binding_id 和 event_id；当前 Coding Rail 不提供这些任务参数。
SDK 接续使用独立配置和共享 Runtime，只注册任务/恢复工具，不应用 Coding 文档配置覆盖。
共享 Runtime 与 Portal 由接续池管理，单个 Provider 退出只释放自身使用权和授权来源；
普通文档模式的资源锁和独立关闭行为保持不变。

## Team 使用

宿主构造 `scene="team"`，通过 `collective_coordinates` 绑定项目、团队和可选 Group，并在初始化时传空 `session_id`。Core 的 `JiuwenTeamMemoryRail` 提交真人回合和任务验收来源。常规集群使用稳定主团队及 `main_agent`，专家使用稳定模板身份。

| 工具 | 行为 |
|---|---|
| `team_memory_search` | 按绑定与成员权限统一召回，可按可用落点缩小范围 |
| `team_memory_read` | 按目标读取 `USER.md`、`MEMORY.md` 或项目日记 `YYYY-MM-DD.md` |
| `team_memory_write` | 将选定素材交给内核抽取 |
| `team_memory_edit` | 唯一定位原块并修订正文，保留归属和版本链 |

Team 并行预取共享画像、授权召回与项目、团队兜底文档。对应维度语义召回为空或失败时采用已授权文档。SDK 共享宿主提供的 `document_runtime_holder`，按文档根领取和释放 Runtime。HTTP 复用原有网关凭据，服务端注册专用成员管理身份。配置和验证见 [Team 文档记忆](../../docs/features/control/F11-team-document-memory.md)。

## 写入流程配置

普通自动同步和显式工具写入由场景的 `write_route()` 选择流程。Team 来源写入由服务端装配的具名抽取器执行。

| 场景/操作 | 流程或抽取器 | `infer` |
|---|---|---|
| Work/Code 普通事实 | document_fact | true |
| Team 带来源写入 | collective_turn（具名 Extractor） | true |

模型工具不能设置可信坐标或成员身份。Team 使用 `add` 的 `system_metadata["sources"]` 校验来源、一次抽取和落点选择后持久化派生条目。

SDK 自动调用 `pipeline_profiles.configure_document_pipelines(config)` 补齐配置，保留既有
default/video 及显式具名覆盖。规则相同的应用可以复用算子；不同规则可注册独立组件和 profile。
HTTP 需先在**服务端**加载 `deploy/local/document-memory-http.yaml`，或装配前调用同一个配置
函数；仅在客户端指定流程名不能安装服务端组件。该配置启用 `strict_routes=true`，未知流程
和混合路由写入批次报错；无路由请求仍走 fallback。后台 evolve/EXTRACT 不在本次分流范围内。


## 本机服务连接模式（F17）

```python
AgentMemoryMemoryProvider(connection="local", install_id="jiuwenswarm-<id>")
```

先用 `jiuwen-memory connect jiuwenswarm` 建立安装与令牌。本机模式经 `ensure_service` 自动拉起
服务、读 `installs/<install_id>/token`，`prefetch` 走 `/local/hook/recall`、`sync_turn` 走
`/local/hook/capture`，Scope 保持 SDK 五维直映射（不重写身份）。Swarm 场景要求 Rail
在召回和写回时传递同一组 `host_session_id` 和 `event_id`。两轮输入相同也独立写回，
Provider 重建后仍可凭同一标识匹配服务端未过期的待写记录。缺少 `event_id` 时仍召回，
写回返回 `not_written`。未启用场景的旧接续入口仍可复用 prefetch 生成的轮次 ID。
Provider 退出只释放租约，
不关闭服务。迁移旧 SDK 数据用 `jiuwen-memory migrate jiuwenswarm --config <旧配置>`，需要精确
主体时加 `--actor-from-host <export_actor() 导出的 JSON>`。

## Swarm Work／Code 敏感记忆管控

在 AgentServer 启动时、创建 Work／Code adapter 前安装宿主接线。

```python
from jiuwen_memory_adapter.jiuwenswarm.security_host import (
    SwarmSessionPorts,
    install_swarm_work_code,
)

install_swarm_work_code(authenticate=authenticate, open_session=open_session, mcp_for=mcp_for)
```

- `authenticate(request, mode)` 返回绑定原生会话 ID 的可信 `Actor`。每次对话和审批答复
  都调用此端口，`mode` 使用 Swarm 的 `"agent"`（Work）或 `"code"`。身份来自服务端认证。
- `open_session(actor, mode, notify)` 返回 `SwarmSessionPorts(plugin, model, reader)`。
  每个会话创建独立插件，模型和公开 SDK 安全读取器均由该实例创建。
  `reader` 可取自 `plugin.connect_memory_backend(...).reader`。创建插件时将 `notify`
  传入，使待审批请求能唤醒原会话。
- `mcp_for(actor, mode, names)` 按宿主授权将本轮选中的名字解析为已连接的
  `(server_name, policy_target, ClientSession)`。插件复核发现结果和最终参数，连接由宿主管理。

使用 Swarm 的 harness 驱动和本地记忆模式，自动召回来自插件的安全读取器。
原生 Work／Code 文本入口使用 `chat.send` 和 `chat.ask_user_question`，审批仍走原会话。
Worker 在 Swarm 为 Work／Code 会话创建的原生 DeepAgent 上挂载 Rail，并复用该 Agent
的工具、子 Agent 声明及后台调度。Work／Code 装配要求取得当前会话的原生 DeepAgent。
普通工具和原生子 Agent 沿用各模式的配置。出现
九问记忆来源时，只有已装配的文本 MCP 和子 Agent 路径可接收记忆衍生内容。
Swarm 的覆盖范围以本节为准，`plugin.coverage()` 描述 `plugin.agent(...)` 的托管路径。
自动写回、多模态载荷和旧会话来源重建需要单独接线和验收。

| memoryVault 钩子 | Swarm 接入点 |
|---|---|
| `BEFORE_LLM_CALL` / `AFTER_LLM_CALL` | `JiuwenSecurityRail` 的 `before_model_call` / `after_model_call` 与模型 transport |
| `BEFORE_TOOL_CALL` / `AFTER_TOOL_CALL` | `JiuwenSecurityRail` 的 `before_tool_call` / `after_tool_call` 与工具执行包装 |
| `BEFORE_MEMORY_EXPORT` | SDK 安全读取器交付 |
| `ON_LLM_STREAM_CHUNK` | 模型 transport 的流释放 |
| `BEFORE_AGENT_RESPONSE` | Worker 向原会话交付最终回复 |
| `BEFORE_AGENT_MESSAGE` | 持久子 Agent 派发、追发、回传，以及文本 `TaskTool` 派发和回传 |

已有的 `react.subagent_runtime.enabled` 继续选择 Swarm 的子 Agent 运行方式。
背景队列只接收批准后的文本，子 Agent 的输出在进入父 Agent 或 transcript 之前受控。
派发和回传分别按记忆来源与实际内容判定。命中敏感策略时，审批卡在原会话显示。
运行时发生重建后，需要新建会话登记可信来源。

要复验，在同一个 Python 环境安装记忆 SDK、插件和 Swarm 运行依赖。源码基线为
[WorkSwarm 0.2.10 发布分支](https://github.com/openJiuwen-ai/jiuwenswarm/tree/releases/0.2.10)，
已验证提交 [`e8064cb`](https://github.com/openJiuwen-ai/jiuwenswarm/tree/e8064cb5dd47e49bb933c0cde7a465d77f5a1cbe)，
使用该提交锁定的 agent-core、Agent Gateway 和 E2A。
从仓库根目录执行：

```bash
python -m pytest -rs tests/integration/jiuwen_memory_adapter/jiuwenswarm/test_jiuwenswarm_binding.py
```

检查 Work 和 Code 的用例均执行且通过。它们走 Swarm 原生会话 API，核对已挂载的
`JiuwenMemoryRail` 与追加的 `JiuwenSecurityRail` 同属一个 DeepAgent 实例。用例使用真实 SDK、
本地 stdio MCP 与回环 HTTP 模型协议端，先写入合成 S3 密码，再核对模型实收请求
包含脱敏占位符且没有原文。接收端记录验证继续发送本次候选、中止不发送、脱敏发送
替换值三种效果。测试无需真实账号、密码或模型 API Key。

### 安装到个人版 Swarm

使用个人单机版 WorkSwarm `0.2.10`。
Gateway 和常驻 AgentServer Worker 从同一实例的数据目录加载 Application Plugin，
并从各自的 Python 环境导入本插件和支持公开脱敏视图的 jiuwen memory。
使用本地记忆模式及 harness 驱动。默认对话模型须配置为 API Key 鉴权的 OpenAI
Chat Completions；仅支持该默认模型，登录模型和自定义模型请求头不在当前范围内。
远程模型地址必须使用 HTTPS，本地联调可对 `localhost`、`127.0.0.1` 或 `::1` 使用 HTTP。

1. 正常初始化 Swarm 实例并登录所有者账号。从其已登录状态接口
   `GET /api/v1/auth/status` 取得该账号的 `userId`。记下该实例数据目录，以及打开
   Swarm 的实际网页来源（协议、主机和端口）。`localhost` 和 `127.0.0.1` 是不同来源。
2. 准备已启用 `globals.privacy_enabled: true`、默认使用 `regex` 的 jiuwen memory
   配置文件，保留存储和脱敏配置。该文件用于此实例所有者的 SDK 读取。认证与授权由
   Worker 装配。配置包含 `security`、`authenticator`、`key_store`、`authorizer`、
   `grant_store` 或 `delegation_store` 段时，Worker 会报告冲突并拒绝装配。
   如果要验收工具外发，在 Swarm 的 `mcp.servers` 中登记启用的 Streamable HTTP 服务。
   勾选此工具之前，还需在安装命令中用 `--mcp` 明确授权其服务名。
3. 退出这个 Swarm 实例及其常驻 Worker。在本仓库根目录使用 Swarm 的 Python 环境安装
   九问记忆与 memoryVault，然后运行扩展安装命令。

   升级已安装的评审版时，先卸载旧的独立安全插件分发包，将旧扩展移出 Gateway 的搜索目录。
   如果已有需要保留的保护设置，将原状态目录整体迁移到 `infra/memoryvault` 再安装。

   ```bash
   python -m pip install ".[security]" ./jiuwen_memory_adapter/agent_security
   ```

   安装器将管理页和 Worker 扩展放入 Gateway 为该实例解析的 `application_plugins/memoryvault`，
   WorkSwarm 0.2.10 可将该目录解析到实例根目录或 `domain` 分区。Gateway 和 Worker 共用实例的
   `infra/memoryvault`，用于保存安装配置和保护状态。

```powershell
python -m jiuwen_memory_adapter.jiuwenswarm.security_install `
  --data-dir 'C:/path/to/.jiuwenswarm' `
  --owner '从 Swarm 登录状态取得的 userId' `
  --origin 'http://127.0.0.1:5173' `
  --memory-config 'C:/path/to/jiuwen-memory.yaml'
```

4. 用 Swarm 原有方式启动。Python 环境的标准命令为
   `python -m jiuwenswarm.start_services all`。打开启动提示中的 Web 地址，然后用
   同一个所有者账号进入工作区左侧栏的 **mV**，打开 memoryVault 设置页。若首次启动有
   模型配置引导，完成或跳过引导后再点击。Gateway 和 Worker
   会自行加载扩展，无需单独运行 Worker 启动脚本。若实例启用了扩展允许名单，
   将清单名称 `memoryVault` 加入名单后重启。
5. 「敏感记忆使用保护」默认关闭。打开页面，确认配置摘要出现，状态为「新会话保护已关闭」。
   「记忆写入脱敏」是只读状态，读取九问记忆的配置并结合 Worker 回执显示是否生效。
   「凭据写入兼容模式」是临时选项，默认开启。在专用凭据使用控制接入前，Swarm 内置九问记忆
   SDK 写入时保留凭据原值，以兼容现有凭据流程。关闭后对新写入恢复九问记忆原有的凭据脱敏配置。
   保存后须退出并重启 Swarm，包括常驻 Worker。只有 Swarm 个人版选用内置九问记忆 SDK 时
   才会应用这项设置。写入隐私总开关、其他类别和记忆使用阶段的策略各自独立。
   Markdown 新写入脱敏依赖九问记忆的文档脱敏能力。当前文档脱敏 Runtime 在启动时会
   检查存量，库里已有明文凭据时须迁移后再关闭此选项。专用凭据使用控制接入后即移除
   此临时选项。
   「记忆使用与扫描策略」可配置九问记忆是否用于模型、工具外发和子 Agent 通信，并按类别
   选择扫描和分级。未保存策略时，初始分级为 S3 的凭据类别默认不勾选，可按类别开启。
   保存后在新建会话生效，敏感记忆外发仍在当前对话中审批。
   已选中的动态 MCP 工具由插件包装后直接出现在 Swarm 的工具列表中，发送前会检查记忆策略。
   打开使用保护开关后等到「新会话保护已生效」再新建会话。若始终显示
   「AgentServer 未回报保护状态」，查看隔离实例的 Worker 日志是否出现
   `memoryVault protection mounted in resident Swarm Worker`，并核对默认模型、
   记忆配置、允许名单和 Worker 是否已随重启替换。若 Worker 加载了扩展但装配失败，
   已开启保护的实例会拒绝继续处理 Work／Code 请求，修复配置后重启。
6. 通过九问记忆保存一条合成敏感记忆，再在 **Work** 和 **Code** 分别新建文本会话，
   请求召回该记忆。检查原会话审批、模拟模型收到的实际文本，以及原始值是否被遮盖。
   用包含子任务的请求验收两张消息审批卡，分别检查中止时对应接收端无消息入站。
7. 在管理页关闭保护，再新建 Work／Code 会话确认返回原生路径。已有会话保留绑定，
   正在等待审批的外发仍须按原来的规则处理。可重新打开管理页恢复保护。

保护状态以 Worker 回执为准，扩展清单的 `enabled` 仅表示页面可打开。状态库暂时无法
读写，或上一个 Worker 的回执仍有效时，当前 Worker 暂停准入并定期重试。设置页使用
Swarm 登录 Cookie，复用实例所有者身份，不回显模型密钥或 SDK 私有配置。
首版允许列表只支持无自定义认证头的 Streamable HTTP MCP，远程地址使用 HTTPS，
回环验收可用 HTTP。记忆只读，自动写回仍关闭。

本地验收使用发布分支源码、标准启动命令和原生 Web 会话，登录使用隔离的测试会话。
冻结桌面安装包须单独验证内置 Python 环境是否能加载独立插件 wheel、读取用户扩展目录并
导入所需依赖。
