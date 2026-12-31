# JiuwenSwarm 记忆 Adapter

## 模块地图

- `security_install.py` 选择个人版 WorkSwarm 的安装布局。`sdk_entry.py` 从 Python 环境加载，
  `desktop_entry.py` 从扩展私有包加载，均由 `extension.py` 注册管理页和 Worker。
  `security_control.py` 与 `security_policy.py` 维护所有者设置、版本及 Worker 回执。
  `security_host.py`、`security_worker.py` 和 `security_binding.py` 装配原生 Work 与 Code 会话。
  security_credentials.py 复核实际 MCP 接收方和模型认证目标，调用通用凭据服务。
  `security_memory_tools.py` 管理原生读写、团队、视频工具的权限边界和安全回执。
  `ReadToolProjection` 在单轮内按主体和调用 ID 关联脱敏回执与授权内容，仅在模型请求副本中替换。
  `security_rail.py`、`security_messages.py` 与 `security_delivery.py` 负责调用、消息和回复边界。

| 文件 | 职责 |
|---|---|
| agent_memory_provider.py | Provider、HTTP/普通 SDK 客户端、共享 SDK continuity 客户端、本机服务客户端 `_LocalClient`；continuity_request 校验 DTO 并注入可信上下文 |
| experience_author_key.py | 内置 SDK 装配经验评价器之前，获取或原子保存部署作者密钥 |
| memory_scene.py / memory_scenes.py | 场景协议、请求级上下文与独立实例工厂注册表 |
| base_document_scene.py | Code/Team/Work 共用的项目绑定、文档写入配置、`tail_within_budget(20, 2000)` 预算裁剪、预取超时保护 |
| work_memory.py / coding_memory.py / team_memory.py | Work/Coding/Team 工具、预取、项目归属、提示词及普通 SDK 配置要求 |
| memory_background.py | 按文档目录共享普通短事实巩固和画像后台运行时，登记文档模式的用户任务；同一目录按用户共享进行中的记忆操作计数，运行时装配时绑定就绪判断 |
| pipeline_profiles.py | 普通文档的具名写入配置与 Team 抽取器装配 |
| memory_tools.py | 共用工具定义与文档读取、编辑操作 |
| document_range.py | Provider 和桌面扩展共用的文档行范围解析，不依赖宿主工具模块 |
| recall_contract.py | Work 预取策略请求头、协议版本、旧服务兼容值与搜索上限 |
| sdk_runtime.py | 同进程共享 runtime、lease、统一有界执行池和真实在途操作计数、关闭状态机 |

## 行为铁律

- Work 的工具项目默认值由 Provider 按工具声明的可选 `project` 处理。宿主指定
  `tool_default_project` 时才启用，保留传入的项目和 Markdown 工具显式空串的根目录语义。
  独立调用及 Code、Team 的项目绑定保持各自规则。

- 默认装配将全局 `llm_max_tokens` 标记为普通请求默认值，读取 `JIUWEN_MEMORY_MAX_TOKENS` 后仍允许宿主覆盖。Dreaming 单独计算额度，保留模型实例显式限制。

