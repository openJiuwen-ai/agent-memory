# AutoSwarm HTTP 与经验记忆接入

日期：2026-12-22

## 1 背景与问题

AutoSwarm 首版使用 HTTP 接入 agent-memory，沿用 JiuwenSwarm 的受管 HTTP 服务装配方式：宿主构造 `HttpServer.build_personal`，在现有进程内启动本机 HTTP 监听线程，退出时关闭监听、后台任务与存储。每次任务的 runner 不创建记忆实例，记忆服务与经验处理不启动独立进程。

## 2 设计概览

Desk 的 `desk.watch` 持有 `memory_host.MemoryHost`，通过 `jiuwen_memory_adapter/autoswarm/http.py` 在每个记忆目录装配唯一 HTTP 服务。客户端读取 `<AutoSwarm home>/memory-http.json` 中的本机端口和随机令牌，使用 HTTP POST 与 Bearer 认证访问 `/autoswarm/v1/<操作>`。监听只绑定 `127.0.0.1`，请求最大 2 MiB，不允许浏览器 Origin 调用宿主操作。共享 HttpServer 同时提供已有 `/v1/<MemoryAPI 方法>`，继续使用安装凭据及原鉴权规则。

宿主操作包括 `ensure`、`portal`、`recall`、`capture`、`experience`、`experience-wake`、`profile-search`、`profile-review` 和 `continuity-task`。请求只携带 payload、目标 home、安装 ID、真实调用 ID 和主会话短期授权；模型凭据、Python 解释器和 Scope 不能由 HTTP 请求注入。响应沿用操作回执。Portal 浏览器会话绑定原安装身份、项目和经验空间，复用同一内核；页面继续隐藏团队分类。

目录租约防止重复打开存储。宿主关闭时先停止经验队列接收，等待已执行的提交，再关闭 HTTP 请求处理线程、Portal 和内核资源。端点发现文件由持有者清理；客户端在无宿主时报告不可用，不自动启动服务。

项目改绑可以沿用安装 ID，宿主重启也会清空进程缓存。Desk 因此在入队时保存服务端确定的绑定标识，并在恢复时原样提交。服务端以当前记录核验原项目，无法验证归属的旧轨迹以零新增结束。纠正反馈仅关联同一绑定下的轨迹。捕获模式独立复核，切换策略不会改变绑定标识。

AutoSwarm 新安装的默认空间名最多使用目录名的前 107 个字符，完整保留连字符和 20 位路径摘要，以兼顾 Portal 的长度限制和同名工作区隔离。已有安装和显式项目保持原绑定。

## 3 模型与配置

服务装配读取原 `service.yaml`，调用 `configure_document_pipelines` 配置文档流水线，通过 `HttpServer.build_personal` 注入完整 memory_api 配置、已有配置覆盖存储、模型实例和可信配置授权，沿用 JiuwenSwarm 的受管 HTTP 装配路径。Markdown 根、KV、Shadow、安装、成员授权和受保护模型密钥保留原路径。

模型优先级保持为 Portal 显式连接、已有记忆默认连接、首次主对话当前可用 API 模型；选择无法解析时回退主宿主默认模型。新目录为空 LLM 和 hashing embedder。只有真实主对话 recall/capture 尝试继承，子任务、ensure 和 Portal 打开均不触发。宿主从调用记录解析模型来源；原生模型读取仍为按需短期配置解析，不是独立记忆服务。`configuration.update_defaults_if` 在锁内复核空连接并持久保存，Portal 并发修改和已有不完整连接也不被覆盖。密钥不进入任务记录、HTTP JSON、命令参数或错误响应。

## 4 四类记忆

| 记忆 | HTTP 接入后的读写行为 |
|---|---|
| 用户画像 | recall/capture 复用 HookService、原轮次记录和可信画像写入端口；主用户声明整批保留 |
| 项目记忆 | 沿用安装绑定的项目与普通 Hook 召回隔离；文档、索引和权限不迁移 |
| 经验记忆 | 执行结束后写入持久队列，宿主后台线程通过 HTTP 提交，内核评价与提炼后写入经验空间 |
| Agent 画像 | 主会话检索与验收仍由 CLI、HTTP 宿主双重核对派工关系、工作区、终态回执及短期授权 |

Agent 画像按开发、测试、数据、调研、办公、多模态六个维度记录已验收任务评分。主 Agent 验收每个已派发子任务时选择一个主要维度，依据终态回执和检查到的证据给出 1–5 分：1 表示失败或不可用，2 表示明显未完成或需大幅返工，3 表示核心要求完成但有明显限制，4 表示完整正确且仅有小缺口，5 表示完整正确、已验证且无需返工。接受的任务只能评 3–5 分；失败或拒收任务只能评 1–2 分。校验依据是主 Agent 的有效授权、controller 派发关系及匹配的终态回执；子 Agent 可以在独立项目目录或系统临时目录完成工作，不要求其 workspace 与主会话目录相同。样本通过现有受信 `agent_capability` MemoryAPI 写入，元数据包含维度、分数、验收结论、任务 ID 和复核版本。

