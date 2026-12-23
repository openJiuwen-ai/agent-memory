# AutoSwarm HTTP 记忆接入

AutoSwarm Desk 现有 Python 监听进程持有每个记忆目录唯一的 HTTP 实例。主 Agent、子 Agent 的 runner 通过带随机令牌的本机 HTTP JSON 调用该宿主，由宿主直接调用本目录 `http.py` 和公开 MemoryAPI；记忆服务与经验处理使用宿主线程。

## 模型优先级

1. 记忆 Portal 显式保存的模型连接。
2. 已初始化或显式配置的记忆默认连接。
3. 首次主对话当前选中的可用 API 模型；无法解析时回退该主对话宿主的默认模型。

新目录使用空 LLM 和 hashing embedder。ensure、Portal 打开和子任务不会触发模型继承。Desk 根据真实主调用记录取得选择及原生解释器，`_jiuwen_model.py` 在 JiuwenSwarm 环境中读取完整连接；这是按需解析宿主模型的短期进程，并非记忆运行进程。已有连接时不再运行解析器。

`model_defaults.py` 将 AutoSwarm 的条件传入 HTTP `configuration.update_defaults_if`，在同一配置锁内判断和更新。Portal 并发保存优先；连接继承后持久保存，切换聊天模型和重启不会覆盖。仅修改温度不阻止空连接继承；不完整的显式连接也予以保留。密钥复用已有受保护配置库，不写入 YAML、任务记录、命令参数或 HTTP。规则仅适用于 AutoSwarm。

原生模型解析超时、进程失败或连接信息不完整时，本轮继续使用现有配置，下次携带模型信息且仍未配置模型时重试。配置写入和授权错误仍会报告。

## 工作区与自动捕获

HTTP 和 CLI 新建 AutoSwarm 安装时，若指定工作区且未指定项目，默认空间名由最多 107 个目录名字符、连字符和规范化绝对路径的 20 位摘要组成，总长不超过 Portal 的 128 字符限制。不同父目录下的同名工作区因此使用独立的项目空间。显式指定的项目和已有安装保留原绑定，已共用空间的历史安装不会自动拆分。

每次召回和捕获都读取当前安装的捕获策略。`off` 保留召回，停止自动写入普通记忆、用户画像与任务进度。`task` 仅自动记录已绑定的任务进度。`all` 同时允许普通轮次捕获。

## 普通记忆与画像

普通召回在任务开始前运行，成功且最终答复非空后捕获。HTTP 复用普通 Hook 的轮次记录、过滤和写入回执；不传 JiuwenSwarm 场景，也不开放团队记忆。Portal 页签隐藏团队分类，新增默认使用当前绑定的写入范围。仓库沿用通用 Portal 的列表、搜索、筛选和分页：只用当前安装身份查询当前绑定空间，不强制筛选业务 `project`，因此同空间内有权限访问的多个业务项目可以一起展示。详情及编辑沿用同一身份，不枚举其他安装或切换令牌；其他空间的历史记忆不合并展示。安装断开、身份或空间绑定变化、令牌失效后，旧页签拒绝访问。会话召回继续使用原项目隔离规则。

显式声明的个人职业信息、交流及阅读偏好、开发环境和学习目标支持一次多项完整写入。混合个人偏好与项目内容的消息走普通抽取，避免仅一条偏好命中快捷规则就跳过整轮其余信息。

能力画像继续由主会话在实际派工前检索、终态验收后写入。AutoSwarm 在 CLI 和 HTTP 宿主两端验证短期主会话授权、派工关系、工作区和终态回执。子 Agent 不继承该授权。画像仍经 MemoryAPI 的受信 `agent_capability` 分支落盘，不用新的数据接口。

## 经验轨迹

Desk 在入队时保存服务端返回的 `installation_binding`，重试和重启恢复均原样提交。服务端根据当前安装 ID、身份、项目、连接器、宿主及工作区重新计算标识。安装已断开、工作区不匹配、安装 ID 或标识缺失、标识不一致时，服务端返回 `status=processed`、`created=0`、`reason=installation_unavailable`，队列停止重试。经验请求只使用现有连接和令牌，不会创建安装、重新连接或补授空间权限。

Desk 与 agent-memory 需配套升级。旧队列缺少绑定标识时跳过写入，不能用当前项目补填。纠正反馈只关联同一绑定下的上一条轨迹。经验查询无需该标识。

服务端在每次提交或重试时复核安装的最新捕获策略。只有 `all` 允许写入经验轨迹。切换到 `off` 或 `task` 后，已排队的有效轨迹会收到 `status=processed`、`created=0`、`reason=capture_disabled` 的回执，队列停止重试，经验查询仍可用。

`run` / `resume` 正常结束且有最终答复时，采集用户请求、真实工具调用及结果、最终答复。失败、取消、思考事件、ACP 旧回放及超限轨迹跳过。无工具聊天仅在有上一条轨迹时提交纠正反馈。