- 仅 Work HTTP 前台主检索使用默认条数时发送[预取策略标记](../../docs/specs/S02-memory-api.md#jiuwenswarm-ee-的-work-自动预取)，请求体保留旧服务兼容值。显式条数、主动搜索、补召和 Local 共享检索保持原路。请求头按次合并，不修改共享客户端状态。
- `_AgentMemoryClient.supports_work_prefetch_policy()` 默认关闭，仅普通 HTTP 开启。`BaseDocumentScene.search_memory_client` 优先处理项目共享，再按能力调用 `search_work_prefetch_default`。声明支持却缺少实现时抛出 `NotImplementedError`，失败沿用该路预取降级，不重发。
- `pipeline_profiles.py` 提供共用的有效经验候选条件。Local 开启技能归纳时只写草稿到实例数据目录下的 `skills/distilled`。HTTP 共用装配函数，沿用原发布检查。

- Swarm 侧栏显示 mV，设置页显示 memoryVault。写入脱敏状态只读展示记忆配置，Worker 回执只证明使用保护状态。会话使用保护开关只更新本地期望状态。
- 新安装开启保护、原文读取、S2 和专用凭据使用，关闭 S3 原文读取。四个出口按 S2、S3
  独立配置，默认自动继续。原样发送未获准时仅可改发允许且复检通过的脱敏候选。
  升级不扩大已有授权，缺失策略的旧配置保留逐次审批。
- 策略和使用保护开关共用修订号。新会话取 Worker 已应用的策略快照，已有会话保留原快照，原文读取、外发和凭据使用还要检查当前权限。
- memoryVault 的安装目标为个人版 WorkSwarm 0.2.12。Python 宿主使用 Gateway 的目录接口，
  Windows 桌面版校验前后端版本，扩展位于 `profile/application_plugins`，复用宿主 SDK。
  管理页和 Worker 共用实例的 `infra/memoryvault`。桌面安装最后替换 `installation.json`，
  替换失败时只撤回本次发布的扩展，保留已有配置。
- Gateway 拒绝损坏安装清单和无有效所有者会话的管理请求。Worker 保留记忆后端既有安全配置，遇到装配冲突时拒绝启动受保护路径。
- 控制库初始化校验检测类别的展示标签、分组和默认分级。
- 原生 JiuwenMemoryRail 和 JiuwenMemoryCodingRail 仅在受保护会话内代理预取。
  版本相关的 Provider 绑定、缓存清理与工具归属核验集中在 `_NativeProvider`。
  Code 主子 Agent 共享 Provider，分别核验工具注册和缓存，保留原生写入和
  生命周期，退出时恢复。原生记忆读取需验证注册卡和实时策略，不能绕过 SDK 来源登记。
  个人画像、长期摘要和显式选择的技能均复用文档版本校验。
  主动读取的授权正文只能在本轮模型请求副本中匹配工具名、调用 ID、主体及脱敏结果后使用。
  写入与视频工具须固定路由，复核原生 Provider 和真实参数。团队工具还要求成员与 SDK 范围匹配。
- 短期凭据引用只在已签发的召回批次提示一次，不修改全局提示词。原生 MCP 普通调用沿用原通道。
  只写密码字段和推理认证头在最终发送处逐次复核并注入，未核验的浏览器、脚本等路径拒绝还原。
- 读取开关关闭时清除 S2、S3 授权，重开不得恢复。凭据使用和工具权限不授予原文读取权。
- 工具和模型鉴权各自核验真实目标，单次审批。不得将秘密写入普通工具参数或模型消息。
  主 Agent 才能请求显式原文授权。子 Agent 可接收获准转发的正文，来源继承不授予原文读取权限。
  来源登记与最终发送都要重新核验，审批卡只展示脱敏预览。
  配置页不改变九问记忆写入策略，原生 Provider 与受保护会话的只读接线分开维护。
- Local 与固定个人 HTTP 的文档基线通过 configure_local_experience 复用 SDK 经验组件，保留普通文档路由。Swarm 原生轨迹默认标记来源 jiuwenswarm。
- 内置经验配置默认开启技能生成，保留用户显式设置的 `skill: false`。Local 仅输出草稿，SDK 和 HTTP 沿用各自的发布策略。

- 内置 SDK 的经验文档模式直接输出 `skills_dir/distilled/<skill_name>/SKILL.md`，保留现有同名技能，不启动发布清单同步。HTTP 与其余仍使用技能清单的模式同步时，仅更新或清理带当前空间来源标记且正文摘要未变的文件。

- 经验检索不按 experience_capabilities 或 tier 排除条件动作；该清单只用于非空时的技能同步筛选。空间授权及经验类型、类别过滤保持生效。

- Team 显式工具支持 kind=daily，提交 infer=False、record_kind=daily 的单源项目日记；auto 和自动回写保留抽取。工具回执包含 written 和 status，零新增为 no_new_memory，不能向用户宣称新增成功；客户端计数来自完整返回数组，不能用首条 ID 估算。
- 企业版 Work 主成员的普通项目加上 URL 编码的用户前缀后须与群体项目一致，团队也须属于该用户。工具注册时检查宿主配置和原文回调，初始化后还要求空 session。配置不匹配时关闭个人日程写入和普通项目补查，保留原有群体查询。未配置这项能力的 Team 仍按原项目补查普通事实。
- 主 Agent 依据完整消息判断本人日程、保存意图、取消及撤回，含糊时先确认。适配器只忽略首尾空白，要求 kind=personal_daily 的内容与宿主完整原文一致，拒绝省略保存指令、截句或改写。按宿主原文提交单条 user 来源，项目、来源角色和个人标记都不接受模型指定。预取和主动检索只补查普通项目的长期事实及标记过的个人日程。
- Work 和 Code 的显式事实写入与普通对话自动回写均使用 `source_app="jiuwenswarm"`，`agent_label` 取自当前作用域的 `agent`。
- Team 自动回写和主动提炼通过 add 的 `system_metadata["sources"]` 提交材料。用户原文、派单和交付均由宿主标记来源。
- 普通 Work/Coding/Team 后台 `sync_turn` 捕获写入异常、记录警告并返回，不自动重试；面向 LLM 的显式读写工具统一返回 `{"success": true, ...}`（含 0 抽取/去重或 0 命中检索）或 `{"success": false, "error": "<安全原因>"}`，不再暴露 `stored`/`item_id`；HTTP/SDK 检索失败抛出异常，显式工具返回失败；普通 SDK 未开启文档模式时跳过群体项目补查；预取按来源独立降级；视频和 continuity 工具的调用错误带 `success: false`，作业状态、接续回执与未注册内部工具保留原格式；任务取消继续向上传播。
- 6 个显式写入/编辑工具（`agent_memory_conclude`、`agent_memory_edit_md_file`、`agent_memory_coding_memory_write`、`agent_memory_coding_memory_edit`、`team_memory_write`、`team_memory_edit`）的工具描述与场景系统提示词统一约束为“仅在用户明确要求记住/保存或修改/更正/删除时调用”，常规对话与团队交付依赖后台自动抽取，避免主动调用双写。
- 群体请求用可信宿主绑定坐标；Swarm 个人版内置 HTTP 服务以路由用户注册认证身份，未指定时使用 `developer`；普通工具与 Portal 都使用配置的 `session_id`，默认空串。HTTP 成员管理使用 Memory 预登记的专用身份，数据请求使用普通身份。

- 普通 Work/Coding 按场景策略执行；文档模式且已启用 Dreaming 的 SDK 会话可通过宿主共享 Runtime 登记个人任务。接续预取与回写保持优先，SDK 接续只注册任务/恢复工具，不将文档工具交给接续客户端。
- 普通进程内 SDK 和 HTTP 的前台预读经本人授权读取 Dreaming 画像，将非空正文作为独立小节追加到原有预读。画像读取失败或不可用时保留原结果。HTTP 画像请求不改变普通记忆读写的熔断状态。USER.md 与相关记忆召回继续沿用各场景策略。
- Local Provider 的自动轮次走本机 Hook，显式工具走同一服务的 /v1。服务按安装令牌核验项目并执行 Team 权限检查。普通轮次由服务复用 Work/Code/Team 场景策略。Portal 使用短时启动凭据。
- Local Provider 的 Hook、显式工具和租约共享已验证的安装凭证。按 [S11](../../docs/specs/S11-cross-agent-continuity.md) 处理轮换，认证重试最多一次，不能改换项目或主体，也不能重放执行状态不明的写入。
- 0.2.2 文档迁移后，文档、Team 成员关系和任务统一使用 Local 安装身份和固定项目空间。Provider 不再切换到旧 HTTP 用户。
- Local Provider 的 `local_home` 可绑定宿主选择的专属目录；未传时沿用环境中的目录。关闭 Local 客户端时禁止自动重连，并与正在建立的连接串行；Provider 仅释放租约和客户端，独立服务的所有权与退出等待由常驻 Worker 持有。
- Local 场景的 recall 和 capture 请求级 project 均取安装空间。recall 的 scene.project 沿用 SDK/HTTP 的业务项目解析，Team 优先使用群体项目坐标，缺失时沿用构造项目。capture 只传 scene_route 摘要用于匹配，复用该轮已保存的场景。Team 构造项目回退仅用于普通项目补召，不得补入可信群体坐标。
- Local Work/Code 的显式搜索和普通正文预取可以向本机服务声明同安装项目共享层查询。服务只在默认文档 / SQLite 装配中验证已连接安装和安装项目后，分别调用原有单 Scope 检索，再按各路名次轮流合并并去重；私有路保留文档 `project` 条件，共享路匹配空 `project`，其他过滤不变。业务项目仍通过 `scene.project` 进入文档坐标；画像溢出、Team 和通用客户端不启用共享双查，自动预取共用原有时限，跨 Scope 分数不直接比较。其他连接方式保持单 Scope。
- Swarm 的本机 Team 成员管理通过 Provider 的公开 `local_collective_membership()` 取得安装归属和成员操作。Provider 持有并关闭底层连接，宿主在 Provider 的使用周期内调用成员操作。
- Code/Team 分别继承 BaseDocumentScene，仅复用项目绑定、文档配置与超时保护；工具、Pipeline 和召回策略各自定义，Team 不继承 Code。
- 受管 HTTP 的 Team 在注册工具前探测存储能力，未知时释放连接并允许重新初始化。索引模式通过搜索接口分别查询成员和同用户共享画像，保留 Work 本人项目的补查条件，禁用 Markdown 工具。宿主会话 ID 仅隔离短期指代上下文，不写入共享 Scope。当前轮 `occurred_at` 与后续引用的 `observed_at` 共用排队前记录的时间。排队期间重新绑定 Agent 不改变原请求的客户端、Scope、群体坐标和历史绑定。Work 和 Code 的同项目补查接受 `collective_document` 或 `collective_index`，仍要求无 Team 绑定且 session 为空。
- 普通 Coding/Team 在配置来源解析后覆盖 write_document=true；SDK 接续保留独立配置基准，不应用场景覆盖，HTTP 不应用本地 SDK 配置。
- 内置文档 SDK 配置显式声明 `markdown_store.default.params.root: "."`，供文档存储和看门狗共用。配置片段可以覆盖该目录。
- 内置 SDK 写入装配显式设置 `write.default.params.lock_wait_ms=130000`，允许宿主配置覆盖；不修改通用锁默认等待、租约或宿主调用总超时。
- 单条写入工具保留 SDK/HTTP 写锁超时、HTTP 请求超时与连接失败的安全提示；HTTP 超时表示结果未确认。单条写入的锁竞争不触发服务熔断，其他传输失败仍计数；后台 batch_add 保留逐项结果与降级语义。显式文档读写拒绝格式错误的 HTTP 响应，合法空数组表示零条目。
- 写入工具将模型连接、鉴权、限流及超时的安全错误传回调用方；HTTP 502/504 的模型错误不退化为笼统的 HTTP 状态提示。
- HTTP 明确返回模型领域错误时清零服务连接失败计数，不触发共享读写熔断；显式调用透传错误，默认调用记录脱敏告警后降级。传输故障和其他服务错误保持既有熔断规则。
- HTTP 客户端写入超时默认 300 秒、读取 30 秒；不改变单次 LLM 超时或宿主调用预算。
- 注册表仅保存工厂，每个 Provider 创建独立场景；普通文档可注入宿主持有者共享 Runtime；未注入时各自持有。资源锁与接续共享池保持独立。
- sdk_runtime.py 中的共享池只适用于 mode=continuity、持久 fixed_path SQLite Registry；HTTP 和普通 SDK 不进入共享池。
- Pool 按规范 Registry 路径排他，同路径不同配置/主体返回冲突；Provider 不共享请求安全上下文。
- Registry 路径与配置摘要通过 `jiuwen_memory.api.sdk_continuity_runtime_identity` 取得；Adapter 不直接导入内核配置或安全类型包。
- 经验文档开关通过 `jiuwen_memory.api.should_write_document` 归一。
- 经验作者密钥由内置 SDK 装配注入，部署配置和环境变量优先；本地生成的密钥存放于部署配置目录。
- Provider 在调用线程取得可信安全上下文，客户端只执行已经转换的参数；业务 payload 不能注入 security。
- submit 接受的任务追踪到 concurrent future 实际结束，超时/取消不得传播成底层任务取消。
- SDK continuity 的读写操作共用执行池；globals.sdk_max_workers 默认 16（正整数），globals.sdk_max_queue_size 默认 256（非负整数，0 表示不预留等待容量）。执行及等待槽位合计限制为两者之和，满载时在提交前抛 RateLimitedError，不执行请求。Registry 修改仍由内部实例锁保护；不承诺读写提交顺序，需要读到本次写入时先等待写入完成。
- 并发参数属于可信装配配置，首次 acquire 时校验并纳入共享配置摘要；省略和显式默认值兼容，同 Registry 使用不同参数返回冲突，改值需释放旧 runtime 后重装。取消/超时不归还仍在执行或排队的操作槽位。
- 本机连接的每个 Provider 客户端独立续租、释放常驻服务，安装身份仍用于认证。
- 最后 lease 离开且所有已接受调用结束后关闭；关闭中不准入，关闭失败不复用，不能依赖 GC 释放锁。
- 符合条件的 SDK 文档实例按固定 Markdown 目录和 SQLite 索引共享本地 Portal。配置覆盖和实例 ID 归 Runtime 所有，每个 Provider 分别注册浏览器授权来源。ID 或配置库冲突只影响 Portal 接入。退出时先注销来源并排空其请求，Runtime 确认关闭后才释放实例 ID。
- Portal 为兼容旧宿主继续接受并忽略 `portal.allowed_frame_origins`，收到非空值时记录弃用警告。嵌入无需来源配置。
- 其他 SDK 接续实例的 Portal 由 pool entry 持有。Provider 只借用 handle，退出时注销自己的来源。最后 runtime lease 释放并排空在途操作后，先关闭 Portal、等待浏览器请求结束，再关闭内核；Portal 关闭失败时不关闭仍可能被使用的内核，并禁止复用。
- HTTP 工具与角色模式沿用既有入口；SDK continuity 暴露任务/恢复工具，日常读写由 prefetch/sync_turn 或 continuity_request 执行。
- 进程内 Portal 启动授权在签发时固定 Provider key；省略时只允许唯一已注册来源，多来源必须显式选择。请求拒绝空 key，来源注销后不能转用其他 Provider；未知或已注销 key 不得签发新链接。
- SDK 的 `portal.task_space` 绑定只读任务页，独立于个人写入范围；HTTP 的任务空间由服务端配置。
- Local 任务工具提供 `close`：用户确认整体任务完成或上下文明确整体交付完成时，携带宿主会话和轮次调用 `complete-task`。`completion_pending` 表示已登记意图，最终状态由本轮记忆回写后提交的任务真源决定，不把记忆正文中的完成描述当作状态。
- Local 客户端仅记录成功的非后台 recall 中可被 capture 对应的活动轮次：场景 recall 必须有宿主 `event_id`；非场景 recall 可复用保存的 `_turn_id`。后台召回不创建活动轮次，也不得移除同 ID 的前台轮次。活动轮次按会话隔离，30 分钟过期且每会话最多保留 32 个。bind/close 缺少宿主显式轮次时，只能复用该会话唯一的未过期活动轮次，多轮并行时拒绝猜测。回写发起后移除对应活动轮次，后续工具不得复用已结束轮次。任务错误同时识别服务响应的 `message` 与 `error`，避免把具体校验原因隐藏为 HTTP 状态码。
- Swarm 完成流程在最终记忆写入成功但任务状态读取或 close 被权限拒绝时，保留已提交回执并将本地操作置为 `stopped` 终态；结果说明记忆已保存，并区分任务仍开放或状态无法确认。不得把该情况映射为 capture HTTP 403，也不得自动重试已停止操作。
- continuity 调试日志使用 `[continuity.*]` 标记，记录操作、Session/task/binding/event 身份、条数、缺口和耗时；不记录正文、查询描述或凭证。Provider 沿用宿主 logger 名，sdk_runtime 使用本模块 logger，由宿主按需转发。

## 与其他子目录的边界

本机连接模式（F17）：`connection="local"` 的 `_LocalClient` 经 `ensure_service` 只发现已运行的本机服务，首次连接和重试都不能启动服务，读取 `installs/<install_id>/token`。场景客户端按服务登记的安装主体和项目构造数据请求。本机客户端的 `prefetch` 调 `/local/hook/recall`，`sync_turn` 调 `/local/hook/capture`；轮次标识优先使用 `event_id`，否则由 `prefetch` 生成并在 `sync_turn` 复用，两者皆无时跳过写入。租约随 Provider 生命周期获取和释放，Provider 关闭不触发停服。连接建立失败时客户端重新发现服务并重建 HTTP/Service 客户端后重试一次；已发出的请求超时不重试。`export_actor()` 返回 `bound_scope()` 五维，供 `migrate jiuwenswarm --actor-from-host` 使用。Work 场景在 HTTP 和 Local 初始化时读取 `/healthz`，仅在 `video_ingest` 为布尔真时提供视频提交和查询工具。两个请求沿用同一鉴权和 Scope 映射。Local 使用安装主体和安装空间，工具参数 project 只用于业务归属。不要读取或上传客户端路径。

Work／Code 安全接线复用已安装的 memoryVault，身份和轮次绑定、MCP 连接及扩展生命周期由 Swarm 宿主负责。
安全 Rail 必须挂载到 Swarm 管理的会话 DeepAgent 上，缺少原生实例时拒绝装配。
扩展保留原生子 Agent 配置。受保护子消息在入队或原生执行前
确认最终候选，结果批准后才交给原生聚合器。装配时拒绝无法复核来源的旧会话。

Work 普通会话在 SDK、HTTP 和 Local Hook 共用场景召回、Dreaming 文档注入顺序和正文预算。各接入层负责已鉴权的整文档读取和独立超时。

MemoryAPI 执行授权和任务操作；Adapter 不维护任务目录或业务任务映射，也不为单个 Session 关闭共享内核。
JiuwenSwarm 的 ContinuityRail、用户候选确认和 metadata.json 激活指针属于上游宿主。

Team 的项目、团队和 Group 坐标由宿主绑定。工具使用同一绑定的读写客户端。项目日记及记忆文件的文档边界由 Memory 校验，项目或团队的预取兜底使用已授权文档。

Work 给定项目时，自动召回与搜索工具使用 project 等值过滤；Work 自动预取以 `OR` 条件覆盖提炼层（`semantic`/`core`/`procedural`）与 `daily_memory`（含 `tier="episodic"` 的完整单轮日记），继续排除无类别 `episodic` 原始对话、`team_memory` 与凭据，并并行读取画像、检索结果和绑定项目的文档，在没有有效检索结果时选用同项目 `MEMORY.md` 预算尾部（未绑定项目时不做无项目 `MEMORY.md` 兜底）；画像独立读取 `USER.md`，并在超出预取条数/字数上限截断时补一次仅限 `user_profile` 且排除已注入条目、受独立字数预算约束的按需检索（不混入无项目 `MEMORY.md` / daily；单 agent 范围检索，跨 agent 共享 `USER.md` 补召回暂维持有界画像直读）。Work/Coding/Team 通用预取统一使用 `tail_within_budget(max_items=20, max_chars=2000)` 裁剪 `USER.md` 与 0 命中 `MEMORY.md` 兜底（过滤凭据、跳过超长单条而不截断句中）；`AgentMemoryMemoryProvider.prefetch` 按活动场景格式（Work `- ` 列表、Coding `## Project memory`）并入宿主项目补充召回；通用预取均过滤 `is_credential="true"` 凭据，显式搜索保持按需可查；手工修改含凭据的 `MEMORY.md` 块触发 `LocalWatchdog` 重建时，由于 Markdown 正文不内嵌元数据标记，重建条目将失去 `is_credential` 标记（已知边界；`TeamLlmExtractor` 凭据分流与静态加密归属后续演进/F04）。
进程内和 HTTP Provider 经整文档 Markdown API 预读 Dreaming 画像和当前项目或可信团队的长期摘要，各段独立限时。无项目的 Work 预读 Dreaming 画像和根目录的个人长期摘要，普通记忆照常召回。Team 预取画像、项目和团队文档及语义召回并行且分别限时。项目和团队独立采用召回或有界文档兜底，单段异常保留其他结果。仅当 `scope.agent == "main_agent"`、`not scope.session` 且 `project` 非空时，`TeamMemoryScene` 经 `ordinary_request()` 双向补召单 Agent 普通项目记忆（预取排除凭据、不做跨模式 `MEMORY.md` 兜底；`team_memory_search` 在 `target` 为空或 `"project"` 时合并去重），固定专家身份与隔离会话保持严格隔离。

普通文档自动同步（`sync_turn` 对 `user` 剥壳并校验双方非空白后按 `message_role="user"`/`"assistant"` 走 `batch_add`）和显式写入工具统一调用场景 write_route；pipeline/infer 不暴露为工具参数。
SDK 与 Swarm 托管的 Local 服务复用 configure_video_pipeline，调用方提供已解析的模型和目录。Local 不从 SDK 的环境变量补充凭据或目录。同名视频组件、路由、profile 或自定义规约器存在时保留宿主拓扑。
SDK 加载配置并应用场景覆盖后，仅当 write_document 归一为 true 时，通过
configure_document_pipelines 装配文档场景流程，保留具名覆盖及 default/video；
非文档 Work 保留原 Pipeline，不注入 Shadow 去重依赖。共享 Runtime 不保存当前场景。
HTTP 服务端需装配同名流程，客户端不创建本地 Runtime。查询、读改文档和后台 evolve 保持既有入口。