只有 AutoSwarm Portal 在会话初始化成功后启用 Agent 画像页签。宿主身份来自服务端核验的安装记录，不能通过 URL 参数、来源字段或普通 Operator 权限开启。画像的写入、召回和查看均限定在当前 AutoSwarm 安装及项目内。

Portal 的雷达图按 Agent 和维度展示当前评分。每个任务只保留最高复核版本参与计算，再对有效样本取算术平均并四舍五入到一位小数；该处理使修正过的验收结论不会重复计入。无带分数样本时显示 3.0 和“暂无样本”。旧画像样本可继续出现在对应维度的历史详情中，但因没有评分而不参与均值。用户可按 Agent、项目和维度设置 1.0–5.0 的一位小数覆盖分；启用后覆盖雷达图和分数卡的系统值，清除覆盖后恢复自动均值。覆盖保存在 AutoSwarm 记忆 home 的 `data/autoswarm-agent-profile-scores.json`，按项目空间、Agent 和维度隔离，不修改原始画像样本。

经验采集保留用户请求、真实工具调用、完整可用结果、退出码和最终答复；排除思考、ACP 旧回放、失败/取消任务及超限轨迹。无工具聊天仅在关联上一条轨迹时作为反馈提交。工具结果优先采用原始结构化值或模型可见文本，不能用短预览代替验证证据。

队列冻结 home、安装 ID、绑定标识与轨迹 ID，最多尝试三次，成功项不重复提交，纠正反馈等待前一条处理完成。`queued` 表示入队，`processed` 表示已处理，`created` 表示新增数，零新增仍是合法结果。原请求保留七天、回执三十天。默认经验空间为 `autoswarm-experience`，正文仍在 `memory/experience/EXPERIENCE.md`；经验召回至多三条并携带使用引用。安装在经验空间保留 Editor 内容权限。

## 5 上游宿主需要的修改

AutoSwarm 的 `memory.py` 使用 HTTPConnection 发送 JSON 请求；`memory_host.py` 在已有 watcher 中创建共享 HttpServer 及 HTTP 监听线程；`runner.py`、画像 CLI 和经验队列改用 HTTPMemory。Desk 通过 stdin 管道持有 watcher，退出或重连发送 EOF，等待服务与资源回收；超出有界退出时间才强制停止。经验队列继续异步处理，不创建工作进程；打包环境在 Desk 使用的 Python 3.11+ 中安装 agent-memory 的 local 依赖。

`memory` 只接受 `enabled`（布尔，默认开启）、`home`、`source` 和 `install_id`（可选字符串）。未指定 home 时使用 JIUWEN_MEMORY_HOME，否则为 AutoSwarm 记录目录下的 memory。HTTP 端口和令牌由宿主生成，不由 Agent 请求指定。

## 6 存储与队列

宿主租约和发现使用 `memory-http.lock`、`memory-http.json`；每个记忆目录以 `run/autoswarm-http.lock` 保证唯一持有者，轮次数据库使用 `data/autoswarm_turns.db`。配置、安装身份、受保护密钥、Markdown、KV 与 Shadow 由同一 HTTP 实例持有。

经验队列仅冻结目标 home、source 与安装 ID，重试始终使用 HTTP。保留目标快照可避免运行中修改配置后将待处理任务写入另一记忆目录；该机制不包含传输方式选择。首版不提供其他接入方式的迁移、发现或回退逻辑。

## 7 任务接续

原有普通记忆和经验提供事实与方法，无法独立表达跨轮次任务的绑定、进展和完成状态。新增宿主操作 `continuity-task`，复用主会话的受限 CLI 与 JiuwenSwarm Team 本机 Hook，支持 find/get/create/bind/unbind/close。模型只提供任务业务字段；宿主验证主会话授权并确定安装身份、项目、稳定会话、轮次和修订。创建自动绑定，创建和绑定后立即返回背景；后续 recall 在普通记忆之后独立追加任务背景。

选择主会话统一记录任务进展：成功轮次结束且相关子任务验收完整后，保存本轮请求与最终答复的有界摘录。子 Agent 只能读取同工作区主会话的任务背景。close 先记录 completion_pending，最终任务记忆确认后才关闭。持久请求与回执支持响应丢失后的同内容重试及主会话下一轮恢复，避免重复事件和先关闭后丢失成果。运行期新增安装通过可信维护端口更新 live connector 映射并保存配置，无需重启 Runtime；原权限校验仍由内核执行。Portal 使用当前绑定项目 scope 显示任务与记录。

未选择让每个子 Agent 独立写进展或直接关闭任务，以免未经主 Agent 验收的结果成为任务终态；也未替换普通 Hook 的路由，避免改变普通记忆的写入行为。首版保留 CLI/Hook 入口，不逐个 Provider 注册原生工具。任务绑定跟随稳定 Agent ID，新会话需显式查找和绑定；检查点只保存摘录，不宣称完整团队轨迹或另行模型总结。

自动化验证使用真实本机 HTTP、鉴权与存储、确定性模型，覆盖主会话创建和关闭、子 Agent 只读限制、未验收结果禁止写任务进度、写入响应丢失后恢复且无重复、解绑响应丢失后重放、重启恢复绑定，以及 Portal 任务目录和记录读取。
