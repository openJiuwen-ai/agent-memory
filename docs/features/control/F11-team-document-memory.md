# F11 — Team 场景文档记忆

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-20 |
| 影响范围 | JiuwenSwarm Adapter、文档读改、Markdown、Watchdog 与 Shadow |
| 设计依据 | D-20261113-2017-jiuwen-memory-team-upgrade、[F12 群体记忆](F12-collective-memory.md) |

## 背景

常规 Work/Code 集群和专家团共用 Team 文档场景。F11 原有项目日记读改、项目和团队文档预取兜底接入 F12 的授权与存储规则。成员治理、分享、落点和跨成员召回规则见 F12。

## 决策

- 宿主创建 Team Provider，绑定稳定身份和项目、Team、Group 坐标。SDK 和 HTTP 共用对外工具行为，面向 LLM 的显式读写工具统一返回 `{"success": true, ...}` 或 `{"success": false, "error": ...}`（去除写工具的 `stored`/`item_id`，显式检索透出客户端错误）；6 个写/改工具描述及系统提示词约定“仅在用户明确要求保存或修改/删除时调用”。Swarm 个人版内置 HTTP 服务以路由用户注册认证身份，未指定时使用 `developer`；普通工具与 Portal 使用配置的 `session_id`，默认空串。SDK 按文档根复用 Runtime、Watchdog 和 Shadow，每个 Provider 使用自己的请求绑定。HTTP 由服务端配置模型、文档根、索引和看门狗。
- Team 共用四个工具：`team_memory_search`、`team_memory_write`、`team_memory_read` 和 `team_memory_edit`。显式提炼交给群体抽取；`TeamLlmExtractor` 与单 Agent `AgentLlmExtractor` 均采用两阶段漏斗提示词——先围绕独立主题完整记录 `daily_memory`（保留显式主体、背景起因、关键细节与结论，避免碎片化），再以高门槛筛选具备跨任务/跨会话长期价值的条目（日常进度或拿不准时止步于 `daily_memory`）；`TeamLlmExtractor` 区分长期写作/协作规则（`user_fact`）与团队共识/职责分工（`experience`）并增加不记忆豁免、`kind`/`label` 归一化、真实来源和单源连续原文证据校验。显式提炼遇到模型返回非法 JSON 或顶层非数组时返回失败，合法空数组和去重按零新增处理。单 Agent 去重经 `is_memory_class_dedup_isolated` 与 `ShadowDedup` / `ProjectTeamDedup` 谓词下推把 `user_profile`、`long_term_memory`、`daily_memory` 分池隔离，避免完整日记与长期记忆互吞。抽取、落库日志按同一请求标识关联候选数、丢弃原因、去重数与写入数。工具请求携带文档目标、文件名和正文范围，可信坐标由宿主提供。
- `USER.md` 按用户归属读取和定位修订块。同一 org、space、user 和 session 内共享画像，修订沿用 SUPERSEDE 保留原归属。普通 Work/Code 的显式搜索和自动预取补充宿主绑定项目下已授权的项目条目（Work 自动预取允许相关 `daily_memory` 含 `episodic` 完整日记参与语义召回，继续排除无类别 `episodic` 原文、`team_memory` 与凭据，按对应场景格式注入）；当 `scope.agent == "main_agent"` 且 `not scope.session` 且项目非空时，`TeamMemoryScene` 亦可在 `prefetch`（排除凭据，不做跨模式 `MEMORY.md` 全读兜底）和 `team_memory_search`（`target` 为空或 `"project"`）双向检索同项目单 Agent 记忆，同时保持固定专家身份严格隔离。项目支持群体长期文档 `MEMORY.md` 和沿用的项目日期文档 `YYYY-MM-DD.md`。Team、Group 和个人经验支持各自的 `MEMORY.md`。项目日记复用日期文件和 Shadow 索引。Team 的日期入口按完整群体坐标读写当日日记，普通项目日记沿用单 Agent 入口。
- 预取并行读取用户画像、项目与团队兜底文档及语义召回；Work/Coding/Team 统一采用 `tail_within_budget(20, 2000)` 裁剪 `USER.md` 与 0 命中 `MEMORY.md` 兜底（Work 仅在 `project` 非空时兜底，跳过超长单条且排除凭据），Work 外层预算对齐 6s、内层预取默认 5s。某一维度已有语义命中时该维度采用命中内容。Group 和个人经验使用语义召回。Work 和 Team 后台回合只预取用户画像；单人 Coding 后台同时读取项目文档。
- 文档读改按可信坐标和文档授权定位条目。编辑唯一匹配的正文段，使用 `SUPERSEDE` 记录版本关系，保留原作者、Scope、维度及分享状态。实际发起编辑的人记录在审计里。底层持锁重新校验原块和版本一致性。
- Watchdog 沿用原有文件事件和增量对账。群体文档的目录规则可反查落点，并与 API 写入共用归属字段默认值。直接编辑磁盘时，Watchdog 按路径和同文件的既有 Scope 恢复能确定的字段。

Work 的视频工具注册按客户端的可调用 `supports_video_ingest()` 能力判断，兼容宿主租约转发，不依赖客户端具体类名。共享前后底层能力一致时，视频提交和状态工具的注册与调用保持一致；缺少能力方法、方法不可调用或返回 false 时不注册。HTTP 仍不注册这两个工具；本修复不改变首份配置生效规则，也不动态追加媒体目录。

## 方案取舍

群体长期文档和群体项目日记都置于 `memory/team_memory` 下，按 F12 的稳定维度定位。独立的文件路径使普通项目日记入口只处理自己的日记。复用 Markdown 与 Shadow 以及 SDK Runtime 持有者，使同一根目录的文件监听和索引协调集中处理。

## 验证

Team Provider 和真实 HTTP 回归覆盖项目日记、授权文档预取兜底、共享文档正文修订及撤权。配置一致性用例覆盖 SDK 与服务端示例，Core 与 Swarm 回归覆盖挂载、结束排空及实际的 Team 文档落盘。定向验证使用离线模型或模型替身。

`test_agent_memory_provider_unit.py` 复用视频写入用例，覆盖租约转发后的工具注册、提交、状态查询、文档落盘和目录准入；视频 Pipeline 不完整时仍拒绝调用，并校验缺少能力、不可调用能力和 HTTP 不注册视频工具。

## 已知遗留

- 文件由磁盘直接修改时，重建可能丢失无法从路径或原文件推导的业务元数据；API 编辑保留这些字段。
- 同一会话内切项目的限制及成员撤权失败后的补偿，见 [F12 已知遗留](F12-collective-memory.md#已知遗留)。
