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
| `tool_default_project` | 空串 | Work 宿主可指定工具的缺省项目。空串关闭注入；非空值须为字符串，禁止首尾空白、点目录、路径分隔符及 NUL。已传入的非空项目优先，Markdown 工具显式传空串仍指向根目录。独立调用默认关闭，Code、Team 忽略。 |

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

本机 Provider 只连接已运行的服务。可由 Swarm Worker 启动服务，或由用户手动执行
`jiuwen-memory service start` 后再执行 `jiuwen-memory connect jiuwenswarm`。
本机 Provider 读取 `installs/<install_id>/token`，`prefetch` 走 `/local/hook/recall`、`sync_turn` 走
`/local/hook/capture`，Scope 保持 SDK 五维直映射（不重写身份）。Swarm 场景要求 Rail
在召回和写回时传递同一组 `host_session_id` 和 `event_id`。两轮输入相同也独立写回，
Provider 重建后仍可凭同一标识匹配服务端未过期的待写记录。缺少 `event_id` 时仍召回，
写回返回 `not_written`。未启用场景的旧接续入口仍可复用 prefetch 生成的轮次 ID。
Provider 退出只释放租约，
不关闭服务。迁移旧 SDK 数据用 `jiuwen-memory migrate jiuwenswarm --config <旧配置>`，需要精确
主体时加 `--actor-from-host <export_actor() 导出的 JSON>`。

## Swarm Work／Code 敏感记忆管控

### 读取与使用分别设置

在 **mV → 敏感记忆使用保护 → 记忆使用与扫描策略** 配置。下列设置只管理九问记忆。
不带记忆来源的正常聊天和工具操作不受这些开关限制。

| 设置 | 默认值 | 生效条件与结果 |
|---|---|---|
| 敏感记忆使用保护 | 开 | 新会话接入 memoryVault。关闭后清除原文读取授权 |
| 允许 Agent 读取敏感原文 | 开 | 关闭后只读脱敏内容，清除并禁用 S2、S3 授权。再开启时两项均保持关闭 |
| S2 个人隐私 | 开 | 后端授权后，主 Agent 可以读取手机号等 S2 片段 |
| S3 高敏信息 | 关 | 可授权读取其他 S3 片段。受保护的凭据不进入模型上下文 |
| 模型请求 | 开 | 允许将记忆用于推理。关闭后跳过自动召回，不影响无记忆的对话 |
| 工具调用 | 开 | 允许已有记忆来源的会话使用受控工具 |
| 回复用户 | 开 | 允许将记忆用于原会话的最终回复 |
| 子 Agent 通信 | 开 | 允许受控派发和回传。子 Agent 不继承主 Agent 的原文读取权限 |
| 凭据使用 | 开 | 允许用短期引用申请使用凭据，每次实际执行都要审批 |

**新安装的八项外发策略默认自动继续。** 例如，获准读取的手机号可以随请求直接发送给
已登记的模型。希望先确认时，在「外发控制」将「模型请求」的 S2 选为「每次询问」。
希望模型始终看不到手机号时，关闭 S2 原文读取。升级保留原有开关，旧版未设置策略的出口沿用逐次询问。

每个出口都能分别选择 S2、S3 的处理方式。关闭「允许使用」后，对应的处理方式不可选。

| 方式 | 结果 |
|---|---|
| 自动继续 | 优先原样发送已获准的内容。原样发送未获准时，改发复检通过的脱敏稿。两者均不可用时中止 |
| 每次询问 | 在原会话显示审批卡，只提供当前权限允许的操作 |
| 自动脱敏 | 发送复检通过的脱敏内容，无法安全替换时停止 |
| 自动中止 | 阻止本次发送或执行 |

同一请求涉及多个等级时采用来源与实际内容中的最高等级。自动处理不跳过目标和权限检查。
例如，请求同时含有明文密码和手机号且不能原样发送时，插件使用整份脱敏稿，两个值都会被遮盖。