请求先写入 `<AutoSwarm home>/memory-experience/<call_id>.json`，冻结记忆目录和安装 ID。Desk HTTP 宿主的后台线程读取队列并直接调用 HTTP，任务返回不等待经验模型调用。首次 HTTP 装配补齐具名经验组件，默认使用 `autoswarm-experience` 空间，保留已有显式装配。评价与提炼继续由原内核处理，不将进程退出转换为外部成功评分。

`queued` 只代表入队，最终以队列的 `status`、`response.created` 和 `error_code` 为准。超时与失败最多尝试三次并保持轨迹 ID；成功项不重复提交。纠正反馈等待上一条轨迹确认处理后发送。后台线程在启动、唤醒及周期扫描时恢复队列，原请求保留七天、回执三十天。`python -m autoswarm.experience <AutoSwarm home>` 只唤醒正在运行的 Desk 宿主。

普通召回后单独检索至多三条经验，使用引用随下一条轨迹回传。正文仍落到文档根的 `memory/experience/EXPERIENCE.md`，Portal 使用同一 HTTP 实例及绑定的经验空间访问。

内核经验 `list/get` 要求 Editor 内容角色；可信宿主初始化时将安装身份在该经验空间中的既有 Contributor/Viewer 补齐为 Editor，保留治理角色。浏览器不能指定成员或角色。轨迹仍按源项目与会话提交，提炼结果统一落在配置的经验空间。

## 任务接续

主 Agent 通过 `memory continuity-task --input FILE` 使用任务管理；FILE 是 UTF-8 JSON，业务字段如下。JiuwenSwarm Team 主 Agent 使用本地 `AUTOSWARM_HOOK_V1` 的 `continuity-task` 操作，由 AutoSwarm 本机桥接执行。此入口对应 `agent_memory_continuity_task`，首版复用受限 CLI/Hook，没有逐个 Provider 注册原生工具。

| operation | 业务字段 | 行为 |
|---|---|---|
| find | 可选 query | 无 query 时查本会话绑定；有 query 时检索当前项目内可访问任务 |
| get | task_id | 读取当前任务状态和背景引用 |
| create | title、description | 创建并绑定当前主会话，返回任务背景 |
| bind | task_id | 绑定已有任务并返回背景；切换前先解绑 |
| unbind | task_id | 解除当前会话绑定，任务保留 |
| close | task_id、reason | 返回 completion_pending，本轮最终记录确认后关闭 |

短期主会话授权由 CLI 和 HTTP 宿主双重验证。安装身份、项目、connector、稳定会话 ID、调用 ID 和修订不由模型填写。绑定随 AutoSwarm Agent ID 保存，正常 resume 和 Desk 重启后继续有效；新会话或切换为新 Agent ID 时需查找并绑定旧任务，不按标题自动合并。

绑定后，每轮普通记忆召回之外追加任务背景；同工作区的直接子 Agent 可以读取主会话背景，不能管理任务或写入任务进度。主 Agent 成功结束且子任务均完成所需验收后，自动写入本轮请求最多 2000 字符、最终答复最多 6000 字符的摘录；这是任务进展记录，不另做一次 LLM 总结。未绑定时不生成任务记录，普通记忆、经验和能力画像保持原流程。

close 表示提交结束意图，不能立即宣称已关闭。宿主先保存最终记录，确认记忆 ID 后再关闭。写入或关闭响应丢失时保留冻结请求及回执，下一次主会话召回恢复；同事件不重复记账。恢复信息位于 `<memory.home>/data/autoswarm-tasks/`，任务登记和事件正文仍由原内核存储管理。Portal 的任务记忆页使用当前安装绑定的项目范围读取任务与记录，不提供 Agent 管理授权。

可这样对话：“为订单接口改造创建一个接续任务，记录目标和剩余步骤”；后续说“继续这个任务，先读取上次进展”；全部完成后说“保存最终成果并结束这个任务”。是否实际调用以工具回执为准，口头回复不代表保存成功。

## 运行环境

Desk 所选 Python 必须是 3.11+ 并安装本项目及 `[local]` 依赖；开发环境可直接选择 agent-memory 的 `.venv`。`memory` 配置只接受 `enabled`、`source`、`home` 和 `install_id`。打包流程将 agent-memory 安装到 Desk 自带的 Python。

服务使用 `service.yaml`、模型覆盖库、受保护密钥、安装记录、Markdown 和数据库保存配置与记忆。宿主发现与进程租约使用 `memory-http.json`、`memory-http.lock`；存储目录租约使用 `run/autoswarm-http.lock`，轮次记录使用 `data/autoswarm_turns.db`。纯 CLI 可显式运行 `python -m autoswarm.desk.watch --home <AutoSwarm home>` 持有 HTTP 服务，客户端在宿主未运行时报告不可用。
