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
- Team 共用四个工具：`team_memory_search`、`team_memory_write`、`team_memory_read` 和 `team_memory_edit`。显式工具 kind=auto 交给群体抽取；kind=daily 保存用户明确要求记录的项目日程或当日进展，通过内核受控单源日记路径落盘，不调用抽取模型；工具明确回报 written 与 written/no_new_memory 状态，合法空结果继续是零新增；`TeamLlmExtractor` 与单 Agent `AgentLlmExtractor` 均采用两阶段漏斗提示词——先围绕独立主题完整记录 `daily_memory`（保留显式主体、背景起因、关键细节与结论，避免碎片化），再以高门槛筛选具备跨任务/跨会话长期价值的条目（日常进度或拿不准时止步于 `daily_memory`）；`TeamLlmExtractor` 区分长期写作/协作规则（`user_fact`）与团队共识/职责分工（`experience`）并增加不记忆豁免、`kind`/`label` 归一化、真实来源和单源连续原文证据校验。显式提炼遇到模型返回非法 JSON 或顶层非数组时返回失败，合法空数组和去重按零新增处理。单 Agent 去重经 `is_memory_class_dedup_isolated` 与 `ShadowDedup` / `ProjectTeamDedup` 谓词下推把 `user_profile`、`long_term_memory`、`daily_memory` 分池隔离，避免完整日记与长期记忆互吞。抽取、落库日志按同一请求标识关联候选数、丢弃原因、去重数与写入数。工具请求携带文档目标、文件名和正文范围，可信坐标由宿主提供。
- `USER.md` 按同一 org、space、user 和 session 共享画像，修订沿用 SUPERSEDE 保留原归属。普通 Work/Code 只补查宿主绑定项目的群体长期记忆。Work 的普通检索仍可召回自己的日记。无会话隔离的 `main_agent` 仍可从 Team 补查同项目的普通长期记忆。
- 群体项目日记沿用 `memory/team_memory/projects/{project}/daily_memory/YYYY-MM-DD.md`，同项目同日共用文件。索引按可信 project、team 和 group 精确匹配，未分组只匹配未分组。日期读取只返回群体日记，`line_range` 先按原文件物理行取范围，再过滤坐标。没有 team 的历史或手动新增条目由同一用户通过 Portal 管理。
- 预取并行读取用户画像、项目与团队兜底文档及语义召回；Work/Coding/Team 统一采用 `tail_within_budget(20, 2000)` 裁剪 `USER.md` 与 0 命中 `MEMORY.md` 兜底（Work 仅在 `project` 非空时兜底，跳过超长单条且排除凭据），Work 外层预算对齐 6s、内层预取默认 5s。某一维度已有语义命中时该维度采用命中内容。Group 和个人经验使用语义召回。Work 和 Team 后台回合只预取用户画像；单人 Coding 后台同时读取项目文档。
- 文档读改按可信坐标和文档授权定位条目。编辑唯一匹配的正文段，使用 `SUPERSEDE` 记录版本关系，保留原作者、Scope、维度及分享状态。实际发起编辑的人记录在审计里。底层持锁重新校验原块和版本一致性。
- Watchdog 沿用原有文件事件和增量对账。群体文档的目录规则可反查落点，并与 API 写入共用归属字段默认值。直接编辑群体项目日记时，Watchdog 保留旧索引，新正文仅在能确认用户归属时恢复为该用户的私有条目。团队日记通过文档接口纠正并继承原条目坐标。

Work 的视频工具注册按客户端的可调用 `supports_video_ingest()` 能力判断，兼容宿主租约转发，不依赖客户端具体类名。共享前后底层能力一致时，视频提交和状态工具的注册与调用保持一致；缺少能力方法、方法不可调用或返回 false 时不注册。HTTP 和 Local 在初始化时读取服务能力，未声明能力时不注册。首份配置生效规则不变，不动态追加媒体目录。

## 方案取舍

群体长期文档和群体项目日记都置于 `memory/team_memory` 下，按 F12 的稳定维度定位。独立的文件路径使普通项目日记入口只处理自己的日记。复用 Markdown 与 Shadow 以及 SDK Runtime 持有者，使同一根目录的文件监听和索引协调集中处理。

## 验证

Team Provider 和真实 HTTP 回归覆盖项目日记、授权文档预取兜底、共享文档正文修订及撤权。配置一致性用例覆盖 SDK 与服务端示例，Core 与 Swarm 回归覆盖挂载、结束排空及实际的 Team 文档落盘。定向验证使用离线模型或模型替身。

`test_agent_memory_provider_unit.py` 复用视频写入用例，覆盖租约转发后的工具注册、提交、状态查询、文档落盘和目录准入；视频 Pipeline 不完整时仍拒绝调用，并校验缺少能力、不可调用能力和 HTTP 未声明视频能力时不注册视频工具。

## 已知遗留

- 文件由磁盘直接修改时，重建可能丢失无法从路径或原文件推导的业务元数据；API 编辑保留这些字段。
- **共享日记中相同正文无法分别管理。** 同一项目同一天，不同 Team 或 Group 的独立新增可能产生完全相同的正文。两条记忆在影子索引中有各自的 ID，Markdown 块仍按正文定位。无法唯一确认块归属时，团队记忆编辑、按条目改写、遗忘和删除都会被拒绝，Portal 操作也受此限制。仅从文件移除其中一块时，两个索引条目仍对应同一正文，定位歧义依然存在。所有同正文块均已缺失时，授权用户可按条目 ID 清理残留索引。普通和群体日记的统一块定位留待后续处理。
- 同一会话内切项目的限制及成员撤权失败后的补偿，见 [F12 已知遗留](F12-collective-memory.md#已知遗留)。


## Issue #402 日程可靠保存

日期：2026-12-11。工具写入的单段助手材料曾受交付导向提示词影响而漏提日程，空候选又被统一包装为 success=true。现在显式 kind=daily 直接保留来源正文并附观察日期（无发生时间时取部署本地日期，保证锚点与日记文件日期同一天），复用群体成员校验、日记可见性、去重和文档/索引写入；自动抽取提示词同步明确日程资格。计划不转换为完成，未来事件日期与观察日期独立。

拒绝仅降低温度或增加 few-shot 作为可靠性保证；拒绝从正文关键词猜测分类、伪造真人来源、直接写 Markdown 或套用普通 Work 路径绕过群体契约。保持 MemoryAPI 的列表返回类型，工具用 written 明示零新增，空结果的具体原因由已有关联日志及补充审计计数辨别，不虚构 no_candidates/deduplicated 回执。

验证：memory 的 SDK 日程/完成事实、候选解析、工具契约及真实 HTTP 回归合计 68 passed；本地 swarm-develop + agent-memory + agent-core 的真实 Runner 回归 4 passed（自动回写、显式 daily × Work/Code），验证工具回执、实际落盘及独立 Provider 的检索和预取。覆盖多条结果计数、去重、观察日期、事件时间、成员撤权、非法来源和缺少项目的拒绝。Provider 兼容性全文件 189 项执行中 188 项通过，1 项旧空结果断言更新到新契约后，相关错误处理参数组重跑 22 passed；未因测试修改重跑其他已通过且不受影响的用例。Windows Portal ACL 检查在沙箱中受限，该兼容性回归通过正常权限执行。未执行真实在线模型质量评估；自动抽取仍受模型能力影响，确定性保证适用于显式 kind=daily 路径。