一条记忆同时包含电话和密码时，单独授权 S2 仍会隐藏密码。读取权限受后端资源权限、
等级的 `reveal` 和当前版本约束。审批卡的「继续外发」只发送已获准读取的当前候选。
「脱敏外发」使用插件复检后的文本。「中止外发」取消本次操作。凭据使用另有一张审批卡。
扫描页面的分级只影响使用阶段。SDK 标记的等级不能降低，读取时始终检查凭据，保护历史明文。
若本地检测器无法从还原结果重建相同的脱敏候选，插件只交付脱敏文本。
子 Agent 策略覆盖插件已装配的
派发、追发和回传路径，不覆盖其他通信渠道。只有主 Agent 可以从记忆中读取授权原文。
例如主 Agent 可以转发获准的手机号。若选择脱敏外发，子 Agent 只能收到 `[PRIVATE]`，
不能凭继承的来源取回号码。受保护的子 Agent 不开放独立的原生记忆检索工具。

### Work 和 Code 如何读取不同类型的记忆

- 对话分别检索当前所有者的普通记忆和经验，覆盖视频转写、字幕和摘要等入库文字。
  插件不自动扩大到团队共享经验空间。还会读取当前用户的
  `user_profile.md`、`memory_summary.md`。例如输入 `/support-call 联系客户`
  会额外加载已发布到本机技能库的 `distilled/support-call/SKILL.md`。
  技能名只从用户本轮指令解析。无权访问或文件已变更时不会按旧授权发送。
- 原生记忆 Rail 继续负责写入。保护开启后，同一会话只执行一次受控预取。
  原生检索、读文件、查看画像等工具也通过受控读取器交付，需同时允许模型和工具使用记忆。
  工具历史保留脱敏视图。插件在实际模型请求中按当轮工具调用和来源复核原文授权。
  写入和编辑复用原生 Provider，文档位置和替换目标不能随审批更改。视频提交和状态查询
  只在原生 Provider 提供该能力时可用，文件、任务权限由后端校验。个人版不会借用个人身份
  读取团队文档。团队版宿主的安装和会话接入需要单独验证。
- 受保护的凭据及同段配对邮箱即使被摘要引用也保持隐藏。普通外发批准不授予凭据使用权。

### 让模型使用凭据而不读取原文

新安装默认开启凭据使用，关闭 S3 原文读取。升级保留已有设置，旧版未配置凭据使用时
仍保持关闭。无需填写记忆 ID、版本、片段序号或登录地址。

例如，用户说“用我保存的凭据解锁回访系统”。自动召回或主动检索命中可用凭据时，
主 Agent 拿到形如 `[JW-CRED:v1:…]` 的短期引用。当批结果只提示一次
“以下凭据引用可直接作为工具参数使用，执行时由系统自动替换。”
用户手写相似字符串不会签发引用。普通召回、只含脱敏文本的结果和全局提示词均不增加说明。

1. 选择可信的 MCP 服务并加入本实例允许列表。只有明确作为凭据最终接收方的服务才适合
   处理秘密。工具应只接收一个字符串字段，声明 `writeOnly: true` 和 `format: password`。
   例如下列工具的 `inputSchema` 可以接收完整引用。

   ```json
   {
     "type": "object",
     "properties": {"password": {"type": "string", "writeOnly": true, "format": "password"}},
     "required": ["password"]
   }
   ```

2. Agent 原样传递引用。原会话的“凭据使用审批”卡显示实际工具、服务地址及字段，
   只能选择**允许本次使用**或**拒绝使用**。普通外发的自动继续、脱敏和审批都不能替代它。
3. 执行前再次检查当前会话、权限、记忆版本、服务地址和工具参数。只有在发出这次
   `tools/call` 请求时才填入真值。服务须返回标准 JSON 成功回执。Agent 只获得
   `{"status":"completed"}`，收不到服务响应正文。此状态表示工具调用成功，不判断第三方登录态。

**支持范围**

- 同一会话可使用多条记忆和多个片段。每个引用最多有效 10 分钟，过期或记忆更新后请重新召回。
  当前每次调用仅还原一个字段。拒绝、撤权、目标改变或无法核验时不会注入。收到请求后的
  行为由目标服务负责，不应批准会转发给其他模型、记录明文或接收方不明的服务。
- 模型认证只接受可信宿主在限定单一目标的请求客户端中显式提供的 Bearer 引用。
  每次实际发送均需单独审批，包括重试。普通 Work／Code 使用原有 Swarm 密钥，
  插件不会从对话或记忆列表自动挑选推理密钥。
- 受控文本子 Agent 可按通信权限接收引用。WorkSwarm 的浏览器子 Agent
  无法在当前接线核验最终页面和字段，暂不支持凭据代填。普通无引用业务沿用原有流程。
  插件不添加登录工具、取回原文的工具或网页自动化脚本。

### 自定义装配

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
派发和回传分别按记忆来源与实际内容判定。选用「每次询问」时，审批卡在原会话显示。
运行时发生重建后，需要新建会话登记可信来源。

要复验原生会话，在同一个 Python 环境安装记忆 SDK、插件和 WorkSwarm 0.2.12，
使用对应构建锁定的 agent-core、Agent Gateway 和 E2A。对照 Windows 桌面版时，
可在 `resources/backend/_internal/workswarm-0.2.12.dist-info/METADATA` 核对依赖版本。
从仓库根目录执行：

```bash
python -m pytest -rs tests/integration/jiuwen_memory_adapter/jiuwenswarm/test_jiuwenswarm_binding.py
```

检查 Work 和 Code 的用例均执行且通过。它们走 Swarm 原生会话 API，核对已挂载的
`JiuwenMemoryRail` 与追加的 `JiuwenSecurityRail` 同属一个 DeepAgent 实例。用例使用真实 SDK、
本地 MCP 与回环 HTTP 模型协议端。通用授权用例验证原文交付及继续、中止、脱敏三种外发结果。
凭据用例见 `test_credential_use.py`，通过原生 Worker 和设置页核验凭据逐次审批、
MCP 实际收件及回显隔离。用例使用合成数据，无需真实账号和模型密钥。

### 安装到个人版 Swarm

memoryVault 面向个人版 WorkSwarm 0.2.12，Python 环境和 Windows 桌面包共用一个安装入口。
桌面安装时指定 WorkSwarm 安装目录，安装器在写入前核对前端和后端版本。
Gateway 和常驻 AgentServer Worker 从同一实例的数据目录加载 Application Plugin。
宿主必须包含支持公开脱敏视图的九问记忆 SDK、框架和 regex 等运行依赖。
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
3. 退出对应的 Swarm 实例和常驻 Worker。在仓库根目录准备安装环境。
   Windows 桌面版可用独立的 Python 3.11 及以上环境，源码版用 Swarm 的 Python 环境。
   两个包应来自同一份代码。升级时先把旧的 `memoryvault` 扩展目录移出搜索路径，
   保留实例内的 `infra/memoryvault`。桌面安装器遇到已有扩展时会停止，避免覆盖。
   若写入或替换 `installation.json` 失败，安装器会清理临时配置并撤回本次发布的扩展。
   解除文件占用或修复目录写入权限后，可直接重试原命令。

   ```bash
   python -m pip install ".[security]" ./jiuwen_memory_adapter/agent_security
   ```

   以下命令中的 `--workswarm-dir` 指向含 `WorkSwarm.exe` 的程序目录，
   `--data-dir` 指向这个实例的数据根。Python 源码版省略 `--workswarm-dir`，
   安装器会使用当前 Gateway 的目录接口。

```powershell
python -m jiuwen_memory_adapter.jiuwenswarm.security_install `
  --workswarm-dir 'D:/WorkSwarm' `
  --data-dir 'C:/path/to/.jiuwenswarm' `
  --owner '从 Swarm 登录状态取得的 userId' `
  --origin 'http://127.0.0.1:5173' `
  --memory-config 'C:/path/to/jiuwen-memory.yaml'
```

   安装器会核对实例声明的配置版本。遇到版本冲突，请先用 WorkSwarm 0.2.12
   打开该实例完成配置迁移后再退出。扩展位于 `profile/application_plugins/memoryvault`。
   扩展自带 memoryVault 核心、适配代码和网页资源，程序安装目录保持原样。
   文档行范围由扩展内的 `document_range.py` 解析，无需宿主提供 `memory_tools.py`。

4. 用 Swarm 原有方式启动。Python 环境的标准命令为
   `python -m jiuwenswarm.start_services all`。打开启动提示中的 Web 地址，然后用
   同一个所有者账号进入工作区左侧栏的 **mV**，打开 memoryVault 设置页。若首次启动有
   模型配置引导，完成或跳过引导后再点击。Gateway 和 Worker
   会自行加载扩展，无需单独运行 Worker 启动脚本。若实例启用了扩展允许名单，
   将清单名称 `memoryVault` 加入名单后重启。
5. 新安装默认开启「敏感记忆使用保护」。打开页面，确认配置摘要出现，状态为「新会话保护已生效」。
   「记忆写入脱敏」只读展示所选九问记忆配置的 `privacy_enabled`。读取 Worker 的
   在线状态无法证明独立写入端已应用配置。可写入一条合成样本检查实际文件和读取结果。
   旧的凭据明文写入兼容选项已移除。写入端也要打开九问记忆的隐私保护，使用同一份
   记忆库、片段库和密钥。既有明文数据需另行迁移。
   展开「记忆使用与扫描策略」，按需设置原文读取、外发和扫描类别。保存后新建会话。
   关闭读取权限会阻止后续授权和外发，已经发送的内容无法收回。
   已选中的动态 MCP 工具由插件包装后直接出现在 Swarm 的工具列表中，发送前会检查记忆策略。
   打开使用保护开关后等到「新会话保护已生效」再新建会话。若始终显示
   「AgentServer 未回报保护状态」，查看隔离实例的 Worker 日志是否出现
   `memoryVault protection mounted in resident Swarm Worker`，并核对默认模型、
   记忆配置、允许名单和 Worker 是否已随重启替换。若 Worker 加载了扩展但装配失败，
   已开启保护的实例会拒绝继续处理 Work／Code 请求，修复配置后重启。
6. 通过九问记忆保存一条合成敏感记忆。将待测出口和子 Agent 通信的对应等级设为「每次询问」，
   再在 **Work** 和 **Code** 分别新建文本会话，
   请求召回该记忆。检查原会话审批、模拟模型收到的实际文本，以及原始值是否被遮盖。
   用包含子任务的请求验收两张消息审批卡，分别检查中止时对应接收端无消息入站。
7. 在管理页关闭保护，再新建 Work／Code 会话确认返回原生路径。已有会话保留绑定，
   使用过记忆的待审批操作在执行前重新检查授权。重新打开保护后需要重新授权原文等级。

保护状态以 Worker 回执为准，扩展清单的 `enabled` 仅表示页面可打开。状态库暂时无法
读写，或上一个 Worker 的回执仍有效时，当前 Worker 暂停准入并定期重试。设置页使用
Swarm 登录 Cookie，复用实例所有者身份，不回显模型密钥或 SDK 私有配置。
首版允许列表只支持无自定义认证头的 Streamable HTTP MCP，远程地址使用 HTTPS，
回环验收可用 HTTP。原生记忆工具仍可按权限写入，插件不自动写回。

请分开检查模型请求与工具收件。模型返回的工具参数在进入框架前已经过结果检查，
「继续外发」不会还原这个阶段已遮盖的内容。用接收方的记录核对每一步的实际结果。
